# LLM: 静态缓存按规范目录单槽、逐文件stat重验、4096条硬上限；坏记录仅凭严格一致归属隔离，不凭年龄忽略错误。
# 模块用途: 给TUI与插件提供严格归属校验的只读进程观察，有界重试目录换代，保留真实错误分类与实时状态。
from __future__ import annotations

import errno
import json
import math
import os
import stat
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from ..common.bounded_byte_cache import ShardedByteBudgetCache
from ..common.bounded_walk import directory_page
from ..common.cache_freshness import cache_entry_trustworthy
from ..common.nofollow_fs import (
    NoFollowPathError,
    _portable_directory,
    _supports_dir_fd,
    open_directory_beneath,
    open_readonly_file_beneath,
    read_bytes_beneath,
)
from ..tooling.process_registry import process_registry
from ..tooling.process_scope import ProcessAccessScope
from ..tooling.process_session_records import (
    RetiredProcessRecord,
    is_retired_process_record,
    validate_process_record,
    validate_session_id,
)
from ..tooling.process_session_store import process_observation_ids, process_session_store_root
from .background_process_owner import canonical_observation_owner_id
from .process_events import _managed_instance_still_live

try:
    from ..common import cache_capacity
except ImportError:
    # R0 未合入时没有登记容量，按接口契约保留原下限；合入后使用同一个推导口。
    cache_capacity = SimpleNamespace(owners_scaled=lambda floor: floor)

_TERMINAL = frozenset({"exited", "failed", "killed", "completed", "not_started"})
# 只读后台进程投影最多读取的日志尾部字节数。
_PROCESS_LOG_TAIL_BYTES = 64 * 1024
# 后台进程只读视图最多缓存的规范目录条数，每个目录只占一槽。
_PROCESS_VIEW_DIR_CACHE_MAX_ENTRIES = 64
# 后台进程只读视图最多缓存的单文件快照条数。
_FILE_CACHE_MAX_ENTRIES = 2048
# 进程内解码后的后台进程记录及其缓存键共享此字节预算，不随 owner 数放大。
_FILE_CACHE_MAX_BYTES = 32 * 1024 * 1024
# 单个后台记录目录允许观察的记录数量上限，超限失败关闭。
_MAX_DIRECTORY_RECORDS_COUNT = 4096
# 后台静态快照必须重新核验的最长秒数，热命中不延长有效期。
_CACHE_RECHECK_SECONDS = 60.0
# 显式换代或扫描边界瞬态异常总共最多尝试四次。
_MAX_SCAN_ATTEMPT_COUNT = 4
# 目录扫描遇到换代竞争时的单次退避等待秒数（5毫秒）。
_DIR_SCAN_RETRY_BACKOFF_SECONDS = 0.005
_TRANSIENT_SCAN_ERRNOS = frozenset({errno.EINTR, errno.EAGAIN, errno.ENOENT, getattr(errno, "ESTALE", errno.ENOENT), errno.ESRCH})
_PERMISSION_SCAN_ERRNOS = frozenset({errno.EACCES, errno.EPERM})
_SCOPE_FIELDS = ("access_scope", "execution_scope", "activation_scope", "completion_target", "metadata", "scope")
_ATTRIBUTION_FIELDS = ("owner_id", "thread_id", "conversation_id", "owner_home", "task_id", "request_id")


# LLM: 仅owner错配/冲突/非法owner声明使用此ValueError子类；稳定双字段供列表投影和详情异常识别，不按文案猜权限。
# 类用途: 保留真实reader的owner拒绝语义，同时兼容原有ValueError捕获链。
class _OwnerMismatchError(ValueError):
    error_code = "OWNER_MISMATCH"
    reason_code = "OWNER_MISMATCH"


# LLM: 保留文件名身份及实际stat代次；失败仅存归属字符串/非法标记和errno，不保存正文或猜测瞬态性质。
# 类用途: 保存静态记录、无正文错误与实际复核时间，不保存动态探活或会话过滤结论。
@dataclass(frozen=True)
class _SessionSnapshot:
    session_id: str
    payload: dict | None = None
    error: str = ""
    mtime_ns: int = 0
    verified_at: float = 0.0
    stat_key: tuple[int, ...] = ()
    error_code: str = ""
    error_errno: int | None = None
    thread_id: str | None = None


# 目录只保留名单及代次，不延长被单文件缓存淘汰的正文寿命。
@dataclass(frozen=True)
class _DirectoryCacheEntry:
    cached_at: float
    dir_stat_key: tuple[int, ...]
    record_names: tuple[str, ...]
    active_names: tuple[str, ...] | None = None


@dataclass
class _HistoryCoverage:
    complete: bool = True
    errors: list[dict] = field(default_factory=list)


@dataclass(frozen=True)
class _WatchPage:
    thread_id: str
    limit: int
    scopes: tuple[ProcessAccessScope, ...]
    coverage: _HistoryCoverage


@dataclass(frozen=True)
class _HistoryPage:
    stamp: tuple[int, ...]
    ids: tuple[str, ...]
    limit: int
    names: tuple[str, ...]
    position: int
    cursor: dict | None
    incomplete: bool


_Selection = tuple[ProcessAccessScope, ...] | _WatchPage | None


_DIRECTORY_CACHE: OrderedDict[tuple[str, str], _DirectoryCacheEntry] = OrderedDict()
_DIRECTORY_CACHE_LOCK = threading.Lock()
_FILE_CACHE = ShardedByteBudgetCache(
    "background_process_view",
    shard_count=1,  # 保留全局 LRU，避免多个目录共用的预算被哈希片切小。
    max_entries=lambda: cache_capacity.owners_scaled(_FILE_CACHE_MAX_ENTRIES),
    max_bytes=lambda: _FILE_CACHE_MAX_BYTES,
    register_health=False,
)


# LLM: 这些字段仅作展示，不授予进程输入、停止或完成通知消费权限。
# 类用途: 保存一项后台任务的公开概要。
@dataclass(frozen=True)
class BackgroundProcessSummary:
    session_id: str
    command: str = ""
    status: str = "unknown"
    pid: int = 0
    cwd: str = ""
    thread_id: str = ""
    task_id: str = ""
    run_id: str = ""
    started_at: float | str = 0.0
    elapsed_seconds: float | None = None
    exit_code: int | None = None
    log_path: str = ""
    alive: bool = False
    wake_pending: bool = False

    # LLM: 返回独立标量字典，不暴露可写的原始记录。
    # 函数用途: 供 JSON 接口和导航器读取概要字段。
    def to_dict(self) -> dict[str, object]:
        return {name: getattr(self, name) for name in self.__dataclass_fields__}


# LLM: 显式owner上下文每次在缓存前回验；缓存接受条件只依赖home的唯一规范身份，拒绝在静态/动态出口均保留双字段。
# 函数用途: 返回本范围进程及结构化诊断，让真实owner错配能触发消费端清帧。
def list_background_processes(owner_home: Path, *, thread_id: str | None = None, active_only: bool = False,
                              expected_owner_id: str | None = None,
                              thread_ids: frozenset[str] | None = None, watch_limit: int | None = None) -> dict[str, object]:
    home = Path(owner_home).expanduser().absolute()
    try:
        resolved_home_path: Path | None = home.resolve()
    except (OSError, RuntimeError):
        resolved_home_path = None
    resolved_home = str(resolved_home_path) if resolved_home_path is not None else None
    items, errors, unrelated_errors = [], [], []
    if expected_owner_id is not None and (type(expected_owner_id) is not str or not expected_owner_id
            or canonical_observation_owner_id(home, resolved=resolved_home_path) != expected_owner_id):
        return {"items": [], "active_count": 0, "active_count_is_minimum": True, "total": 0, "projection_ok": False,
                "errors": [{"error_code": "OWNER_MISMATCH", "reason_code": "OWNER_MISMATCH"}],
                "unrelated_errors": [], "unscoped_error_count": 0}
    now = time.time()
    threads = frozenset((thread_id,)) if thread_id else thread_ids
    history = _HistoryCoverage()
    for root, snapshot in _owner_session_snapshots(
        home, active_only=active_only, resolved_home=resolved_home, threads=threads, watch_limit=watch_limit, history=history,
    ):
        if snapshot.error:
            destination = unrelated_errors if _unrelated_error(snapshot, home, thread_id, now, resolved_home=resolved_home) else errors
            diagnostic = {"session_id": snapshot.session_id, "error": snapshot.error}
            if snapshot.error_code:
                diagnostic["error_code"] = snapshot.error_code
                if snapshot.error_code == "OWNER_MISMATCH":
                    diagnostic["reason_code"] = snapshot.error_code
            if snapshot.error_errno is not None:
                diagnostic["errno"] = snapshot.error_errno
            destination.append(diagnostic)
            continue
        try:
            payload = snapshot.payload
            record_thread = snapshot.thread_id if snapshot.thread_id is not None else _record_thread_id(payload)
            if threads is not None and record_thread not in threads:
                continue
            # 概要只需一层归属字段副本；不把缓存中的可写 scope 字典交给概要消费者。
            summary_payload = dict(payload)
            summary_payload.update((name, dict(payload[name])) for name in _SCOPE_FIELDS
                                   if isinstance(payload.get(name), dict))
            items.append(_summary(root, summary_payload).to_dict())
        except (OSError, TypeError, ValueError) as exc:
            diagnostic = {"session_id": snapshot.session_id, "error": type(exc).__name__}
            code = exc.error_code if isinstance(exc, _OwnerMismatchError) else ""
            if code:
                diagnostic.update(error_code=code, reason_code=code)
            if isinstance(exc, OSError) and exc.errno is not None:
                diagnostic["errno"] = exc.errno
            failed = replace(snapshot, error=type(exc).__name__, error_code=code)
            destination = unrelated_errors if _unrelated_error(failed, home, thread_id, now, resolved_home=resolved_home) else errors
            destination.append(diagnostic)
    active = [item for item in items if item["alive"] or item["wake_pending"]]
    selected = active if active_only else items
    if watch_limit is not None:
        selected = sorted(selected, key=lambda row: not (row["alive"] or row["wake_pending"]))[:watch_limit]
    return {"items": deepcopy(selected) if selected else [], "active_count": len(active),
            "active_count_is_minimum": bool(errors),
            **({"history_complete": history.complete, "history_errors": history.errors} if watch_limit is not None else {}),
            "total": len(items), "errors": errors, "projection_ok": not errors,
            "unrelated_errors": unrelated_errors, "unscoped_error_count": len(unrelated_errors)}


def _clear_background_process_view_cache() -> None:
    with _DIRECTORY_CACHE_LOCK:
        _DIRECTORY_CACHE.clear()
    _FILE_CACHE.clear()


def _lookup_directory_cache(key):
    with _DIRECTORY_CACHE_LOCK:
        entry = _DIRECTORY_CACHE.get(key)
        if entry is not None:
            _DIRECTORY_CACHE.move_to_end(key)
        return entry


def _store_directory_cache(key, verified_at, stat_key, names, active_names=None):
    entry = _DirectoryCacheEntry(verified_at, stat_key, tuple(names), active_names)
    limit = cache_capacity.owners_scaled(_PROCESS_VIEW_DIR_CACHE_MAX_ENTRIES)
    with _DIRECTORY_CACHE_LOCK:
        _DIRECTORY_CACHE[key] = entry
        _DIRECTORY_CACHE.move_to_end(key)
        while len(_DIRECTORY_CACHE) > limit:
            _DIRECTORY_CACHE.popitem(last=False)


def _snapshot_size(key: str, snapshot: _SessionSnapshot) -> int:
    # JSON 树没有循环。重复引用按各位置计费，避免额外维护一份对象身份表。
    total = sys.getsizeof(snapshot) + sys.getsizeof(vars(snapshot))
    pending = [key, *vars(snapshot).values()]
    while pending and total <= _FILE_CACHE_MAX_BYTES:
        value = pending.pop()
        total += sys.getsizeof(value)
        if isinstance(value, dict):
            pending.extend(value)
            pending.extend(value.values())
        elif isinstance(value, (list, tuple)):
            pending.extend(value)
    return total


# LLM: 目录在本次扫描内只打开一次；路径前后检查不能只看已固定的描述符。
# 函数用途: 读取当前路径的目录指纹；非 dir_fd 平台保留原逐段检查。
def _directory_stat_key(root: Path) -> tuple[int, ...]:
    metadata = root.lstat() if _supports_dir_fd() else _portable_directory(root, (), create=False).lstat()
    if not stat.S_ISDIR(metadata.st_mode):
        raise NoFollowPathError("process record root is not a directory")
    return metadata.st_dev, metadata.st_ino, metadata.st_mtime_ns, metadata.st_size, metadata.st_ctime_ns


# LLM: 目录错误与同名坏文件不得去重；仅有效记录按原优先级保留首项，错误保留真实errno，不将未知错误解释为瞬态。
# 函数用途: 遍历本owner的快照，保留全部只读错误并去重成功展示项。
def _owner_session_snapshots(home: Path, *, active_only: bool = False, resolved_home: str | None = None,
                             threads: frozenset[str] | None = None, watch_limit: int | None = None,
                             history: _HistoryCoverage):
    seen = set()
    if watch_limit is not None and (not threads or len(threads) != 1 or active_only or not 0 < watch_limit <= 128):
        raise ValueError("观察页需要一个会话，页大小应为 1 至 128")
    roots = _session_directories(home, active_only=active_only or watch_limit is not None)
    scopes = None
    if (active_only or watch_limit is not None) and threads:
        owner = canonical_observation_owner_id(home, resolved=Path(resolved_home) if resolved_home else None)
        # 旧记录可以缺 owner_id，显式空 home 则必须报错。取回两类候选后仍按原读口核验。
        scopes = tuple(ProcessAccessScope(identity, thread, path)
                       for thread in threads for identity in (owner, "") for path in (str(home), "")) if owner else ()

    # 函数用途: 所有根的活项优先，面板仍有空位时才按原目录顺序补一页历史。
    def selections():
        for root in roots:
            yield root, scopes if root == roots[0] or scopes is None else ()
        if watch_limit is not None:
            for root in _session_directories(home):
                if len(seen) >= watch_limit:
                    history.complete = False
                    break
                yield root, _WatchPage(next(iter(threads)), watch_limit - len(seen),
                                       scopes if root == roots[0] else (), history)

    for root, selection in selections():
        try:
            snapshots = _directory_snapshots(root, home, resolved_home=resolved_home, scopes=selection)
        except (OSError, TypeError, ValueError) as exc:
            snapshots = (_SessionSnapshot(str(root), error=type(exc).__name__,
                error_errno=exc.errno if isinstance(exc, OSError) else None),)
        for snapshot in snapshots:
            if isinstance(selection, _WatchPage) and snapshot.error and not _history_access_denied(snapshot):
                history.complete = False
                history.errors.append({"session_id": snapshot.session_id, "error": snapshot.error,
                                       "error_code": snapshot.error_code})
                continue
            if snapshot.payload is None and not snapshot.error:
                continue
            if not snapshot.error and snapshot.session_id in seen:
                continue
            if not snapshot.error:
                if watch_limit is not None and (snapshot.thread_id not in threads or
                        not isinstance(selection, _WatchPage) and not _may_be_active(snapshot.payload)):
                    continue
                seen.add(snapshot.session_id)
            yield root, snapshot


# 函数用途: 与概要的唤醒条件保持一致，不能凭终态过滤仍欠通知的自然退出。
def _may_be_active(payload: dict) -> bool:
    status = str(payload.get("status") or "unknown")
    return status not in _TERMINAL or (
        status == "exited" and bool(payload.get("completion_target"))
        and not payload.get("completion_notice_id") and not payload.get("stop_requested")
    )


# LLM: 最多收集4096个候选名；第4097个即失败关闭，避免扫描时先构造无界名字列表或超大快照。
# 函数用途: 有界列出后台记录名，超限返回None，不解析文件或写盘。
def _directory_record_names(root: Path):
    names = []
    with os.scandir(root) as entries:
        for item in entries:
            if not (item.name.startswith("bg-") and item.name.endswith(".json")):
                continue
            if len(names) == _MAX_DIRECTORY_RECORDS_COUNT:
                return None
            names.append(item.name)
    return sorted(names)


# LLM: 目录级错误不得归属隔离；锁内移除失效投影，异常仅保留类型/errno，不保存正文或写磁盘。
# 函数用途: 丢弃此目录旧缓存并报告超限、换代或明确权限拒绝。
def _directory_projection_error(root, key, code, *, failure: OSError | None = None):
    with _DIRECTORY_CACHE_LOCK:
        _DIRECTORY_CACHE.pop(key, None)
    return (_SessionSnapshot(str(root), error=type(failure).__name__ if failure is not None else code,
                             error_code=code, error_errno=failure.errno if failure is not None else None),)


# LLM: 换代及准确瞬态异常共用四次完整尝试；权限优先立即失败，未知错误透传，不拿旧帧冒充稳定扫描。
# 函数用途: 在扫描边界竞争时最多退避重试三次，耗尽统一报告目录读取期间换代。
def _directory_snapshots(root: Path, home: Path, *, resolved_home: str | None = None,
                         scopes: _Selection = None) -> tuple[_SessionSnapshot, ...]:
    for attempt in range(_MAX_SCAN_ATTEMPT_COUNT):
        try:
            snapshots = _directory_snapshot_attempt(
                root, home, allow_initial_missing=attempt == 0, resolved_home=resolved_home, scopes=scopes,
            )
        except OSError as exc:
            denied = isinstance(exc, PermissionError) or exc.errno in _PERMISSION_SCAN_ERRNOS
            if not denied and not (isinstance(exc, (FileNotFoundError, ProcessLookupError)) or exc.errno in _TRANSIENT_SCAN_ERRNOS):
                raise
            try:
                key = (resolved_home if resolved_home is not None else str(home.resolve()), str(root.resolve()))
            except OSError:
                # 规范化本身也被拒绝时保留最初错误，不让额外文件系统访问掩盖它。
                key = (str(home), str(root))
            code = "PERMISSION_DENIED" if denied else "DIRECTORY_CHANGED_DURING_READ"
            snapshots = _directory_projection_error(root, key, code, failure=exc)
        if not any(item.error_code == "DIRECTORY_CHANGED_DURING_READ" for item in snapshots):
            return snapshots
        if attempt + 1 < _MAX_SCAN_ATTEMPT_COUNT:
            time.sleep(_DIR_SCAN_RETRY_BACKOFF_SECONDS)
    return snapshots


# 名单缓存不受目录粗时间窗限制；每个文件仍独立核验指纹、可信窗口及原复核期限。
def _directory_snapshot_attempt(
    root: Path, home: Path, *, allow_initial_missing: bool = True, resolved_home: str | None = None,
    scopes: _Selection = None,
) -> tuple[_SessionSnapshot, ...]:
    try:
        before = _directory_stat_key(root)
    except FileNotFoundError:
        if not allow_initial_missing:
            raise
        return ()
    descriptor = open_directory_beneath(root, ()) if _supports_dir_fd() else None
    try:
        return _read_directory_snapshot(root, home, before, descriptor, resolved_home=resolved_home, scopes=scopes)
    finally:
        if descriptor is not None:
            os.close(descriptor)


# 函数用途: 权限、归属和链接拒绝仍交给原观察入口，不能当作普通坏项跳过后推进页码。
def _history_access_denied(snapshot):
    return (snapshot.error_code in {"OWNER_MISMATCH", "PERMISSION_DENIED"}
            or snapshot.error in {"PermissionError", "NoFollowPathError"}
            or snapshot.error_errno in _PERMISSION_SCAN_ERRNOS)


# 函数用途: 未建会话索引的历史沿原目录游标分批取名，换代后先看新到项和前页已显示项。
def _history_names(root, cursor, previous):
    entries, resume, complete = directory_page(root, (), cursor, _MAX_DIRECTORY_RECORDS_COUNT, require_dir_fd=False)
    names = sorted(name[:-5] for name in entries if name.startswith("bg-") and name.endswith(".json"))
    if previous is not None:
        known, shown = set(previous.names), set(previous.ids)
        names.sort(key=lambda sid: (sid in known, sid not in shown))
    return tuple(names), None if complete else resume


# 函数用途: 目录代次只证明名单未变。已选编号仍核单文件，未满一页才从续点核对更多归属。
def _history_page(root, home, before, dir_fd, page, trusted):
    cache_key = f"page\0{home}\0{root}\0{page.thread_id}"
    cached = _FILE_CACHE.get(cache_key)
    hit = trusted and cached is not None and cached.stamp == before and cached.limit >= page.limit
    if hit:
        names, position, cursor = cached.names, cached.position, cached.cursor
        selected = cached.ids[:page.limit]
        incomplete = cached.incomplete
    else:
        names = process_observation_ids(root, page.scopes, page.limit + 1, section="finished") if page.scopes else None
        cursor = None
        if names is None:
            names, cursor = _history_names(root, {}, cached)
        position, selected, incomplete = 0, (), False
    if hit and position == len(names) and cursor is not None and len(selected) < page.limit:
        names, cursor = _history_names(root, cursor, None)
        position = 0
    end = min(len(names), position + page.limit - len(selected))
    rows = []
    for sid in (*selected, *names[position:end]):
        snapshot = _file_snapshot(root, sid, home, dir_fd=dir_fd)
        if snapshot.error:
            # 已显示项可能只坏了这一拍。保留其编号，下拍沿原单文件入口核实修复。
            if sid not in selected:
                incomplete = True
            rows.append(snapshot)
        elif snapshot.thread_id == page.thread_id and not _may_be_active(snapshot.payload):
            rows.append(snapshot)
    if incomplete or end < len(names) or cursor is not None or (hit and len(cached.ids) > page.limit):
        page.coverage.complete = False
    if (trusted and _directory_stat_key(root) == before and (not hit or len(cached.ids) <= page.limit)
            and not any(_history_access_denied(row) for row in rows)):
        ids = tuple(row.session_id for row in rows if not row.error or row.session_id in selected)
        if not hit or end != cached.position or ids != cached.ids or cursor is not cached.cursor:
            # 活动数增多会挤压历史页。候选仍来自原页宽，缩窄时也要记下已经查到的位置。
            value = _HistoryPage(before, ids, cached.limit if hit else page.limit, names, end, cursor, incomplete)
            size = (sys.getsizeof(cache_key) + sys.getsizeof(value) + sys.getsizeof(vars(value))
                    + sys.getsizeof(ids) + sum(map(sys.getsizeof, ids))
                    + sys.getsizeof(names) + sum(map(sys.getsizeof, names))
                    + sys.getsizeof(cursor) + (len(json.dumps(cursor)) if cursor else 0))
            _FILE_CACHE.put(cache_key, value, size)
    return tuple(rows)


# 函数用途: 已绑定会话先读相应索引，老目录在完整核验后只复用可信的活动名单。
def _read_directory_snapshot(
    root: Path, home: Path, before: tuple[int, ...], dir_fd: int | None, *, resolved_home: str | None = None,
    scopes: _Selection = None,
):
    now = time.monotonic()
    key = (resolved_home if resolved_home is not None else str(home.resolve()), str(root.resolve()))
    entry = _lookup_directory_cache(key)
    trusted = cache_entry_trustworthy(before[2])
    if scopes is not None:
        if isinstance(scopes, _WatchPage):
            snapshots = _history_page(root, home, before, dir_fd, scopes, trusted)
        else:
            selected = process_observation_ids(root, scopes, _MAX_DIRECTORY_RECORDS_COUNT, section="active") if scopes else None
            if (selected is None and trusted and entry is not None and entry.dir_stat_key == before
                    and entry.active_names is not None):
                selected = entry.active_names
            snapshots = (tuple(_file_snapshot(root, sid, home, dir_fd=dir_fd) for sid in selected)
                         if selected is not None else None)
        if snapshots is not None:
            if (_directory_stat_key(root) != before
                    or dir_fd is not None and not os.path.samestat(os.fstat(dir_fd), root.lstat())):
                return _directory_projection_error(root, key, "DIRECTORY_CHANGED_DURING_READ")
            return snapshots
    expired = entry is not None and not 0 <= now - entry.cached_at < _CACHE_RECHECK_SECONDS
    if (entry is not None and entry.dir_stat_key == before and not expired
            and (not trusted or entry.active_names is not None)):
        names = entry.record_names
    else:
        names = _directory_record_names(root)
        if names is None:
            return _directory_projection_error(root, key, "DIRECTORY_RECORD_LIMIT_EXCEEDED")
    session_ids = tuple(name[:-5] for name in names)
    cached: dict[str, _SessionSnapshot] = {}
    # 先复核本轮命中的快照，避免加载缺失项时淘汰尚未读取的有效快照。
    if not expired and session_ids:
        cache_prefix = f"{home}\0{root}\0"
        check_now = time.monotonic()
        for session_id in session_ids:
            snapshot = _cached_file_snapshot(
                root, session_id, home,
                dir_fd=dir_fd, cache_prefix=cache_prefix, now=check_now,
            )
            if snapshot is not None:
                cached[session_id] = snapshot
    snapshots = tuple(cached.get(session_id) or _file_snapshot(root, session_id, home, force_read=True, dir_fd=dir_fd)
                      for session_id in session_ids)
    after = _directory_stat_key(root)
    if after != before or (dir_fd is not None and not os.path.samestat(os.fstat(dir_fd), root.lstat())):
        oversized = _directory_record_names(root) is None
        code = "DIRECTORY_RECORD_LIMIT_EXCEEDED" if oversized else "DIRECTORY_CHANGED_DURING_READ"
        return _directory_projection_error(root, key, code)
    observed_at = entry.cached_at if entry is not None and not expired else now
    verified_at = min(observed_at, min((item.verified_at for item in snapshots), default=observed_at))
    active_names = None
    if trusted:
        # 老布局没有写者索引。只记仍可能变化的名字，坏记录也继续检查，探活不进缓存。
        active_names = tuple(item.session_id for item in snapshots
                             if item.error or item.payload and _may_be_active(item.payload))
    _store_directory_cache(key, verified_at, before, names, active_names)
    return snapshots


# LLM: 类型及多链接门与原reader一致；mtime/size之外加ctime防同inode原位改写，键同时绑定home防跨owner复用。
# 函数用途: 取普通单链接元数据文件的安全代次指纹。
def _file_stat_key(path: Path | tuple[int, str]) -> tuple[int, ...]:
    metadata = (os.stat(path[1], dir_fd=path[0], follow_symlinks=False)
                if isinstance(path, tuple) else path.lstat())
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
        raise NoFollowPathError("process record is not a regular single-link file")
    return metadata.st_dev, metadata.st_ino, metadata.st_mtime_ns, metadata.st_size, metadata.st_ctime_ns


def _file_cache_key(root: Path, session_id: str, home: Path) -> str:
    # 归属校验使用原路径拼写，文件校验结果不可跨路径别名复用。
    return "\0".join((str(home), str(root), session_id))


def _verified_file_snapshot(candidate: _SessionSnapshot | None,
                            before: tuple[int, ...], now: float) -> _SessionSnapshot | None:
    if (candidate is not None and candidate.stat_key == before
            and 0 <= now - candidate.verified_at < _CACHE_RECHECK_SECONDS):
        return candidate
    return None


def _cached_file_snapshot(
    root: Path, session_id: str, home: Path, *,
    dir_fd: int | None = None, cache_prefix: str | None = None, now: float | None = None,
) -> _SessionSnapshot | None:
    key = f"{cache_prefix}{session_id}" if cache_prefix is not None else _file_cache_key(root, session_id, home)
    candidate = _FILE_CACHE.get(key)
    if candidate is None:
        return None
    name = f"{session_id}.json"
    observed_at = time.monotonic() if now is None else now
    path = (dir_fd, name) if dir_fd is not None else root / name
    try:
        before = _file_stat_key(path)
        if cache_entry_trustworthy(before[2]):
            return _verified_file_snapshot(candidate, before, observed_at)
    except OSError:
        # 读取缺失项时统一生成逐文件诊断，复核阶段不解码正文或缓存新条目。
        pass
    return None


# LLM: 仅复用同代可信文件；owner专用异常保留结构化code及原归属，普通错误不误标权限，不缓存动态探活。
# 函数用途: 读取真实记录并保留owner拒绝分类，让缓存和实时列表具有相同错误语义。
def _file_snapshot(root: Path, session_id: str, home: Path, *,
                   force_read: bool = False, dir_fd: int | None = None) -> _SessionSnapshot:
    name, now = f"{session_id}.json", time.monotonic()
    path = (dir_fd, name) if dir_fd is not None else root / name
    key = _file_cache_key(root, session_id, home)
    payload, before, trusted = None, None, False
    try:
        before = _file_stat_key(path)
        trusted = cache_entry_trustworthy(before[2])
        if trusted and not force_read:
            candidate = _verified_file_snapshot(_FILE_CACHE.get(key), before, now)
            if candidate is not None:
                return candidate
        raw = _read_session_payload(root, session_id)
        payload = raw if isinstance(raw, dict) else None
        payload = _validate_session_payload(raw, session_id, home)
        snapshot = _SessionSnapshot(session_id, payload, mtime_ns=before[2], verified_at=now,
                                    thread_id=_record_thread_id(payload))
    except RetiredProcessRecord:
        snapshot = _SessionSnapshot(session_id, mtime_ns=before[2], verified_at=now)
    except (OSError, TypeError, ValueError, RecursionError) as exc:
        snapshot = _SessionSnapshot(session_id, _error_scope_payload(payload), type(exc).__name__,
                                    before[2] if before else 0, verified_at=now,
                                    error_code=exc.error_code if isinstance(exc, _OwnerMismatchError) else "",
                                    error_errno=exc.errno if isinstance(exc, OSError) else None)
    try:
        after = _file_stat_key(path)
    except OSError:
        after = None
    if snapshot.error:
        snapshot = replace(snapshot, mtime_ns=after[2] if after else 0)
    if trusted and after == before:
        snapshot = replace(snapshot, stat_key=before)
        _FILE_CACHE.put(key, snapshot, _snapshot_size(key, snapshot))
    return snapshot


# LLM: 坏JSON仅保留归属字符串；非字符串保留None反证，坏scope也保留标记；不复制任意嵌套正文。
# 函数用途: 从校验失败的原字典提取有界深度的线程和owner诊断信息。
def _error_scope_payload(payload: object) -> dict | None:
    if not isinstance(payload, dict):
        return None
    result = {}
    for name in ("", *_SCOPE_FIELDS):
        if name and name not in payload:
            continue
        scope = payload if not name else payload.get(name)
        if not isinstance(scope, dict):
            result[name] = None
            continue
        fields = {key: scope[key] if isinstance(scope[key], str) else None
                  for key in _ATTRIBUTION_FIELDS if key in scope}
        if name:
            result[name] = fields
        else:
            result.update(fields)
    return result


# LLM: 正常校验与错误诊断共用原JSON字典位置；只枚举字典，不在此转换归属类型或丢弃原字符串差异。
# 函数用途: 提取顶层与含activation的六类scope，供严格验证和只读线程提取使用。
def _raw_record_scopes(payload: object) -> tuple[dict, ...]:
    if not isinstance(payload, dict):
        return ()
    return (payload, *(payload[key] for key in _SCOPE_FIELDS if isinstance(payload.get(key), dict)))


# LLM: 空观察线程也可隔离严格确认的非空其他线程；坏记录的空串/坏类型/owner或激活归属冲突仍不得洗白。
# 函数用途: 每次观察重新判断坏文件是否与当前会话无关。
def _unrelated_error(
    snapshot: _SessionSnapshot, home: Path, thread_id: str | None, now: float, *, resolved_home: str | None = None,
) -> bool:
    if thread_id is not None and not isinstance(thread_id, str) or not isinstance(snapshot.payload, dict):
        return False
    if any(key in snapshot.payload and not isinstance(snapshot.payload[key], dict) for key in _SCOPE_FIELDS):
        return False
    scopes = _raw_record_scopes(snapshot.payload)
    claims = {key: set() for key in _ATTRIBUTION_FIELDS}
    for scope in scopes:
        for key in _ATTRIBUTION_FIELDS:
            if key not in scope:
                continue
            value = scope[key]
            if not isinstance(value, str) or not value.strip():
                return False
            claims[key].add(value)
    threads = claims["thread_id"] | claims["conversation_id"]
    try:
        owners = {str(Path(value).expanduser().resolve()) for value in claims["owner_home"]}
    except (OSError, ValueError, RuntimeError):
        return False
    if len(threads) > 1 or len(owners) > 1 or any(len(claims[key]) > 1 for key in ("owner_id", "owner_home", "task_id", "request_id")):
        return False
    if thread_id and thread_id.strip() in {value.strip() for value in threads}:
        return False
    return bool(threads or owners and (resolved_home if resolved_home is not None else str(home.resolve())) not in owners)


class ProcessLogScopeDeniedError(ValueError):
    """进程身份有效，但其日志路径不在本 owner 的只读授权范围。"""


# LLM: 显式owner每次先回验；详情不借缓存，随后严格同线程匹配，在存活探针/日志读取前拒绝跨范围记录。
# 函数用途: 在可选当前会话范围内只读查看后台进程；可选返回独立日志失败，不改变身份校验及拒读边界。
def inspect_background_process(owner_home: Path, session_id: str, *, thread_id: str | None = None, tail_lines: int = 80,
                               expected_owner_id: str | None = None, include_log_errors: bool = False) -> dict[str, object]:
    selected = validate_session_id(session_id)
    home = Path(owner_home).expanduser().absolute()
    if expected_owner_id is not None and (type(expected_owner_id) is not str or not expected_owner_id
            or canonical_observation_owner_id(home) != expected_owner_id):
        raise _OwnerMismatchError("observation owner context mismatch")
    for root in _session_directories(home):
        try:
            payload = _read_session(root, selected, home)
        except (FileNotFoundError, RetiredProcessRecord):
            continue
        if thread_id and _record_thread_id(payload) != thread_id:
            raise KeyError(selected)
        summary = _summary(root, payload)
        detail = summary.to_dict()
        log_root = root.parent if root == process_session_store_root(home, home) / "finished" else root
        try:
            detail["log_tail"] = _log_tail(home, log_root, selected, payload, tail_lines)
        except (OSError, ValueError) as exc:
            if not include_log_errors:
                raise
            # 身份与状态已通过原校验；日志独立失败不能伪造进程失败或丢掉其它有效行。
            code = "PROCESS_LOG_SCOPE_DENIED" if isinstance(exc, ProcessLogScopeDeniedError) else "PROCESS_LOG_READ_FAILED"
            detail["log_tail"] = []
            detail["log_error"] = {
                "code": code, "error_type": type(exc).__name__, "summary": str(exc),
                "effect_outcome": "not_started",
                "next_action": "请在原授权工作区核查日志，或重新启动任务使用宿主日志目录。",
            }
        return detail
    return {"session_id": selected, "status": "not_found", "log_tail": [], "error_code": "PROCESS_SESSION_NOT_FOUND"}


# LLM: 固定 owner 哈希权威目录优先；附加目录只取原 registry 已登记且位于本 owner 下的路径，不搜索其它 owner。
# 函数用途: 列出原受管目录及文档约定目录，不创建目录或新 registry。
def _session_directories(home: Path, *, active_only: bool = False) -> tuple[Path, ...]:
    primary = process_session_store_root(home, home)
    roots = [primary, home / "workspace/runtime/processes/sessions",
             home / ".background_jobs/process_sessions"]
    if not active_only:
        finished = primary / "finished"
        try:
            finished.lstat()
        except FileNotFoundError:
            pass
        except OSError:
            # 发现阶段的拒绝交给原 nofollow reader 报告，不能逃出列表或伪装成空历史。
            roots.append(finished)
        else:
            roots.append(finished)
    with process_registry._lock:
        registered = {Path(record.store_root) for record in process_registry._processes.values()}
    roots.extend(sorted(root for root in registered if root.is_relative_to(home)))
    return tuple(dict.fromkeys(roots))


# LLM: 详情始终沿同一只读解析/校验链，不调用Store.load/transaction或复用动态日志；身份验证在内容返回前完成。
# 函数用途: 为详情读取并验证一条当前进程元数据。
def _read_session(root: Path, session_id: str, home: Path) -> dict:
    selected = validate_session_id(session_id)
    return _validate_session_payload(_read_session_payload(root, selected), selected, home)


# LLM: JSON只读有界1MiB，原nofollow链禁止链接/危险类型，不恢复事务或创建目录；坏JSON沿原异常报告。
# 函数用途: 读取一条原始JSON，保留校验失败前可用的归属信息。
def _read_session_payload(root: Path, session_id: str) -> object:
    selected = validate_session_id(session_id)
    raw = read_bytes_beneath(root, (f"{selected}.json",), max_bytes=1024 * 1024)
    if raw is None:
        raise FileNotFoundError(selected)
    return json.loads(raw)


# LLM: 只允许已绑定v1的access缺省home延后至完整schema验证；其它显式空home、坏类型和owner冲突继续先拒绝。
# 函数用途: 精确区分owner归属拒绝与其它元数据错误，供列表和详情共享。
def _validate_session_attribution(payload: dict, *, home: Path | None = None) -> None:
    invalid_scope = any(payload.get(key) is not None and not isinstance(payload[key], dict) for key in _SCOPE_FIELDS)
    invalid_attribution = False
    for name in ("access_scope", "execution_scope", "activation_scope"):
        scope = payload.get(name)
        if isinstance(scope, dict) and (
            ((scope.get("owner_home") == "" or payload.get("schema") in {
                "managed_process_session.v3", "managed_process_session.v4"
            } and scope.get("owner_home") is None))
            or name == "activation_scope" and scope.get("owner_id") == ""
        ):
            raise _OwnerMismatchError("invalid_session_attribution")
    claims = {key: set() for key in _ATTRIBUTION_FIELDS}
    for scope in _raw_record_scopes(payload):
        for key in _ATTRIBUTION_FIELDS:
            value = scope.get(key)
            if value is None:
                continue
            if not isinstance(value, str):
                if key in {"owner_id", "owner_home"}:
                    raise _OwnerMismatchError("invalid_session_attribution")
                invalid_attribution = True
                continue
            if value == "":
                continue
            if not value.strip():
                if key in {"owner_id", "owner_home"}:
                    raise _OwnerMismatchError("invalid_session_attribution")
                invalid_attribution = True
                continue
            claims[key].add(value)
    threads = claims["thread_id"] | claims["conversation_id"]
    if any(len(claims[key]) > 1 for key in ("owner_id", "owner_home")):
        raise _OwnerMismatchError("conflicting_session_attribution")
    if home is not None:
        _validate_session_owner_home(payload, home)
    if invalid_scope:
        raise ValueError("invalid_session_scope")
    if invalid_attribution:
        raise ValueError("invalid_session_attribution")
    if len(threads) > 1 or any(len(claims[key]) > 1 for key in ("task_id", "request_id")):
        raise ValueError("conflicting_session_attribution")


# LLM: 规范home唯一身份绑定冷热缓存；v1只读豁免须原始owner/线程严格有效且原生全记录通过，不补写或升级执行权限。
# 函数用途: 验证真实或待缓存元数据，并将跨owner错配显式传给上层。
def _validate_session_payload(payload: object, selected: str, home: Path) -> dict:
    if not isinstance(payload, dict) or payload.get("session_id") != selected:
        raise ValueError("process session identity mismatch")
    if is_retired_process_record(payload):
        raise RetiredProcessRecord("retired managed process session format")
    expected = canonical_observation_owner_id(home)
    _validate_session_attribution(payload, home=home)
    if expected and any(scope.get("owner_id") not in (None, "", expected) for scope in _raw_record_scopes(payload)):
        raise _OwnerMismatchError("process owner identity mismatch")
    if payload.get("schema"):
        payload = validate_process_record(payload)
        _validate_session_attribution(payload, home=home)
    return payload


# LLM: 仅检查已验证owner字段的原home声明，原边界不放宽；普通错误尚可待报，不能遮盖已明确的跨owner拒绝。
# 函数用途: 将真实owner_home错配稳定标成OWNER_MISMATCH，不读其它owner文件。
def _validate_session_owner_home(payload: dict, home: Path) -> None:
    owners = [scope["owner_home"] for scope in _raw_record_scopes(payload) if scope.get("owner_home")]
    if any(not isinstance(owner, str) or Path(owner).absolute() != home for owner in owners):
        raise _OwnerMismatchError("process owner mismatch")


# LLM: 列表/详情输入已严格验证；直接调用也只取非空str，永不将非字符串转换为线程身份，冲突不猜归属。
# 函数用途: 为会话过滤和概要提取原始字符串线程身份，无有效绑定返回空串。
def _record_thread_id(payload: dict) -> str:
    threads = {scope[key] for scope in _raw_record_scopes(payload) for key in ("thread_id", "conversation_id")
               if isinstance(scope.get(key), str) and scope[key].strip()}
    if len(threads) > 1:
        raise ValueError("conflicting_session_attribution")
    return next(iter(threads), "")


# LLM: 非有限或畸形时间保持不可用，不让旧文案或当前时刻冒充原开始。
# 函数用途: 解析数值或 ISO 时间供耗时展示。
def _timestamp(value: object) -> float:
    try:
        number = float(value) if isinstance(value, (int, float)) else datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
        return number if math.isfinite(number) and number >= 0 else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0


# LLM: 终态不探测PID；包括unknown的非终态每轮核原实例，线程身份共用reader，不因探活成功改写业务状态或消费通知。
# 函数用途: 为静态快照实时计算存活与耗时，保留原unknown及待唤醒事实。
def _summary(root: Path, payload: dict) -> BackgroundProcessSummary:
    status = str(payload.get("status") or "unknown")
    sid = str(payload["session_id"])
    pid = payload.get("pid") or payload.get("launcher_pid") or 0
    if type(pid) is not int or pid < 0:
        raise ValueError("invalid process pid")
    alive = status not in _TERMINAL and _managed_instance_still_live(sid, root, payload)
    if status not in _TERMINAL and not alive:
        status = "unknown"
    target = payload.get("completion_target") or {}
    execution = payload.get("execution_scope") or {}
    start = _timestamp(payload.get("started_at"))
    end = _timestamp(payload.get("finished_at") or payload.get("completed_at"))
    elapsed = max(0.0, (end or time.time()) - start) if start and (end or status not in _TERMINAL) else None
    wake_pending = status == "exited" and bool(target) and not payload.get("completion_notice_id") and not payload.get("stop_requested")
    return BackgroundProcessSummary(session_id=sid, command=str(payload.get("command") or ""), status=status,
        pid=pid, cwd=str(payload.get("cwd") or ""), thread_id=_record_thread_id(payload),
        task_id=str(execution.get("root_task_id") or target.get("task_id") or payload.get("task_id") or ""),
        run_id=str(execution.get("run_id") or target.get("run_id") or payload.get("run_id") or ""),
        started_at=payload.get("started_at") or 0.0, elapsed_seconds=elapsed,
        exit_code=payload.get("exit_code") if type(payload.get("exit_code")) is int else None,
        log_path=str(payload.get("output_path") or payload.get("log_path") or payload.get("output_file") or ""),
        alive=bool(alive), wake_pending=bool(wake_pending))


# LLM: 日志只允许 owner 下或本 owner 的权威 session 目录下；nofollow 拒链接/设备/FIFO，最多从文件尾读 64KiB。
# 函数用途: 返回有限行的 UTF-8 输出尾部；不打开任意外部路径，不解释终端控制码。
def _log_tail(home: Path, root: Path, session_id: str, payload: dict, tail_lines: int) -> list[str]:
    count = max(0, min(1000, int(tail_lines)))
    if not count:
        return []
    declared = payload.get("output_path") or payload.get("log_path") or payload.get("output_file")
    candidates = [Path(str(declared))] if declared else [root / f"{session_id}.log", root / f"{session_id}.out"]
    for path in candidates:
        path = path if path.is_absolute() else root / path
        anchor = home if path.is_relative_to(home) else root if path.is_relative_to(root) else None
        if anchor is None:
            raise ProcessLogScopeDeniedError("process log outside owner boundary")
        try:
            fd = open_readonly_file_beneath(anchor, path.relative_to(anchor).parts)
        except FileNotFoundError:
            continue
        with os.fdopen(fd, "rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            offset = max(0, size - _PROCESS_LOG_TAIL_BYTES)
            stream.seek(offset)
            content = stream.read(_PROCESS_LOG_TAIL_BYTES)
        if offset:
            # 窗口从一条长行中部开始时舍掉残片；不能把残片冒充完整日志行。
            content = content.partition(b"\n")[2]
        return content.decode("utf-8", errors="replace").splitlines()[-count:]
    return []


# LLM: 只接受有准确 session_id 的有界标量展示行，不持有原 metadata 或控制句柄；最多显示 128 项。
# 函数用途: 为导航器清洗进程快照，日志总长保持每项 64KiB 内。
def background_watch_rows(value: object) -> tuple[dict, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    rows, seen = [], set()
    fields = tuple(BackgroundProcessSummary.__dataclass_fields__)
    for raw in value[:128]:
        if not isinstance(raw, Mapping):
            continue
        try:
            sid = validate_session_id(raw.get("session_id"))
        except ValueError:
            continue
        if sid in seen:
            continue
        row = {key: raw[key] for key in fields if key in raw and isinstance(raw[key], (str, int, float, bool, type(None)))}
        if raw.get("history_incomplete") is True:
            row["history_incomplete"] = True
        tail = raw.get("log_tail")
        row["log_tail"] = "\n".join(str(line) for line in tail[-80:])[-_PROCESS_LOG_TAIL_BYTES:].splitlines() if isinstance(tail, (list, tuple)) else []
        rows.append(row)
        seen.add(sid)
    return tuple(rows)


# LLM: 纯展示，运行数来自范围内alive/wake_pending；不宣称跨会话全量可见，文字不驱动生命周期。
# 函数用途: 生成当前可见范围的后台标题、任务概要与选中项日志。
def background_watch_text(rows: tuple[dict, ...], selected: str, *, active_count: int | None = None) -> tuple[str, ...]:
    active = active_count if active_count is not None else sum(row.get("alive") is True or row.get("wake_pending") is True for row in rows)
    lines = [f"⚡ 后台驻留监控（后台进程 {active} 个运行中） · Ctrl+G / Esc 返回", "当前可见范围 · 只读观察 · 结束或异常时由宿主原通知链唤醒主代理"]
    if not rows or rows[0].get("history_incomplete") is True:
        lines.append("仅显示本会话当前页，历史记录可能不完整。")
    for row in rows:
        sid = str(row["session_id"])
        chosen = selected == f"bg:{sid}"
        status = "进程存活运行中" if row.get("alive") else "刚退出待唤醒" if row.get("wake_pending") else str(row.get("status") or "unknown")
        elapsed = f"{int(_timestamp(row.get('elapsed_seconds')))}s" if row.get("elapsed_seconds") is not None else "耗时未知"
        lines.append(f"{'›' if chosen else ' '} {sid} · PID {row.get('pid', 0)} · {status} · {elapsed}")
        lines.append(str(row.get("command") or ""))
        if chosen:
            lines.extend(str(line) for line in row.get("log_tail", []))
    return tuple(lines)
