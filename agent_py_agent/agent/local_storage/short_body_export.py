"""LocalStore 原位域。只在 K0 已封口的回导批次内补件；不接管长文或自定义目录。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import uuid
from contextlib import closing
from pathlib import Path

from ..common.nofollow_fs import open_directory_beneath
from ..contracts.storage_lane_budget import STORAGE_LANE_SLICE_ENTRIES
from ..io.readonly_sqlite import _projection_directory, _regular_file_stat, _verify_sidefiles
from ..io.sqlite_pool import open_budgeted_sqlite
from .events import read_events_db_identity
from .fts_downgrade_flat import _STATE_KEY
from .records import SHORT_BODY_CURSOR, _LocalStoreRecordHelpers, complete_preview, managed_body
from .schema import _read_local_state, _write_local_state

_EXPORT_KEY = "local_store_short_body_export.v1"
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
        raise ValueError(f"LOCAL_STORE_EXPORT_{reason}: 保持封口，核对工作区、原批次和现存正文后重试。")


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


def _stage(fd, temp, raw, saved):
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
        os.fsync(f.fileno())
    _require(_read(fd, temp, _stat(fd, temp), 1, raw) == raw)


def _link(fd, temp, name):
    os.link(temp, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)


def _finish(fd, temp, name, raw):
    target = _stat(fd, name)
    _require(target and target == _stat(fd, temp) and _read(fd, temp, target, 2, raw) == raw)
    os.fsync(fd)
    os.unlink(temp, dir_fd=fd)
    os.fsync(fd)


def _publish(root, path, raw, temp):
    fd = open_directory_beneath(root, path.parent.relative_to(root).parts,
                                create=temp is not None, require_dir_fd=True)
    try:
        saved = _stat(fd, temp) if temp else None
        target = _stat(fd, path.name)
        made = target is None
        if made:
            _require(temp, "MISSING")
            _stage(fd, temp, raw, saved)
            _link(fd, temp, path.name)
        if made or saved:
            _finish(fd, temp, path.name, raw)
        _require(_read(fd, path.name, _stat(fd, path.name), 1, raw) == raw)
        return int(made)
    finally:
        os.close(fd)


def _page(conn, after):
    where, args = ("", ()) if after is None else ("WHERE rowid>?", (after,))
    return conn.execute(f"SELECT rowid,id,content_path,content_hash,content_preview FROM records {where} "
                        "ORDER BY rowid LIMIT ?", (*args, STORAGE_LANE_SLICE_ENTRIES)).fetchall()


def _intent(conn, token, rows, previous):
    # 一页一个意图，不建逐件账本。行序、正文摘要、路径均进入临时名；登记先于任何文件写入。
    manifest = [(r["rowid"], r["id"], r["content_path"], r["content_hash"]) for r in rows]
    digest = hashlib.sha256(json.dumps(manifest).encode()).hexdigest()
    nonce = uuid.uuid4().hex if previous is None else previous["nonce"]
    intent = dict(token=token, nonce=nonce, digest=digest, first=rows[0]["rowid"])
    _require(re.fullmatch("[0-9a-f]{32}", nonce) and previous in (None, intent), "INTENT_CHANGED")
    names = [".export-local-" + hashlib.sha256(f"{token}:{nonce}:{digest}:{r[0]}".encode()).hexdigest()
             for r in rows]
    if previous is None:
        _write_local_state(conn, _EXPORT_KEY, json.dumps(intent))
        conn.commit()
    return names


def _restore_pages(conn, store, token, verify_only):
    saved = _read_local_state(conn, _EXPORT_KEY)
    pending = None if saved is None else json.loads(saved)
    _require(pending is None or not verify_only and pending["token"] == token, "INTENT_CHANGED")
    after = None
    restored = 0
    while rows := _page(conn, after):
        # 中断重入也重验前面每页，不能把游标当成正文仍在的证据。
        before_pending = pending is not None and rows[0]["rowid"] < pending["first"]
        writing = not verify_only and not before_pending
        names = _intent(conn, token, rows, pending) if writing else [None] * len(rows)
        for row, temp in zip(rows, names, strict=True):
            path = managed_body(store, row)
            raw = complete_preview(row)
            if path is not None and raw is not None:
                restored += _publish(store.root, path, raw, temp)
        if writing:
            pending = None
        after = rows[-1]["rowid"]
    _require(pending is None, "INTENT_CHANGED")
    if not verify_only:
        conn.execute("DELETE FROM metadata WHERE key IN (?,?)", (SHORT_BODY_CURSOR, _EXPORT_KEY))
        conn.commit()
    return restored


def export_workspace(root, workspace, token, *, verify_only):
    """完整一遍补件，恢复头之前只复验。没有启动 Store、写事件、创建正文锁或替换目标。"""
    db = root / workspace.key
    _require(workspace_key(root, db) == workspace.key and workspace.revision == 1, "WORKSPACE")
    store = _LocalStoreRecordHelpers()
    store.root = db.parent
    store.files_dir = db.parent / "files"
    with _projection_directory(db, read_only=True) as (_, verify):
        before = _regular_file_stat(db, require_owner=True)
        _require(before, "DATABASE")
        _verify_sidefiles(db)
        mode = "ro" if verify_only else "rw"
        with closing(open_budgeted_sqlite(db, db.as_uri() + "?mode=" + mode, uri=True, timeout=0)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA trusted_schema=OFF")
            conn.execute("PRAGMA synchronous=FULL")
            _require(workspace_value(db, conn) == workspace.value, "WORKSPACE")
            if downgrade_pending(conn):
                raise ValueError(FTS_PENDING)
            result = _restore_pages(conn, store, token, verify_only)
            verify()
            _require(os.path.samestat(before, _regular_file_stat(db, require_owner=True)), "DATABASE")
            return result
