"""Gateway 权威状态的文件同步和 Darwin 受理、终态介质屏障。"""
from __future__ import annotations

import os
import stat
import sys
import threading
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

from ..common.json_io import _sync_parent_directory

TERMINAL_COMMIT_TOKEN = "durable_terminal_commit_token"
# 同组持久化操作合并提交前允许等待其他成员的时间。
_GROUP_SECONDS = 0.002
# 持久化批次同时等待同一次提交的成员数上限。
_GROUP_LIMIT = 32
# 已持业务锁的规范写可提前合批；不跳过文件、目录或设备同步，不改变同批成员的确认顺序。
flush_group_immediately = ContextVar("gateway_flush_group_immediately", default=False)


@dataclass(slots=True)
class _SyncGroup:
    ready: threading.Event = field(default_factory=threading.Event)
    committed: threading.Event = field(default_factory=threading.Event)
    members: int = 0
    error: BaseException | None = None


_groups: dict[tuple[int, int, str], _SyncGroup] = {}
_groups_lock = threading.Lock()


def terminal_confirmation_path(path: Path) -> Path:
    return path.parent.parent.parent / "projection_state" / "terminal_complete" / path.name


def control_receipt_durability(payload: dict) -> str:
    state = payload.get("state")
    if state == "executing":
        return "admission"
    # S1-4：physical_exit_unconfirmed 与 completed 一样不再推进，按终态持久化。
    if state in {"completed", "terminal_unknown", "physical_exit_unconfirmed"}:
        return "terminal"
    return "state"


def durable_writer_options(phase: str) -> dict:
    if not phase:
        return {}
    if phase not in {"state", "admission", "terminal"}:
        raise ValueError("Unknown Gateway durability phase")
    options = {"durable": True}
    if sys.platform == "darwin" and phase in {"admission", "terminal"}:
        options["commit_barrier"] = lambda path: _sync_path(path, phase, data_already_synced=True)
    return options


def sync_moved_source(source: Path) -> None:
    """目标目录已经同步。确认同一次跨目录 rename 从源目录实际删除了旧目录项。"""
    from ..user_space import kept_files

    if kept_files.active_ref(source) is not None:
        return
    _sync_parent_directory(source)


def reaffirm_durable_commit(path: Path, phase: str) -> None:
    """原写者退出后，只同步已核对的同一规范文件，不再执行业务。"""
    from ..user_space import kept_files

    if kept_files.active_ref(path) is not None:
        return
    _sync_path(path, phase, data_already_synced=False)


def _sync_path(path: Path, phase: str, *, data_already_synced: bool) -> None:
    from ..user_space import kept_files

    if kept_files.active_ref(path) is not None:
        return
    fd = os.open(path, os.O_RDONLY | (os.__dict__.get("O_NOFOLLOW") or 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("Gateway 权威同步需要原单链接普通文件")
        if not data_already_synced:
            os.fsync(fd)
            _sync_parent_directory(path)
        if sys.platform == "darwin" and phase in {"admission", "terminal"}:
            _fullsync_group(fd, info.st_dev, phase)
    finally:
        os.close(fd)


def _fullsync_group(fd: int, device: int, phase: str) -> None:
    key = (os.getpid(), device, phase)
    with _groups_lock:
        batch = _groups.get(key)
        leader = batch is None
        if leader:
            batch = _SyncGroup()
            _groups[key] = batch
        batch.members += 1
        if batch.members == _GROUP_LIMIT or flush_group_immediately.get():
            del _groups[key]
            batch.ready.set()
    if leader:
        _finish_sync_group(fd, key, batch)
    else:
        batch.committed.wait()
    if batch.error is not None:
        raise OSError("Gateway 文件已可见，介质同步尚未确认；核对原请求及回执后仅重试确认。") from batch.error


def _finish_sync_group(fd: int, key: tuple[int, int, str], batch: _SyncGroup) -> None:
    try:
        import fcntl

        batch.ready.wait(_GROUP_SECONDS)
        with _groups_lock:
            if _groups.get(key) is batch:
                del _groups[key]
        # Darwin fcntl(2)：设备刷新覆盖同一设备此前成功 fsync 的所有数据。
        # 组成员在加入前已完成各自文件和父目录 fsync，之后才共同收到完成。
        fcntl.fcntl(fd, fcntl.F_FULLFSYNC, 0)
    except BaseException as exc:
        batch.error = exc
        if not isinstance(exc, Exception):
            raise
    finally:
        with _groups_lock:
            if _groups.get(key) is batch:
                del _groups[key]
        batch.committed.set()
