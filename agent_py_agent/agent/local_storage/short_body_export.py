"""LocalStore 原位域。只在 K0 已封口的回导批次内补件；不接管长文或自定义目录。"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import sqlite3
import stat
import time
import uuid
from collections import Counter
from contextlib import ExitStack, closing
from decimal import Decimal, DecimalException
from pathlib import Path

from ..common.nofollow_fs import open_directory_beneath
from ..contracts.storage_lane_budget import STORAGE_LANE_SLICE_ENTRIES
from ..io.readonly_sqlite import _projection_directory, _regular_file_stat, _verify_sidefiles
from ..io.sqlite_pool import open_budgeted_sqlite
from . import short_body_inventory as inventory
from .body_chunks import BodyReadError, body_read_view, read_stored_body, stored_byte_length
from .events import read_events_db_identity
from .fts_downgrade_flat import _STATE_KEY
from .records import SHORT_BODY_CURSOR, _LocalStoreRecordHelpers, complete_preview, managed_body
from .schema import _read_local_state, _write_local_state

_EXPORT_KEY = inventory.EXPORT_KEY
FTS_PENDING = "LOCAL_STORE_FTS_DOWNGRADE_PENDING"


def downgrade_pending(conn):
    """不用校验或装载整个 FTS 作业，空值或完成态的原像登记也不能忽略。"""
    registered, table = conn.execute(
        "SELECT EXISTS(SELECT 1 FROM metadata WHERE key=?),"
        "EXISTS(SELECT 1 FROM sqlite_master WHERE name='maintenance_fts_job')", (_STATE_KEY,)
    ).fetchone()
    if registered or not table:
        return bool(registered)
    return any(slot != 1 or phase != "complete" for slot, phase in
               conn.execute("SELECT slot,phase FROM maintenance_fts_job LIMIT 2"))


def _require(ok, reason="BODY_CHANGED"):
    if not ok:
        raise ValueError(f"LOCAL_STORE_EXPORT_{reason}: 短正文导回凭据未通过复核。"
                         "系统停止本次导回，保留现有文件和已保存的进度。")


def workspace_key(root: Path, db: Path) -> str:
    parts = db.relative_to(root).parts
    _require(root.is_absolute() and ".." not in db.parts and (
        parts in {("data", "local.db"), ("data", "local_store", "local.db"), ("local_store", "local.db")}
        or len(parts) == 6 and parts[:3] == ("workspace", "runtime", "workspaces")
        and parts[-2:] == ("local_store", "local.db")
    ), "WORKSPACE")
    return "/".join(parts)


def workspace_value(db, conn):
    # 工作区锚点和随影子重建保留的逻辑库身份共同绑定；重建会更换数据库 inode。
    identity = read_events_db_identity(conn)
    _require(re.fullmatch("[0-9a-f]{32}", identity), "DATABASE")
    with _projection_directory(db, read_only=True) as (fd, verify):
        info = os.fstat(fd)
        _require(_regular_file_stat(db, require_owner=True) is not None, "DATABASE")
        verify()
    return json.dumps([info.st_dev, info.st_ino, identity]).encode()


def _stat(fd, name):
    try:
        value = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    _require(stat.S_ISREG(value.st_mode) and value.st_uid == os.geteuid()
             and not value.st_mode & 0o077, "NOT_PRIVATE")
    return value


def _same_file(info, seen):
    return (info and os.path.samestat(info, seen) and info.st_size == seen.st_size
            and info.st_mtime_ns == seen.st_mtime_ns and info.st_ctime_ns == seen.st_ctime_ns
            and info.st_nlink == seen.st_nlink)


def _read(fd, name, seen, links, raw):
    _require(seen and seen.st_nlink == links and seen.st_size <= len(raw))
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as f:
        _require(_same_file(os.fstat(f.fileno()), seen))
        data = f.read(len(raw) + 1)
        _require(_same_file(os.fstat(f.fileno()), seen) and _same_file(_stat(fd, name), seen))
        return data


def _set_body_time(fd, updated_at):
    # 按秒值的十进制表示转纳秒，避免浮点乘法丢失低位。无可信正时间就保留写入时刻。
    try:
        value = Decimal(str(updated_at)).scaleb(9)
    # absent: updated_at 不是数：没有可信的正时间，保留写入时刻
    except DecimalException:
        return
    if not value.is_finite() or not 1 <= value < time.time_ns():
        return
    stamp = int(value)
    try:
        os.utime(fd, ns=(stamp, stamp))
    # absent: 平台不支持按 FD 改时间（os.utime 抛 NotImplementedError）：保留写入时刻
    except NotImplementedError:
        return
    except OSError as exc:
        # 仅明确不支持的文件系统退回原写入时间；权限或 I/O 故障仍须在发布前中止。
        if exc.errno not in (errno.ENOSYS, errno.ENOTSUP):
            raise


def _stage(fd, temp, raw, saved, updated_at):
    # 只有当前已登记的名字可以续写，且只能补齐已核验的前缀。
    flags = os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    if saved is None:
        flags |= os.O_CREAT | os.O_EXCL
        size = 0
    else:
        prefix = _read(fd, temp, saved, 1, raw)
        _require(raw.startswith(prefix) and len(prefix) == saved.st_size, "TEMP_CHANGED")
        flags |= os.O_APPEND
        size = len(prefix)
    with os.fdopen(os.open(temp, flags, 0o600, dir_fd=fd), "wb") as f:
        current = os.fstat(f.fileno())
        _require(current.st_nlink == 1 and (saved is None or _same_file(current, saved)))
        f.write(raw[size:])
        f.flush()
        _set_body_time(f.fileno(), updated_at)
        os.fsync(f.fileno())
    _require(_read(fd, temp, _stat(fd, temp), 1, raw) == raw)


def _link(fd, temp, name):
    os.link(temp, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)


def _restore_sidecar(fd, name):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    try:
        sidecar = os.open(name + ".lock", flags, 0o600, dir_fd=fd)
    except FileExistsError:
        return
    try:
        if stat.S_IMODE(os.fstat(sidecar).st_mode) != 0o600:
            os.fchmod(sidecar, 0o600)
    finally:
        os.close(sidecar)


def _finish(fd, temp, name, raw):
    target = _stat(fd, name)
    _require(target and target == _stat(fd, temp) and _read(fd, temp, target, 2, raw) == raw)
    # 暂名仍能证明本批归属时才补旁件；先同步这一对，再摘暂名。
    _restore_sidecar(fd, name)
    os.fsync(fd)
    os.unlink(temp, dir_fd=fd)
    os.fsync(fd)


def _publish(fd, name, raw, temp, target, updated_at):
    # 只有登记时缺席的目标走这里。即使中断后暂名已经清掉，仍须按本批产物重读验字节。
    saved = _stat(fd, temp) if temp else None
    if target is None:
        _require(temp, "MISSING")
        _stage(fd, temp, raw, saved, updated_at)
        _link(fd, temp, name)
    if target is None or saved:
        _finish(fd, temp, name, raw)
    _require(_read(fd, name, _stat(fd, name), 1, raw) == raw)


def _page(conn, after):
    where, args = ("", ()) if after is None else ("WHERE i.rid>?", (after,))
    # 以正向清单为外表，已删行也消费游标，但不生成任何文件。
    return conn.execute(
        "SELECT i.rid AS rowid,i.version,i.present,r.id,r.content_path,r.content_hash,r.content_preview,"
        "r.created_at,r.updated_at FROM maintenance_short_bodies i LEFT JOIN records r ON r.rowid=i.rid "
        f"{where} ORDER BY i.rid LIMIT ?", (*args, STORAGE_LANE_SLICE_ENTRIES)).fetchall()


def _intent(conn, token, digest, rows, previous):
    nonce = uuid.uuid4().hex if previous is None else previous["nonce"]
    intent = dict(token=token, nonce=nonce, digest=digest, first=rows[0]["rowid"])
    _require(re.fullmatch("[0-9a-f]{32}", nonce) and previous in (None, intent), "INTENT_CHANGED")
    if previous is None:
        _write_local_state(conn, _EXPORT_KEY, json.dumps(intent))
        conn.commit()
    return nonce


def _observe(fd, name):
    try:
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None, None
    return info, json.dumps([info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_nlink,
                             info.st_size, info.st_mtime_ns, info.st_ctime_ns])


def _export_evidence(conn, row, *, size_only=False, admitted=False):
    # 调用者已从本轮正向清单（容量预检也可来自已验版本的 pending）选中当前行；
    # 这不是开户或给无票行补正文的入口。
    with body_read_view(conn):
        try:
            body = read_stored_body(conn, row, raw=not size_only, text=False)
        except BodyReadError as exc:
            from .body_legacy import known_pre_body

            if (not admitted or exc.reason != "LS_BODY_SCHEMA_UNSUPPORTED"
                    or not known_pre_body(conn, enrolled_short=True)):
                raise
            body = None  # 1217.1 旧短件登记仅证明这一行；完整预览仍须逐字节验哈希。
        if body is not None:
            return (body.length if size_only else body.raw), True
        raw = complete_preview(row)
        _require(raw is not None, "INVENTORY_CHANGED")
        return (len(raw) if size_only else raw), False


def _export_source(conn, row, *, size_only=False, admitted=False):
    value, _stored = _export_evidence(conn, row, size_only=size_only, admitted=admitted)
    return value


class BodyExportIncomplete(ValueError):
    def __init__(self, retained, reasons):
        self.retained = retained
        self.reasons = dict(reasons)
        unaccounted = retained - sum(reasons.values())
        if unaccounted > 0:
            self.reasons["unverified"] = unaccounted
        super().__init__(f"LOCAL_STORE_EXPORT_INCOMPLETE: retained_versions={retained} reasons={self.reasons}")


def _body_tables(conn):
    return tuple(r[0] for r in conn.execute(
        "SELECT name FROM sqlite_schema WHERE type='table' AND name IN ('ls_body','ls_body_revision')"))


def _body_version_count(conn, tables):
    if not tables:
        return 0
    union = " UNION ".join(f"SELECT DISTINCT record_id,revision FROM {table}" for table in tables)
    return conn.execute(f"SELECT count(*) FROM ({union})").fetchone()[0]


def _settle_verified(conn, tables, keys, *, clear):
    # keys 只来自本次按记录版本取出的精确字节，并已经逐字节重读发布的文件。
    if clear:
        for table in tables:
            conn.executemany(f"DELETE FROM {table} WHERE record_id=? AND revision=?", keys)
        return 0
    return len(keys)


def _restore_page(conn, store, rows, token, pending, writing, digest, result):
    # 页内复用桶 fd；登记时见到的旧件只做不跟随的 stat，绝不开正文、改权限或动链接。
    # 旧件身份随页意图先于任何暂存提交，续做不能把自己先前暂存的件重归为旧件。
    fresh = writing and pending is None
    directories, missing, verified, skipped_keys = {}, [], [], []
    with ExitStack() as stack:
        for row in rows:
            rid = row["rowid"]
            present = row["present"]
            if row["id"] is None:
                digest.update(json.dumps([rid, "erased"]).encode())
                continue
            current = inventory.version(row)
            changed = current != row["version"]
            path = managed_body(store, row)
            _require(path is not None, "INVENTORY_CHANGED")
            if path.parent not in directories:
                try:
                    fd = open_directory_beneath(store.root, path.parent.relative_to(store.root).parts,
                                                create=writing and not changed, require_dir_fd=True)
                except FileNotFoundError:
                    if changed:
                        _require(False, "INVENTORY_CHANGED")
                    raise
                stack.callback(os.close, fd)
                directories[path.parent] = fd
            fd = directories[path.parent]
            target, stamp = _observe(fd, path.name)
            if changed:
                # 前台改写或复用 rowid 后，只有当前行自己的独立私有正文可跳过。
                # 新件可以是长文；决不拿旧授权补新件，续做也不能追认意图提交后才出现的件。
                _require(target is not None and stat.S_ISREG(target.st_mode)
                         and target.st_uid == os.geteuid() and not target.st_mode & 0o077
                         and target.st_nlink == 1 and (fresh or present is not None), "INVENTORY_CHANGED")
            if fresh:
                _require(present is None, "INTENT_CHANGED")
                if stamp is not None:
                    conn.execute("UPDATE maintenance_short_bodies SET present=? WHERE rid=?", (stamp, rid))
                    present = stamp
            if present is not None:
                _require(present == stamp, "PRESENT_CHANGED")
                # 原有文件只看元数据。使用实际库中字节长度，不把换行归一化的预览当物理长度。
                reason = "reexternalized"
                if not changed:
                    raw = _export_source(conn, row, admitted=True)
                    reason = inventory.reason_for(target, raw)
                    if reason == "present":
                        reason = "preexisting_unverified"
                inventory.note(result, reason, rid)
                skipped_keys.append(((row["id"], current), reason))
            else:
                missing.append((rid, fd, path.name, row, target))
            # 未改写行保持旧批次的摘要格式；跳过的改写行另绑定当前记录版本。
            evidence = [rid, row["version"].hex(), present]
            if changed:
                evidence.append(current.hex())
            digest.update(json.dumps(evidence).encode())
        page_digest = digest.hexdigest()
        if writing:
            nonce = _intent(conn, token, page_digest, rows, pending)
        for rid, fd, name, row, target in missing:
            raw, stored = _export_evidence(conn, row, admitted=True)
            temp = None
            if writing:
                key = f"{token}:{nonce}:{page_digest}:{rid}".encode()
                temp = ".export-local-" + hashlib.sha256(key).hexdigest()
            if not writing and stored:
                reason = "missing" if target is None else inventory.reason_for(target, raw)
                if reason == "present" and _read(fd, name, target, 1, raw) != raw:
                    reason = "differs"
                if reason != "present":
                    inventory.note(result, reason, rid)
                    skipped_keys.append(((row["id"], row["version"]), reason))
                    continue
            else:
                _publish(fd, name, raw, temp, target, row["updated_at"])
            result["restored"] += 1
            if stored:
                verified.append((row["id"], row["version"]))
    return verified, skipped_keys


def _restore_pages(conn, store, token, cursor, verify_only, *, clear=False):
    saved = _read_local_state(conn, _EXPORT_KEY)
    pending = None if saved is None else json.loads(saved)
    _require(pending is None or pending.get("token") == token, "INTENT_CHANGED")
    done = pending if pending and "complete" in pending else None
    _require(not verify_only or done, "INTENT_CHANGED")
    if done:
        pending = None
    elif pending is None and cursor["pending"]:
        inventory.track_pending(conn, cursor)
        inventory.clear_pending(cursor)
        _write_local_state(conn, SHORT_BODY_CURSOR, json.dumps(cursor, sort_keys=True))
    result = dict(restored=0, skipped=cursor["skipped"], samples=cursor["samples"])
    after, seen, verified_count = None, 0, 0
    tables = _body_tables(conn)
    reasons = Counter()
    digest = hashlib.sha256()
    while rows := _page(conn, after):
        # 续做时重验此前每页，页摘要串接前缀，不能只靠最后一个 rowid 证明完整性。
        before = pending is not None and rows[0]["rowid"] < pending["first"]
        writing = not done and not before
        keys, skipped_keys = _restore_page(conn, store, rows, token, pending, writing, digest, result)
        verified_count += _settle_verified(conn, tables, keys, clear=clear)
        if "ls_body_revision" in tables:
            for key, reason in skipped_keys:
                if conn.execute("SELECT 1 FROM ls_body_revision WHERE record_id=? AND revision=?", key).fetchone():
                    reasons[reason] += 1
        if writing:
            pending = None
        after = rows[-1]["rowid"]
        seen += len(rows)
    _require(pending is None and seen == cursor["entries"], "INVENTORY_CHANGED")
    receipt = dict(token=token, complete=digest.hexdigest())
    if done:
        _require(done == receipt, "INVENTORY_CHANGED")
    retained = _body_version_count(conn, tables) - verified_count
    if retained:
        raise BodyExportIncomplete(retained, reasons)
    if not done:
        _write_local_state(conn, _EXPORT_KEY, json.dumps(receipt))
        conn.commit()
    return result


def _run(conn, store, token, epoch, verify_only, lowered, cleanup):
    saved = _read_local_state(conn, SHORT_BODY_CURSOR)
    if saved is None:
        _require(lowered and _read_local_state(conn, inventory.CLOSED_KEY) == token, "INVENTORY_REQUIRED")
        return dict(restored=0, skipped={}, samples={})
    cursor = json.loads(saved)
    _require(cursor.get("inventory") == 1 and cursor.get("epoch") == epoch
             and conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='maintenance_short_bodies'"
                              ).fetchone(), "INVENTORY_REQUIRED")
    if not cleanup:
        return _restore_pages(conn, store, token, cursor, verify_only)
    # runtime.db 已成功降代，才在 local.db 同一次提交中撤销写票、删除清单并签收。
    # 两库之间中断，原清单仍在，原批次可复验并补收尾；清单不在时必须核对同批签收。
    # 降代后旧写者已可合法改写或删除记录与正文文件，不再重验磁盘文件；只清本批已验并签收的旧版本。
    conn.execute("BEGIN IMMEDIATE")
    receipt = json.loads(_read_local_state(conn, _EXPORT_KEY) or "{}")
    _require(lowered and receipt.get("token") == token and "complete" in receipt, "INTENT_CHANGED")
    _require(_read_local_state(conn, SHORT_BODY_CURSOR) == saved, "INVENTORY_CHANGED")
    tables = _body_tables(conn)
    if tables:
        after = None
        while rows := _page(conn, after):
            keys = [(row["id"], row["version"]) for row in rows if row["id"] is not None and row["present"] is None]
            if keys:
                _settle_verified(conn, tables, keys, clear=True)
            after = rows[-1]["rowid"]
    if inventory.due_layout(conn, cursor):
        conn.execute("DROP TABLE maintenance_short_body_due")
    conn.execute("DROP TABLE maintenance_short_bodies")
    conn.execute("DELETE FROM metadata WHERE key IN (?,?)", (SHORT_BODY_CURSOR, _EXPORT_KEY))
    _write_local_state(conn, inventory.CLOSED_KEY, token)
    conn.commit()


def export_local_store_bodies(db_path: str | Path, *, clear_db_bodies: bool = False) -> dict[str, int]:
    """将已停写 local.db 内的短正文导回磁盘 txt，供 1208 搜索、读取与体检使用。"""
    db = Path(os.path.abspath(db_path))
    store = _LocalStoreRecordHelpers()
    store.root = db.parent
    store.files_dir = db.parent / "files"
    restored = 0
    present = 0
    with _projection_directory(db, read_only=True) as (_, verify):
        before = _regular_file_stat(db, require_owner=True)
        _require(before, "DATABASE")
        _verify_sidefiles(db)
        mode = "rw" if clear_db_bodies else "ro"
        with closing(open_budgeted_sqlite(db, db.as_uri() + "?mode=" + mode, uri=True, timeout=0)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA trusted_schema=OFF")
            conn.execute("PRAGMA synchronous=FULL")
            if downgrade_pending(conn):
                raise ValueError(FTS_PENDING)
            if clear_db_bodies:
                conn.execute("BEGIN IMMEDIATE")
            tables = _body_tables(conn)
            reasons = {}
            verified_count = 0
            nonce = uuid.uuid4().hex
            after = None
            while True:
                where, args = ("", ()) if after is None else ("WHERE rowid>?", (after,))
                rows = conn.execute(
                    f"""SELECT rowid, id, content_path, content_hash, content_preview, created_at, updated_at
                        FROM records {where} ORDER BY rowid LIMIT ?""",
                    (*args, STORAGE_LANE_SLICE_ENTRIES),
                ).fetchall()
                if not rows:
                    break
                directories: dict[Path, int] = {}
                verified = []
                with ExitStack() as stack:
                    for row in rows:
                        path = managed_body(store, row)
                        if path is None:
                            continue
                        with body_read_view(conn):
                            stored = read_stored_body(conn, row, raw=True, text=False)
                        raw = stored.raw if stored is not None else complete_preview(row)
                        if raw is None:
                            continue
                        if path.parent not in directories:
                            fd = open_directory_beneath(
                                store.root,
                                path.parent.relative_to(store.root).parts,
                                create=True,
                                require_dir_fd=True,
                            )
                            stack.callback(os.close, fd)
                            directories[path.parent] = fd
                        fd = directories[path.parent]
                        target, _ = _observe(fd, path.name)
                        if target is not None:
                            _require(
                                stat.S_ISREG(target.st_mode)
                                and target.st_uid == os.geteuid()
                                and not target.st_mode & 0o077
                                and target.st_nlink == 1,
                                "NOT_PRIVATE",
                            )
                            present += 1
                            if stored is not None:
                                reason = inventory.reason_for(target, raw)
                                if reason == "present":
                                    reason = "preexisting_unverified"
                                reasons[reason] = reasons.get(reason, 0) + 1
                            continue
                        temp = ".export-local-" + hashlib.sha256(
                            f"standalone:{nonce}:{row['rowid']}".encode(),
                        ).hexdigest()
                        _publish(fd, path.name, raw, temp, None, row["updated_at"])
                        restored += 1
                        if stored is not None:
                            verified.append((row["id"], inventory.version(row)))
                verified_count += _settle_verified(conn, tables, verified, clear=clear_db_bodies)
                after = rows[-1]["rowid"]
            retained = _body_version_count(conn, tables) - verified_count
            verify()
            _require(os.path.samestat(before, _regular_file_stat(db, require_owner=True)), "DATABASE")
            if clear_db_bodies:
                conn.commit()
            if retained:
                raise BodyExportIncomplete(retained, reasons)
    return {"restored": restored, "present": present}


def export_workspace(root, workspace, token, *, epoch, verify_only, lowered=False, cleanup=False):
    """完整一遍补正文与缺席的旁件，恢复头之前只复验。不启动 Store、写事件或替换目标。"""
    db = root / workspace.key
    _require(workspace_key(root, db) == workspace.key and workspace.revision == 1, "WORKSPACE")
    store = _LocalStoreRecordHelpers()
    store.root = db.parent
    store.files_dir = db.parent / "files"
    # Keep the strict private-folder gate, even for preview-only or already-completed pages.
    with _projection_directory(db, read_only=True) as (_, verify):
        before = _regular_file_stat(db, require_owner=True)
        _require(before, "DATABASE")
        _verify_sidefiles(db)
        mode = "ro" if verify_only and not cleanup else "rw"
        with closing(open_budgeted_sqlite(db, db.as_uri() + "?mode=" + mode, uri=True, timeout=0)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA trusted_schema=OFF")
            conn.execute("PRAGMA synchronous=FULL")
            _require(workspace_value(db, conn) == workspace.value, "WORKSPACE")
            if downgrade_pending(conn):
                raise ValueError(FTS_PENDING)
            result = _run(conn, store, token, epoch, verify_only, lowered, cleanup)
            verify()
            _require(os.path.samestat(before, _regular_file_stat(db, require_owner=True)), "DATABASE")
            return result


def workspace_capacity(root, workspace, epoch, disk_for):
    """按正式导回的正向清单逐页记缺件，不开户、不续写游标、不创建 bucket 或旁锁。"""
    from ..io.readonly_sqlite import readonly_sqlite_connection

    db = root / workspace.key
    _require(workspace_key(root, db) == workspace.key and workspace.revision == 1, "WORKSPACE")
    store = _LocalStoreRecordHelpers()
    store.root, store.files_dir = db.parent, db.parent / "files"
    missing_dirs = set()
    disk_for(db.parent)  # 短件可能写在另一挂载点；清单与回执仍写本库。
    # Capacity uses the same strict directory policy; a refusal is never evidence of an empty body store.
    with readonly_sqlite_connection(db, blocking=False, stable_wal_snapshot=True, readonly_shm=True) as conn:
        conn.execute("BEGIN")
        conn.row_factory = sqlite3.Row
        _require(workspace_value(db, conn) == workspace.value, "WORKSPACE")
        cursor = json.loads(_read_local_state(conn, SHORT_BODY_CURSOR) or "null")
        _require(isinstance(cursor, dict) and cursor.get("inventory") == 1
                 and cursor.get("epoch") == epoch, "INVENTORY_REQUIRED")
        after, seen = None, 0
        pending = cursor["pending"]
        pending_rid = None
        if pending:
            pending_rid, _, _, _, _ = pending
        while rows := _page(conn, after):
            with ExitStack() as stack:
                folders = {}
                for row in rows:
                    # 正式导回会先将断点纳入清单，可能覆盖已有行的旧版；估算不提交该操作。
                    stamp = row["version"]
                    if pending_rid == row["rowid"]:
                        pending_rid = None
                        if row["id"] == pending[1]:
                            stamp = inventory.pending_stamp(cursor, row)
                    if row["id"] is not None and inventory.version(row) == stamp:
                        _capacity_body(conn, store, row, folders, missing_dirs, stack, disk_for)
            after, seen = rows[-1]["rowid"], seen + len(rows)
        _require(seen == cursor["entries"], "INVENTORY_CHANGED")
        if pending_rid is not None:
            row = conn.execute("SELECT id,content_path,content_hash,content_preview,created_at,updated_at "
                               "FROM records WHERE rowid=? AND id=?", (pending_rid, pending[1])).fetchone()
            if row is not None and inventory.version(row) == inventory.pending_stamp(cursor, row):
                with ExitStack() as stack:
                    _capacity_body(conn, store, row, {}, missing_dirs, stack, disk_for)


def _capacity_body(conn, store, row, folders, missing_dirs, stack, disk_for):
    path, raw = managed_body(store, row), complete_preview(row)
    _require(path is not None and (raw is not None or stored_byte_length(conn, row) is not None), "INVENTORY_CHANGED")
    parts = path.parent.relative_to(store.root).parts
    if parts not in folders:
        directory, new_dirs = path.parent, []
        try:
            fd = open_directory_beneath(store.root, parts, require_dir_fd=True)
        except FileNotFoundError:
            directory = store.root
            # 只在物理目录缺失时逐级核实/计入。单库最多 files 及固定 256 个哈希桶。
            for depth in range(1, len(parts) + 1):
                prefix = parts[:depth]
                if prefix not in missing_dirs:
                    try:
                        existing = open_directory_beneath(store.root, prefix, require_dir_fd=True)
                    except FileNotFoundError:
                        missing_dirs.add(prefix)
                        new_dirs.append(prefix)
                    else:
                        os.close(existing)
                        directory = store.root.joinpath(*prefix)
            fd = None
        else:
            stack.callback(os.close, fd)
        add_file = disk_for(directory).add_file
        for _ in new_dirs:
            add_file(1)
        folders[parts] = fd, add_file
    fd, add_file = folders[parts]
    target = _observe(fd, path.name)[0] if fd is not None else None
    if target is None:
        add_file(_export_source(conn, row, size_only=True, admitted=True))
    # 新补正文、或中断在 link 与补旁锁之间的双链接，才可能再建一个空旁锁。
    if (target is None or target.st_nlink == 2) and (fd is None or _observe(fd, path.name + ".lock")[0] is None):
        add_file(0)
