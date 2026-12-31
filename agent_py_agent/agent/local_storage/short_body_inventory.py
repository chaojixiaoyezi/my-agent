"""仅票据生效期间存在的回导清单。不根据缺件、行号范围或预览完整性推导授权。"""
from __future__ import annotations

import hashlib
import json
import os
import stat

from ..common.nofollow_fs import open_directory_beneath
from .body_chunks import row_revision as version
from .schema import _read_local_state, _write_local_state
from .short_body_schema import DUE_SCHEMA as _DUE_SCHEMA
from .short_body_schema import INVENTORY_SQL
from .short_body_ticket import CLOSED_KEY, SHORT_BODY_CURSOR, complete_preview, managed_body
from .short_body_ticket import EXPORT_KEY as EXPORT_KEY


class DueLayoutChanged(ValueError):
    pass


def due_layout(conn, cursor):
    objects = dict(conn.execute(
        "SELECT name,sql FROM sqlite_schema WHERE tbl_name COLLATE NOCASE='maintenance_short_body_due' "
        "OR name COLLATE NOCASE IN ('maintenance_short_body_due','maintenance_short_body_due_at')"))
    if "due_table" not in cursor and not objects:
        return False
    if type(cursor.get("due_table")) is int and cursor["due_table"] == 1 and objects == _DUE_SCHEMA:
        return True
    raise DueLayoutChanged("LOCAL_STORE_WORKSPACE_CHANGED")


def require_restore_inventory(conn, cursor):
    # A due page can revisit a completed cursor for the first time on this release.
    # Check the positive restore table before attempting an unlink, never recreate it.
    shape = [(r[1], r[2], r[3], r[5]) for r in conn.execute("PRAGMA main.table_info(maintenance_short_bodies)")]
    if type(cursor.get("inventory")) is not int or cursor["inventory"] != 1 or shape != [
        ("rid", "INTEGER", 0, 1), ("version", "BLOB", 1, 0), ("present", "TEXT", 0, 0)
    ] or conn.execute("SELECT 1 FROM sqlite_schema WHERE tbl_name='maintenance_short_bodies' "
                      "AND type NOT IN ('table','index') LIMIT 1").fetchone():
        raise DueLayoutChanged("LOCAL_STORE_WORKSPACE_CHANGED")


def start_due(conn, cursor):
    if due_layout(conn, cursor):
        raise DueLayoutChanged("LOCAL_STORE_WORKSPACE_CHANGED")
    for ddl in _DUE_SCHEMA.values():
        conn.execute(ddl)
    cursor["due_table"] = 1


def owed(conn, now):
    return conn.execute("SELECT 1 FROM maintenance_short_body_due WHERE due<=? LIMIT 1", (now,)).fetchone() is not None


def start(conn, cursor):
    # 绝不领用上代遗留的表。和首个游标一起提交；影子重建随 local.db 复制。
    conn.execute(INVENTORY_SQL)
    start_due(conn, cursor)
    conn.execute("DELETE FROM metadata WHERE key=?", (CLOSED_KEY,))
    cursor.update(inventory=1, entries=0, skipped={}, samples={})
    # 整个前缀仍须在激活时可导回，直到维护入口把逐页登记与自己的 after 同一次保存。
    through = conn.execute("SELECT max(rowid) FROM records").fetchone()[0]
    track_committed_page(conn, cursor, after=None, through=through)


def track_committed_page(conn, cursor, *, after, through):
    """登记当前事务内已经扫描的 rowid 区间 (after, through]，不提交或代推调用方的游标。"""
    from .models import PREVIEW_CHARS

    if through is None or conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='ls_body_revision'",
    ).fetchone() is None:
        return
    lower, args = ("", (through,)) if after is None else (" AND r.rowid>?", (through, after))
    # 首次切换从库内正文表找起：旧版留下的几十万条记录大多还没有库内正文，从记录表找起要占着写锁把整张表读一遍。
    pair = "ls_body_revision v CROSS JOIN records r" if after is None else "records r CROSS JOIN ls_body_revision v"
    rows = conn.execute(
        "SELECT r.rowid,r.id,r.content_path,r.content_hash,r.created_at,r.updated_at,v.revision "
        f"FROM {pair} "
        f"WHERE v.record_id=r.id AND r.rowid<=?{lower} AND v.state='committed' AND typeof(v.total_chars)='integer' "
        "AND v.total_chars<=? ORDER BY r.rowid", (*args, PREVIEW_CHARS))
    for row in rows:
        stamp = version(row)
        if row["revision"] == stamp:
            _track_version(conn, cursor, row["rowid"], stamp)


def _track(conn, cursor, row, inline):
    rid = row["rowid"]
    if not inline:
        cursor["entries"] -= conn.execute("DELETE FROM maintenance_short_bodies WHERE rid=?", (rid,)).rowcount
        return
    _track_version(conn, cursor, rid, version(row))


def _track_version(conn, cursor, rid, stamp):
    added = conn.execute("INSERT INTO maintenance_short_bodies(rid,version) VALUES(?,?) "
                         "ON CONFLICT(rid) DO NOTHING", (rid, stamp)).rowcount
    if not added:
        conn.execute("UPDATE maintenance_short_bodies SET version=? WHERE rid=? AND version<>?", (stamp, rid, stamp))
    cursor["entries"] += added


def track_write(conn, record_id, inline):
    # 在原 records/FTS 事务内。短改长或改回外置不再补旧短件；新短写仍须兼容旧读者。
    cursor = json.loads(_read_local_state(conn, SHORT_BODY_CURSOR))
    row = conn.execute("SELECT rowid,id,content_path,content_hash,created_at,updated_at FROM records WHERE id=?",
                       (record_id,)).fetchone()
    _track(conn, cursor, row, inline)
    if cursor["pending"] and cursor["pending"][1] == record_id:
        clear_pending(cursor)
    _write_local_state(conn, SHORT_BODY_CURSOR, json.dumps(cursor, sort_keys=True))


def clear_pending(cursor):
    cursor["pending"] = None
    cursor.pop("pending_version", None)


def pending_version(cursor, pending, row):
    # 五项断点沿用原格式。额外绑定本代与原行版本，才能区分同 ID、同内容的前台重写。
    data = json.dumps([cursor["epoch"], pending]).encode()
    return hashlib.sha256(data + version(row)).hexdigest()


def track_pending(conn, cursor):
    # 旧断点没有时间版本，仅凭路径和内容相同不能证明缺件仍属于原行。
    # 改写或证据不足：33 字节哨兵绝不等于 32 字节行版本，导回仍须核实当前私有单链现件。
    if pending := cursor["pending"]:
        rid, ident, _, _, _ = pending
        row = conn.execute("SELECT rowid,id,content_path,content_hash,created_at,updated_at FROM records "
                           "WHERE rowid=? AND id=?", (rid, ident)).fetchone()
        if row is None:
            return
        _track_version(conn, cursor, rid, pending_stamp(cursor, row))


def pending_stamp(cursor, row):
    """只读估算与正式登记共用同一断点版本判断。"""
    pending = cursor["pending"]
    if ((row["content_hash"], row["content_path"]) == (pending[2], pending[3])
            and cursor.get("pending_version") == pending_version(cursor, pending, row)):
        return version(row)
    return b"\x00" + hashlib.sha256(json.dumps(pending).encode()).digest()


def note(result, reason, rid):
    totals = result.setdefault("skipped", {})
    totals[reason] = totals.get(reason, 0) + 1
    sample = result.setdefault("samples", {}).setdefault(reason, [])
    if len(sample) < 5:
        sample.append(rid)


def merge(total, result):
    total["restored"] = total.get("restored", 0) + result["restored"]
    totals = total.setdefault("skipped", {})
    samples = total.setdefault("samples", {})
    for reason, count in result["skipped"].items():
        totals[reason] = totals.get(reason, 0) + count
        samples[reason] = (samples.get(reason, []) + result["samples"][reason])[:5]


def reason_for(info, raw, *, mismatch=False):
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        return "not_private"
    if info.st_nlink != 1:
        return "links"
    if info.st_size > len(raw):
        return "larger"
    if mismatch or info.st_size != len(raw):
        return "differs"
    return "present"


def observe_skip(store, cursor, row, reason):
    # 不在回导时扫描未退行。只汇总原维护片已见的异常；同长且未比较的文件不声称内容相同。
    if reason not in {"mismatch", "unsafe", "whitespace", "no_empty_lock"}:
        return
    path, raw = managed_body(store, row), complete_preview(row)
    if path is None or raw is None:
        return
    try:
        fd = open_directory_beneath(store.root, path.parent.relative_to(store.root).parts, require_dir_fd=True)
        try:
            info = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
        finally:
            os.close(fd)
    except OSError:
        return
    kind = reason_for(info, raw, mismatch=reason == "mismatch")
    if kind != "present":
        note(cursor, kind, row["scan_id"])
