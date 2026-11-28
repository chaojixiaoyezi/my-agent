"""已认证读者只发布候选索引维护需求；原宿主车道逐个处理，规范候选数据仍归原写者。"""
from __future__ import annotations

import errno
import os
import stat
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path

from ..common.json_io import check_io_deadline
from ..common.nofollow_fs import NoFollowPathError
from ..gateway_parts.recovery_pending_index import private_projection_connection
from ..io.readonly_sqlite import (
    ProjectionReadUnavailableError,
    _projection_directory,
    _regular_file_stat,
)
from ..io.sqlite_pool import SQLITE_POOLED_CAPACITY_WAIT_SECONDS, check_read_cancelled
from ..user_space.owner_resolver import (
    home_paths_with_owner,
    owner_identity_from_owner_id,
    resolve_owner_home,
)

_WAKE_LOCK = threading.Lock()
_WAKERS: dict[Path, dict[object, Callable[[], None]]] = {}


def _reset_after_fork():
    global _WAKE_LOCK, _WAKERS
    _WAKE_LOCK, _WAKERS = threading.Lock(), {}


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_after_fork)


def register_waker(root: Path, callback: Callable[[], None]) -> Callable[[], None]:
    """借用当前宿主车道的 Event.set；注销后不再保留 dispatcher 的引用。"""
    root, token = Path(root), object()
    with _WAKE_LOCK:
        _WAKERS.setdefault(root, {})[token] = callback

    def unregister():
        with _WAKE_LOCK:
            callbacks = _WAKERS.get(root)
            if callbacks is not None:
                callbacks.pop(token, None)
                if not callbacks:
                    del _WAKERS[root]

    return unregister


def _database(home):
    return Path(home.root) / "cache" / "candidate_index_repair.sqlite3"


def _io_deadline(deadline):
    check_read_cancelled()
    if deadline is None:
        deadline = time.monotonic() + SQLITE_POOLED_CAPACITY_WAIT_SECONDS
    check_io_deadline(deadline)
    return deadline


def _owner(home, owner_id):
    owner = resolve_owner_home(home.root, owner_identity_from_owner_id(owner_id))
    if owner.root != Path(home.root) or owner.owner_id != owner_id:
        raise ValueError("candidate repair requires the canonical owner and host")
    return owner


def publish(home, *, deadline=None):
    """调用方已通过 owner 读权限；本端只接收其规范候选路径，不存请求上下文或自报文件路径。"""
    deadline = _io_deadline(deadline)
    owner = _owner(home, home.owner_id)
    if owner.home_dir != Path(home.owner_home_dir) or owner.memory_candidates_jsonl != Path(home.owner_memory_candidates_jsonl):
        raise ValueError("candidate repair source does not match the authenticated owner")
    path = _database(home)
    try:
        if _has_demand(path, deadline, pending_owner=owner.owner_id):
            return
    except ProjectionReadUnavailableError as exc:
        if not exc.retryable:
            raise
    with private_projection_connection(path, existing_parent=True, deadline=deadline) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS demand (
            ticket INTEGER PRIMARY KEY, owner_id TEXT NOT NULL UNIQUE, claim TEXT)""")
        changed = db.execute("""INSERT INTO demand(owner_id) VALUES (?)
            ON CONFLICT(owner_id) DO UPDATE SET claim=NULL WHERE claim IS NOT NULL""", (owner.owner_id,)).rowcount
        check_read_cancelled()
    if changed:
        with _WAKE_LOCK:
            callbacks = tuple(_WAKERS.get(owner.root, {}).values())
        for callback in callbacks:
            callback()


def _has_demand(path, deadline, *, pending_owner=None):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    try:
        with private_projection_connection(path, read_only=True, deadline=_io_deadline(deadline)) as db:
            table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='demand'").fetchone()
            if not table:
                return False
            if pending_owner is None:
                return db.execute("SELECT 1 FROM demand LIMIT 1").fetchone() is not None
            return db.execute("SELECT 1 FROM demand WHERE owner_id=? AND claim IS NULL", (pending_owner,)).fetchone() is not None
    except ProjectionReadUnavailableError as exc:
        if exc.reason != "projection_file_missing":
            raise
        return False


def _untrusted_directory(owner):
    # 复核失败后只按可观察的越权事实撤销；临时访问拒绝或目录换代保留到下一拍。
    parent = owner.memory_candidates_jsonl.parent
    current = owner.root
    for part in ("", *parent.relative_to(current).parts):
        current = current / part
        info = current.lstat()
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return True
        if os.name != "nt" and info.st_uid != os.geteuid() and (info.st_uid != 0 or current == parent):
            return True
    return False


def _existing_source(owner):
    """逐层拒绝宿主、owners、任一 provider/owner/子目录和叶子的链接；维护不物化已删除的用户。"""
    path = owner.memory_candidates_jsonl
    try:
        with _projection_directory(path, read_only=True, require_private_directory=False) as (_, verify):
            try:
                info = _regular_file_stat(path)
            except ValueError:
                return False  # 叶子有硬链接、是特殊文件或重解析点。
            verify()
            return info is not None and (os.name == "nt" or info.st_uid == os.geteuid())
    except (NoFollowPathError, PermissionError, ValueError):
        if _untrusted_directory(owner):
            return False
        raise
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            return False
        raise


def step(base_home, advance, *, deadline=None, on_corrupt=None) -> bool:
    """原宿主车道每拍只推进一个 owner。入队顺序持久，崩溃中断的认领在下拍仍可接续。"""
    path = _database(base_home)
    if not _has_demand(path, deadline):
        return False
    claim = uuid.uuid4().hex
    with private_projection_connection(path, existing_parent=True, deadline=_io_deadline(deadline)) as db:
        row = db.execute("SELECT ticket, owner_id FROM demand ORDER BY ticket LIMIT 1").fetchone()
        if row is None:
            return False
        ticket, owner_id = row
        db.execute("DELETE FROM demand WHERE ticket=?", (ticket,))
        db.execute("INSERT INTO demand(owner_id, claim) VALUES(?, ?)", (owner_id, claim))
    try:
        owner = _owner(base_home, owner_id)
    except ValueError:
        owner = None
    if owner is not None and _existing_source(owner):
        from .candidates import CandidateStoreCorruptError

        check_read_cancelled()
        try:
            ready = advance(home_paths_with_owner(base_home, owner))
        except CandidateStoreCorruptError as error:
            # 原写者已确证正文/结构损坏。记录本次错误后，由新的显式读需求触发下一次尝试。
            pending = _finish(path, owner_id, claim, deadline)
            if on_corrupt is None:
                raise
            on_corrupt(error)
            return pending
        if not ready:
            return True
    return _finish(path, owner_id, claim, deadline)


def _finish(path, owner_id, claim, deadline):
    # 同一 owner 在本片执行中收到了新的需求，旧完成回执不得将新需求清空。
    with private_projection_connection(path, existing_parent=True, deadline=_io_deadline(deadline)) as db:
        db.execute("DELETE FROM demand WHERE owner_id=? AND claim=?", (owner_id, claim))
        return db.execute("SELECT 1 FROM demand LIMIT 1").fetchone() is not None
