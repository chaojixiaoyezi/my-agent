"""可丢弃的列表定位投影。只保存文件引用/排序元数据，不保存任务正文、状态或执行许可。

旧目录按有界批次回填，未追平明确partial；常规写者提交canonical后发布索引修订。
每次返回仍读原文件，跨进程原位改写以文件身份复核；不缓存可变Session。
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import os
import sqlite3
import stat
import threading
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import Callable, Iterable
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import NamedTuple

from ..common.json_io import check_io_deadline, locked_json_path
from ..common.nofollow_fs import ensure_private_dir
from ..common.settled_files import settled_answer
from ..io import sqlite_scope
from ..io.readonly_sqlite import readonly_sqlite_connection
from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES, sqlite_error_details
from ..io.sqlite_scope import (
    connect_projection_sqlite,
    owns_connection_scope,
    retire_borrowed_connection,
    scoped_connection,
    scoped_guarded_connection,
)
from ..runtime_db.recovery_guard import (
    RuntimeDatabaseDeferred,
    guarded_runtime_connect,
    retire_idle_runtime_connections,
    runtime_db_recovery_pending,
)
from ..runtime_db.schema import one_read_snapshot
from ..user_space import kept_files
from ..user_space.directory_paging import directory_page
from ..user_space.kept_file_families import resolve_kept_dir_ref, resolve_kept_dirs
from .projection_sqlite import close_failed_factory

logger = logging.getLogger(__name__)

_REBUILD_BATCH = 128
# 展示游标只保留短时查询边界，过期后从首页重新建立。
_LIST_CURSOR_TTL_SECONDS = 120
# 一批展示最多读取的过滤键数及原文总量。
_LIST_PAGE_MAX_KEYS = 100
# 会话清单生成一页时允许读取的来源总字节数。
_LIST_PAGE_SOURCE_MAX_BYTES = 8 * 1024 * 1024
# 列表投影建表结论缓存上限；键为 (路径, dev, ino, kind)，值为建表提交后的 schema_version，超出按 LRU 淘汰。
_LIST_PROJECTION_DDL_MEMO_ENTRIES = 4096
_LIST_PROJECTION_DDL_MEMO: OrderedDict[tuple[str, int, int, str], int] = OrderedDict()
_LIST_PROJECTION_DDL_LOCK = threading.Lock()
# 稳态只读探针的进程内滚动游标（LRU 有界），避免每次只读页向 SQLite 写入 probe_after。
_PROBE_AFTER_MEMO_ENTRIES = 4096
_PROBE_AFTER_MEMO: OrderedDict[Path, str] = OrderedDict()
_PENDING_REPAIR_HINTS: OrderedDict[Path, OrderedDict[str, None]] = OrderedDict()
_PROBE_AFTER_LOCK = threading.Lock()
# S4-5c：本进程定位投影发布失败（规范写入已落盘、投影没跟上）时的唤醒钩子；Gateway 读视图维护据此退出空载退避。
_PUBLISH_FAILURE_WAKERS: tuple[Callable[[], None], ...] = ()
_PUBLISH_FAILURE_ROOTS: tuple[deque[Path], ...] = ()
_PUBLISH_FAILURE_WAKERS_LOCK = threading.Lock()
# 进程内纯展示更新导致的目录戳变更链（O(1) 有界 LRU + 纪元锚点），使连续展示写后只读列表快路仍可直接核验。
_DISPLAY_DIR_TRANSITIONS_MAX_DIRS = 4096
# 每个目录最多保留的纯展示目录戳转移边数，超出按最旧淘汰。
_DISPLAY_DIR_TRANSITIONS_MAX_STAMPS_PER_DIR_COUNT = 512
_DISPLAY_DIR_TRANSITIONS_LOCK = threading.Lock()


class _DisplayTransitionRootState:
    __slots__ = ("edges", "adj")

    def __init__(self) -> None:
        self.edges: OrderedDict[tuple[str, str], None] = OrderedDict()
        self.adj: dict[str, set[str]] = {}


_DISPLAY_DIR_TRANSITIONS: OrderedDict[str, _DisplayTransitionRootState] = OrderedDict()
_RESOLVED_INDEX_ROOTS: OrderedDict[str, tuple[tuple[int, int], Path]] = OrderedDict()


def _resolve_root_path(root: Path | str, *, strict: bool = False) -> Path:
    path = root if isinstance(root, Path) else Path(root)
    if not strict:
        dir_ref = resolve_kept_dir_ref(path)
        if dir_ref is not None and (
            f"{dir_ref.family.scope}:{dir_ref.root}:{dir_ref.family.name}" in kept_files._ENABLED_FAMILIES
            or not os.path.lexists(path)
        ):
            rel = path.relative_to(dir_ref.root)
            return _resolve_root_path(dir_ref.root, strict=False).joinpath(*rel.parts)
    key = str(path)
    dev_ino: tuple[int, int] | None = None
    try:
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            dev_ino = (info.st_dev, info.st_ino)
    except OSError:  # absent: 目录尚未建立或不可访问时回退完整路径解析
        dev_ino = None
    if dev_ino is not None:
        with _DISPLAY_DIR_TRANSITIONS_LOCK:
            cached = _RESOLVED_INDEX_ROOTS.get(key)
            if cached is not None and cached[0] == dev_ino:
                _RESOLVED_INDEX_ROOTS.move_to_end(key)
                return cached[1]
    resolved = path.resolve(strict=strict)
    if dev_ino is not None:
        try:
            after = path.lstat()
            if stat.S_ISDIR(after.st_mode) and (after.st_dev, after.st_ino) == dev_ino:
                with _DISPLAY_DIR_TRANSITIONS_LOCK:
                    _RESOLVED_INDEX_ROOTS[key] = (dev_ino, resolved)
                    _RESOLVED_INDEX_ROOTS.move_to_end(key)
                    while len(_RESOLVED_INDEX_ROOTS) > _DISPLAY_DIR_TRANSITIONS_MAX_DIRS:
                        _RESOLVED_INDEX_ROOTS.popitem(last=False)
        except OSError:  # absent: 解析期间目录消失时不登记目录身份映射
            pass
    return resolved


def _resolved_display_root_key(root: Path | str) -> str:
    return str(_resolve_root_path(root, strict=False))


def _parse_display_dir_stamp(stamp: str) -> tuple[str, str, str, str, str] | None:
    if not isinstance(stamp, str) or not stamp or stamp == "missing":
        return None
    parts = stamp.split(":")
    if len(parts) != 5 or any(not part for part in parts):
        return None
    return (parts[0], parts[1], parts[2], parts[3], parts[4])


def clear_display_dir_transitions_key(root_key: str) -> None:
    with _DISPLAY_DIR_TRANSITIONS_LOCK:
        _DISPLAY_DIR_TRANSITIONS.pop(root_key, None)


def clear_display_dir_transitions(root: Path | str) -> None:
    """在进程内结构性变更时清除该根缓存的展示目录戳有向图。"""
    clear_display_dir_transitions_key(_resolved_display_root_key(root))


def record_display_dir_transition_key(root_key: str, before_stamp: str, after_stamp: str) -> None:
    before_parts = _parse_display_dir_stamp(before_stamp)
    after_parts = _parse_display_dir_stamp(after_stamp)
    if before_parts is None or after_parts is None or before_stamp == after_stamp:
        return
    if before_parts[:2] != after_parts[:2]:
        return
    edge = (before_stamp, after_stamp)
    with _DISPLAY_DIR_TRANSITIONS_LOCK:
        state = _DISPLAY_DIR_TRANSITIONS.get(root_key)
        if state is None:
            state = _DisplayTransitionRootState()
            _DISPLAY_DIR_TRANSITIONS[root_key] = state
        _DISPLAY_DIR_TRANSITIONS.move_to_end(root_key)
        while len(_DISPLAY_DIR_TRANSITIONS) > _DISPLAY_DIR_TRANSITIONS_MAX_DIRS:
            _DISPLAY_DIR_TRANSITIONS.popitem(last=False)

        if edge in state.edges:
            state.edges.move_to_end(edge)
        else:
            state.edges[edge] = None
            targets = state.adj.get(before_stamp)
            if targets is None:
                targets = set()
                state.adj[before_stamp] = targets
            targets.add(after_stamp)
            while len(state.edges) > _DISPLAY_DIR_TRANSITIONS_MAX_STAMPS_PER_DIR_COUNT:
                old_before, old_after = state.edges.popitem(last=False)
                old_targets = state.adj.get(old_before)
                if old_targets is not None:
                    old_targets.discard(old_after)
                    if not old_targets:
                        state.adj.pop(old_before, None)


def record_display_dir_transition(root: Path | str, before_stamp: str, after_stamp: str) -> None:
    """登记一次已核验的纯展示目录戳有向边，支持同根乱序到达的连续展示更新。"""
    before_parts = _parse_display_dir_stamp(before_stamp)
    after_parts = _parse_display_dir_stamp(after_stamp)
    if before_parts is None or after_parts is None or before_stamp == after_stamp:
        return
    if before_parts[:2] != after_parts[:2]:
        return
    record_display_dir_transition_key(_resolved_display_root_key(root), before_stamp, after_stamp)


def _is_verified_display_dir_transition(root_key: str, meta_dir_stamp: str, current_dir_stamp: str) -> bool:
    meta_parts = _parse_display_dir_stamp(meta_dir_stamp)
    current_parts = _parse_display_dir_stamp(current_dir_stamp)
    if meta_parts is None or current_parts is None:
        return False
    if meta_dir_stamp == current_dir_stamp:
        return True
    if meta_parts[:2] != current_parts[:2]:
        return False
    with _DISPLAY_DIR_TRANSITIONS_LOCK:
        state = _DISPLAY_DIR_TRANSITIONS.get(root_key)
        if state is None:
            return False
        _DISPLAY_DIR_TRANSITIONS.move_to_end(root_key)
        if meta_dir_stamp not in state.adj:
            return False
        queue = deque([meta_dir_stamp])
        visited = {meta_dir_stamp}
        max_visits = len(state.edges) + 1
        while queue and len(visited) <= max_visits:
            node = queue.popleft()
            neighbors = state.adj.get(node)
            if not neighbors:
                continue
            if current_dir_stamp in neighbors:
                return True
            for nxt in neighbors:
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append(nxt)
        return False


class _ListProjectionNeedsMigration(Exception):
    """只读路径发现投影库仍处于旧日志模式或身份已切换，需退回写路径一次性迁移/重建。"""


def _probe_key(path: Path) -> Path:
    return Path(os.path.abspath(path))


def _get_probe_after(path: Path, loader: Callable[[], str]) -> str:
    key = _probe_key(path)
    with _PROBE_AFTER_LOCK:
        cached = _PROBE_AFTER_MEMO.get(key)
        if cached is not None:
            _PROBE_AFTER_MEMO.move_to_end(key)
            return cached
    value = loader()
    with _PROBE_AFTER_LOCK:
        existing = _PROBE_AFTER_MEMO.get(key)
        if existing is not None:
            _PROBE_AFTER_MEMO.move_to_end(key)
            return existing
        _PROBE_AFTER_MEMO[key] = value
        _PROBE_AFTER_MEMO.move_to_end(key)
        while len(_PROBE_AFTER_MEMO) > _PROBE_AFTER_MEMO_ENTRIES:
            _PROBE_AFTER_MEMO.popitem(last=False)
        return value


def _set_probe_after(path: Path, value: str) -> None:
    key = _probe_key(path)
    with _PROBE_AFTER_LOCK:
        _PROBE_AFTER_MEMO[key] = value
        _PROBE_AFTER_MEMO.move_to_end(key)
        while len(_PROBE_AFTER_MEMO) > _PROBE_AFTER_MEMO_ENTRIES:
            _PROBE_AFTER_MEMO.popitem(last=False)


def _clear_probe_after(path: Path) -> None:
    key = _probe_key(path)
    with _PROBE_AFTER_LOCK:
        _PROBE_AFTER_MEMO.pop(key, None)


def _record_probe_repair_hints(path: Path, rel_paths: list[str] | tuple[str, ...]) -> None:
    if not rel_paths:
        return
    key = _probe_key(path)
    with _PROBE_AFTER_LOCK:
        bucket = _PENDING_REPAIR_HINTS.get(key)
        if bucket is None:
            bucket = OrderedDict()
            _PENDING_REPAIR_HINTS[key] = bucket
        _PENDING_REPAIR_HINTS.move_to_end(key)
        while len(_PENDING_REPAIR_HINTS) > _PROBE_AFTER_MEMO_ENTRIES:
            _PENDING_REPAIR_HINTS.popitem(last=False)
        for rel in rel_paths:
            if rel in bucket:
                bucket.move_to_end(rel)
            else:
                bucket[rel] = None
                while len(bucket) > 128:
                    bucket.popitem(last=False)


def _pop_probe_repair_hints(path: Path) -> list[str]:
    key = _probe_key(path)
    with _PROBE_AFTER_LOCK:
        bucket = _PENDING_REPAIR_HINTS.pop(key, None)
        return list(bucket.keys()) if bucket else []


def _clear_probe_repair_hints(path: Path) -> None:
    key = _probe_key(path)
    with _PROBE_AFTER_LOCK:
        _PENDING_REPAIR_HINTS.pop(key, None)


def _ensure_wal_journal_mode(conn: sqlite3.Connection, *, timeout: float) -> None:
    """将列表投影切到 WAL 模式；旧 DELETE 库迁移遇到瞬态忙时按有界退避重试。"""
    deadline = time.monotonic() + min(max(0.0, float(timeout)), 0.5)
    delay = 0.005
    while True:
        try:
            mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            break
        except sqlite3.OperationalError as exc:
            if (sqlite_error_details(exc).get("category") != "busy"
                    or timeout <= 0 or time.monotonic() >= deadline):
                raise
            time.sleep(min(delay, max(0.0, deadline - time.monotonic())))
            delay = min(delay * 2, 0.05)
    if str(mode).lower() != "wal":
        raise sqlite3.OperationalError("list projection journal mode did not change")


def _configure_writable_projection(conn: sqlite3.Connection, *, timeout: float) -> None:
    conn.execute(f"PRAGMA busy_timeout={int(max(0.0, float(timeout)) * 1000)}")
    # 统一使用 WAL + synchronous=NORMAL + 仓内标准 journal_size_limit；旧 DELETE 库在可写打开时平滑迁移到 WAL。
    _ensure_wal_journal_mode(conn, timeout=timeout)
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute(f"PRAGMA journal_size_limit={SQLITE_JOURNAL_SIZE_LIMIT_BYTES}")
    conn.execute("PRAGMA cache_size=-1024")


def _is_readonly_fallback_sqlite_error(exc: sqlite3.DatabaseError) -> bool:
    code = (getattr(exc, "sqlite_errorcode", 0) or 0) & 0xFF
    if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
        return True
    if isinstance(exc, sqlite3.OperationalError):
        msg = str(exc).lower()
        return "no such table" in msg or "no such column" in msg
    return False


# LLM: 只省去已提交且 schema_version 未变的幂等建表；换 inode、删库重建或他处改表都重新走原 DDL。
# 函数用途: 判断这条新连接是否可以跳过 CREATE IF NOT EXISTS 建表语句。
def _projection_ddl_current(key: tuple[str, int, int, str] | None, version: int) -> bool:
    if key is None or version <= 0:
        return False
    with _LIST_PROJECTION_DDL_LOCK:
        if _LIST_PROJECTION_DDL_MEMO.get(key) != version:
            return False
        _LIST_PROJECTION_DDL_MEMO.move_to_end(key)
        return True


# 函数用途: 记住某个投影身份在建表提交后的 schema_version。
def _remember_projection_ddl(key: tuple[str, int, int, str] | None, version: int) -> None:
    if key is None or version <= 0:
        return
    with _LIST_PROJECTION_DDL_LOCK:
        _LIST_PROJECTION_DDL_MEMO[key] = version
        _LIST_PROJECTION_DDL_MEMO.move_to_end(key)
        while len(_LIST_PROJECTION_DDL_MEMO) > _LIST_PROJECTION_DDL_MEMO_ENTRIES:
            _LIST_PROJECTION_DDL_MEMO.popitem(last=False)


# LLM: 钩子只能做常数时间、不抛异常的事（如 Event.set）：它在发布失败的异常上抛前同步调用；注销函数可重复调用。
# 函数用途: 登记一个本进程定位投影发布失败的唤醒钩子，返回注销函数。
def register_list_publish_failure_waker(waker: Callable[[], None], *,
                                        failed_roots: deque[Path] | None = None) -> Callable[[], None]:
    global _PUBLISH_FAILURE_WAKERS, _PUBLISH_FAILURE_ROOTS
    with _PUBLISH_FAILURE_WAKERS_LOCK:
        if failed_roots is not None:
            if not failed_roots.maxlen:
                raise ValueError("failure hints require a bounded deque")
            _PUBLISH_FAILURE_ROOTS = (*_PUBLISH_FAILURE_ROOTS, failed_roots)
        _PUBLISH_FAILURE_WAKERS = (*_PUBLISH_FAILURE_WAKERS, waker)

    def unregister() -> None:
        global _PUBLISH_FAILURE_WAKERS, _PUBLISH_FAILURE_ROOTS
        with _PUBLISH_FAILURE_WAKERS_LOCK:
            _PUBLISH_FAILURE_WAKERS = tuple(item for item in _PUBLISH_FAILURE_WAKERS if item is not waker)
            _PUBLISH_FAILURE_ROOTS = tuple(item for item in _PUBLISH_FAILURE_ROOTS if item is not failed_roots)

    return unregister


def _source_exists(path: Path) -> bool:
    if kept_files.active_ref(path) is not None:
        return kept_files.exists(path)
    return path.exists()


def _source_size(path: Path) -> int:
    if kept_files.active_ref(path) is not None:
        return kept_files.stat(path).st_size
    return path.lstat().st_size


def _stamp(path: Path) -> str:
    if kept_files.active_ref(path) is not None:
        try:
            st = kept_files.stat(path)
        except FileNotFoundError:  # absent: kept_files 中记录不存在时返回 missing 戳记
            return "missing"
        return _kept_version(st.st_size, st.st_mtime_ns, st.revision)
    if kept_files.active_dir(path) is not None:
        tok = kept_files.change_token(path) or "0"
        return f"keptdir:1:0:{tok}:{tok}"
    try:
        item = path.lstat()
    except FileNotFoundError:
        return "missing"
    if stat.S_ISLNK(item.st_mode) or (not stat.S_ISREG(item.st_mode) and not stat.S_ISDIR(item.st_mode)):
        raise ValueError("list projection source is not a regular file/directory")
    return f"{item.st_dev}:{item.st_ino}:{item.st_size}:{item.st_mtime_ns}:{item.st_ctime_ns}"


# 函数用途: 库里一条记录的版本写成文字；记录换过一次，这串字就不同。
def _kept_version(size: int, mtime_ns: int, revision: int) -> str:
    return f"kept:1:{size}:{mtime_ns}:{revision}"


def _disk_only_stamp(path: Path) -> str:
    try:
        item = path.lstat()
    except FileNotFoundError:  # absent: 切换前磁盘源目录或文件不存在时返回 missing 戳记
        return "missing"
    if stat.S_ISLNK(item.st_mode) or (not stat.S_ISREG(item.st_mode) and not stat.S_ISDIR(item.st_mode)):
        raise ValueError("list projection source is not a regular file/directory")
    return f"{item.st_dev}:{item.st_ino}:{item.st_size}:{item.st_mtime_ns}:{item.st_ctime_ns}"


@dataclass(frozen=True, slots=True)
class _RuntimeListTarget:
    owner_root: Path
    index_kind: str
    conv_scope: str
    marker_family: str
    kept_family_name: str
    item_table: str

    # LLM: 会话记录和名单在同一个事务里写，所以“会话这一类的变更号没有再动”就说明每一行都是对的，不必一条条回去核。
    #   第一名的时间可以比会话自己的旧（_rt_keeps_first_place），先后不受影响。任务列表不靠这个，照旧一条条核。
    @property
    def rows_follow_changes(self) -> bool:
        return self.index_kind == "threadlist"


_RT_ITEM_TABLES = {
    "threadlist": "threadlist_entries",
    "sessiontasklist": "sessiontasklist_entries",
    "learningpending": "learningpending_entries",
}

_RT_LEGACY_SIDECAR_EXTS = (
    "",
    "-wal",
    "-shm",
    "-journal",
    ".dirty",
    ".lock",
    ".generation.lock",
    ".recovery-intent.json",
    ".recovery-intent.json.lock",
)


def _resolve_runtime_list_target(root: Path, index_kind: str | None) -> _RuntimeListTarget | None:
    if index_kind is None:
        return None
    dir_ref = resolve_kept_dir_ref(root)
    if dir_ref is None:
        return None
    rel_parts = root.relative_to(dir_ref.root).parts
    if len(rel_parts) < 2:
        return None
    conv_scope = "/".join(rel_parts[:-1])
    return _RuntimeListTarget(
        owner_root=dir_ref.root,
        index_kind=index_kind,
        conv_scope=conv_scope,
        marker_family=f"idx_{index_kind}:{conv_scope}",
        kept_family_name=dir_ref.family.name,
        item_table=_RT_ITEM_TABLES[index_kind],
    )


def _kept_dir_delta_is_one(before_stamp: str, after_stamp: str) -> bool:
    before_parts = _parse_display_dir_stamp(before_stamp)
    after_parts = _parse_display_dir_stamp(after_stamp)
    if (
        before_parts is None
        or after_parts is None
        or before_parts[:3] != ("keptdir", "1", "0")
        or after_parts[:3] != ("keptdir", "1", "0")
    ):
        return False
    return (
        before_parts[3].isdecimal()
        and after_parts[3].isdecimal()
        and int(after_parts[3]) - int(before_parts[3]) == 1
    )


def export_session_task_list_projections(
    owner_home: Path,
    *,
    target_root: Path | None = None,
) -> list[Path]:
    """退回 1208 时导回标'混'的 O07 会话任务列表小库（保留游标代次、删除墓碑位置与发布时刻），原位导回时清空 runtime.db 列表投影表。"""
    owner_home = Path(owner_home)
    dest_root = owner_home if target_root is None else Path(target_root)
    in_place = target_root is None or dest_root.resolve(strict=False) == owner_home.resolve(strict=False)
    db_path = owner_home / "runtime.db"
    if not db_path.is_file():
        return []

    scopes_data: dict[str, dict[str, list]] = {}
    has_list_tables = False
    with kept_files._borrow_read_connection(owner_home, "user", writable_hint=False) as conn:
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conv_list_meta' LIMIT 1"
        ).fetchone() is None:
            return []
        has_list_tables = True
        scopes = sorted(
            {
                str(row[0])
                for row in conn.execute(
                    "SELECT DISTINCT conv_scope FROM conv_list_meta WHERE index_kind='sessiontasklist' "
                    "UNION SELECT DISTINCT conv_scope FROM sessiontasklist_publications "
                    "UNION SELECT DISTINCT conv_scope FROM sessiontasklist_changes "
                    "UNION SELECT DISTINCT conv_scope FROM sessiontasklist_entries"
                ).fetchall()
            }
        )
        for scope in scopes:
            scopes_data[scope] = {
                "meta": list(
                    conn.execute(
                        "SELECT key, value FROM conv_list_meta WHERE index_kind='sessiontasklist' AND conv_scope=?",
                        (scope,),
                    ).fetchall()
                ),
                "entries": list(
                    conn.execute(
                        "SELECT path, sort_at, filter_key, stamp, generation FROM sessiontasklist_entries WHERE conv_scope=?",
                        (scope,),
                    ).fetchall()
                ),
                "artifact_refs": list(
                    conn.execute(
                        "SELECT artifact_id, task_path FROM sessiontasklist_artifact_refs WHERE conv_scope=?",
                        (scope,),
                    ).fetchall()
                ),
                "artifact_errors": list(
                    conn.execute(
                        "SELECT task_path FROM sessiontasklist_artifact_errors WHERE conv_scope=?",
                        (scope,),
                    ).fetchall()
                ),
                "changes": list(
                    conn.execute(
                        "SELECT path, position FROM sessiontasklist_changes WHERE conv_scope=? ORDER BY position",
                        (scope,),
                    ).fetchall()
                ),
                "publications": list(
                    conn.execute(
                        "SELECT path, position, birth, deleted, published_at FROM sessiontasklist_publications WHERE conv_scope=?",
                        (scope,),
                    ).fetchall()
                ),
                "sent_sources": list(
                    conn.execute(
                        "SELECT path, stamp, sender FROM sessiontasklist_sent_sources WHERE conv_scope=?",
                        (scope,),
                    ).fetchall()
                ),
            }

    exported: list[Path] = []
    for scope, data in scopes_data.items():
        if not any(data.values()):
            continue
        conv_dir = dest_root.joinpath(*Path(scope).parts)
        tasks_dir = conv_dir / "session_tasks"
        dest_db = conv_dir / ".session_tasks-session_task-list.sqlite3"
        ensure_private_dir(conv_dir)
        for ext in ("", "-wal", "-shm", "-journal"):
            candidate = Path(str(dest_db) + ext)
            if os.path.lexists(candidate):
                os.unlink(candidate)
        fd = os.open(dest_db, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        disk_dir_stamp = _disk_only_stamp(tasks_dir)
        meta_map = {str(k): str(v) for k, v in data["meta"]}
        if disk_dir_stamp != "missing":
            meta_map["directory"] = disk_dir_stamp
            meta_map["sent_active_directory"] = disk_dir_stamp
            if meta_map.get("task_change_epoch"):
                meta_map["task_change_source"] = disk_dir_stamp
        meta_map["pass_dirty_stamp"] = "missing"
        meta_map["publish_dirty_ack"] = "missing"
        with closing(sqlite3.connect(dest_db)) as out_conn:
            out_conn.execute("PRAGMA journal_mode=DELETE")
            out_conn.execute(
                "CREATE TABLE entries (path TEXT PRIMARY KEY, sort_at REAL, filter_key TEXT, stamp TEXT, generation INTEGER)"
            )
            out_conn.execute("CREATE INDEX list_order ON entries(filter_key, sort_at DESC, path DESC)")
            out_conn.execute("CREATE INDEX list_order_all ON entries(sort_at DESC, path DESC)")
            out_conn.execute("CREATE INDEX list_generation ON entries(generation,path)")
            out_conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            out_conn.execute(
                "CREATE TABLE artifact_refs (artifact_id TEXT, task_path TEXT, PRIMARY KEY(artifact_id,task_path))"
            )
            out_conn.execute("CREATE INDEX artifact_refs_task ON artifact_refs(task_path)")
            out_conn.execute("CREATE TABLE artifact_errors (task_path TEXT PRIMARY KEY)")
            out_conn.execute(
                "CREATE TRIGGER artifact_entry_deleted AFTER DELETE ON entries BEGIN "
                "DELETE FROM artifact_refs WHERE task_path=OLD.path; "
                "DELETE FROM artifact_errors WHERE task_path=OLD.path; END"
            )
            out_conn.execute("CREATE TABLE task_changes (path TEXT PRIMARY KEY, position INTEGER NOT NULL UNIQUE)")
            out_conn.execute(
                "CREATE TABLE task_list_publications "
                "(path TEXT PRIMARY KEY, position INTEGER NOT NULL, birth INTEGER NOT NULL, "
                "deleted INTEGER NOT NULL, published_at REAL NOT NULL)"
            )
            out_conn.execute(
                "CREATE INDEX task_list_tombstones ON task_list_publications(published_at,path) WHERE deleted=1"
            )
            out_conn.execute(
                "CREATE TRIGGER task_change_entry_deleted AFTER DELETE ON entries BEGIN "
                "DELETE FROM task_changes WHERE path=OLD.path; END"
            )
            out_conn.execute(
                "CREATE TABLE sent_task_sources (path TEXT PRIMARY KEY, stamp TEXT NOT NULL, sender TEXT)"
            )
            out_conn.execute(
                "CREATE INDEX sent_active_tasks_sender ON sent_task_sources(sender,path) "
                "WHERE sender <> '' OR sender IS NULL"
            )
            out_conn.execute(
                "CREATE TRIGGER sent_active_task_deleted AFTER DELETE ON entries BEGIN "
                "DELETE FROM sent_task_sources WHERE path=OLD.path; END"
            )
            for path_rel, sort_at, filter_key, stamp, generation in data["entries"]:
                file_stamp = _disk_only_stamp(tasks_dir / str(path_rel))
                actual_stamp = file_stamp if file_stamp != "missing" else str(stamp)
                out_conn.execute(
                    "INSERT INTO entries VALUES (?,?,?,?,?)",
                    (str(path_rel), float(sort_at), str(filter_key), actual_stamp, int(generation)),
                )
            for artifact_id, task_path in data["artifact_refs"]:
                out_conn.execute("INSERT OR IGNORE INTO artifact_refs VALUES (?,?)", (str(artifact_id), str(task_path)))
            for (task_path,) in data["artifact_errors"]:
                out_conn.execute("INSERT OR IGNORE INTO artifact_errors VALUES (?)", (str(task_path),))
            for path_rel, pos in data["changes"]:
                out_conn.execute("INSERT OR REPLACE INTO task_changes VALUES (?,?)", (str(path_rel), int(pos)))
            for path_rel, pos, birth, deleted, published_at in data["publications"]:
                out_conn.execute(
                    "INSERT OR REPLACE INTO task_list_publications VALUES (?,?,?,?,?)",
                    (str(path_rel), int(pos), int(birth), int(deleted), float(published_at)),
                )
            for path_rel, stamp, sender in data["sent_sources"]:
                file_stamp = _disk_only_stamp(tasks_dir / str(path_rel))
                actual_stamp = file_stamp if file_stamp != "missing" else str(stamp)
                out_conn.execute(
                    "INSERT OR REPLACE INTO sent_task_sources VALUES (?,?,?)",
                    (str(path_rel), actual_stamp, None if sender is None else str(sender)),
                )
            for k, v in sorted(meta_map.items()):
                out_conn.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (k, v))
            out_conn.commit()
        if os.name == "posix":
            os.chmod(dest_db, 0o600)
        exported.append(dest_db)

    if in_place and has_list_tables:
        with kept_files.transaction(owner_home, scope="user", durable=True) as conn:
            for tbl in (
                "conv_list_meta",
                "threadlist_entries",
                "sessiontasklist_entries",
                "sessiontasklist_artifact_refs",
                "sessiontasklist_artifact_errors",
                "sessiontasklist_changes",
                "sessiontasklist_publications",
                "sessiontasklist_sent_sources",
                "learningpending_entries",
                "learningpending_references",
            ):
                if conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
                    (tbl,),
                ).fetchone() is not None:
                    conn.execute(f"DELETE FROM {tbl}")
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_families' LIMIT 1"
            ).fetchone() is not None:
                conn.execute("DELETE FROM kept_families WHERE family LIKE 'idx_%'")
        kept_files.close_connections(owner_home, scope="user")

    return exported


_ACTIVE_SENT_SESSION_TASK_STATUSES = frozenset({"queued", "accepted"})


class _OlderTaskList(NamedTuple):
    """旧任务列表小库里还有用的部分：代次和续点、列过哪些任务、改动次序、发布位置。"""

    meta: dict[str, str]
    entries: set[str]
    changes: list[tuple[str, int]]
    publications: list[tuple[str, int, int, int, float]]

    @classmethod
    def read(cls, old: sqlite3.Connection) -> _OlderTaskList:
        tables = {str(row[0]) for row in old.execute("SELECT name FROM sqlite_master WHERE type='table'")}

        def rows(table: str, columns: str) -> list:
            return old.execute(f"SELECT {columns} FROM {table}").fetchall() if table in tables else []

        meta = {str(key): str(value) for key, value in rows("meta", "key, value")}
        for name in ("generation", "revision", "task_change_position"):
            int(meta.get(name) or 0)  # 不是整数就在这里报错，整份旧小库按读不出来处理
        return cls(
            meta,
            {str(path) for (path,) in rows("entries", "path")},
            [(str(path), int(position)) for path, position in rows("task_changes", "path, position")],
            [(str(path), int(position), int(birth), int(deleted), float(at))
             for path, position, birth, deleted, at in rows(
                 "task_list_publications", "path, position, birth, deleted, published_at")],
        )


def _remaining_ms(deadline):
    return None if deadline is None else max(0, int((deadline - time.monotonic()) * 1000))


def _kept_source_page(root, pattern, cursor, count):
    after = str(cursor.get("kept_after") or "")
    if count <= 0:
        return [], cursor, False
    refs = resolve_kept_dirs(root)
    if len(refs) == 1:
        names, next_after, complete = kept_files.listing_page(root, pattern, after=after, limit=count)
    else:
        pages = [kept_files.listing_page(root, pattern, after=after, limit=count,
                                         families={ref.family.name: ref.family}) for ref in refs]
        merged = sorted(name for names, _, _ in pages for name in names)
        names = merged[:count]
        complete = all(eof for _, _, eof in pages) and len(merged) <= count
        next_after = names[-1] if not complete else ""
    return names, {} if complete else {"kept_after": next_after}, complete


class _InvalidPublicationPosition(ValueError):
    """已发布页头的普通位置字段不是可解析的整数，不改写原行。"""


def _unavailable_published_pages(pages, error):
    detail = {"code": "SESSION_LIST_PROJECTION_UNAVAILABLE", "reason": type(error).__name__,
              "effect_outcome": "not_started", "next_action": "retry after index maintenance"}
    if isinstance(error, _InvalidPublicationPosition):
        detail.update(code="SESSION_LIST_PUBLICATION_POSITION_INVALID", field="task_change_position",
                      reason=str(error), count=1, next_action="repair the retained publication header")
        logger.warning("SESSION_LIST_PUBLICATION_POSITION_INVALID field=task_change_position reason=%s count=1", error)
    for page in pages.values():
        page.update(coverage="unavailable", load_errors=[detail.copy()])
    return pages


class SessionListIndex:
    """每次查询内存与正文读取有界，SQLite只作检索；删除索引不会删除或改变业务记录。"""

    def __init__(self, root: Path, *, kind: str, reader, resolved_root: Path | None = None):
        if kind not in {"session", "session_task", "thread"}:
            raise ValueError("invalid list projection kind")
        self.root, self.kind, self.reader = Path(root), kind, reader
        self.path = self.root.parent / f".{self.root.name}-{kind}-list.sqlite3"
        # OPT-O7a：留下这次解析出的规范根，子类按它计算自己的 scope，不再对同一个 root 第二次 resolve。
        self._resolved_root = resolved_root if resolved_root is not None else _resolve_root_path(self.root)
        self.scope = hashlib.sha256(f"{self._resolved_root}:{kind}".encode()).hexdigest()[:24]
        self._rt_info = _resolve_runtime_list_target(self.root, self._runtime_index_kind())

    def _runtime_index_kind(self) -> str | None:
        if self.kind == "thread":
            return "threadlist"
        if self.kind == "session_task":
            return "sessiontasklist"
        return None

    # LLM: 多数人从来没有旧小库，而这个问题每句话要问好几遍：名字增减都会动文件夹的时间，文件夹没变过就还是上次的回答。
    # 函数用途: 旧版的列表小库（连同它的伴生文件）还在不在原处。
    def _has_older_list(self) -> bool:
        return settled_answer(f"older-list:{self.path}", [self.path.parent], lambda: any(
            os.path.lexists(f"{self.path}{ext}") for ext in _RT_LEGACY_SIDECAR_EXTS))

    def _rt_active(self, *, write: bool = False, wait_ms: int | None = None) -> bool:
        t = self._rt_info
        if t is None or (not write and not os.path.isdir(t.owner_root)):
            return False
        return kept_files.adopt_tables(
            t.owner_root, t.marker_family, found=self._older_list_waits if wait_ms is None else self._has_older_list,
            install=self._adopt_older_list, for_write=write, wait_ms=wait_ms,
        )

    # 函数用途: 名单还没建就现在建好，旧版留下的列表小库一起接进来；建过的什么也不做。
    def take_over_older(self) -> None:
        self._rt_active(write=True)

    # LLM: 会话记录自己先进库、先提交，重建名单时几个读者才看得见它们。不肯等写库的调用方不走这里：切换要拿写锁。
    # 函数用途: 有旧的列表小库要接手时，先把它列的那些记录接进库。
    def _older_list_waits(self) -> bool:
        waits = self._has_older_list()
        if waits:
            kept_files.active_dir(self.root)
        return waits

    def _rt_kept_dir_stamp(self, conn: sqlite3.Connection) -> str:
        assert self._rt_info is not None
        row = conn.execute(
            "SELECT changes FROM kept_families WHERE family=?",
            (self._rt_info.kept_family_name,),
        ).fetchone()
        tok = str(int(row[0])) if row is not None else "0"
        return f"keptdir:1:0:{tok}:{tok}"

    def _rt_meta(self, conn: sqlite3.Connection, key: str, default: str = "", *, index_kind: str | None = None) -> str:
        assert self._rt_info is not None
        row = conn.execute(
            "SELECT value FROM conv_list_meta WHERE index_kind=? AND conv_scope=? AND key=?",
            (index_kind or self._rt_info.index_kind, self._rt_info.conv_scope, key),
        ).fetchone()
        return str(row[0]) if row is not None else default

    def _rt_put_meta(self, conn: sqlite3.Connection, key: str, value: object, *, index_kind: str | None = None) -> None:
        assert self._rt_info is not None
        conn.execute(
            "INSERT OR REPLACE INTO conv_list_meta(index_kind, conv_scope, key, value) VALUES (?,?,?,?)",
            (index_kind or self._rt_info.index_kind, self._rt_info.conv_scope, key, str(value)),
        )

    # LLM: SQLite 按 SET 里写了哪几列来重写索引，值没变也照写一遍；所以已有的行只写真变了的列。
    # 函数用途: 新增或改动列表里的一行；existing 是这一行现在的排序时间、分组、指纹和代次，没有这一行时是 None。
    def _rt_write_entry(self, conn: sqlite3.Connection, table: str, relative: str, existing, wanted) -> None:
        if existing is None:
            conn.execute(
                f"INSERT INTO {table}(conv_scope, path, sort_at, filter_key, stamp, generation) VALUES (?,?,?,?,?,?)",
                (self._rt_info.conv_scope, relative, *wanted),
            )
            return
        changed = [(name, new) for name, old, new in zip(("sort_at", "filter_key", "stamp", "generation"), existing, wanted, strict=True)
                   if old != new]
        if changed:
            conn.execute(
                f"UPDATE {table} SET {', '.join(name + '=?' for name, _ in changed)} WHERE conv_scope=? AND path=?",
                (*(new for _, new in changed), self._rt_info.conv_scope, relative),
            )

    def _rt_delete_entry_row(self, conn: sqlite3.Connection, relative: str) -> int:
        t = self._rt_info
        assert t is not None
        deleted = conn.execute(
            f"DELETE FROM {t.item_table} WHERE conv_scope=? AND path=?",
            (t.conv_scope, relative),
        ).rowcount
        if t.index_kind == "sessiontasklist":
            conn.execute(
                "DELETE FROM sessiontasklist_artifact_refs WHERE conv_scope=? AND task_path=?",
                (t.conv_scope, relative),
            )
            conn.execute(
                "DELETE FROM sessiontasklist_artifact_errors WHERE conv_scope=? AND task_path=?",
                (t.conv_scope, relative),
            )
            conn.execute(
                "DELETE FROM sessiontasklist_changes WHERE conv_scope=? AND path=?",
                (t.conv_scope, relative),
            )
            conn.execute(
                "DELETE FROM sessiontasklist_sent_sources WHERE conv_scope=? AND path=?",
                (t.conv_scope, relative),
            )
        elif t.index_kind == "learningpending":
            conn.execute(
                "DELETE FROM learningpending_references WHERE conv_scope=? AND path=?",
                (t.conv_scope, relative),
            )
        return deleted

    def _rt_record_learning_row(
        self,
        conn: sqlite3.Connection,
        conv_scope: str,
        relative: str,
        version: str,
        payload: dict,
        error: object,
        generation: int,
    ) -> None:
        from .session_task_pending_index import LearningDebtShapeError, learning_repair_owed

        if version == "missing":
            conn.execute("DELETE FROM learningpending_entries WHERE conv_scope=? AND path=?", (conv_scope, relative))
            conn.execute("DELETE FROM learningpending_references WHERE conv_scope=? AND path=?", (conv_scope, relative))
            return
        conn.execute(
            "INSERT OR REPLACE INTO learningpending_references(conv_scope, path, stamp, generation) VALUES (?,?,?,?)",
            (conv_scope, relative, version, generation),
        )
        owed = False
        has_err = error is not None
        if not has_err:
            try:
                owed = bool(learning_repair_owed(payload))
            except LearningDebtShapeError:  # keep: 学习债务字段损坏按坏候选保留在待办索引中供页面报告错误
                has_err = True
        if has_err:
            conn.execute(
                "INSERT OR REPLACE INTO learningpending_entries(conv_scope, path, sort_at, filter_key, stamp, generation) VALUES (?,?,?,?,?,?)",
                (conv_scope, relative, 0.0, "", version, generation),
            )
        elif owed:
            conn.execute(
                "INSERT OR REPLACE INTO learningpending_entries(conv_scope, path, sort_at, filter_key, stamp, generation) VALUES (?,?,?,?,?,?)",
                (conv_scope, relative, float(payload.get("created_at") or 0.0), "", version, generation),
            )
        else:
            conn.execute("DELETE FROM learningpending_entries WHERE conv_scope=? AND path=?", (conv_scope, relative))

    # 函数用途: 看一条记录现在的版本和内容，不写库。
    def _rt_look(self, path: Path) -> tuple[str, dict, object]:
        version = _stamp(path)
        return (version, {}, None) if version == "missing" else (version, *self.reader(path))

    # 函数用途: 一次看一叠记录，顺序不变。
    def _rt_look_pile(self, paths: tuple[Path, ...]) -> list[tuple[str, dict, object]]:
        return [self._rt_look(path) for path in paths]

    # 函数用途: 名单刚清空时，把看好的记录逐条写进去。
    def _rt_fill(self, conn: sqlite3.Connection, generation: int, looked: Iterable[tuple[Path, tuple]]) -> None:
        for path, seen in looked:
            self._rt_record(conn, path, generation, seen)

    # 函数用途: 一条记录在名单里按什么时间排、归在哪一组；读不懂的排在最后。
    def _rt_place(self, payload: dict, error: object) -> tuple[float, str]:
        if error is not None:
            return 0.0, ""
        return (float(payload.get("created_at" if self.kind == "session_task" else "updated_at") or 0.0),
                str(payload.get(self._filter_field()) or ""))

    # 函数用途: 按一条记录现在的样子写好它在名单里的那一行；记录没有了就删掉那一行。seen 是已经看好的版本和内容。
    def _rt_record(self, conn: sqlite3.Connection, path: Path, generation: int, seen: tuple | None = None) -> None:
        t = self._rt_info
        assert t is not None
        relative = str(path.relative_to(self.root))
        version, payload, error = seen or self._rt_look(path)
        if version == "missing":
            self._rt_delete_entry_row(conn, relative)
            return
        if t.index_kind == "learningpending":
            self._rt_record_learning_row(conn, t.conv_scope, relative, version, payload, error, generation)
            return
        sort_at, filter_key = self._rt_place(payload, error)
        if t.index_kind == "sessiontasklist" and self._rt_meta(conn, "page_epoch"):
            prior = conn.execute(
                "SELECT sort_at, filter_key FROM sessiontasklist_entries WHERE conv_scope=? AND path=?",
                (t.conv_scope, relative),
            ).fetchone()
            if prior is not None and (float(prior[0]), str(prior[1])) != (sort_at, filter_key):
                self._rt_put_meta(conn, "page_epoch", uuid.uuid4().hex)
        existing = conn.execute(
            f"SELECT sort_at, filter_key, stamp, generation FROM {t.item_table} WHERE conv_scope=? AND path=?",
            (t.conv_scope, relative),
        ).fetchone()
        self._rt_write_entry(conn, t.item_table, relative, existing, (sort_at, filter_key, version, generation))
        if t.index_kind == "sessiontasklist":
            sender = payload.get("sender_thread_id") if payload.get("status") in _ACTIVE_SENT_SESSION_TASK_STATUSES else ""
            conn.execute(
                "INSERT OR REPLACE INTO sessiontasklist_sent_sources(conv_scope, path, stamp, sender) VALUES (?,?,?,?)",
                (t.conv_scope, relative, version, None if error is not None else (sender or "")),
            )
            conn.execute(
                "DELETE FROM sessiontasklist_artifact_refs WHERE conv_scope=? AND task_path=?",
                (t.conv_scope, relative),
            )
            conn.execute(
                "DELETE FROM sessiontasklist_artifact_errors WHERE conv_scope=? AND task_path=?",
                (t.conv_scope, relative),
            )
            metadata = payload.get("metadata", {}) if error is None else {}
            refs = metadata.get("result_artifacts", []) if isinstance(metadata, dict) else None
            invalid = error is not None or not isinstance(refs, list)
            for item in refs if isinstance(refs, list) else []:
                identifier = item.get("artifact_id") if isinstance(item, dict) else None
                if (
                    not isinstance(identifier, str)
                    or not identifier
                    or len(identifier.encode("utf-8")) > 128
                    or "/" in identifier
                    or "\\" in identifier
                ):
                    invalid = True
                    continue
                conn.execute(
                    "INSERT OR IGNORE INTO sessiontasklist_artifact_refs(conv_scope, artifact_id, task_path) VALUES (?,?,?)",
                    (t.conv_scope, identifier, relative),
                )
            if invalid:
                conn.execute(
                    "INSERT OR IGNORE INTO sessiontasklist_artifact_errors(conv_scope, task_path) VALUES (?,?)",
                    (t.conv_scope, relative),
                )

    def _rt_task_publication(self, conn: sqlite3.Connection, relative: str, *, deleted: bool, already_indexed: bool = False) -> None:
        t = self._rt_info
        assert t is not None
        position = int(self._rt_meta(conn, "task_change_position", "0")) + 1
        conn.execute(
            "INSERT INTO sessiontasklist_publications(conv_scope, path, position, birth, deleted, published_at) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(conv_scope, path) DO UPDATE SET "
            "position=excluded.position, birth=CASE WHEN sessiontasklist_publications.deleted=1 "
            "THEN excluded.birth ELSE sessiontasklist_publications.birth END, "
            "deleted=excluded.deleted, published_at=excluded.published_at",
            (t.conv_scope, relative, position, 0 if already_indexed else position, int(deleted), time.time()),
        )
        if deleted:
            conn.execute(
                "DELETE FROM sessiontasklist_changes WHERE conv_scope=? AND path=?",
                (t.conv_scope, relative),
            )
        else:
            conn.execute(
                "INSERT INTO sessiontasklist_changes(conv_scope, path, position) VALUES (?,?,?) "
                "ON CONFLICT(conv_scope, path) DO UPDATE SET position=excluded.position",
                (t.conv_scope, relative, position),
            )
        self._rt_put_meta(conn, "task_change_position", position)

    # LLM: 名单、目录代次和索引行都在同一个写事务里取，中途新来的会话不会漏在外面却记成"已经齐了"。
    # 函数用途: 第一次用到时从会话记录建好列表索引；任务列表还要接上旧小库里的发布位置，外面拿着的续点才能接着用。
    def _adopt_older_list(self, conn: sqlite3.Connection, first: bool, older: kept_files.OlderFiles) -> None:
        t = self._rt_info
        assert t is not None
        retire_idle_runtime_connections(self.path)
        if not first or t.index_kind != "sessiontasklist":
            older.drop_database(self.path)
        if not first:
            return
        known: _OlderTaskList | None = None
        pre_disk_stamp = "missing"
        if t.index_kind == "sessiontasklist":
            pre_disk_stamp = _disk_only_stamp(self.root)
            try:
                with older.database(self.path) as old:
                    known = None if old is None else _OlderTaskList.read(old)
            except (ValueError, TypeError) as exc:  # keep: 里面的值认不得，和读不出来一样：只从会话记录重建
                logger.warning("SESSION_TASK_LIST_OLDER_INDEX_SKIPPED path=%s error=%s", self.path, exc)
            except sqlite3.DatabaseError as exc:  # keep: 旧列表库读不出来就只从会话记录重建，外面拿着的续点作废
                if sqlite_error_details(exc).get("category") in {"busy", "locked"}:
                    raise
                logger.warning("SESSION_TASK_LIST_OLDER_INDEX_SKIPPED path=%s error=%s", self.path, exc)
        old_meta, old_entries, old_changes, old_pubs = known or _OlderTaskList({}, set(), [], [])

        kept_files.active_dir(self.root)
        versions = {name: _kept_version(size, mtime_ns, revision)
                    for name, mtime_ns, revision, size in kept_files.list_stats(self.root, "*.json")}
        names_set = set(versions)
        conn.execute(
            "DELETE FROM conv_list_meta WHERE index_kind=? AND conv_scope=?",
            (t.index_kind, t.conv_scope),
        )
        conn.execute(f"DELETE FROM {t.item_table} WHERE conv_scope=?", (t.conv_scope,))
        if t.index_kind == "sessiontasklist":
            for tbl in (
                "sessiontasklist_artifact_refs",
                "sessiontasklist_artifact_errors",
                "sessiontasklist_changes",
                "sessiontasklist_publications",
                "sessiontasklist_sent_sources",
            ):
                conn.execute(f"DELETE FROM {tbl} WHERE conv_scope=?", (t.conv_scope,))
        elif t.index_kind == "learningpending":
            conn.execute("DELETE FROM learningpending_references WHERE conv_scope=?", (t.conv_scope,))

        generation = max(1, int(old_meta.get("generation") or 1))
        revision = max(1, int(old_meta.get("revision") or 1))
        paths = [self.root / name for name in versions]
        with closing(kept_files.rows_side_by_side(t.owner_root, paths, self._rt_look_pile)) as looked:
            # 读者看到的是最近一次提交；和这个事务里的版本对不上（他没看到、这里已经改过），就在这里自己再看一遍。
            self._rt_fill(conn, generation, ((path, seen if seen[0] == versions[path.name] else self._rt_look(path))
                                             for path, seen in looked))

        current_dir = self._rt_kept_dir_stamp(conn)
        page_epoch = old_meta.get("page_epoch") or uuid.uuid4().hex
        self._rt_put_meta(conn, "directory", current_dir)
        self._rt_put_meta(conn, "directory_cursor", "{}")
        self._rt_put_meta(conn, "offset", len(versions))
        self._rt_put_meta(conn, "complete", 1)
        self._rt_put_meta(conn, "generation", generation)
        self._rt_put_meta(conn, "revision", revision)
        self._rt_put_meta(conn, "page_epoch", page_epoch)
        self._rt_put_meta(conn, "pass_dirty_stamp", "missing")
        self._rt_put_meta(conn, "publish_dirty_ack", "missing")

        if t.index_kind == "threadlist":
            self._rt_put_meta(conn, "pass_dirty", 0)
            self._rt_put_meta(conn, "passes_completed", 1)
        elif t.index_kind == "learningpending":
            self._rt_put_meta(conn, "references_schema", 2)
            self._rt_put_meta(conn, "reference_probe_after", "")
        elif t.index_kind == "sessiontasklist":
            for path_rel, pos, birth, deleted, pub_at in old_pubs:
                conn.execute(
                    "INSERT OR REPLACE INTO sessiontasklist_publications"
                    "(conv_scope, path, position, birth, deleted, published_at) VALUES (?,?,?,?,?,?)",
                    (t.conv_scope, path_rel, pos, birth, deleted, pub_at),
                )
            for path_rel, pos in old_changes:
                if path_rel in names_set:
                    conn.execute(
                        "INSERT OR REPLACE INTO sessiontasklist_changes(conv_scope, path, position) VALUES (?,?,?)",
                        (t.conv_scope, path_rel, pos),
                    )
            max_pos = max(
                [
                    int(old_meta.get("task_change_position") or 0),
                    *(pos for _, pos in old_changes),
                    *(pos for _, pos, _, _, _ in old_pubs),
                ]
            )
            self._rt_put_meta(conn, "task_change_position", max_pos)
            caught_up = (
                known is not None
                and old_meta.get("complete") == "1"
                and old_entries == names_set
                and (pre_disk_stamp == "missing" or old_meta.get("directory") == pre_disk_stamp)
            )
            if known is not None and old_entries != names_set:
                now_ts = time.time()
                for missing_old in sorted(old_entries - names_set):
                    max_pos += 1
                    conn.execute(
                        "INSERT INTO sessiontasklist_publications"
                        "(conv_scope, path, position, birth, deleted, published_at) VALUES (?,?,?,?,?,?) "
                        "ON CONFLICT(conv_scope, path) DO UPDATE SET "
                        "position=excluded.position, deleted=1, published_at=excluded.published_at",
                        (t.conv_scope, missing_old, max_pos, 0, 1, now_ts),
                    )
                    conn.execute(
                        "DELETE FROM sessiontasklist_changes WHERE conv_scope=? AND path=?",
                        (t.conv_scope, missing_old),
                    )
                for added_new in sorted(names_set - old_entries):
                    max_pos += 1
                    conn.execute(
                        "INSERT INTO sessiontasklist_publications"
                        "(conv_scope, path, position, birth, deleted, published_at) VALUES (?,?,?,?,?,?) "
                        "ON CONFLICT(conv_scope, path) DO UPDATE SET "
                        "position=excluded.position, birth=0, deleted=0, published_at=excluded.published_at",
                        (t.conv_scope, added_new, max_pos, 0, 0, now_ts),
                    )
                    conn.execute(
                        "INSERT OR REPLACE INTO sessiontasklist_changes(conv_scope, path, position) VALUES (?,?,?)",
                        (t.conv_scope, added_new, max_pos),
                    )
                self._rt_put_meta(conn, "task_change_position", max_pos)
                self._rt_put_meta(conn, "page_epoch", uuid.uuid4().hex)
            change_epoch = (
                old_meta["task_change_epoch"]
                if (
                    caught_up
                    and old_meta.get("task_change_epoch")
                    and old_meta.get("task_change_source") == old_meta.get("directory")
                )
                else uuid.uuid4().hex
            )
            self._rt_put_meta(conn, "task_change_epoch", change_epoch)
            self._rt_put_meta(conn, "task_change_source", current_dir)
            self._rt_put_meta(conn, "sent_active_directory", current_dir)
            self._rt_put_meta(conn, "artifact_backfill_complete", 1)

    def _rt_publish(self, path: Path, *, source_before: str | None = None, wait_ms: int | None = None) -> None:
        t = self._rt_info
        assert t is not None
        relative = str(path.relative_to(self.root))
        with kept_files.transaction(t.owner_root, scope="user", durable=False, wait_ms=wait_ms) as conn:
            current_dir = self._rt_kept_dir_stamp(conn)
            meta_dir = self._rt_meta(conn, "directory")
            can_advance_dir = (
                self._rt_meta(conn, "complete") == "1"
                and (
                    meta_dir == current_dir
                    or (source_before is not None and meta_dir == source_before)
                    or _kept_dir_delta_is_one(meta_dir, current_dir)
                )
            )
            generation = int(self._rt_meta(conn, "generation", "1"))
            version = _stamp(path)

            if t.index_kind == "threadlist":
                existing = conn.execute(
                    "SELECT sort_at, filter_key, stamp, generation FROM threadlist_entries WHERE conv_scope=? AND path=?",
                    (t.conv_scope, relative),
                ).fetchone()
                if version == "missing":
                    if existing is not None:
                        self._rt_delete_entry_row(conn, relative)
                        self._rt_put_meta(conn, "revision", int(self._rt_meta(conn, "revision", "0")) + 1)
                else:
                    payload, pre_error = self.reader(path)
                    sort_at = 0.0 if pre_error is not None else float(payload.get("updated_at") or 0.0)
                    filter_key = "" if pre_error is not None else str(payload.get(self._filter_field()) or "")
                    if pre_error is not None or not (
                        can_advance_dir and self._rt_keeps_first_place(conn, relative, existing, (sort_at, filter_key, generation))
                    ):
                        self._rt_write_entry(conn, "threadlist_entries", relative, existing, (sort_at, filter_key, version, generation))
                        # 只有名次或分组真变了，已经翻到一半的人才要从头再翻。
                        if pre_error is not None or existing is None or (float(existing[0]), str(existing[1])) != (sort_at, filter_key):
                            self._rt_put_meta(conn, "revision", int(self._rt_meta(conn, "revision", "0")) + 1)
                if can_advance_dir and meta_dir != current_dir:
                    self._rt_put_meta(conn, "directory", current_dir)
                return

            if t.index_kind == "learningpending":
                existing_ref = conn.execute(
                    "SELECT stamp, generation FROM learningpending_references WHERE conv_scope=? AND path=?",
                    (t.conv_scope, relative),
                ).fetchone()
                if version == "missing" and existing_ref is None:
                    if can_advance_dir and meta_dir != current_dir:
                        self._rt_put_meta(conn, "directory", current_dir)
                    return
                if existing_ref is not None and str(existing_ref[0]) == version and int(existing_ref[1]) == generation:
                    if can_advance_dir and meta_dir != current_dir:
                        self._rt_put_meta(conn, "directory", current_dir)
                    return
                self._rt_record(conn, path, generation)
                self._rt_put_meta(conn, "revision", int(self._rt_meta(conn, "revision", "0")) + 1)
                if can_advance_dir and meta_dir != current_dir:
                    self._rt_put_meta(conn, "directory", current_dir)
                return

            # sessiontasklist (O07)
            known = conn.execute(
                "SELECT 1 FROM sessiontasklist_entries WHERE conv_scope=? AND path=?",
                (t.conv_scope, relative),
            ).fetchone() is not None
            self._rt_record(conn, path, generation)
            self._rt_put_meta(conn, "revision", int(self._rt_meta(conn, "revision", "0")) + 1)
            self._rt_task_publication(conn, relative, deleted=(version == "missing"), already_indexed=known)
            task_source = self._rt_meta(conn, "task_change_source")
            if (
                (source_before is not None and task_source == source_before)
                or _kept_dir_delta_is_one(task_source, current_dir)
            ):
                self._rt_put_meta(conn, "task_change_source", current_dir)
            healthy = conn.execute(
                "SELECT 1 FROM sessiontasklist_artifact_errors WHERE conv_scope=? AND task_path=?",
                (t.conv_scope, relative),
            ).fetchone() is None
            if healthy and can_advance_dir:
                self._rt_put_meta(conn, "directory", current_dir)
                sent_dir = self._rt_meta(conn, "sent_active_directory")
                if (
                    sent_dir == meta_dir
                    or (source_before is not None and sent_dir == source_before)
                    or _kept_dir_delta_is_one(sent_dir, current_dir)
                ):
                    self._rt_put_meta(conn, "sent_active_directory", current_dir)

            # 同事务联动更新已启用的 learningpending（O06），省去独立写事务与后台追平。
            learning_marker = f"idx_learningpending:{t.conv_scope}"
            if kept_files._query_family_enabled_in_db(conn, learning_marker, "user"):
                l_gen = int(self._rt_meta(conn, "generation", "1", index_kind="learningpending"))
                l_dir = self._rt_meta(conn, "directory", index_kind="learningpending")
                l_complete = self._rt_meta(conn, "complete", index_kind="learningpending") == "1"
                payload, err = ({}, None) if version == "missing" else self.reader(path)
                self._rt_record_learning_row(conn, t.conv_scope, relative, version, payload, err, l_gen)
                self._rt_put_meta(
                    conn,
                    "revision",
                    int(self._rt_meta(conn, "revision", "0", index_kind="learningpending")) + 1,
                    index_kind="learningpending",
                )
                if l_complete and (
                    l_dir == current_dir
                    or (source_before is not None and l_dir == source_before)
                    or _kept_dir_delta_is_one(l_dir, current_dir)
                ):
                    self._rt_put_meta(conn, "directory", current_dir, index_kind="learningpending")

    # LLM: 一句话要动会话记录两次，动的多半是同一个会话，而它本来就排在最前面；名次没变，这一行和它的两条索引就不用重写。
    #   行里记的时间因此会比会话自己的旧，只有第一名会这样。换了第一名，先把原来那个补准，再写新的，名单的先后始终是对的。
    # 函数用途: 这个会话原来就是第一名，改完还是，分组也没变；不是的话，把欠着的第一名补准。
    def _rt_keeps_first_place(self, conn: sqlite3.Connection, relative: str, existing, now) -> bool:
        t = self._rt_info
        assert t is not None
        first = conn.execute(
            f"SELECT path FROM {t.item_table} WHERE conv_scope=? ORDER BY sort_at DESC, path DESC LIMIT 1", (t.conv_scope,),
        ).fetchone()
        sort_at, filter_key, generation = now
        if first is not None and first[0] != relative:
            self._rt_refresh_entry(conn, self.root / first[0], generation)
            return False
        return (existing is not None and float(existing[0]) <= sort_at
                and (str(existing[1]), int(existing[3])) == (filter_key, generation))

    def _rt_start_pass(self, conn: sqlite3.Connection, directory: str) -> None:
        self._rt_put_meta(conn, "directory", directory)
        self._rt_put_meta(conn, "directory_cursor", "{}")
        self._rt_put_meta(conn, "offset", 0)
        self._rt_put_meta(conn, "complete", 0)
        self._rt_put_meta(conn, "generation", int(self._rt_meta(conn, "generation", "0")) + 1)
        self._rt_put_meta(conn, "revision", int(self._rt_meta(conn, "revision", "0")) + 1)
        self._rt_put_meta(conn, "pass_dirty_stamp", "missing")
        if self._continues_pass:
            self._rt_put_meta(conn, "pass_dirty", 0)

    def _rt_refresh_entry(self, conn: sqlite3.Connection, path: Path, generation: int) -> None:
        t = self._rt_info
        assert t is not None
        relative = str(path.relative_to(self.root))
        version = _stamp(path)
        if version == "missing":
            self._rt_delete_entry_row(conn, relative)
            return
        if t.index_kind == "learningpending":
            known_ref = conn.execute(
                "SELECT stamp FROM learningpending_references WHERE conv_scope=? AND path=?",
                (t.conv_scope, relative),
            ).fetchone()
            if known_ref is not None and str(known_ref[0]) == version:
                conn.execute(
                    "UPDATE learningpending_references SET generation=? WHERE conv_scope=? AND path=?",
                    (generation, t.conv_scope, relative),
                )
                conn.execute(
                    "UPDATE learningpending_entries SET generation=? WHERE conv_scope=? AND path=?",
                    (generation, t.conv_scope, relative),
                )
                return
            self._rt_record(conn, path, generation)
            return
        known = conn.execute(
            f"SELECT stamp FROM {t.item_table} WHERE conv_scope=? AND path=?",
            (t.conv_scope, relative),
        ).fetchone()
        retry_source = False
        if t.index_kind == "sessiontasklist":
            retry_source = conn.execute(
                "SELECT 1 FROM sessiontasklist_artifact_errors WHERE conv_scope=? AND task_path=?",
                (t.conv_scope, relative),
            ).fetchone() is not None
            if known is not None and str(known[0]) == version and not retry_source:
                retry_source = conn.execute(
                    "SELECT 1 FROM sessiontasklist_sent_sources WHERE conv_scope=? AND path=? AND stamp=?",
                    (t.conv_scope, relative, version),
                ).fetchone() is None
        if known is not None and str(known[0]) == version and not retry_source:
            conn.execute(
                f"UPDATE {t.item_table} SET generation=? WHERE conv_scope=? AND path=? AND generation<>?",
                (generation, t.conv_scope, relative, generation),
            )
            return
        self._rt_record(conn, path, generation)

    def _rt_refresh(self, conn: sqlite3.Connection, *, budget=None, ensure_progress: bool = False) -> bool:
        t = self._rt_info
        assert t is not None
        current = self._rt_kept_dir_stamp(conn)
        if (
            t.index_kind == "sessiontasklist"
            and self._rt_meta(conn, "directory") == current
            and self._rt_meta(conn, "complete") == "1"
            and self._rt_meta(conn, "sent_active_directory") != current
        ):
            self._rt_start_pass(conn, current)
        if self._rt_meta(conn, "directory") == current and self._rt_meta(conn, "complete", "0") == "1":
            return True
        prev_dir = self._rt_meta(conn, "directory")
        same_dir_identity = prev_dir.split(":")[:2] == current.split(":")[:2]
        if prev_dir != current or self._rt_meta(conn, "complete", "0") == "1":
            if (
                self._continues_pass
                and same_dir_identity
                and self._rt_meta(conn, "complete", "0") != "1"
                and self._rt_meta(conn, "directory_cursor") not in ("", "{}")
            ):
                self._rt_put_meta(conn, "pass_dirty", 1)
            else:
                self._rt_start_pass(conn, current)
        cursor_raw = self._rt_meta(conn, "directory_cursor")
        cursor: dict = {}
        valid_cursor = False
        if cursor_raw:
            try:
                parsed = json.loads(cursor_raw)
                if isinstance(parsed, dict):
                    cursor = parsed
                    valid_cursor = True
            except (ValueError, TypeError):  # keep: 损坏的游标 JSON 回退为空起点从头回填
                cursor = {}
        enumerated = int(self._rt_meta(conn, "offset", "0") or 0) if valid_cursor else 0
        generation = int(self._rt_meta(conn, "generation", "0"))
        before = conn.total_changes
        pending = cursor.pop("list_pending", [])
        if pending:
            names, exhausted = pending, bool(cursor.pop("list_exhausted", False))
        else:
            count = min(_REBUILD_BATCH, max(0, budget.max_entries - budget.entries)) if budget is not None else _REBUILD_BATCH
            if ensure_progress and budget.exhausted():
                count = min(count, 1) if self._can_refresh_one(budget, ensure_progress) else 0
            names, cursor, exhausted = _kept_source_page(self.root, "*.json", cursor, count)
        consumed = 0
        for position, name in enumerate(names):
            if budget is not None and budget.exhausted() and not self._can_refresh_one(budget, ensure_progress):
                cursor["list_pending"] = names[position:]
                cursor["list_exhausted"] = exhausted
                exhausted = False
                break
            path, record_bytes = self._refresh_candidate(name)
            if ensure_progress and record_bytes > budget.max_bytes - budget.size:
                cursor["list_pending"] = names[position:]
                cursor["list_exhausted"] = exhausted
                exhausted = False
                break
            if budget is not None:
                budget.charge(entries=1, size=record_bytes)
            consumed += 1
            if path is not None:
                self._rt_refresh_entry(conn, path, generation)
        changed = conn.total_changes > before
        complete = exhausted and current == self._rt_kept_dir_stamp(conn)
        ended = complete
        if self._continues_pass:
            ended = exhausted
            complete = complete and self._rt_meta(conn, "pass_dirty", "0") != "1"
        self._rt_put_meta(conn, "directory_cursor", json.dumps(cursor))
        self._rt_put_meta(conn, "offset", enumerated + consumed)
        self._rt_put_meta(conn, "complete", int(complete))
        if ended:
            stale = conn.execute(
                f"SELECT path FROM {t.item_table} WHERE conv_scope=? AND generation<? ORDER BY generation, path LIMIT ?",
                (t.conv_scope, generation, _REBUILD_BATCH),
            ).fetchall()
            removed = 0
            settled = True
            for row in stale:
                rel_name = str(row[0])
                path = self.root / rel_name
                if budget is not None and budget.exhausted() and not self._can_refresh_one(budget, ensure_progress):
                    complete = settled = False
                    self._rt_put_meta(conn, "complete", 0)
                    break
                if self._continues_pass:
                    found, record_bytes = self._refresh_candidate(rel_name)
                    exists = found is not None
                else:
                    exists = t.index_kind == "sessiontasklist" and _stamp(path) != "missing"
                    record_bytes = _source_size(path) if exists else 0
                if ensure_progress and record_bytes > budget.max_bytes - budget.size:
                    complete = settled = False
                    self._rt_put_meta(conn, "complete", 0)
                    break
                if budget is not None:
                    budget.charge(entries=1, size=record_bytes)
                if exists:
                    self._rt_refresh_entry(conn, path, generation)
                    continue
                if t.index_kind == "sessiontasklist":
                    self._rt_task_publication(conn, rel_name, deleted=True)
                removed += self._rt_delete_entry_row(conn, rel_name)
            if t.index_kind == "learningpending" and complete and (budget is None or not budget.exhausted()):
                ref_limit = 16 if budget is None else max(1, min(16, budget.max_entries - budget.entries))
                conn.execute(
                    "DELETE FROM learningpending_references WHERE conv_scope=? AND path IN ("
                    "SELECT path FROM learningpending_references WHERE conv_scope=? AND generation<? "
                    "ORDER BY generation, path LIMIT ?)",
                    (t.conv_scope, t.conv_scope, generation, ref_limit),
                )
            if len(stale) == _REBUILD_BATCH:
                complete = settled = False
                self._rt_put_meta(conn, "complete", 0)
            changed = changed or removed > 0
            if self._continues_pass and settled and not complete:
                self._rt_put_meta(conn, "passes_completed", int(self._rt_meta(conn, "passes_completed", "0")) + 1)
                self._rt_start_pass(conn, self._rt_kept_dir_stamp(conn))
        if complete and t.index_kind == "sessiontasklist":
            self._rt_put_meta(conn, "sent_active_directory", current)
            self._rt_put_meta(conn, "artifact_backfill_complete", 1)
        if changed:
            self._rt_put_meta(conn, "revision", int(self._rt_meta(conn, "revision", "0")) + 1)
        return complete

    def _rt_page_receipt(self, conn: sqlite3.Connection, *, complete: bool) -> dict:
        key = "generation" if self._tracks_task_changes else "revision"
        meta = self._page_meta_values(conn, ("page_epoch", key, "task_change_position"), runtime=True)
        return {"coverage": "complete" if complete else "partial",
                "generation": f"{meta.get('page_epoch', '')}:{meta.get(key, '0')}",
                "publication_position": int(meta.get("task_change_position", "0"))}

    def _rt_legacy_page_rows(self, conn: sqlite3.Connection, revision: str, filter_key: str | None, cursor: str | None, limit: int):
        t = self._rt_info
        assert t is not None
        where = ["conv_scope=?"]
        args: list[object] = [t.conv_scope]
        if filter_key is not None:
            where.append("(filter_key=? OR filter_key='')")
            args.append(filter_key)
        if cursor:
            try:
                value = json.loads(base64.urlsafe_b64decode(cursor.encode()))
                if value[:3] != [self.scope, revision, filter_key]:
                    return None
                after = (float(value[3]), str(value[4]))
            except (ValueError, TypeError, IndexError):
                raise ValueError("invalid list cursor") from None
            where.append("(sort_at, path)<(?, ?)")
            args.extend(after)
        sql = f"SELECT path, sort_at, filter_key, stamp, generation FROM {t.item_table} WHERE " + " AND ".join(where)
        return conn.execute(sql + " ORDER BY sort_at DESC, path DESC LIMIT ?", (*args, limit + 1)).fetchall()

    def _rt_read_page_rows(self, conn: sqlite3.Connection, key: str | None, after, position: int, limit: int):
        t = self._rt_info
        assert t is not None
        rows = []
        for selected in (None,) if key is None else ("", key) if key else ("",):
            where = ["conv_scope=?"]
            args: list[object] = [t.conv_scope]
            if selected is not None:
                where.append("filter_key=?")
                args.append(selected)
            if after is not None:
                where.append("(sort_at, path)<(?, ?)")
                args.extend(after)
            if self._tracks_task_changes:
                where.append(
                    f"COALESCE((SELECT birth FROM sessiontasklist_publications WHERE conv_scope=? AND path={t.item_table}.path), 0)<=?"
                )
                args.extend((t.conv_scope, position))
            sql = f"SELECT path, sort_at, filter_key, stamp, generation FROM {t.item_table} WHERE " + " AND ".join(where)
            rows.extend(conn.execute(sql + " ORDER BY sort_at DESC, path DESC LIMIT ?", (*args, limit)).fetchall())
        return sorted(rows, key=lambda row: (row["sort_at"], row["path"]), reverse=True)[:limit]

    def _rt_keyed_first_page_sources(self, conn: sqlite3.Connection, keys: list[str], count: int):
        t = self._rt_info
        assert t is not None
        keyed = {key: [] for key in keys}
        query_keys = [key for key in keys if key]
        branch = (
            f"SELECT * FROM (SELECT path, sort_at, filter_key, stamp, generation FROM {t.item_table} "
            "WHERE conv_scope=?2 AND filter_key=?{} ORDER BY sort_at DESC, path DESC LIMIT ?1)"
        )
        for start in range(0, len(query_keys), 500):
            chunk = query_keys[start : start + 500]
            sql = " UNION ALL ".join(branch.format(i) for i in range(3, len(chunk) + 3))
            for row in conn.execute(sql, (count, t.conv_scope, *chunk)):
                keyed[row["filter_key"]].append(row)
        shared = conn.execute(
            f"SELECT path, sort_at, filter_key, stamp, generation FROM {t.item_table} "
            "WHERE conv_scope=? AND filter_key='' ORDER BY sort_at DESC, path DESC LIMIT ?",
            (t.conv_scope, count),
        ).fetchall()
        return keyed, shared

    @property
    def _publish_dirty_path(self) -> Path:
        return self.path.with_name(f"{self.path.name}.dirty")

    def mark_publish_dirty(self) -> None:
        """原子写入跨进程发布失败脏标记（仅在 publish 失败异常分支调用，正常路径绝不创建）。"""
        if self._rt_active():
            return
        dirty_path = self._publish_dirty_path
        parent = dirty_path.parent
        tmp_path: Path | None = None
        try:
            ensure_private_dir(parent)
            tmp_name = f".{dirty_path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex}.tmp"
            tmp_path = parent / tmp_name
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            try:
                payload = f"{time.time_ns()}:{os.getpid()}:{uuid.uuid4().hex}\n".encode("ascii")
                os.write(fd, payload)
            finally:
                os.close(fd)
            os.replace(tmp_path, dirty_path)
            tmp_path = None
        except (OSError, ValueError):
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _dirty_stamp(self) -> str:
        try:
            return _stamp(self._publish_dirty_path)
        except ValueError:
            return "invalid"

    def _has_unacked_publish_dirty(self, conn) -> bool:
        dirty_stamp = self._dirty_stamp()
        return dirty_stamp != "missing" and dirty_stamp != self._meta(conn, "publish_dirty_ack")

    def _ddl_cache_key(self) -> tuple[str, int, int, str] | None:
        try:
            info = self.path.lstat()
            return (str(self.path), info.st_dev, info.st_ino, f"{self.kind}:{type(self).__qualname__}")
        except OSError:
            return None

    def _install_subclass_schema(self, conn: sqlite3.Connection) -> None:
        """子类覆写以在同一建表写事务内安装额外表结构与版本迁移。"""
        return

    def _ensure_projection_state(self, conn: sqlite3.Connection) -> None:
        """子类覆写以在 DDL 缓存命中时仍复核非结构化的元信息迁移状态。"""
        return

    def _readonly_subclass_ready(self, conn: sqlite3.Connection) -> bool:
        """子类覆写以声明只读快路所需的额外元信息就绪条件。"""
        return True

    def _ensure_projection_ready(self, conn: sqlite3.Connection, *, seed_revision: bool) -> None:
        key = self._ddl_cache_key()
        installed = _projection_ddl_current(key, conn.execute("PRAGMA schema_version").fetchone()[0])
        if not installed:
            self._install_projection_schema(conn, key)
        self._ensure_projection_state(conn)
        if seed_revision:
            before_changes = conn.total_changes
            conn.execute("INSERT OR IGNORE INTO meta VALUES ('revision', ?)", (str(time.time_ns()),))
            if conn.total_changes == before_changes and conn.in_transaction:
                conn.rollback()

    @contextmanager
    def _projection_write_guard(self, *, lock_held: bool, blocking: bool):
        ensure_private_dir(self.path.parent)
        tracked = self._tracks_task_changes
        guard = nullcontext() if (lock_held or not tracked) else locked_json_path(self.path, blocking=blocking)
        with guard:
            try:
                info = self.path.lstat()
            except FileNotFoundError:  # absent: 列表投影库尚未建立时走原子出生流程
                info = None
            if info is None:
                birth_guard = (
                    nullcontext()
                    if (lock_held or tracked)
                    else locked_json_path(self.path, blocking=blocking)
                )
                with birth_guard:
                    if not self.path.exists():
                        sqlite_scope.ensure_private_sqlite_birth(self.path)
                info = self.path.lstat()
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise ValueError("list projection source is not a regular file/directory")
            if info.st_nlink != 1:
                raise ValueError("list projection hardlink rejected")
            yield

    @staticmethod
    @contextmanager
    def _projection_write_transaction(conn: sqlite3.Connection, prev_ms: int, target_ms: int):
        try:
            yield conn
            if conn.in_transaction:
                conn.commit()
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            if prev_ms != target_ms:
                try:
                    if conn.in_transaction:
                        conn.rollback()
                    conn.execute(f"PRAGMA busy_timeout={prev_ms}").close()
                except sqlite3.Error:
                    pass

    @contextmanager
    def _connection(self, *, blocking=True, lock_held=False, projection_page=False, read_only=False):
        if read_only:
            with self._read_connection(blocking=blocking) as conn:
                yield conn
            return
        with self._projection_write_guard(lock_held=lock_held, blocking=blocking):
            if projection_page:
                # 活跃 owner 轮转不能在一座坏库前等待全量恢复；结构错误意图仍经原代次门登记。
                connect = partial(self._open_projection, timeout=0, projection_page=True)
                guarded = partial(guarded_runtime_connect, self.path, connect, admission_wait_seconds=0.0)
                scope = scoped_guarded_connection(self.path, False, guarded, admission_wait_seconds=0.0)
            else:
                connect = self._open_projection if blocking else lambda: self._open_projection(timeout=0)
                scope = scoped_connection(self.path, False, connect, rebuild_projection=self._projection_rebuild_proof,
                                          admission_wait_seconds=None if blocking else 0.0)
            target_ms = 0 if (projection_page or not blocking) else 5000
            with scope as conn:
                prev_ms = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
                if prev_ms != target_ms:
                    conn.execute(f"PRAGMA busy_timeout={target_ms}").close()
                with self._projection_write_transaction(conn, prev_ms, target_ms):
                    yield conn

    @contextmanager
    def _read_connection(self, *, blocking=True):
        """无锁 WAL 只读快路：不持 locked_json_path、不写数据页；每次借用按需施加并还原 busy_timeout。"""
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            yield None
            return
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size == 0:
            yield None
            return
        if runtime_db_recovery_pending(self.path):
            yield None
            return
        identity = (info.st_dev, info.st_ino)
        timeout_s = 5.0 if blocking else 0.0
        target_ms = 5000 if blocking else 0
        prev_ms = target_ms

        def connect():
            raw = sqlite_scope.connect_projection_sqlite(self.path, read_only=True, timeout=timeout_s, reusable=True)
            try:
                raw.row_factory = sqlite3.Row
                mode = raw.execute("PRAGMA journal_mode").fetchone()[0]
                if str(mode).lower() != "wal":
                    raise _ListProjectionNeedsMigration(str(mode))
                raw.execute("PRAGMA query_only=ON").close()
                raw.execute("PRAGMA cache_size=-1024").close()
                return raw
            except BaseException as error:
                close_failed_factory(raw, error)
                raise

        def prepare(conn):
            nonlocal prev_ms
            prev_ms = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
            if prev_ms != target_ms:
                conn.execute(f"PRAGMA busy_timeout={target_ms}").close()
            conn.execute("BEGIN").close()

        from contextlib import ExitStack

        with ExitStack() as stack:
            conn = None
            try:
                conn = stack.enter_context(
                    scoped_connection(
                        self.path,
                        True,
                        connect,
                        admission_wait_seconds=timeout_s,
                        shared=None,
                        prepare=prepare,
                    )
                )
                current = self.path.lstat()
                if (current.st_dev, current.st_ino) != identity:
                    retire_borrowed_connection(conn, _ListProjectionNeedsMigration("replaced"))
                    stack.close()
                    conn = None
            except (_ListProjectionNeedsMigration, FileNotFoundError, RuntimeDatabaseDeferred):
                stack.close()
                conn = None
            except sqlite3.DatabaseError as exc:
                stack.close()
                if _is_readonly_fallback_sqlite_error(exc):
                    conn = None
                else:
                    raise
            try:
                yield conn
            finally:
                if conn is not None:
                    try:
                        if conn.in_transaction:
                            conn.rollback()
                    finally:
                        if prev_ms != target_ms:
                            try:
                                conn.execute(f"PRAGMA busy_timeout={prev_ms}").close()
                            except sqlite3.Error:
                                pass

    @contextmanager
    def _scoped_write_connection(self, *, lock_held=False):
        """在活跃 sqlite_connection_scope 内复用本线程可写连接，减少同回合多次 publish 的开关开销。"""
        with self._projection_write_guard(lock_held=lock_held, blocking=True):
            def connect():
                raw = sqlite_scope.connect_projection_sqlite(self.path, timeout=5.0, reusable=True)
                raw.row_factory = sqlite3.Row
                try:
                    _configure_writable_projection(raw, timeout=5.0)
                    return raw
                except BaseException as error:
                    close_failed_factory(raw, error)
                    raise

            prev_ms = 5000

            def prepare(conn):
                nonlocal prev_ms
                prev_ms = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
                if prev_ms != 5000:
                    conn.execute("PRAGMA busy_timeout=5000").close()
                self._ensure_projection_ready(conn, seed_revision=False)
                if conn.execute("SELECT 1 FROM meta WHERE key='revision'").fetchone() is None:
                    conn.execute("INSERT OR IGNORE INTO meta VALUES ('revision', ?)", (str(time.time_ns()),))
                    conn.commit()

            with scoped_connection(
                self.path,
                False,
                connect,
                rebuild_projection=self._projection_rebuild_proof,
                prepare=prepare,
            ) as conn:
                with self._projection_write_transaction(conn, prev_ms, 5000):
                    yield conn

    def _projection_rebuild_proof(self):
        return _stamp(self.root) if (kept_files.active_dir(self.root) is not None or self.root.is_dir()) else None

    def _install_projection_schema(self, conn: sqlite3.Connection, key: tuple[str, int, int, str] | None) -> None:
        # C5：建表与 schema_version 读取在同一写事务内完成，提交成功后才记 memo；中途失败由
        #   close_failed_factory 关连接回滚、不记 memo；WAL 等 PRAGMA 已在事务外执行。
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("CREATE TABLE IF NOT EXISTS entries (path TEXT PRIMARY KEY, sort_at REAL, filter_key TEXT, stamp TEXT, generation INTEGER)")
        conn.execute("CREATE INDEX IF NOT EXISTS list_order ON entries(filter_key, sort_at DESC, path DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS list_order_all ON entries(sort_at DESC, path DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS list_generation ON entries(generation,path)")
        conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        if self.kind == 'session_task':
            conn.execute('CREATE TABLE IF NOT EXISTS artifact_refs (artifact_id TEXT, task_path TEXT, PRIMARY KEY(artifact_id,task_path))')
            conn.execute('CREATE INDEX IF NOT EXISTS artifact_refs_task ON artifact_refs(task_path)')
            conn.execute('CREATE TABLE IF NOT EXISTS artifact_errors (task_path TEXT PRIMARY KEY)')
            conn.execute('CREATE TRIGGER IF NOT EXISTS artifact_entry_deleted AFTER DELETE ON entries BEGIN '
                         'DELETE FROM artifact_refs WHERE task_path=OLD.path; '
                         'DELETE FROM artifact_errors WHERE task_path=OLD.path; END')
        if self._tracks_task_changes:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_changes'").fetchone() is None:
                conn.execute("CREATE TABLE task_changes "
                             "(path TEXT PRIMARY KEY, position INTEGER NOT NULL UNIQUE)")
                conn.execute("DELETE FROM meta WHERE key IN ('task_change_epoch','task_change_source')")
            conn.execute("CREATE TABLE IF NOT EXISTS task_list_publications "
                         "(path TEXT PRIMARY KEY, position INTEGER NOT NULL, birth INTEGER NOT NULL, "
                         "deleted INTEGER NOT NULL, published_at REAL NOT NULL)")
            conn.execute("CREATE INDEX IF NOT EXISTS task_list_tombstones "
                         "ON task_list_publications(published_at,path) WHERE deleted=1")
            conn.execute("CREATE TRIGGER IF NOT EXISTS task_change_entry_deleted AFTER DELETE ON entries BEGIN "
                         "DELETE FROM task_changes WHERE path=OLD.path; END")
            conn.execute("CREATE TABLE IF NOT EXISTS sent_task_sources "
                         "(path TEXT PRIMARY KEY, stamp TEXT NOT NULL, sender TEXT)")
            conn.execute("CREATE INDEX IF NOT EXISTS sent_active_tasks_sender ON sent_task_sources(sender,path) "
                         "WHERE sender <> '' OR sender IS NULL")
            conn.execute("CREATE TRIGGER IF NOT EXISTS sent_active_task_deleted AFTER DELETE ON entries BEGIN "
                         "DELETE FROM sent_task_sources WHERE path=OLD.path; END")
        self._install_subclass_schema(conn)
        version = conn.execute("PRAGMA schema_version").fetchone()[0]
        conn.commit()
        _remember_projection_ddl(key, version)

    # LLM: 两个排序索引分别服务过滤和无过滤 keyset 查询，按原建库路径幂等升级。
    #   同一 inode 建表已提交且 schema_version 未变时只跳过全部 CREATE；WAL 设置与 revision 种子写仍每次执行，
    #   保持“首条语句即发现 meta/表结构损坏”的原合同；若 revision 已存在则不留挂起写事务。
    # 函数用途: 打开私有列表投影并补齐有界分页所需索引。
    def _open_projection(self, *, timeout=5.0, projection_page=False):
        conn = connect_projection_sqlite(self.path, timeout=timeout)
        conn.row_factory = sqlite3.Row
        try:
            _configure_writable_projection(conn, timeout=timeout)
            self._ensure_projection_ready(conn, seed_revision=True)
            return conn
        except BaseException as error:
            close_failed_factory(conn, error)
            raise

    def _meta(self, conn, key, default=""):
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def _put_meta(self, conn, key, value):
        conn.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, str(value)))

    def _record(self, conn, path: Path, generation: int):
        relative = str(path.relative_to(self.root))
        if not _source_exists(path):
            conn.execute("DELETE FROM entries WHERE path=?", (relative,))
            return
        version = _stamp(path)
        payload, error = self.reader(path)
        if error is not None:
            # 坏记录也保留定位引用，页面读原文件时返回load_errors，不能当不存在。
            sort_at, filter_key = 0.0, ""
        else:
            sort_at = float(payload.get("created_at" if self.kind == "session_task" else "updated_at") or 0)
            filter_key = str(payload.get(self._filter_field()) or "")
        if self._tracks_task_changes and self._meta(conn, "page_epoch"):
            prior = conn.execute("SELECT sort_at,filter_key FROM entries WHERE path=?", (relative,)).fetchone()
            if prior is not None and tuple(prior) != (sort_at, filter_key):
                self._put_meta(conn, "page_epoch", uuid.uuid4().hex)
        conn.execute("INSERT INTO entries VALUES (?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET "
                     "sort_at=excluded.sort_at,filter_key=excluded.filter_key,stamp=excluded.stamp,"
                     "generation=excluded.generation", (relative, sort_at, filter_key, version, generation))
        if self._tracks_task_changes:
            sender = payload.get("sender_thread_id") if payload.get("status") in _ACTIVE_SENT_SESSION_TASK_STATUSES else ""
            # 空串认证非活跃行，NULL 表示来源不可判定。只有活跃与错误行进入查找索引。
            conn.execute("INSERT OR REPLACE INTO sent_task_sources VALUES (?,?,?)",
                         (relative, version, None if error is not None else sender or ""))
        if self.kind == 'session_task':
            conn.execute('DELETE FROM artifact_refs WHERE task_path=?', (relative,))
            conn.execute('DELETE FROM artifact_errors WHERE task_path=?', (relative,))
            metadata = payload.get('metadata', {}) if error is None else {}
            refs = metadata.get('result_artifacts', []) if isinstance(metadata, dict) else None
            invalid = error is not None or not isinstance(refs, list)
            for item in refs if isinstance(refs, list) else []:
                identifier = item.get('artifact_id') if isinstance(item, dict) else None
                if (not isinstance(identifier, str) or not identifier or len(identifier.encode()) > 128
                        or '/' in identifier or '\\' in identifier):
                    invalid = True
                    continue
                conn.execute('INSERT OR IGNORE INTO artifact_refs VALUES(?,?)', (identifier, relative))
            if invalid:
                conn.execute('INSERT OR IGNORE INTO artifact_errors VALUES(?)', (relative,))

    @property
    def _tracks_task_changes(self):
        return self.kind == "session_task" and type(self)._record is SessionListIndex._record

    @contextmanager
    def track_task_change(self, path: Path, *, deadline=None):
        """Hold the list lock across the canonical replacement and its publication."""
        if self._rt_active(write=True, wait_ms=_remaining_ms(deadline)):
            assert self._rt_info is not None
            check_io_deadline(deadline)
            with kept_files.transaction(self._rt_info.owner_root, scope="user", durable=False, wait_ms=_remaining_ms(deadline)):
                source_before = _stamp(self.root)
                file_before = _stamp(path)
                yield
                if _stamp(path) != file_before or _stamp(self.root) != source_before:
                    self._rt_publish(path, source_before=source_before)
            return
        with locked_json_path(self.path, deadline_s=deadline):
            source_before = _stamp(self.root)
            file_before = _stamp(path)
            yield
            if _stamp(path) != file_before or _stamp(self.root) != source_before:
                options = {} if deadline is None else {"blocking": False}
                self.publish(path, source_before=source_before, lock_held=True, **options)

    def _task_publication(self, conn, relative, *, deleted, already_indexed=False):
        position = int(self._meta(conn, "task_change_position", "0")) + 1
        conn.execute(
            "INSERT INTO task_list_publications VALUES (?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET "
            "position=excluded.position, birth=CASE WHEN task_list_publications.deleted=1 "
            "THEN excluded.birth ELSE task_list_publications.birth END, deleted=excluded.deleted, "
            "published_at=excluded.published_at",
            (relative, position, 0 if already_indexed else position, int(deleted), time.time()),
        )
        if deleted:
            conn.execute("DELETE FROM task_changes WHERE path=?", (relative,))
        else:
            conn.execute("INSERT INTO task_changes VALUES (?,?) ON CONFLICT(path) "
                         "DO UPDATE SET position=excluded.position", (relative, position))
        self._put_meta(conn, "task_change_position", position)

    # LLM: S4-5c：发布失败（任何异常）照原样上抛，上抛前唤醒已登记的读视图维护，让后台尽快补齐这条没跟上的投影。
    # 函数用途: 在原定位事务中发布规范变更及可排序水位。
    def publish(self, path: Path, *, source_before=None, lock_held=False, blocking=True) -> None:
        """在原定位事务中发布规范变更及可排序水位。"""
        try:
            wait_ms = None if blocking else 0
            if self._rt_active(write=True, wait_ms=wait_ms):
                self._rt_publish(path, source_before=source_before, wait_ms=wait_ms)
                return
            options = {} if blocking else {"blocking": False}
            self._publish_projection(path, source_before=source_before, lock_held=lock_held, **options)
        except Exception:
            # 失败处只传定位提示，不能同步解析、打开或刷新 owner。
            for hints in _PUBLISH_FAILURE_ROOTS:
                hints.append(self.root)
            for waker in _PUBLISH_FAILURE_WAKERS:
                waker()
            raise

    @contextmanager
    def _publish_connection(self, *, lock_held=False, blocking=True):
        if blocking and owns_connection_scope():
            with self._scoped_write_connection(lock_held=lock_held) as conn:
                yield conn
            return
        with self._connection(lock_held=lock_held, blocking=blocking) as conn:
            yield conn

    @staticmethod
    def _fast_publish_matches(
        existing,
        *,
        pre_exists: bool,
        pre_sort_at: float,
        pre_filter_key: str,
        pre_stamp: str,
        pre_error: object,
        generation: int,
    ) -> bool:
        if not pre_exists:
            return existing is None
        if existing is None:
            return False
        if tuple(existing) == (pre_sort_at, pre_filter_key, pre_stamp, generation):
            return True
        return (
            pre_error is None
            and (existing[0], existing[1]) == (pre_sort_at, pre_filter_key)
            and existing[3] == generation
            and (existing[0] != 0.0 or existing[1] != "")
        )

    # LLM: 原 publish 事务体，WAL 下不持外层 locked_json_path；先在锁外读取文件与计算排序键，
    #   并先走无锁只读连接核对：若行印记、索引列与健康状态未变（或已删除条目本就不在库内），零写锁零 DML 直接返回。
    # 函数用途: publish 的事务体：写入定位记录、推进版本与任务变更水位。
    def _publish_projection(self, path: Path, *, source_before=None, lock_held=False, blocking=True) -> None:
        can_fast_publish = (
            not self._tracks_task_changes
            and type(self)._record is SessionListIndex._record
        )
        if can_fast_publish:
            relative = str(path.relative_to(self.root))
            pre_stamp = _stamp(path)
            pre_exists = pre_stamp != "missing"
            pre_sort_at, pre_filter_key, pre_error = 0.0, "", None
            if pre_exists:
                payload, pre_error = self.reader(path)
                if pre_error is None:
                    pre_sort_at = float(payload.get("created_at" if self.kind == "session_task" else "updated_at") or 0)
                    pre_filter_key = str(payload.get(self._filter_field()) or "")
            fast_skip = False
            # 本线程自有作用域内的阻塞发布改走作用域写连接，写连接在 BEGIN IMMEDIATE 之前做同一核对、未变即返回，
            #   线程列表的写守卫为空上下文，所以这里不再另开一条只读连接（每次发布少开一次库）。
            scoped_write = blocking and owns_connection_scope()
            with (nullcontext() if scoped_write else self._connection(read_only=True, blocking=blocking)) as ro_conn:
                if ro_conn is not None:
                    try:
                        schema_ver = ro_conn.execute("PRAGMA schema_version").fetchone()[0]
                        if _projection_ddl_current(self._ddl_cache_key(), schema_ver):
                            generation = int(self._meta(ro_conn, "generation", "0"))
                            existing = ro_conn.execute(
                                "SELECT sort_at,filter_key,stamp,generation FROM entries WHERE path=?",
                                (relative,),
                            ).fetchone()
                            fast_skip = self._fast_publish_matches(
                                existing,
                                pre_exists=pre_exists,
                                pre_sort_at=pre_sort_at,
                                pre_filter_key=pre_filter_key,
                                pre_stamp=pre_stamp,
                                pre_error=pre_error,
                                generation=generation,
                            )
                    except sqlite3.DatabaseError as exc:
                        if not _is_readonly_fallback_sqlite_error(exc):
                            raise
            if fast_skip:
                return
            with self._publish_connection(lock_held=lock_held, blocking=blocking) as conn:
                generation = int(self._meta(conn, "generation", "0"))
                if not pre_exists:
                    existing = conn.execute("SELECT 1 FROM entries WHERE path=?", (relative,)).fetchone()
                    if existing is None:
                        return
                    if not conn.in_transaction:
                        conn.execute("BEGIN IMMEDIATE")
                    if _source_exists(path):
                        self._record(conn, path, generation)
                        self._put_meta(conn, "revision", int(self._meta(conn, "revision", "0")) + 1)
                        return
                    deleted = conn.execute("DELETE FROM entries WHERE path=?", (relative,)).rowcount
                    if deleted:
                        self._put_meta(conn, "revision", int(self._meta(conn, "revision", "0")) + 1)
                    return
                existing = conn.execute(
                    "SELECT sort_at,filter_key,stamp,generation FROM entries WHERE path=?",
                    (relative,),
                ).fetchone()
                if self._fast_publish_matches(
                    existing,
                    pre_exists=True,
                    pre_sort_at=pre_sort_at,
                    pre_filter_key=pre_filter_key,
                    pre_stamp=pre_stamp,
                    pre_error=pre_error,
                    generation=generation,
                ):
                    return
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                generation = int(self._meta(conn, "generation", "0"))
                # 进入写事务后复核文件 stamp；未再变化则复用已算好的索引列，否则重读规范文件。
                current_stamp = _stamp(path) if _source_exists(path) else "missing"
                if current_stamp != pre_stamp:
                    self._record(conn, path, generation)
                    self._put_meta(conn, "revision", int(self._meta(conn, "revision", "0")) + 1)
                    return
                existing = conn.execute(
                    "SELECT sort_at,filter_key,stamp,generation FROM entries WHERE path=?",
                    (relative,),
                ).fetchone()
                if self._fast_publish_matches(
                    existing,
                    pre_exists=True,
                    pre_sort_at=pre_sort_at,
                    pre_filter_key=pre_filter_key,
                    pre_stamp=pre_stamp,
                    pre_error=pre_error,
                    generation=generation,
                ):
                    if conn.in_transaction:
                        conn.rollback()
                    return
                if (
                    pre_error is None
                    and existing is not None
                    and (existing[0], existing[1]) == (pre_sort_at, pre_filter_key)
                ):
                    conn.execute(
                        "UPDATE entries SET stamp=?, generation=? WHERE path=?",
                        (pre_stamp, generation, relative),
                    )
                    return
                conn.execute(
                    "INSERT INTO entries VALUES (?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET "
                    "sort_at=excluded.sort_at,filter_key=excluded.filter_key,stamp=excluded.stamp,"
                    "generation=excluded.generation",
                    (relative, pre_sort_at, pre_filter_key, pre_stamp, generation),
                )
                self._put_meta(conn, "revision", int(self._meta(conn, "revision", "0")) + 1)
            return

        with self._publish_connection(lock_held=lock_held, blocking=blocking) as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            generation = int(self._meta(conn, "generation", "0"))
            known = self._tracks_task_changes and conn.execute(
                "SELECT 1 FROM entries WHERE path=?", (path.name,)
            ).fetchone() is not None
            self._record(conn, path, generation)
            self._put_meta(conn, "revision", int(self._meta(conn, "revision", "0")) + 1)
            if not self._tracks_task_changes:
                return
            source = _stamp(self.root)
            self._task_publication(conn, path.name, deleted=not _source_exists(path), already_indexed=known)
            if source_before is not None:
                if self._meta(conn, "task_change_source") == source_before:
                    self._put_meta(conn, "task_change_source", source)
                # 单条原文不完整时不能把发布证明升级成已覆盖，需要原后台重建补齐。
                healthy = conn.execute(
                    "SELECT 1 FROM artifact_errors WHERE task_path=?", (path.name,)
                ).fetchone() is None
                if healthy and self._meta(conn, "directory") == source_before:
                    self._put_meta(conn, "directory", source)
                    if self._meta(conn, "sent_active_directory") == source_before:
                        self._put_meta(conn, "sent_active_directory", source)

    @contextmanager
    def _task_page_snapshot(self, *, blocking=True):
        """维护轮询的冷 WAL 只读快路；旧模式、旧表及代次变化仍交给原路径。"""
        from contextlib import ExitStack

        from ..io.readonly_sqlite import ProjectionReadUnavailableError

        with ExitStack() as stack:
            conn = None
            try:
                if self.path.is_file():
                    db = stack.enter_context(readonly_sqlite_connection(
                        self.path, blocking=blocking, stable_wal_snapshot=True, require_private_directory=False,
                    ))
                    db.row_factory = sqlite3.Row
                    if getattr(db, "_verified_cold_wal", False) or db.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
                        db.execute("BEGIN")
                        conn = db
            except ProjectionReadUnavailableError as exc:
                if exc.reason not in {"projection_file_missing", "recovery_pending", "sqlite_hot_journal"}:
                    raise
                stack.close()
            except sqlite3.DatabaseError as exc:
                if not _is_readonly_fallback_sqlite_error(exc):
                    raise
                stack.close()
            yield conn

    def task_change_page(self, epoch, after, *, limit):
        """Return an indexed change page at a canonical directory boundary.

        A projection created, rebuilt or separated from the source by an
        unaccounted write starts a new epoch. Readers then need a canonical walk.
        """
        if self._rt_active():
            t = self._rt_info
            assert t is not None
            with kept_files._borrow_read_connection(t.owner_root, "user") as ro_conn, one_read_snapshot(ro_conn):
                source = self._rt_kept_dir_stamp(ro_conn)
                current = self._rt_meta(ro_conn, "task_change_epoch")
                task_source = self._rt_meta(ro_conn, "task_change_source")
                if current and task_source == source:
                    head = int(self._rt_meta(ro_conn, "task_change_position", "0"))
                    if epoch != current or after > head:
                        return current, head, []
                    rows = ro_conn.execute(
                        "SELECT position, path FROM sessiontasklist_changes "
                        "WHERE conv_scope=? AND position>? AND position<=? ORDER BY position LIMIT ?",
                        (t.conv_scope, after, head, limit),
                    ).fetchall()
                    return current, head, [(int(row[0]), str(row[1])) for row in rows]
            if not kept_files.is_writable_process():
                return uuid.uuid4().hex, 0, []
            with kept_files.transaction(t.owner_root, scope="user", durable=False) as conn:
                source = self._rt_kept_dir_stamp(conn)
                current = self._rt_meta(conn, "task_change_epoch")
                head = int(self._rt_meta(conn, "task_change_position", "0"))
                if not current or self._rt_meta(conn, "task_change_source") != source:
                    current = uuid.uuid4().hex
                    self._rt_put_meta(conn, "task_change_epoch", current)
                    self._rt_put_meta(conn, "task_change_source", source)
                if epoch != current or after > head:
                    return current, head, []
                rows = conn.execute(
                    "SELECT position, path FROM sessiontasklist_changes "
                    "WHERE conv_scope=? AND position>? AND position<=? ORDER BY position LIMIT ?",
                    (t.conv_scope, after, head, limit),
                ).fetchall()
                return current, head, [(int(row[0]), str(row[1])) for row in rows]

        source = _stamp(self.root)
        with self._task_page_snapshot() as conn:
            if conn is not None:
                try:
                    current = self._meta(conn, "task_change_epoch")
                    task_source = self._meta(conn, "task_change_source")
                    if current and task_source == source:
                        head = int(self._meta(conn, "task_change_position", "0"))
                        if epoch != current or after > head:
                            return current, head, []
                        rows = conn.execute(
                            "SELECT position,path FROM task_changes WHERE position>? AND position<=? ORDER BY position LIMIT ?",
                            (after, head, limit),
                        )
                        return current, head, [(row["position"], row["path"]) for row in rows]
                except sqlite3.DatabaseError as exc:
                    if not _is_readonly_fallback_sqlite_error(exc):
                        raise

        with self._connection() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            source = _stamp(self.root)
            current = self._meta(conn, "task_change_epoch")
            head = int(self._meta(conn, "task_change_position", "0"))
            if not current or self._meta(conn, "task_change_source") != source:
                current = uuid.uuid4().hex
                self._put_meta(conn, "task_change_epoch", current)
                self._put_meta(conn, "task_change_source", source)
            if epoch != current or after > head:
                return current, head, []
            rows = conn.execute(
                "SELECT position,path FROM task_changes WHERE position>? AND position<=? ORDER BY position LIMIT ?",
                (after, head, limit),
            )
            return current, head, [(row["position"], row["path"]) for row in rows]

    def _filter_field(self):
        return {"session": "user_id", "session_task": "target_thread_id", "thread": "owner_id"}[self.kind]

    # LLM: 仅在未覆写 _record 的基类/同类子类重建批内复用未变 stamp（session_task 存在 artifact_errors 行时仍走 _record 重读）；覆写 _record 的子类须维护自有引用表。
    # 函数用途: 有界重建期间按文件身份决定仅推进代次还是全量重读。
    def _refresh_entry(self, conn, path: Path, generation: int) -> None:
        if type(self)._record is SessionListIndex._record:
            relative = str(path.relative_to(self.root))
            if not _source_exists(path):
                conn.execute("DELETE FROM entries WHERE path=?", (relative,))
                return
            version = _stamp(path)
            known = conn.execute("SELECT stamp FROM entries WHERE path=?", (relative,)).fetchone()
            retry_source = False
            if self.kind == "session_task":
                retry_source = conn.execute(
                    "SELECT 1 FROM artifact_errors WHERE task_path=?", (relative,)
                ).fetchone() is not None
            if self._tracks_task_changes and known is not None and known[0] == version and not retry_source:
                retry_source = conn.execute(
                    "SELECT 1 FROM sent_task_sources WHERE path=? AND stamp=?", (relative, version),
                ).fetchone() is None
            if known is not None and known[0] == version and not retry_source:
                conn.execute("UPDATE entries SET generation=? WHERE path=?", (generation, relative))
                return
        self._record(conn, path, generation)

    @staticmethod
    def _can_refresh_one(budget, ensure_progress):
        # 显式维护已用非阻塞方式进入 SQLite。若准备耗尽墙钟，只保留一个尚未花费的条目，
        # 仍遵守条目和字节限额，不延长时钟，也不再进入第二个条目。
        return (ensure_progress and budget.entries == 0 and budget.size == 0
                and budget.max_entries > 0 and budget.max_bytes > 0)

    # 写者只发布单条记录、不推进目录戳的种类（线程）置真：一轮在途时目录变化不从头重扫，
    # 本轮记脏照常走完，走完后清理并从头再开一轮补漏；只有干净的一轮才算 complete。
    _continues_pass = False

    def _start_pass(self, conn, directory):
        _clear_probe_after(self.path)
        _clear_probe_repair_hints(self.path)
        self._put_meta(conn, "directory", directory)
        self._put_meta(conn, "directory_cursor", "{}")
        self._put_meta(conn, "offset", 0)
        self._put_meta(conn, "complete", 0)
        self._put_meta(conn, "generation", int(self._meta(conn, "generation", "0")) + 1)
        self._put_meta(conn, "revision", int(self._meta(conn, "revision", "0")) + 1)
        self._put_meta(conn, "pass_dirty_stamp", self._dirty_stamp())
        if self._continues_pass:
            self._put_meta(conn, "pass_dirty", 0)

    # LLM: 重建和游标版本在同一连接事务提交；每批成员变化都废弃前一批的游标。
    # 函数用途: 有界补齐定位记录，防止后续批次插入到已越过的排序区间。
    def _refresh(self, conn, *, budget=None, ensure_progress=False) -> bool:
        current = _stamp(self.root)
        if (self._tracks_task_changes and self._meta(conn, "directory") == current
                and self._meta(conn, "complete") == "1"
                and self._meta(conn, "sent_active_directory") != current):
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            # 老投影只证明接收线程，须经原有界目录页补齐来源线程定位。
            self._start_pass(conn, current)
        if (self._meta(conn, "directory") == current
                and self._meta(conn, "complete", "0") == "1"
                and not self._has_unacked_publish_dirty(conn)):
            if ensure_progress:
                return not self._probe_file_identities(conn, budget=budget, ensure_progress=True)
            return not (self._probe_file_identities(conn) if budget is None
                        else self._probe_file_identities(conn, budget=budget))
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
            current = _stamp(self.root)
            if (self._meta(conn, "directory") == current
                    and self._meta(conn, "complete", "0") == "1"
                    and not self._has_unacked_publish_dirty(conn)):
                conn.rollback()
                if ensure_progress:
                    return not self._probe_file_identities(conn, budget=budget, ensure_progress=True)
                return not (self._probe_file_identities(conn) if budget is None
                            else self._probe_file_identities(conn, budget=budget))
        dirty_now = self._dirty_stamp()
        prev_dir = self._meta(conn, "directory")
        same_dir_identity = prev_dir.split(":")[:2] == current.split(":")[:2]
        if (prev_dir != current
                or self._meta(conn, "complete", "0") == "1"
                or (self._meta(conn, "pass_dirty_stamp", "missing") != dirty_now
                    and (not self._continues_pass or self._meta(conn, "directory_cursor") in ("", "{}")))):
            if (self._continues_pass and same_dir_identity and self._meta(conn, "complete", "0") != "1"
                    and self._meta(conn, "directory_cursor") not in ("", "{}")):
                self._put_meta(conn, "pass_dirty", 1)
            else:
                self._start_pass(conn, current)
        if self._meta(conn, "complete", "0") == "1":
            if ensure_progress:
                return not self._probe_file_identities(conn, budget=budget, ensure_progress=True)
            return not (self._probe_file_identities(conn) if budget is None
                        else self._probe_file_identities(conn, budget=budget))
        cursor_raw = self._meta(conn, "directory_cursor")
        cursor: dict = {}
        valid_cursor = False
        if cursor_raw:
            try:
                parsed = json.loads(cursor_raw)
                if isinstance(parsed, dict):
                    cursor = parsed
                    valid_cursor = True
            except (ValueError, TypeError):
                cursor = {}
        # 仅维护兼容进度计数；严禁把历史数字 offset 当作目录 cookie 重放。
        enumerated = int(self._meta(conn, "offset", "0") or 0) if valid_cursor else 0
        generation = int(self._meta(conn, "generation", "0"))
        before = conn.total_changes
        pending = cursor.pop("list_pending", [])
        if pending:
            names, exhausted = pending, bool(cursor.pop("list_exhausted", False))
        else:
            count = min(_REBUILD_BATCH, max(0, budget.max_entries - budget.entries)) if budget is not None else _REBUILD_BATCH
            if ensure_progress and budget.exhausted():
                count = min(count, 1) if self._can_refresh_one(budget, ensure_progress) else 0
            if kept_files.active_dir(self.root) is not None:
                pattern = "*.json" if self.kind != "session" else "*"
                names, cursor, exhausted = _kept_source_page(self.root, pattern, cursor, count)
            else:
                names, cursor, exhausted = directory_page(
                    self.root, (), cursor, count, require_dir_fd=False,
                )
        consumed = 0
        for position, name in enumerate(names):
            if budget is not None and budget.exhausted() and not self._can_refresh_one(budget, ensure_progress):
                cursor["list_pending"] = names[position:]
                cursor["list_exhausted"] = exhausted
                exhausted = False
                break
            path, record_bytes = self._refresh_candidate(name)
            if ensure_progress and record_bytes > budget.max_bytes - budget.size:
                cursor["list_pending"] = names[position:]
                cursor["list_exhausted"] = exhausted
                exhausted = False
                break
            if budget is not None:
                budget.charge(entries=1, size=record_bytes)
            consumed += 1
            if path is not None:
                self._refresh_entry(conn, path, generation)
        changed = conn.total_changes > before
        pass_dirty_stamp = self._meta(conn, "pass_dirty_stamp", "missing")
        dirty_unchanged = self._dirty_stamp() == pass_dirty_stamp
        complete = exhausted and current == _stamp(self.root) and dirty_unchanged
        ended = complete
        if self._continues_pass:
            ended = exhausted
            complete = complete and self._meta(conn, "pass_dirty", "0") != "1"
        self._put_meta(conn, "directory_cursor", json.dumps(cursor))
        self._put_meta(conn, "offset", enumerated + consumed)
        self._put_meta(conn, "complete", int(complete))
        if ended:
            stale = conn.execute("SELECT path FROM entries WHERE generation<? ORDER BY generation,path LIMIT ?",
                                 (generation, _REBUILD_BATCH)).fetchall()
            removed = 0
            settled = True
            for row in stale:
                path = self.root / row[0]
                if budget is not None and budget.exhausted() and not self._can_refresh_one(budget, ensure_progress):
                    complete = settled = False
                    self._put_meta(conn, "complete", 0)
                    break
                if self._continues_pass:
                    # 记脏的一轮可能漏掉被换到游标之后的同名文件；仍是常规文件的就重记，不当作已删除。
                    found, record_bytes = self._refresh_candidate(row[0])
                    exists = found is not None
                else:
                    exists = self._tracks_task_changes and _stamp(path) != "missing"
                    record_bytes = _source_size(path) if exists else 0
                if ensure_progress and record_bytes > budget.max_bytes - budget.size:
                    complete = settled = False
                    self._put_meta(conn, "complete", 0)
                    break
                if budget is not None:
                    budget.charge(entries=1, size=record_bytes)
                if exists:
                    self._refresh_entry(conn, path, generation)
                    continue
                if self._tracks_task_changes:
                    self._task_publication(conn, row[0], deleted=True)
                removed += conn.execute("DELETE FROM entries WHERE path=?", (row[0],)).rowcount
            if len(stale) == _REBUILD_BATCH:
                complete = settled = False
                self._put_meta(conn, "complete", 0)
            changed = changed or removed > 0
            if self._continues_pass and settled and not complete:
                self._put_meta(conn, "passes_completed", int(self._meta(conn, "passes_completed", "0")) + 1)
                self._start_pass(conn, _stamp(self.root))
        if complete:
            self._put_meta(conn, "publish_dirty_ack", pass_dirty_stamp)
            if self._tracks_task_changes:
                self._put_meta(conn, "sent_active_directory", current)
        # entries 的写入或最终清理与版本一起提交，不能签发跨批仍有效的旧游标。
        if changed:
            self._put_meta(conn, "revision", int(self._meta(conn, "revision", "0")) + 1)
        return complete

    def _refresh_candidate(self, name):
        if self.kind != "session" and not name.endswith(".json"):
            return None, 0
        path = self.root / name
        if self.kind != "session" and kept_files.active_ref(path) is not None:
            try:
                return path, kept_files.stat(path).st_size
            except FileNotFoundError:  # absent: 列举期间并发移除的 kept 记录跳过回填
                return None, 0
        try:
            info = path.lstat()
            if self.kind == "session":
                if not stat.S_ISDIR(info.st_mode):
                    return None, 0
                path /= "session.json"
                info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                return path, info.st_size
        except FileNotFoundError:
            pass
        return None, 0

    def _probe_identities_readonly(self, conn) -> list[str]:
        """只读快路探测 2 条文件身份；用进程内游标推进，未发现变化时零写入，发现变化则保留游标供写路径修复。"""
        use_refs = type(self)._probe_file_identities is not SessionListIndex._probe_file_identities
        table = "task_references" if use_refs else "entries"
        meta_key = "reference_probe_after" if use_refs else "probe_after"
        cols = "path,stamp" if use_refs else "path,stamp,sort_at,filter_key"
        after = _get_probe_after(self.path, lambda: self._meta(conn, meta_key))
        rows = conn.execute(f"SELECT {cols} FROM {table} WHERE path>? ORDER BY path LIMIT 2", (after,)).fetchall()
        if not rows:
            rows = conn.execute(f"SELECT {cols} FROM {table} ORDER BY path LIMIT 2").fetchall()
        allow_display_skip = (
            not use_refs
            and not self._tracks_task_changes
            and type(self)._record is SessionListIndex._record
        )
        changed: list[str] = []
        for row in rows:
            candidate = self.root / row["path"]
            current_stamp = _stamp(candidate)
            if current_stamp == row["stamp"]:
                continue
            if (
                allow_display_skip
                and current_stamp != "missing"
                and (row["sort_at"] != 0.0 or row["filter_key"] != "")
            ):
                payload, error = self.reader(candidate)
                if error is None:
                    sort_at = float(payload.get("created_at" if self.kind == "session_task" else "updated_at") or 0)
                    filter_key = str(payload.get(self._filter_field()) or "")
                    if (sort_at, filter_key) == (row["sort_at"], row["filter_key"]):
                        continue
            changed.append(row["path"])
        if not changed:
            _set_probe_after(self.path, rows[-1]["path"] if rows else "")
        return changed

    def _sync_probed_changes(self, conn, changed_paths: list[str]) -> bool:
        if not changed_paths:
            return False
        use_refs = type(self)._probe_file_identities is not SessionListIndex._probe_file_identities
        table = "task_references" if use_refs else "entries"
        synced = False
        for rel in changed_paths:
            path = self.root / rel
            row = conn.execute(f"SELECT stamp FROM {table} WHERE path=?", (rel,)).fetchone()
            current_stamp = _stamp(path)
            if row is None or row[0] != current_stamp:
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                if self._tracks_task_changes and current_stamp == "missing":
                    self._task_publication(conn, rel, deleted=True)
                self._record(conn, path, int(self._meta(conn, "generation", "0")))
                synced = True
        if synced:
            self._put_meta(conn, "revision", int(self._meta(conn, "revision", "0")) + 1)
        return synced

    def _probe_file_identities(self, conn, *, budget=None, ensure_progress=False):
        # 老写者可原位改正文而不改变目录mtime。每页只stat两个引用，循环游标落进程内/原投影；
        # 仅发现变化时写入 SQLite，避免稳态读触发写事务。
        changed = False
        hints = _pop_probe_repair_hints(self.path)
        if hints:
            try:
                for pos, rel in enumerate(hints):
                    if budget is not None and budget.exhausted() and not self._can_refresh_one(budget, ensure_progress):
                        _record_probe_repair_hints(self.path, hints[pos:])
                        break
                    path = self.root / rel
                    known = conn.execute("SELECT stamp FROM entries WHERE path=?", (rel,)).fetchone()
                    version = _stamp(path)
                    mismatched = known is None or version != known[0]
                    record_bytes = _source_size(path) if version != "missing" and mismatched else 0
                    if ensure_progress and record_bytes > budget.max_bytes - budget.size:
                        _record_probe_repair_hints(self.path, hints[pos:])
                        break
                    if budget is not None:
                        budget.charge(entries=1, size=record_bytes)
                    if mismatched:
                        if not conn.in_transaction:
                            conn.execute("BEGIN IMMEDIATE")
                        if self._tracks_task_changes and _stamp(path) == "missing":
                            self._task_publication(conn, rel, deleted=True)
                        self._record(conn, path, int(self._meta(conn, "generation", "0")))
                        changed = True
            except BaseException:
                _record_probe_repair_hints(self.path, hints)
                raise

        after = _get_probe_after(self.path, lambda: self._meta(conn, "probe_after"))
        rows = conn.execute("SELECT path,stamp FROM entries WHERE path>? ORDER BY path LIMIT 2", (after,)).fetchall()
        if not rows:
            rows = conn.execute("SELECT path,stamp FROM entries ORDER BY path LIMIT 2").fetchall()
        checked = []
        row_changed = False
        for row in rows:
            if budget is not None and budget.exhausted() and not self._can_refresh_one(budget, ensure_progress):
                break
            path = self.root / row["path"]
            version = _stamp(path)
            record_bytes = _source_size(path) if version not in ("missing", row["stamp"]) else 0
            if ensure_progress and record_bytes > budget.max_bytes - budget.size:
                break
            checked.append(row)
            if budget is not None:
                budget.charge(entries=1, size=record_bytes)
            if version != row["stamp"]:
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                if self._tracks_task_changes and _stamp(path) == "missing":
                    self._task_publication(conn, row["path"], deleted=True)
                self._record(conn, path, int(self._meta(conn, "generation", "0")))
                changed = True
                row_changed = True
        next_after = checked[-1]["path"] if checked else ""
        if checked or not rows:
            _set_probe_after(self.path, next_after)
        if row_changed:
            self._put_meta(conn, "probe_after", next_after)
        if changed:
            self._put_meta(conn, "revision", int(self._meta(conn, "revision", "0")) + 1)
        return changed

    def _fast_row_still_matches_source(self, row, path: Path) -> bool:
        if _stamp(path) == row["stamp"]:
            return True
        if self._tracks_task_changes or type(self)._record is not SessionListIndex._record:
            return False
        if row["sort_at"] == 0.0 and row["filter_key"] == "":
            return False
        if not _source_exists(path):
            return False
        payload, error = self.reader(path)
        if error is not None:
            return False
        sort_at = float(payload.get("created_at" if self.kind == "session_task" else "updated_at") or 0)
        filter_key = str(payload.get(self._filter_field()) or "")
        return (sort_at, filter_key) == (row["sort_at"], row["filter_key"])

    def _readonly_index_ready(self, conn) -> tuple[bool, list[str]]:
        if "_refresh" in self.__dict__ or "_probe_file_identities" in self.__dict__:
            return False, []
        if self._has_unacked_publish_dirty(conn):
            return False, []
        meta_dir = self._meta(conn, "directory")
        current_dir = _stamp(self.root)
        if meta_dir != current_dir:
            if (
                self._tracks_task_changes
                or type(self)._record is not SessionListIndex._record
                or not _is_verified_display_dir_transition(str(self._resolved_root), meta_dir, current_dir)
            ):
                return False, []
        if self._meta(conn, "complete", "0") != "1":
            return False, []
        if not self._readonly_subclass_ready(conn):
            return False, []
        changed = self._probe_identities_readonly(conn)
        return not changed, changed

    @staticmethod
    def _expired_legacy_page() -> dict:
        return {"items": [], "next_cursor": None, "coverage": "expired", "load_errors": []}

    def _legacy_page_rows(self, conn, revision, filter_key, cursor, limit):
        where, args = [], []
        if filter_key is not None:
            where.append("(filter_key=? OR filter_key='')")
            args.append(filter_key)
        if cursor:
            try:
                value = json.loads(base64.urlsafe_b64decode(cursor.encode()))
                if value[:3] != [self.scope, revision, filter_key]:
                    return None
                after = (float(value[3]), str(value[4]))
            except (ValueError, TypeError, IndexError):
                raise ValueError("invalid list cursor") from None
            where.append("(sort_at,path)<(?,?)")
            args.extend(after)
        sql = "SELECT * FROM entries" + (" WHERE " + " AND ".join(where) if where else "")
        return conn.execute(
            sql + " ORDER BY sort_at DESC,path DESC LIMIT ?", (*args, limit + 1)
        ).fetchall()

    def _legacy_page_report(self, rows, limit, revision, filter_key, items, errors, *, complete=True, changed=False):
        next_cursor = None
        if len(rows) > limit and not changed:
            last = rows[limit - 1]
            position = [self.scope, revision, filter_key, last["sort_at"], last["path"]]
            next_cursor = base64.urlsafe_b64encode(json.dumps(position, separators=(",", ":")).encode()).decode()
        return {
            "items": items,
            "next_cursor": next_cursor,
            "coverage": "complete" if complete and not changed else "partial",
            "load_errors": errors,
        }

    # 函数用途: 读出一行对应的会话放进这一页；返回假说明它在取名单之后被删掉或挪去了别的组，这一页要重取。
    def _append_legacy_page_item(self, relative, path, filter_key, items, errors, *, payloads=None) -> bool:
        if not _source_exists(path):
            return False
        if payloads is None:
            payload, error = self.reader(path)
        else:
            if relative not in payloads:
                payloads[relative] = self.reader(path)
            payload, error = payloads[relative]
        if error:
            errors.append(error)
        elif filter_key is None or str(payload.get(self._filter_field()) or "") == filter_key:
            items.append(payload)
        else:
            return False
        return True

    def page(self, *, limit: int = 50, cursor: str | None = None, filter_key: str | None = None,
             projection_only: bool = False, deadline: float | None = None) -> dict:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("list limit must be 1..100")
        if projection_only:
            options = {} if deadline is None else {"deadline": deadline}
            return self._published_pages([filter_key], limit=limit, cursor=cursor, **options)[filter_key]

        if self._rt_active():
            t = self._rt_info
            assert t is not None
            fast_rows = None
            fast_revision = "0"
            with kept_files._borrow_read_connection(t.owner_root, "user") as ro_conn, one_read_snapshot(ro_conn):
                if (
                    "_refresh" not in self.__dict__
                    and self._rt_meta(ro_conn, "complete") == "1"
                    and self._rt_meta(ro_conn, "directory") == self._rt_kept_dir_stamp(ro_conn)
                ):
                    fast_revision = self._rt_meta(ro_conn, "revision", "0")
                    fast_rows = self._rt_legacy_page_rows(ro_conn, fast_revision, filter_key, cursor, limit)
                    if fast_rows is None:
                        return self._expired_legacy_page()
            if fast_rows is not None and (t.rows_follow_changes or all(
                self._fast_row_still_matches_source(row, self.root / row["path"]) for row in fast_rows[:limit]
            )):
                result, errors = [], []
                there = [self._append_legacy_page_item(row["path"], self.root / row["path"], filter_key, result, errors)
                         for row in fast_rows[:limit]]
                if all(there):
                    return self._legacy_page_report(fast_rows, limit, fast_revision, filter_key, result, errors)
            with kept_files.transaction(t.owner_root, scope="user", durable=False) as conn:
                complete = self._rt_refresh(conn)
                revision = self._rt_meta(conn, "revision", "0")
                rows = self._rt_legacy_page_rows(conn, revision, filter_key, cursor, limit)
                if rows is None:
                    return self._expired_legacy_page()
                result, errors = [], []
                changed = False
                for row in rows[:limit]:
                    path = self.root / row["path"]
                    if _stamp(path) != row["stamp"]:
                        self._rt_record(conn, path, int(self._rt_meta(conn, "generation", "1")))
                        changed = True
                    self._append_legacy_page_item(row["path"], path, filter_key, result, errors)
                if changed:
                    self._rt_put_meta(conn, "revision", int(revision) + 1)
                return self._legacy_page_report(
                    rows, limit, revision, filter_key, result, errors, complete=complete, changed=changed
                )

        fast_rows = None
        fast_revision = "0"
        probed_changes: list[str] = []
        with self._connection(read_only=True) as conn:
            if conn is not None:
                try:
                    ready, probed_changes = self._readonly_index_ready(conn)
                    if ready:
                        fast_revision = self._meta(conn, "revision", "0")
                        fast_rows = self._legacy_page_rows(conn, fast_revision, filter_key, cursor, limit)
                        if fast_rows is None:
                            return self._expired_legacy_page()
                except sqlite3.DatabaseError as exc:
                    if not _is_readonly_fallback_sqlite_error(exc):
                        raise
                    fast_rows = None

        if fast_rows is not None:
            if all(self._fast_row_still_matches_source(row, self.root / row["path"]) for row in fast_rows[:limit]):
                result, errors = [], []
                for row in fast_rows[:limit]:
                    relative = row["path"]
                    self._append_legacy_page_item(relative, self.root / relative, filter_key, result, errors)
                return self._legacy_page_report(fast_rows, limit, fast_revision, filter_key, result, errors)

        with self._connection() as conn:
            complete = self._refresh(conn)
            if self._sync_probed_changes(conn, probed_changes):
                complete = False
            revision = self._meta(conn, "revision", "0")
            rows = self._legacy_page_rows(conn, revision, filter_key, cursor, limit)
            if rows is None:
                return self._expired_legacy_page()
            result, errors = [], []
            changed = False
            for row in rows[:limit]:
                path = self.root / row["path"]
                if _stamp(path) != row["stamp"]:
                    if not conn.in_transaction:
                        conn.execute("BEGIN IMMEDIATE")
                    self._record(conn, path, int(self._meta(conn, "generation", "0")))
                    changed = True
                self._append_legacy_page_item(row["path"], path, filter_key, result, errors)
            if changed:
                self._put_meta(conn, "revision", int(revision) + 1)
            return self._legacy_page_report(
                rows, limit, revision, filter_key, result, errors, complete=complete, changed=changed
            )


    # LLM: 等价于对每个 key 各调一次 page(limit=limit, filter_key=key)（无游标）：同一连接只 _refresh 一次，
    #   每个键直接从 list_order 取前 limit+1，在同一 SQL 快照内合并；空键行另取一次，按原排序合并。
    #   60-TUI 实测名册 N+1：每个助手一次独占锁+刷新，121/128 个 HTTP 工人卡在这里。
    # 函数用途: 一次取多个过滤键的首页，返回 {key: 与 page() 同形的页}。
    def first_pages(self, filter_keys, *, limit: int = 50, projection_only: bool = False) -> dict:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("list limit must be 1..100")
        keys = list(dict.fromkeys(str(key) for key in filter_keys))
        if not keys:
            return {}
        if projection_only:
            if len(keys) > _LIST_PAGE_MAX_KEYS:
                raise ValueError("list page accepts at most 100 filter keys")
            return self._published_pages(keys, limit=limit)

        if self._rt_active():
            t = self._rt_info
            assert t is not None
            fast_keyed = None
            fast_shared: list = []
            fast_revision = "0"
            with kept_files._borrow_read_connection(t.owner_root, "user") as ro_conn, one_read_snapshot(ro_conn):
                if (
                    "_refresh" not in self.__dict__
                    and self._rt_meta(ro_conn, "complete") == "1"
                    and self._rt_meta(ro_conn, "directory") == self._rt_kept_dir_stamp(ro_conn)
                ):
                    fast_revision = self._rt_meta(ro_conn, "revision", "0")
                    fast_keyed, fast_shared = self._rt_keyed_first_page_sources(ro_conn, keys, limit + 1)
            if fast_keyed is not None:
                merged_by_key = {
                    key: self._merge_first_page_rows(fast_keyed[key], fast_shared, limit + 1)
                    for key in keys
                }
                shown = {} if t.rows_follow_changes else {row["path"]: row for rows in merged_by_key.values() for row in rows[:limit]}
                if all(self._fast_row_still_matches_source(row, self.root / rel) for rel, row in shown.items()):
                    payloads, pages, there = {}, {}, True
                    for key in keys:
                        rows = merged_by_key[key]
                        result, errors = [], []
                        for row in rows[:limit]:
                            relative = row["path"]
                            there &= self._append_legacy_page_item(relative, self.root / relative, key, result, errors, payloads=payloads)
                        pages[key] = self._legacy_page_report(rows, limit, fast_revision, key, result, errors)
                    if there:
                        return pages
            with kept_files.transaction(t.owner_root, scope="user", durable=False) as conn:
                complete = self._rt_refresh(conn)
                revision = self._rt_meta(conn, "revision", "0")
                keyed, shared = self._rt_keyed_first_page_sources(conn, keys, limit + 1)
                generation = int(self._rt_meta(conn, "generation", "1"))
                restamped, payloads, pages, any_changed = set(), {}, {}, False
                for key in keys:
                    rows = self._merge_first_page_rows(keyed[key], shared, limit + 1)
                    result, errors, changed = [], [], False
                    for row in rows[:limit]:
                        path = self.root / row["path"]
                        if row["path"] not in restamped and _stamp(path) != row["stamp"]:
                            self._rt_record(conn, path, generation)
                            restamped.add(row["path"])
                        changed = changed or row["path"] in restamped
                        self._append_legacy_page_item(row["path"], path, key, result, errors, payloads=payloads)
                    any_changed = any_changed or changed
                    pages[key] = self._legacy_page_report(
                        rows, limit, revision, key, result, errors, complete=complete, changed=changed
                    )
                if any_changed:
                    self._rt_put_meta(conn, "revision", int(revision) + 1)
                return pages

        fast_keyed: dict[str, list] | None = None
        fast_shared: list = []
        fast_revision = "0"
        probed_changes: list[str] = []
        with self._connection(read_only=True) as conn:
            if conn is not None:
                try:
                    ready, probed_changes = self._readonly_index_ready(conn)
                    if ready:
                        fast_revision = self._meta(conn, "revision", "0")
                        fast_keyed, fast_shared = self._keyed_first_page_sources(conn, keys, limit + 1)
                except sqlite3.DatabaseError as exc:
                    if not _is_readonly_fallback_sqlite_error(exc):
                        raise
                    fast_keyed = None

        if fast_keyed is not None:
            merged_by_key = {
                key: self._merge_first_page_rows(fast_keyed[key], fast_shared, limit + 1)
                for key in keys
            }
            checked_stamps: set[str] = set()
            stale = False
            for rows in merged_by_key.values():
                for row in rows[:limit]:
                    rel = row["path"]
                    if rel not in checked_stamps:
                        checked_stamps.add(rel)
                        if not self._fast_row_still_matches_source(row, self.root / rel):
                            stale = True
                            break
                if stale:
                    break
            if not stale:
                payloads, pages = {}, {}
                for key in keys:
                    rows = merged_by_key[key]
                    result, errors = [], []
                    for row in rows[:limit]:
                        relative = row["path"]
                        self._append_legacy_page_item(relative, self.root / relative, key, result, errors, payloads=payloads)
                    pages[key] = self._legacy_page_report(rows, limit, fast_revision, key, result, errors)
                return pages

        with self._connection() as conn:
            complete = self._refresh(conn)
            if self._sync_probed_changes(conn, probed_changes):
                complete = False
            revision = self._meta(conn, "revision", "0")
            keyed, shared = self._keyed_first_page_sources(conn, keys, limit + 1)
            generation = int(self._meta(conn, "generation", "0"))
            restamped, payloads, pages, any_changed = set(), {}, {}, False
            for key in keys:
                rows = self._merge_first_page_rows(keyed[key], shared, limit + 1)
                result, errors, changed = [], [], False
                for row in rows[:limit]:
                    path = self.root / row["path"]
                    if row["path"] not in restamped and _stamp(path) != row["stamp"]:
                        if not conn.in_transaction:
                            conn.execute("BEGIN IMMEDIATE")
                        self._record(conn, path, generation)
                        restamped.add(row["path"])
                    changed = changed or row["path"] in restamped
                    self._append_legacy_page_item(row["path"], path, key, result, errors, payloads=payloads)
                any_changed = any_changed or changed
                pages[key] = self._legacy_page_report(
                    rows, limit, revision, key, result, errors, complete=complete, changed=changed
                )
            if any_changed:
                self._put_meta(conn, "revision", int(revision) + 1)
            return pages

    def _keyed_first_page_sources(self, conn, keys, count):
        keyed = self._keyed_first_page_rows(conn, keys, count)
        shared = conn.execute(
            "SELECT * FROM entries WHERE filter_key='' ORDER BY sort_at DESC,path DESC LIMIT ?",
            (count,),
        ).fetchall()
        return keyed, shared

    @staticmethod
    def _merge_first_page_rows(keyed, shared, count):
        return sorted(
            [*keyed, *shared], key=lambda row: (row["sort_at"], row["path"]), reverse=True
        )[:count]

    def _keyed_first_page_rows(self, conn, keys, count):
        keyed = {key: [] for key in keys}
        query_keys = [key for key in keys if key]
        # 各分支按现有复合索引定点取页；共享 ?1 作为页大小，保持原分批和绑定参数上限。
        branch = ("SELECT * FROM (SELECT * FROM entries WHERE filter_key=?{} "
                  "ORDER BY sort_at DESC,path DESC LIMIT ?1)")
        for start in range(0, len(query_keys), 500):
            chunk = query_keys[start:start + 500]
            # ?1 必须先绑定到页大小；各键以结构化参数按声明顺序传入。
            sql = " UNION ALL ".join(branch.format(i) for i in range(2, len(chunk) + 2))
            for row in conn.execute(sql, (count, *chunk)):
                keyed[row["filter_key"]].append(row)
        return keyed

    def _page_meta_values(self, conn, keys, *, runtime):
        """在调用方自己的连接上一次取齐普通页头字段，不改变连接或事务。"""
        slots = ",".join("?" for key in keys)
        if runtime:
            t = self._rt_info
            assert t is not None
            rows = conn.execute(
                f"SELECT key, value FROM conv_list_meta WHERE index_kind=? AND conv_scope=? AND key IN ({slots})",
                (t.index_kind, t.conv_scope, *keys),
            )
            return {key: str(value) for key, value in rows}
        return dict(conn.execute(f"SELECT key, value FROM meta WHERE key IN ({slots})", keys))

    def _published_head(self, conn, *, runtime):
        version = "generation" if self._tracks_task_changes else "revision"
        meta = self._page_meta_values(
            conn, ("page_epoch", version, "task_change_position", "complete", "directory"), runtime=runtime,
        )
        epoch = meta.get("page_epoch")
        if not epoch:
            return None  # 尚未发表任何一页；调用方保留 initializing 状态。
        try:
            position = int(meta.get("task_change_position", "0"))
        except (OverflowError, TypeError, ValueError) as exc:
            raise _InvalidPublicationPosition(f"expected an integer; {type(exc).__name__}") from exc
        return f"{epoch}:{meta.get(version, '0')}", position, meta.get("complete") == "1", meta.get("directory", "")

    # 函数用途: 列表已经建完、没有要接着做的事时的回执；还有事要做时是 None。
    def _rt_finished_page(self) -> dict | None:
        t = self._rt_info
        assert t is not None
        with kept_files._borrow_read_connection(t.owner_root, "user") as conn:
            meta = self._page_meta_values(conn, ("page_epoch", "complete", "directory"), runtime=True)
            if not (meta.get("page_epoch") and meta.get("complete") == "1"
                    and meta.get("directory", "") == self._rt_kept_dir_stamp(conn)):
                return None
            # 删除标记过一会儿才清。那时文件没有变过，所以只要还有标记就不算“没事要做”，清完这份回执才作数。
            if t.index_kind == "sessiontasklist" and conn.execute(
                "SELECT 1 FROM sessiontasklist_publications WHERE conv_scope=? AND deleted=1 LIMIT 1", (t.conv_scope,),
            ).fetchone() is not None:
                return None
            return self._rt_page_receipt(conn, complete=True)

    def refresh_page(self, *, budget) -> dict:
        """维护方显式推进一片，不等待前台持有的索引写锁。"""
        if self._rt_active(wait_ms=0):
            t = self._rt_info
            assert t is not None
            # 库文件和它的 -wal 都没动过，里面就没有新的提交，不用再打开。
            database = kept_files.db_path_for_root(t.owner_root, "user")
            finished = settled_answer(f"finished {t.index_kind} {t.conv_scope} {database}", (database, f"{database}-wal"),
                                      self._rt_finished_page)
            if finished is not None:
                return dict(finished)
            cutoff = time.time() - _LIST_CURSOR_TTL_SECONDS
            with kept_files.transaction(t.owner_root, scope="user", durable=False, wait_ms=0) as conn:
                if not self._rt_meta(conn, "page_epoch"):
                    self._rt_put_meta(conn, "page_epoch", uuid.uuid4().hex)
                complete = self._rt_refresh(conn, budget=budget, ensure_progress=True)
                if t.index_kind == "sessiontasklist" and complete and not budget.exhausted():
                    conn.execute(
                        "DELETE FROM sessiontasklist_publications WHERE conv_scope=? AND path IN ("
                        "SELECT path FROM sessiontasklist_publications "
                        "WHERE conv_scope=? AND deleted=1 AND published_at<? "
                        "ORDER BY published_at, path LIMIT ?)",
                        (t.conv_scope, t.conv_scope, cutoff, _REBUILD_BATCH),
                    )
                return self._rt_page_receipt(conn, complete=complete)

        with self._connection(blocking=False, projection_page=True) as conn:
            generation = self._meta(conn, "page_epoch")
            if not generation:
                self._put_meta(conn, "page_epoch", uuid.uuid4().hex)
            complete = self._refresh(conn, budget=budget, ensure_progress=True)
            if self._tracks_task_changes and complete and not budget.exhausted():
                conn.execute(
                    "DELETE FROM task_list_publications WHERE path IN (SELECT path FROM task_list_publications "
                    "WHERE deleted=1 AND published_at<? ORDER BY published_at,path LIMIT ?)",
                    (time.time() - _LIST_CURSOR_TTL_SECONDS, _REBUILD_BATCH),
                )
            return {"coverage": "complete" if complete else "partial",
                    "generation": self._page_generation(conn),
                    "publication_position": int(self._meta(conn, "task_change_position", "0"))}

    def _page_generation(self, conn):
        epoch = self._meta(conn, "page_epoch")
        key = "generation" if self._tracks_task_changes else "revision"
        return f"{epoch}:{self._meta(conn, key, '0')}"

    def _published_pages(self, keys, *, limit, cursor=None, deadline=None):
        """从已完成的发布读取定位快照；原文复核不持有 SQLite 事务。"""
        pages = {key: {"items": [], "next_cursor": None, "coverage": "initializing", "load_errors": [],
                       "generation": None, "publication_position": 0} for key in keys}
        rows_by_key = {}
        rows_are_current = False

        try:
            runtime = self._rt_active(wait_ms=0)
        except (OSError, sqlite3.Error) as error:
            return _unavailable_published_pages(pages, error)
        if runtime:
            t = self._rt_info
            assert t is not None
            try:
                with kept_files.readonly_snapshot(t.owner_root, deadline=deadline) as conn:
                    if conn is None:
                        return pages
                    source = self._rt_kept_dir_stamp(conn)
                    head = self._published_head(conn, runtime=True)
                    if head is None:
                        return pages
                    generation, publication, complete, directory = head
                    stale = directory != source
                    rows_are_current = t.rows_follow_changes and not stale
                    now = time.time()
                    for key, page in pages.items():
                        page.update(generation=generation, publication_position=publication)
                        if deadline is not None and time.monotonic() >= deadline:
                            page.update(coverage="unavailable", load_errors=[{
                                "code": "SESSION_LIST_PROJECTION_UNAVAILABLE", "reason": "OperationalError",
                                "effect_outcome": "not_started", "next_action": "retry after index maintenance",
                            }])
                            return pages
                        boundary = self._page_boundary(cursor, key, generation, publication, now)
                        if boundary is None:
                            page["coverage"] = "expired"
                            continue
                        position, issued, after = boundary
                        rows = self._rt_read_page_rows(conn, key, after, position, limit + 1)
                        rows_by_key[key] = (rows, position, issued)
                        page["coverage"] = "stale" if stale else "complete" if complete else "partial"
            except (OSError, sqlite3.Error, _InvalidPublicationPosition) as error:
                return _unavailable_published_pages(pages, error)
        else:
            try:
                if not self.path.is_file():
                    return pages
                source = _stamp(self.root)
                with readonly_sqlite_connection(
                    self.path, blocking=False, stable_wal_snapshot=True, require_private_directory=False,
                ) as conn:
                    conn.row_factory = sqlite3.Row
                    ticks_left = max(64, len(keys) * (limit + 1))
                    def meter():
                        nonlocal ticks_left
                        ticks_left -= 1
                        return int(ticks_left <= 0 or (deadline is not None and time.monotonic() >= deadline))
                    conn.set_progress_handler(meter, 256)
                    conn.execute("BEGIN")
                    head = self._published_head(conn, runtime=False)
                    if head is None:
                        return pages
                    generation, publication, complete, directory = head
                    stale = directory != source
                    now = time.time()
                    for key, page in pages.items():
                        page.update(generation=generation, publication_position=publication)
                        if source == "missing":
                            page["coverage"] = "stale"
                            continue
                        boundary = self._page_boundary(cursor, key, generation, publication, now)
                        if boundary is None:
                            page["coverage"] = "expired"
                            continue
                        position, issued, after = boundary
                        rows = self._read_page_rows(conn, key, after, position, limit + 1)
                        rows_by_key[key] = (rows, position, issued)
                        page["coverage"] = "stale" if stale else "complete" if complete else "partial"
            except (OSError, sqlite3.Error, _InvalidPublicationPosition) as error:
                return _unavailable_published_pages(pages, error)

        payloads = {}
        remaining = _LIST_PAGE_SOURCE_MAX_BYTES
        for key, (rows, position, issued) in rows_by_key.items():
            page = pages[key]
            last = None
            has_more = len(rows) > limit
            for row in rows[:limit]:
                if deadline is not None and time.monotonic() >= deadline:
                    page["coverage"] = "partial"
                    page["next_cursor"] = cursor
                    has_more = True
                    break
                relative = row["path"]
                path = self.root / relative
                if relative not in payloads:
                    try:
                        parts = Path(relative).parts
                        if (Path(relative).is_absolute() or any(part in {".", ".."} for part in parts)
                                or len(parts) != (2 if self.kind == "session" else 1)):
                            raise ValueError("invalid list projection locator")
                        if self.kind == "session" and not stat.S_ISDIR(path.parent.lstat().st_mode):
                            raise ValueError("invalid list projection source parent")
                        cost = _source_size(path)
                        if cost > _LIST_PAGE_SOURCE_MAX_BYTES:
                            stamp, payload = "oversized", {}
                            error = {"code": "SESSION_LIST_SOURCE_TOO_LARGE", "path": str(path)}
                        else:
                            if cost > remaining:
                                page["coverage"] = "partial"
                                has_more = True
                                break
                            remaining -= cost
                            stamp = _stamp(path)
                            payload, error = self.reader(path) if stamp != "missing" else ({}, None)
                            if _stamp(path) != stamp:
                                stamp = "changed"
                    except (OSError, ValueError):
                        stamp, payload = "missing", {}
                        error = {"code": "SESSION_LIST_SOURCE_CHANGED", "path": str(path)}
                    payloads[relative] = (stamp, payload, error)
                last = row
                stamp, payload, error = payloads[relative]
                if error:
                    page["load_errors"].append(error)
                    page["coverage"] = "partial"
                elif stamp in ("missing", "changed") or (stamp != row["stamp"] and not rows_are_current):
                    page["coverage"] = "partial"
                elif key is None or str(payload.get(self._filter_field()) or "") == key:
                    page["items"].append(payload)
            if last is not None and has_more:
                value = [self.scope, generation, key, position, issued, last["sort_at"], last["path"]]
                page["next_cursor"] = base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode()).decode()
        try:
            source_changed = _stamp(self.root) != source
        except (OSError, ValueError):
            source_changed = True
        if source_changed:
            for key in rows_by_key:
                if pages[key]["coverage"] == "complete":
                    pages[key]["coverage"] = "stale"
        return pages

    def _page_boundary(self, cursor, key, generation, publication, now):
        if not cursor:
            return publication, now, None
        if type(cursor) is not str or len(cursor) > 4096:
            raise ValueError("invalid list cursor")
        try:
            scope, epoch, filter_key, position, issued, sort_at, path = json.loads(
                base64.urlsafe_b64decode(cursor.encode())
            )
            if (type(position) is not int or type(issued) not in (int, float)
                    or type(sort_at) not in (int, float) or not math.isfinite(sort_at)
                    or not isinstance(path, str)):
                raise ValueError
            if ([scope, epoch, filter_key] != [self.scope, generation, key]
                    or not 0 <= position <= publication or not 0 <= now - issued <= _LIST_CURSOR_TTL_SECONDS):
                return None
            return position, issued, (sort_at, path)
        except (ValueError, TypeError, OverflowError):
            raise ValueError("invalid list cursor") from None

    def _read_page_rows(self, conn, key, after, position, limit):
        # 每键单独沿排序索引 seek，空过滤键只承担原坏记录的诊断定位。
        rows = []
        for selected in (None,) if key is None else ("", key) if key else ("",):
            where, args = [], []
            if selected is not None:
                where.append("filter_key=?")
                args.append(selected)
            if after is not None:
                where.append("(sort_at,path)<(?,?)")
                args.extend(after)
            if self._tracks_task_changes:
                where.append("COALESCE((SELECT birth FROM task_list_publications WHERE path=entries.path),0)<=?")
                args.append(position)
            sql = "SELECT * FROM entries"
            if where:
                sql += " WHERE " + " AND ".join(where)
            rows.extend(conn.execute(sql + " ORDER BY sort_at DESC,path DESC LIMIT ?", (*args, limit)))
        return sorted(rows, key=lambda row: (row["sort_at"], row["path"]), reverse=True)[:limit]

    def active_sent_tasks(self, sender: str, *, limit: int) -> dict:
        """从同一已验证发布代次定位来源线程的活跃任务，再重核规范记录。"""
        if not self._tracks_task_changes or not sender or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("invalid active sent task selection")
        incomplete = {"items": [], "complete": False, "unreadable": False}
        unreadable = {**incomplete, "unreadable": True}
        if self._rt_active():
            t = self._rt_info
            assert t is not None
            try:
                projection_reason = ""
                rows = []
                with kept_files._borrow_read_connection(t.owner_root, "user") as conn:
                    source = self._rt_kept_dir_stamp(conn)
                    if self._rt_meta(conn, "complete") != "1":
                        projection_reason = "projection_rebuilding"
                    elif (
                        self._rt_meta(conn, "sent_active_directory") != source
                        or self._rt_meta(conn, "directory") != source
                    ):
                        projection_reason = "projection_stale"
                    elif conn.execute(
                        "SELECT 1 FROM sessiontasklist_sent_sources WHERE conv_scope=? AND sender IS NULL LIMIT 1",
                        (t.conv_scope,),
                    ).fetchone() is not None:
                        return {**unreadable, "reason": "canonical_task_unreadable"}
                    else:
                        rows = conn.execute(
                            "SELECT path, stamp FROM sessiontasklist_sent_sources "
                            "WHERE conv_scope=? AND sender=? AND sender<>'' ORDER BY path LIMIT ?",
                            (t.conv_scope, sender, limit + 1),
                        ).fetchall()
                if projection_reason:
                    return self._cold_active_sent_tasks(sender, limit, _stamp(self.root), "missing", projection_reason)
                if len(rows) > limit:
                    return {**incomplete, "reason": "sender_page_limit"}
                remaining = _LIST_PAGE_SOURCE_MAX_BYTES
                items = []
                for relative, stamp in rows:
                    rel_str = str(relative)
                    if tuple(Path(rel_str).parts) != (rel_str,) or not rel_str.endswith(".json"):
                        return {**unreadable, "reason": "invalid_task_locator"}
                    path = self.root / rel_str
                    if not stamp or _stamp(path) != str(stamp):
                        return {**incomplete, "reason": "task_source_changed"}
                    remaining -= _source_size(path)
                    if remaining < 0:
                        return {**incomplete, "reason": "source_byte_limit"}
                    payload, error = self.reader(path)
                    if _stamp(path) != str(stamp):
                        return {**incomplete, "reason": "task_source_changed"}
                    if (
                        error is not None
                        or payload.get("sender_thread_id") != sender
                        or payload.get("status") not in _ACTIVE_SENT_SESSION_TASK_STATUSES
                    ):
                        return {**unreadable, "reason": "canonical_task_unreadable"}
                    items.append(payload)
                if _stamp(self.root) != source:
                    return {**incomplete, "reason": "publication_changed"}
                return {"items": items, "complete": True, "unreadable": False}
            except sqlite3.OperationalError as error:
                if sqlite_error_details(error).get("category") == "busy":
                    return {**incomplete, "reason": "projection_busy"}
                return {**unreadable, "reason": "projection_unreadable"}
            except (OSError, sqlite3.Error, ValueError):
                return {**unreadable, "reason": "task_source_unreadable"}

        try:
            source = _stamp(self.root)
            if source == "missing":
                # 与无目录的规范任务库一致。后续并发创建由快照刷新接收。
                return {**incomplete, "complete": True}
            dirty = self._dirty_stamp()
            if not self.path.is_file():
                return self._cold_active_sent_tasks(sender, limit, source, dirty, "projection_missing")
            projection_reason = ""
            rows = []
            with readonly_sqlite_connection(
                self.path, blocking=False, stable_wal_snapshot=True, require_private_directory=False,
            ) as conn:
                conn.execute("BEGIN")
                if self._meta(conn, "complete") != "1":
                    projection_reason = "projection_rebuilding"
                elif (self._meta(conn, "sent_active_directory") != source
                        or self._meta(conn, "directory") != source
                        or self._has_unacked_publish_dirty(conn)):
                    projection_reason = "projection_stale"
                elif conn.execute("SELECT 1 FROM sent_task_sources WHERE sender IS NULL LIMIT 1").fetchone():
                    return {**unreadable, "reason": "canonical_task_unreadable"}
                else:
                    rows = conn.execute(
                        "SELECT path, stamp FROM sent_task_sources "
                        "WHERE sender=? AND sender<>'' ORDER BY path LIMIT ?", (sender, limit + 1),
                    ).fetchall()
            if projection_reason:
                return self._cold_active_sent_tasks(sender, limit, source, dirty, projection_reason)
            if len(rows) > limit:
                return {**incomplete, "reason": "sender_page_limit"}
            remaining = _LIST_PAGE_SOURCE_MAX_BYTES
            items = []
            for relative, stamp in rows:
                if tuple(Path(relative).parts) != (relative,) or not relative.endswith(".json"):
                    return {**unreadable, "reason": "invalid_task_locator"}
                path = self.root / relative
                if not stamp or _stamp(path) != stamp:
                    return {**incomplete, "reason": "task_source_changed"}
                remaining -= _source_size(path)
                if remaining < 0:
                    return {**incomplete, "reason": "source_byte_limit"}
                payload, error = self.reader(path)
                if _stamp(path) != stamp:
                    return {**incomplete, "reason": "task_source_changed"}
                if (error is not None or payload.get("sender_thread_id") != sender
                        or payload.get("status") not in _ACTIVE_SENT_SESSION_TASK_STATUSES):
                    return {**unreadable, "reason": "canonical_task_unreadable"}
                items.append(payload)
            if _stamp(self.root) != source or self._dirty_stamp() != dirty:
                return {**incomplete, "reason": "publication_changed"}
            return {"items": items, "complete": True, "unreadable": False}
        except sqlite3.OperationalError as error:
            if sqlite_error_details(error).get("category") == "busy":
                return {**incomplete, "reason": "projection_busy"}
            return {**unreadable, "reason": "projection_unreadable"}
        except (OSError, sqlite3.Error, ValueError):
            return {**unreadable, "reason": "task_source_unreadable"}

    def _cold_active_sent_tasks(self, sender, limit, source, dirty, projection_reason):
        """冷投影下只为相同代次的一小页完整规范记录出证，不修索引。"""
        incomplete = {"items": [], "complete": False, "unreadable": False}
        unreadable = {**incomplete, "unreadable": True}
        paths = []
        if kept_files.active_dir(self.root) is not None:
            kept_names = kept_files.listing(self.root, "*.json", limit=_REBUILD_BATCH + 1)
            if len(kept_names) > _REBUILD_BATCH:
                return {**incomplete, "reason": projection_reason}
            paths = [self.root / name for name in kept_names]
        else:
            with os.scandir(self.root) as entries:
                for position, entry in enumerate(entries, 1):
                    if position > _REBUILD_BATCH:
                        return {**incomplete, "reason": projection_reason}
                    if entry.name.endswith(".json"):
                        paths.append(self.root / entry.name)
        remaining = _LIST_PAGE_SOURCE_MAX_BYTES
        versions = {}
        for path in paths:
            stamp = _stamp(path)
            if stamp == "missing":
                return {**incomplete, "reason": "task_source_changed"}
            remaining -= _source_size(path)
            if remaining < 0:
                return {**incomplete, "reason": "source_byte_limit"}
            versions[path] = stamp

        items = []
        for path in sorted(paths):
            payload, error = self.reader(path)
            if error is not None:
                return {**unreadable, "reason": "canonical_task_unreadable"}
            if payload.get("sender_thread_id") == sender and payload.get("status") in _ACTIVE_SENT_SESSION_TASK_STATUSES:
                items.append(payload)
                if len(items) > limit:
                    return {**incomplete, "reason": "sender_page_limit"}
        if (any(_stamp(path) != stamp for path, stamp in versions.items())
                or _stamp(self.root) != source or self._dirty_stamp() != dirty):
            return {**incomplete, "reason": "publication_changed"}
        return {"items": items, "complete": True, "unreadable": False}

    def artifact_tasks(self, artifact_id: str, *, limit: int = 2) -> dict:
        """只在原session_task索引定位候选；旧行每次32条回填，返回前重读原记录。"""
        if self.kind != 'session_task' or type(limit) is not int or not 1 <= limit <= 10:
            raise ValueError('invalid artifact task lookup')

        if self._rt_active():
            t = self._rt_info
            assert t is not None
            fast_candidates = None
            fast_has_errors = False
            with kept_files._borrow_read_connection(t.owner_root, "user") as ro_conn, one_read_snapshot(ro_conn):
                if (
                    self._rt_meta(ro_conn, "complete") == "1"
                    and self._rt_meta(ro_conn, "directory") == self._rt_kept_dir_stamp(ro_conn)
                    and self._rt_meta(ro_conn, "artifact_backfill_complete") == "1"
                ):
                    fast_candidates = ro_conn.execute(
                        "SELECT e.path, e.stamp FROM sessiontasklist_artifact_refs a "
                        "JOIN sessiontasklist_entries e ON e.conv_scope=a.conv_scope AND e.path=a.task_path "
                        "WHERE a.conv_scope=? AND a.artifact_id=? ORDER BY e.path LIMIT ?",
                        (t.conv_scope, artifact_id, limit + 1),
                    ).fetchall()
                    fast_has_errors = ro_conn.execute(
                        "SELECT 1 FROM sessiontasklist_artifact_errors WHERE conv_scope=? LIMIT 1",
                        (t.conv_scope,),
                    ).fetchone() is not None
            if fast_candidates is not None:
                complete = len(fast_candidates) <= limit and not fast_has_errors
                items, errors, needs_repair = [], [], False
                for row in fast_candidates[:limit]:
                    path = self.root / row["path"]
                    payload, error = self.reader(path)
                    if error is not None:
                        errors.append("ARTIFACT_TASK_SOURCE_UNREADABLE")
                        complete = False
                        continue
                    refs = payload.get("metadata", {}).get("result_artifacts", [])
                    if not any(isinstance(item, dict) and item.get("artifact_id") == artifact_id for item in refs):
                        needs_repair = True
                        break
                    items.append(payload)
                if not needs_repair:
                    return {
                        "items": items,
                        "coverage": "complete" if complete else "partial",
                        "load_errors": errors,
                        "truncated": len(fast_candidates) > limit,
                    }
            with kept_files.transaction(t.owner_root, scope="user", durable=False) as conn:
                complete = self._rt_refresh(conn)
                candidates = conn.execute(
                    "SELECT e.path, e.stamp FROM sessiontasklist_artifact_refs a "
                    "JOIN sessiontasklist_entries e ON e.conv_scope=a.conv_scope AND e.path=a.task_path "
                    "WHERE a.conv_scope=? AND a.artifact_id=? ORDER BY e.path LIMIT ?",
                    (t.conv_scope, artifact_id, limit + 1),
                ).fetchall()
                if len(candidates) > limit:
                    complete = False
                items, errors = [], []
                for row in candidates[:limit]:
                    path = self.root / row["path"]
                    payload, error = self.reader(path)
                    if error is not None:
                        errors.append("ARTIFACT_TASK_SOURCE_UNREADABLE")
                        complete = False
                        continue
                    refs = payload.get("metadata", {}).get("result_artifacts", [])
                    if not any(isinstance(item, dict) and item.get("artifact_id") == artifact_id for item in refs):
                        self._rt_record(conn, path, int(self._rt_meta(conn, "generation", "1")))
                        complete = False
                        continue
                    items.append(payload)
                if conn.execute(
                    "SELECT 1 FROM sessiontasklist_artifact_errors WHERE conv_scope=? LIMIT 1",
                    (t.conv_scope,),
                ).fetchone() is not None:
                    complete = False
                return {
                    "items": items,
                    "coverage": "complete" if complete else "partial",
                    "load_errors": errors,
                    "truncated": len(candidates) > limit,
                }

        fast_candidates = None
        fast_has_errors = False
        probed_changes: list[str] = []
        with self._connection(read_only=True) as conn:
            if conn is not None:
                try:
                    ready, probed_changes = self._readonly_index_ready(conn)
                    if ready and self._meta(conn, 'artifact_backfill_complete') == '1':
                        fast_candidates = conn.execute(
                            'SELECT e.path,e.stamp FROM artifact_refs a JOIN entries e ON e.path=a.task_path '
                            'WHERE a.artifact_id=? ORDER BY e.path LIMIT ?', (artifact_id, limit + 1)
                        ).fetchall()
                        fast_has_errors = conn.execute('SELECT 1 FROM artifact_errors LIMIT 1').fetchone() is not None
                except sqlite3.DatabaseError as exc:
                    if not _is_readonly_fallback_sqlite_error(exc):
                        raise
                    fast_candidates = None

        if fast_candidates is not None:
            complete = len(fast_candidates) <= limit and not fast_has_errors
            items, errors, needs_repair = [], [], False
            for row in fast_candidates[:limit]:
                path = self.root / row['path']
                payload, error = self.reader(path)
                if error is not None:
                    errors.append('ARTIFACT_TASK_SOURCE_UNREADABLE')
                    complete = False
                    continue
                refs = payload.get('metadata', {}).get('result_artifacts', [])
                if not any(isinstance(item, dict) and item.get('artifact_id') == artifact_id for item in refs):
                    needs_repair = True
                    break
                items.append(payload)
            if not needs_repair:
                return {'items': items, 'coverage': 'complete' if complete else 'partial', 'load_errors': errors,
                        'truncated': len(fast_candidates) > limit}

        with self._connection() as conn:
            complete = self._refresh(conn)
            if self._sync_probed_changes(conn, probed_changes):
                complete = False
            if self._meta(conn, 'artifact_backfill_complete') != '1':
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                after = self._meta(conn, 'artifact_backfill_after')
                rows = conn.execute('SELECT path FROM entries WHERE path>? ORDER BY path LIMIT 33', (after,)).fetchall()
                for row in rows[:32]:
                    self._record(conn, self.root / row['path'], int(self._meta(conn, 'generation', '0')))
                if rows:
                    self._put_meta(conn, 'artifact_backfill_after', rows[min(32, len(rows)) - 1]['path'])
                if len(rows) <= 32 and complete:
                    self._put_meta(conn, 'artifact_backfill_complete', 1)
            complete = complete and self._meta(conn, 'artifact_backfill_complete') == '1'
            candidates = conn.execute('SELECT e.path,e.stamp FROM artifact_refs a JOIN entries e ON e.path=a.task_path '
                'WHERE a.artifact_id=? ORDER BY e.path LIMIT ?', (artifact_id, limit + 1)).fetchall()
            if len(candidates) > limit:
                complete = False
            items, errors = [], []
            for row in candidates[:limit]:
                path = self.root / row['path']
                payload, error = self.reader(path)
                if error is not None:
                    errors.append('ARTIFACT_TASK_SOURCE_UNREADABLE')
                    complete = False
                    continue
                # 索引只定位，当前原记录必须仍宣称同一ID；失效行通过原发布路径修复。
                refs = payload.get('metadata', {}).get('result_artifacts', [])
                if not any(isinstance(item, dict) and item.get('artifact_id') == artifact_id for item in refs):
                    if not conn.in_transaction:
                        conn.execute("BEGIN IMMEDIATE")
                    self._record(conn, path, int(self._meta(conn, 'generation', '0')))
                    complete = False
                    continue
                items.append(payload)
            if conn.execute('SELECT 1 FROM artifact_errors LIMIT 1').fetchone():
                complete = False
            return {'items': items, 'coverage': 'complete' if complete else 'partial', 'load_errors': errors,
                    'truncated': len(candidates) > limit}
