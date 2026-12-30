# LLM: 原线程文件锁内核对身份及CAS；JSON容器专用复制保留嵌套隔离，不对外暴露缓存引用或改变锁权限。
# 模块用途: 保存会话元数据、目录与通道绑定；继任以原线程指针原子发表，新线程仅在前后指针成对时可见。
from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
import os
import sqlite3
import stat
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from contextlib import ExitStack, closing, contextmanager, nullcontext
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from ..common import step_looks
from ..common.bounded_byte_cache import ShardedByteBudgetCache
from ..common.cache_freshness import cache_entry_trustworthy
from ..common.capacity_profile import derived_cache_budget_bytes
from ..common.json_io import locked_json_path
from ..common.opaque_id import is_opaque_id, validate_opaque_id
from ..contracts.optimization_contracts import require_schema_generation
from ..gateway_parts.io import (
    GATEWAY_RECORD_MAX_BYTES,
    _kept_write_in_time,
    _mark_gateway_request_started,
    locked_file_transition,
    read_bounded_kept_record,
    update_json_file_atomic,
    write_json_file_atomic,
)
from ..runtime_errors import DataCorruptionError, runtime_error_report
from ..user_space import kept_files
from ..user_space.kept_file_families import extract_user_owner_root, resolve_kept_dir_ref
from .compact_headroom import CompactSurfaceCAS, FloorProof, exposure_revision
from .models import (
    ChannelBinding,
    ConversationCompactCommit,
    ConversationThread,
    new_id,
    with_user_activity,
)
from .session_list_index import (
    _resolve_root_path,
    _stamp,
    clear_display_dir_transitions_key,
    record_display_dir_transition,
)
from .store_index import _file_fingerprint
from .store_io import (
    LEDGER_ARCHIVE_DIR,
    archive_ledger_file,
    kept_dir_read_active,
    kept_read_active,
    now,
    read_json_object_report,
)
from .store_layout import ConversationStorage
from .verbose import VERBOSE_LEVEL_SOURCES

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)

# 会话线程元数据进程内缓存的最大条目数。
_THREAD_RECORD_CACHE_MAX_ENTRIES_COUNT = 16384
# 单条会话线程元数据允许进入缓存的最大字节数。
_THREAD_RECORD_CACHE_MAX_RECORD_BYTES = 64 * 1024
# 会话线程元数据进程内缓存允许占用的总字节数上限。
_THREAD_CACHE_MAX_TOTAL_BYTES = 32 * 1024 * 1024
# 会话线程元数据缓存的分片数量（2 的幂，用于降低多核锁竞争）。
_THREAD_RECORD_CACHE_SHARDS_COUNT = 16
# 会话线程元数据缓存占进程受限缓存总预算的百分比。
_THREAD_RECORD_CACHE_BUDGET_PERCENT = 30
# 会话线程元数据缓存动态派生字节预算的封顶上限（512 MiB）。
_THREAD_RECORD_CACHE_MAX_BYTES = 512 * 1024 * 1024
_THREAD_RECORD_CACHE_LOCK = threading.Lock()


@dataclass(frozen=True)
class ThreadRecordObservation:
    parts: tuple[str, ...]
    stat: object
    parents: tuple
    changed_ns: int | None


@dataclass(frozen=True)
class ThreadRecordSnapshot:
    """原记录的同FD读视图；predecessor未核验前不等于已发表的可学习线程。"""
    record: ConversationThread
    observation: ThreadRecordObservation
    predecessor: tuple | None


def _thread_predecessor(thread):
    predecessor = thread.metadata.get("predecessor_thread_id") if thread is not None else None
    if predecessor and thread.metadata.get("succession_published") is not True:
        return predecessor, thread.metadata.get("predecessor_binding", thread.metadata.get("succession_binding"))
    return None


def thread_publication_matches(thread_id, prior, scope):
    """与正式load共享原指针条件，调用者必须先读取真实前驱记录，函数不授写入权。"""
    return prior is not None and _succession_target(prior, scope) == thread_id


# LLM: 仅内存缓存条目，字节来自同次稳定文件指纹，不是精确Python堆占用或新的状态权威。
# 类用途: 保存线程快照、版本指纹及总预算核算用的原始字节数。
@dataclass(frozen=True)
class _CachedThread:
    fingerprint: tuple[int, int, int, int] | int
    thread: ConversationThread
    size_bytes: int = 0


@dataclass(frozen=True, slots=True)
class _StagedThreadOverlay:
    owner_root: Path
    path: Path
    thread_id: str
    base_revision: int
    payload: dict[str, Any]
    thread: ConversationThread
    needs_publish: bool


_THREAD_OVERLAYS: dict[str, _StagedThreadOverlay] = {}
_ACTIVE_TURN_LANES: dict[str, int] = {}


def _thread_path_key(path: Path) -> str:
    return os.path.abspath(os.fspath(path))


# 函数用途: 这条会话有没有本回合里暂存、还没写进库的展示。
def has_thread_overlay(path: Path) -> bool:
    return _thread_path_key(path) in _THREAD_OVERLAYS


@contextmanager
def _owner_kept_tx(path: Path, *, durable: bool = False, blocking: bool = True):
    split = extract_user_owner_root(path.parts)
    if split is None or not (kept_files.is_writable_process() or kept_files.is_enabled(split[0], scope="user")):
        yield
        return
    ref = kept_files.resolve_kept_path(path)
    with _kept_write_in_time(ref, None, blocking=blocking, durable=durable):
        with kept_files.transaction(split[0], scope="user", durable=durable, wait_ms=None if blocking else 0) as conn:
            yield conn


@contextmanager
def _binding_write_scope(storage, thread_paths=(), *, claim=None, bindings=True, blocking=True):
    bound_paths = (storage.bindings_path, storage.user_latest_path) if bindings else ()
    paths = (*sorted(thread_paths), *bound_paths)
    if not all(kept_files.will_use_kept(path) for path in paths):
        yield False
        return
    with ExitStack() as held:
        for path in paths:
            held.enter_context(locked_file_transition(path, blocking=blocking))
        if claim is not None:
            held.enter_context(locked_file_transition(claim, blocking=blocking))
        with _owner_kept_tx(paths[0], blocking=blocking):
            yield True


def _resolve_store_threads(store: object) -> tuple[ConversationStorage | None, ThreadStore | None]:
    from .store import ConversationStore

    if isinstance(store, ThreadStore):
        return store.storage, store
    if isinstance(store, ConversationStore):
        return store.storage, store.threads
    return None, None


def enter_thread_turn_lane(store: object, thread_id: str) -> None:
    storage, _ = _resolve_store_threads(store)
    selected = str(thread_id or "").strip()
    if storage is None or not selected:
        return
    key = _thread_path_key(storage.thread_path(selected))
    _ACTIVE_TURN_LANES[key] = _ACTIVE_TURN_LANES.get(key, 0) + 1


def exit_thread_turn_lane(store: object, thread_id: str) -> None:
    storage, _ = _resolve_store_threads(store)
    selected = str(thread_id or "").strip()
    if storage is None or not selected:
        return
    key = _thread_path_key(storage.thread_path(selected))
    remaining = _ACTIVE_TURN_LANES.get(key, 0) - 1
    if remaining > 0:
        _ACTIVE_TURN_LANES[key] = remaining
    else:
        _ACTIVE_TURN_LANES.pop(key, None)


def _is_thread_lane_active(path_key: str) -> bool:
    return _ACTIVE_TURN_LANES.get(path_key, 0) > 0


@contextmanager
def coalesced_thread_closeout_tx(store: object, thread_id: str):
    storage, threads = _resolve_store_threads(store)
    if storage is None:
        yield None
        return
    path = storage.thread_path(thread_id)
    if _thread_path_key(path) not in _THREAD_OVERLAYS:
        yield None
        return
    with locked_json_path(path):
        @contextmanager
        def under_claim_lock():
            # 通用 claim 更新只在取得原认领锁后进入 commit_scope。
            with _owner_kept_tx(path):
                flush_staged_thread_path(path, threads_store=threads, thread_locked=True)
                yield

        try:
            yield under_claim_lock
        finally:
            # 没有待写 claim（例如仍在执行或已经收尾）也要独立交清本回合会话字段。
            flush_staged_thread_path(path, threads_store=threads, thread_locked=True)


def flush_staged_thread_path(path: Path, *, threads_store: ThreadStore | None = None, thread_locked: bool = False) -> bool:
    path_key = _thread_path_key(path)
    if path_key not in _THREAD_OVERLAYS:
        return False
    ref = kept_files.active_ref(path)
    if ref is None:
        _THREAD_OVERLAYS.pop(path_key, None)
        return False
    with nullcontext() if thread_locked else locked_json_path(path):
        overlay = _THREAD_OVERLAYS.get(path_key)
        if overlay is None:
            return False
        try:
            st = kept_files.stat(path)
        except FileNotFoundError:  # absent: canonical thread deleted before deferred overlay flush
            _THREAD_OVERLAYS.pop(path_key, None)
            _drop_cached_thread(path)
            return False
        if st.revision != overlay.base_revision:
            _THREAD_OVERLAYS.pop(path_key, None)
            return False
        encoded = json.dumps(overlay.payload, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
        with _owner_kept_tx(path):
            from .thread_read_index import publish_thread

            dir_before = _stamp(path.parent)
            _mark_gateway_request_started()
            new_rev = kept_files.write(path, encoded, durable=False)
            def committed():
                if _THREAD_OVERLAYS.get(path_key) is overlay:
                    _THREAD_OVERLAYS.pop(path_key)
                _store_cached_thread_version(path, new_rev, len(encoded), overlay.thread)

            kept_files.after_commit(ref.root, committed, scope="user")
            target_store = threads_store if threads_store is not None else ThreadStore(ConversationStorage(path.parent.parent, initialize=False))
            publish_thread(target_store, path, source_before=dir_before)
        return True


def flush_thread_overlay(store: object, thread_id: str) -> bool:
    storage, threads = _resolve_store_threads(store)
    selected = str(thread_id or "").strip()
    if storage is None or not selected:
        return False
    return flush_staged_thread_path(storage.thread_path(selected), threads_store=threads)


def _drop_thread_overlay(path: Path) -> None:
    _THREAD_OVERLAYS.pop(_thread_path_key(path), None)


_THREAD_RECORD_CACHE: ShardedByteBudgetCache = ShardedByteBudgetCache(
    "thread_records",
    shard_count=_THREAD_RECORD_CACHE_SHARDS_COUNT,
    max_entries=lambda: _THREAD_RECORD_CACHE_MAX_ENTRIES_COUNT,
    max_bytes=lambda: derived_cache_budget_bytes(
        _THREAD_RECORD_CACHE_BUDGET_PERCENT / 100.0,
        floor_bytes=_THREAD_CACHE_MAX_TOTAL_BYTES,
        ceiling_bytes=_THREAD_RECORD_CACHE_MAX_BYTES,
    ),
    max_entry_bytes=lambda: _THREAD_RECORD_CACHE_MAX_RECORD_BYTES,
)
# T6-04：分片缓存直接读 _THREAD_RECORD_CACHE.total_bytes，热路径不再为同步这个值逐片取 16 把锁。
# 线程记录只读缓存当前累计估算字节数，只在测试替换成普通 OrderedDict 的回退路径上维护。
_THREAD_RECORD_CACHE_TOTAL_BYTES: int = 0

# 精确绑定热读只保存请求过的键；不把整个历史绑定表常驻内存。
_BINDING_LOOKUP_CACHE_MAX_ENTRIES = 4096
# 单条会话绑定的缓存体积上界，超出时直接读取权威记录。
_BINDING_LOOKUP_CACHE_MAX_ENTRY_BYTES = 8192
_BINDING_LOOKUP_CACHE: OrderedDict[tuple[str, str], tuple[tuple[int, int, int, int] | int, str]] = OrderedDict()
_BINDING_LOOKUP_CACHE_LOCK = threading.Lock()


def _update_locked_kept_row(path, updater):
    """原路径锁及同一 owner 写事务已持有。使用相同解码、代次门和序列化，不再重取锁。"""
    from ..common.json_io import (
        check_io_deadline,
        write_private_json_file_atomic_no_newline_unlocked,
    )
    from ..gateway_parts.io import (
        _read_json_dict_unlocked_report,
        _serialized_matches,
        gateway_cleanup_deadline,
    )

    deadline = gateway_cleanup_deadline()
    check_io_deadline(deadline)
    data, readable, raw, version = _read_json_dict_unlocked_report(path)
    if not readable and version is not None:
        raise DataCorruptionError("unreadable conversation row: retained_rows=1")
    require_schema_generation(data)
    updated = updater(data, version is not None)
    require_schema_generation(updated)
    if not readable or not _serialized_matches(updated, raw):
        _mark_gateway_request_started()
        write_private_json_file_atomic_no_newline_unlocked(path, updated, deadline=deadline)
    return updated


def _binding_version_token(path: Path) -> tuple[int, int, int, int] | int | None:
    if kept_files.active_ref(path) is not None:
        try:
            return kept_files.lookup_version(path)
        except FileNotFoundError:  # absent: kept binding index not yet created
            return None
    return _private_regular_file_fingerprint(path)


def _private_regular_file_fingerprint(path: Path) -> tuple[int, int, int, int] | None:
    try:
        info = path.lstat()
    except OSError:  # absent: 绑定索引文件不存在或不可访问时退回原子写入
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return None
    if os.name == "posix":
        if stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.geteuid():
            return None
    return (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _evict_binding_cache_for_path(path_str: str) -> None:
    with _BINDING_LOOKUP_CACHE_LOCK:
        for key in [item for item in _BINDING_LOOKUP_CACHE if item[0] == path_str]:
            _BINDING_LOOKUP_CACHE.pop(key, None)


# 进程内 threads_dir 非展示变更追踪（有界 LRU），防止并发创建/删除/排序修改混入纯展示目录戳转移。
_DIR_MUTATION_MAX_DIRS = 4096
_DIR_MUTATION_LOCK = threading.Lock()
_DIR_MUTATION_STATE: OrderedDict[str, list[int]] = OrderedDict()


def _dir_mutation_key(threads_dir: Path) -> str:
    return str(_resolve_root_path(threads_dir, strict=False))


def _evict_idle_dir_mutation_roots() -> None:
    if len(_DIR_MUTATION_STATE) <= _DIR_MUTATION_MAX_DIRS:
        return
    for key in list(_DIR_MUTATION_STATE):
        if len(_DIR_MUTATION_STATE) <= _DIR_MUTATION_MAX_DIRS:
            break
        if _DIR_MUTATION_STATE[key][0] == 0:
            _DIR_MUTATION_STATE.pop(key, None)


def _enter_non_display_mutation(root_key: str) -> None:
    clear_display_dir_transitions_key(root_key)
    with _DIR_MUTATION_LOCK:
        state = _DIR_MUTATION_STATE.get(root_key)
        if state is None:
            state = [0, 0]
            _DIR_MUTATION_STATE[root_key] = state
        _DIR_MUTATION_STATE.move_to_end(root_key)
        state[0] += 1
        state[1] += 1
        _evict_idle_dir_mutation_roots()


def _exit_non_display_mutation(root_key: str, *, mutated: bool = True) -> None:
    if mutated:
        clear_display_dir_transitions_key(root_key)
    with _DIR_MUTATION_LOCK:
        state = _DIR_MUTATION_STATE.get(root_key)
        if state is None:
            return
        state[0] = max(0, state[0] - 1)
        if mutated:
            state[1] += 1
        _DIR_MUTATION_STATE.move_to_end(root_key)
        _evict_idle_dir_mutation_roots()


def _snapshot_dir_mutation(root_key: str) -> tuple[int, int]:
    with _DIR_MUTATION_LOCK:
        state = _DIR_MUTATION_STATE.get(root_key)
        if state is None:
            return 0, 0
        _DIR_MUTATION_STATE.move_to_end(root_key)
        return state[0], state[1]


def _bump_dir_mutation_seq(root_key: str) -> None:
    clear_display_dir_transitions_key(root_key)
    with _DIR_MUTATION_LOCK:
        state = _DIR_MUTATION_STATE.get(root_key)
        if state is None:
            state = [0, 0]
            _DIR_MUTATION_STATE[root_key] = state
        state[1] += 1
        _DIR_MUTATION_STATE.move_to_end(root_key)
        _evict_idle_dir_mutation_roots()



# LLM: canonical线程来自JSON：精确内置容器递归复制、标量共享，非JSON扩展保留通用deepcopy，不把浅副本当隔离。
# 函数用途: 低开销复制线程的嵌套元数据，避免对每个JSON标量重复通用类型分派。
def _clone_thread_value(value):
    kind = type(value)
    if kind in (str, int, float, bool, type(None)):
        return value
    if kind is dict:
        return {key: _clone_thread_value(item) for key, item in value.items()}
    if kind is list:
        return [_clone_thread_value(item) for item in value]
    if kind is tuple:
        return tuple(_clone_thread_value(item) for item in value)
    return copy.deepcopy(value)


# LLM: frozen线程仍含可变成员；缓存出入均复制全部嵌套可变容器，空字典也新建，不能共享调用者对象。
# 函数用途: 克隆线程快照，隔离摘要证据、设置、诊断、宿主通知和会话方法账本。
def _clone_cached_thread(thread: ConversationThread) -> ConversationThread:
    return replace(
        thread,
        compact_operation_evidence=_clone_thread_value(thread.compact_operation_evidence) if thread.compact_operation_evidence else {},
        provider_context_observation=_clone_thread_value(thread.provider_context_observation) if thread.provider_context_observation else {},
        model_context_usage=_clone_thread_value(thread.model_context_usage) if thread.model_context_usage else {},
        learning_source=_clone_thread_value(thread.learning_source) if thread.learning_source else {},
        metadata=_clone_thread_value(thread.metadata) if thread.metadata else {},
        decision_settings=_clone_thread_value(thread.decision_settings) if thread.decision_settings else {},
        model_metrics=_clone_thread_value(thread.model_metrics) if thread.model_metrics else {},
        pending_host_notices=_clone_thread_value(thread.pending_host_notices),
        conversation_methods=_clone_thread_value(thread.conversation_methods),
    )


# LLM: 默认使用分片字节预算缓存；测试把 _THREAD_RECORD_CACHE 替换为普通 OrderedDict / NoValues 时，
#   完整保留原 _THREAD_RECORD_CACHE_LOCK 路径与精确 LRU / O(1) 字节累计语义。
# 函数用途: 保存独立线程快照，按字节与条目双预算淘汰旧记录并同步累计估算字节数。
def _store_cached_thread_version(
    path: Path,
    version: tuple[int, int, int, int] | int | None,
    size_bytes: int,
    thread: ConversationThread,
) -> None:
    global _THREAD_RECORD_CACHE_TOTAL_BYTES
    cache = _THREAD_RECORD_CACHE
    if version is None or size_bytes > _THREAD_RECORD_CACHE_MAX_RECORD_BYTES:
        if (isinstance(cache, ShardedByteBudgetCache) and version is not None
                and _THREAD_RECORD_CACHE_MAX_RECORD_BYTES > 0):
            cache.put(str(path), None, size_bytes=size_bytes)
        else:
            _drop_cached_thread(path)
        return
    snapshot = _clone_cached_thread(thread)
    key = str(path)
    entry = _CachedThread(version, snapshot, size_bytes)
    if isinstance(cache, ShardedByteBudgetCache):
        cache.put(key, entry, size_bytes=size_bytes)
        return
    with _THREAD_RECORD_CACHE_LOCK:
        if not cache:
            _THREAD_RECORD_CACHE_TOTAL_BYTES = 0
        previous = cache.pop(key, None)
        if previous is not None:
            _THREAD_RECORD_CACHE_TOTAL_BYTES -= previous.size_bytes
        cache[key] = entry
        _THREAD_RECORD_CACHE_TOTAL_BYTES += size_bytes
        while cache and (
            len(cache) > _THREAD_RECORD_CACHE_MAX_ENTRIES_COUNT
            or _THREAD_RECORD_CACHE_TOTAL_BYTES > _THREAD_CACHE_MAX_TOTAL_BYTES
        ):
            _key, removed = cache.popitem(last=False)
            _THREAD_RECORD_CACHE_TOTAL_BYTES -= removed.size_bytes


def _store_cached_thread(
    path: Path, fingerprint: tuple[int, int, int, int] | None, thread: ConversationThread,
) -> None:
    _store_cached_thread_version(
        path,
        fingerprint,
        0 if fingerprint is None else fingerprint[1],
        thread,
    )


# LLM: 写入、超大记录、空记录与读取失败都丢弃旧投影；同锁或分片扣除实际移除的字节，不更改原错误。
# 函数用途: 幂等移除指定路径的线程缓存条目并维护累计字节数。
def _drop_cached_thread(path: Path) -> None:
    global _THREAD_RECORD_CACHE_TOTAL_BYTES
    key = str(path)
    cache = _THREAD_RECORD_CACHE
    if isinstance(cache, ShardedByteBudgetCache):
        cache.pop(key, None)
        return
    with _THREAD_RECORD_CACHE_LOCK:
        previous = cache.pop(key, None)
        if previous is not None:
            _THREAD_RECORD_CACHE_TOTAL_BYTES -= previous.size_bytes


# LLM: 仅清理进程内投影并归零字节总额；不删除任何 canonical 线程或改变读取错误合同。
# 函数用途: 清空线程缓存时同步归零预算，供缓存生命周期和测试使用。
def _clear_cached_threads() -> None:
    global _THREAD_RECORD_CACHE_TOTAL_BYTES
    _THREAD_OVERLAYS.clear()
    cache = _THREAD_RECORD_CACHE
    if isinstance(cache, ShardedByteBudgetCache):
        cache.clear()
        _THREAD_RECORD_CACHE_TOTAL_BYTES = 0
        return
    with _THREAD_RECORD_CACHE_LOCK:
        cache.clear()
        _THREAD_RECORD_CACHE_TOTAL_BYTES = 0


# 函数用途: 磁盘或这个人的库读不出这条会话时，给出跟读坏文件一样的结构化错误，由调用方按「暂时读不到」处理，不当成会话不存在。
def _thread_storage_error(exc: BaseException, thread_id: str, key: str) -> dict[str, Any]:
    return {**runtime_error_report(exc, context="conversation.thread.read"), "thread_id": thread_id, "path": key}


# LLM: 默认克隆保持公开隔离；clone=False仅供模块内只读筛选排序，返回前必须克隆最终切片，错误及磁盘校验不变。
# 函数用途: 读取稳定线程快照，内部列表扫描可避免对不会返回的线程深拷贝。
def _read_thread_record_report(
    path: Path, *, thread_id: str = "", clone: bool = True, use_cache: bool = True,
) -> tuple[ConversationThread | None, dict[str, Any] | None]:
    actual_thread_id = str(thread_id or path.stem)
    key = str(path)
    if kept_read_active(path):
        path_key = _thread_path_key(path)
        # 回滚后同一版号会再用。事务内的读不能发布快照或丢弃回合中已有的展示。
        ref = kept_files.resolve_kept_path(path)
        writing = kept_files.open_transaction(kept_files.db_path_for_root(ref.root, "user")) is not None
        use_cache = use_cache and not writing
        if use_cache:
            overlay = _THREAD_OVERLAYS.get(path_key)
            cache = _THREAD_RECORD_CACHE
            if isinstance(cache, ShardedByteBudgetCache):
                cached = cache.get(key)
            else:
                with _THREAD_RECORD_CACHE_LOCK:
                    cached = cache.get(key)
                    if cached is not None:
                        cache.move_to_end(key)
            # 没有可复用的正文时，直接连版本一起读。步内旧戳无权丢弃别人刚暂存的展示。
            if overlay is not None or cached is not None:
                try:
                    st = kept_files.record_look(ref, lambda: kept_files.stat(path))
                except FileNotFoundError:  # absent: 库中已经没有这条会话，清掉展示和缓存
                    _drop_thread_overlay(path)
                    _drop_cached_thread(path)
                    return None, None
                except (OSError, sqlite3.Error) as exc:
                    return None, _thread_storage_error(exc, actual_thread_id, key)
                if overlay is not None:
                    if overlay.base_revision == st.revision and overlay.thread_id == actual_thread_id:
                        return (_clone_cached_thread(overlay.thread) if clone else overlay.thread), None
                elif (cached.fingerprint == st.revision and cached.thread.thread_id == actual_thread_id
                      and st.st_size <= _THREAD_RECORD_CACHE_MAX_RECORD_BYTES):
                    return (_clone_cached_thread(cached.thread) if clone else cached.thread), None
        try:
            found = kept_files.read_with_stat(path)
        except (OSError, sqlite3.Error) as exc:
            return None, _thread_storage_error(exc, actual_thread_id, key)
        if found is None:
            if not writing:
                _drop_thread_overlay(path)
            _drop_cached_thread(path)
            return None, None
        raw_bytes, found_st = found
        if use_cache:
            step_looks.forget_records(ref.family.name)
            kept_files.record_look(ref, lambda: found_st)
        overlay = _THREAD_OVERLAYS.get(path_key)
        if overlay is not None and overlay.base_revision != found_st.revision:
            if not writing:
                _THREAD_OVERLAYS.pop(path_key, None)
            overlay = None
        if overlay is not None and overlay.thread_id == actual_thread_id:
            return (_clone_cached_thread(overlay.thread) if clone else overlay.thread), None
        try:
            payload = json.loads(raw_bytes.decode("utf-8"))
            if not isinstance(payload, dict):
                raise DataCorruptionError(f"{path.name} is {type(payload).__name__}, expected object")
            if not payload:
                _drop_cached_thread(path)
                return None, None
            thread = ConversationThread.from_dict(payload)
            if not thread.thread_id or thread.thread_id != actual_thread_id:
                raise DataCorruptionError(f"conversation thread identity is invalid: {actual_thread_id}")
        except (DataCorruptionError, UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            _drop_cached_thread(path)
            report = runtime_error_report(exc, context="conversation.thread.read")
            report["thread_id"] = actual_thread_id
            report["path"] = key
            return None, report
        if not use_cache:
            return thread, None
        _store_cached_thread_version(path, found_st.revision, found_st.st_size, thread)
        if found_st.st_size <= _THREAD_RECORD_CACHE_MAX_RECORD_BYTES:
            return (_clone_cached_thread(thread) if clone else thread), None
        return thread, None

    before_fp = _file_fingerprint(path) if use_cache else None
    cached_thread: ConversationThread | None = None
    if use_cache and before_fp is not None and before_fp[1] <= _THREAD_RECORD_CACHE_MAX_RECORD_BYTES:
        cache = _THREAD_RECORD_CACHE
        if isinstance(cache, ShardedByteBudgetCache):
            cached = cache.get(key)
            if cached is not None and cached.fingerprint == before_fp and cached.thread.thread_id == actual_thread_id:
                cached_thread = cached.thread
        else:
            with _THREAD_RECORD_CACHE_LOCK:
                cached = cache.get(key)
                if cached is not None and cached.fingerprint == before_fp and cached.thread.thread_id == actual_thread_id:
                    cache.move_to_end(key)
                    cached_thread = cached.thread
    if cached_thread is not None:
        return (_clone_cached_thread(cached_thread) if clone else cached_thread), None
    payload, error = read_json_object_report(path, context="conversation.thread.read")
    if error is not None:
        _drop_cached_thread(path)
        error["thread_id"] = actual_thread_id
        return None, error
    if not payload:
        _drop_cached_thread(path)
        return None, None
    try:
        thread = ConversationThread.from_dict(payload)
        if not thread.thread_id or thread.thread_id != actual_thread_id:
            raise DataCorruptionError(f"conversation thread identity is invalid: {actual_thread_id}")
        if not use_cache:
            return thread, None
        after_fp = _file_fingerprint(path)
        if (before_fp is not None and after_fp == before_fp
                and before_fp[1] <= _THREAD_RECORD_CACHE_MAX_RECORD_BYTES):
            _store_cached_thread(path, after_fp, thread)
            return (_clone_cached_thread(thread) if clone else thread), None
        if before_fp is not None and after_fp == before_fp:
            _store_cached_thread(path, after_fp, thread)
        else:
            _drop_cached_thread(path)
        return thread, None
    except (DataCorruptionError, KeyError, TypeError, ValueError) as exc:
        _drop_cached_thread(path)
        report = runtime_error_report(exc, context="conversation.thread.read")
        report["thread_id"] = actual_thread_id
        report["path"] = key
        return None, report


# LLM: 只校验当前原子事务的选择变化，不提供授权、采用或重试；元数据/Compact 普通更新保持选择事实原样。
# 函数用途: 阻止旧模型版本覆盖新选择，保证引用、来源和最近显式覆盖事实在同次线程写入中前进。
def _validate_model_selection_update(previous: ConversationThread, updated: ConversationThread) -> None:
    fields = ("model_profile_id", "model_selection_revision", "model_selection_source", "model_selection_last_explicit_revision")
    if all(getattr(previous, name) == getattr(updated, name) for name in fields):
        return
    if updated.model_selection_revision != previous.model_selection_revision + 1:
        raise DataCorruptionError("会话模型选择版本必须从当前版本前进一步")
    expected_explicit = (updated.model_selection_revision if updated.model_selection_source == "explicit"
                         else previous.model_selection_last_explicit_revision)
    if updated.model_selection_last_explicit_revision != expected_explicit:
        raise DataCorruptionError("会话模型选择不能改写已发生的显式覆盖事实")
    if updated.model_selection_source in {"default", "inherited"} and previous.model_profile_id:
        raise DataCorruptionError("已有模型选择不能重新声明为初始绑定")


# LLM: 存储命令可能收到列表或元组，必须先规范化再比较准确线程作用域，防止序列化形状伪造任务谱系变化。
# 函数用途: 将会话运行根目录整理成有序、去空、去重的不可变列表。
def normalized_runtime_workspace_roots(value: object) -> tuple[str, ...]:
    items = value if isinstance(value, (list, tuple)) else ()
    return tuple(dict.fromkeys(str(item).strip() for item in items if str(item or "").strip()))


# LLM: store_threads 的持久化合同：按通道、会话和用户生成原有精确索引键，保持分隔符和顺序；修改须同步本领域调用方与存储回归。
# 函数用途: 按通道、会话和用户生成原有精确索引键，保持分隔符和顺序。
def _binding_key(channel: str, conversation_id: str, user_id: str) -> str:
    return "\x1f".join([str(channel), str(conversation_id), str(user_id)])


# 函数用途: 核对行名、本人目录和发表状态，拒绝靠缺字段或类型转换拼出地址。
def _published_bindings(threads, owner_id, home, name, raw):
    data = json.loads(raw.decode('utf-8'))
    if not isinstance(data, dict):
        raise ValueError('会话不是对象')
    if not data.get('channel_bindings'):
        return
    tid = data.get('thread_id')
    if (not is_opaque_id(tid, kind='thread_id') or name != tid + '.json'
            or data.get('owner_id') != owner_id or data.get('owner_home') != home):
        raise ValueError('会话编号或归属不符')
    thread = ConversationThread.from_dict(data)
    if _thread_predecessor(thread) is not None:
        published, error = threads.load_report_uncached(tid)
        if error or published != thread:
            raise ValueError('新会话未发表')
    for row in data['channel_bindings']:
        if not isinstance(row, dict) or row.get('thread_id') != tid:
            continue
        parts = row.get('channel'), row.get('channel_conversation_id'), row.get('channel_user_id')
        stamp = row.get('last_active_at')
        if (all(isinstance(part, str) and '\x1f' not in part for part in parts)
                and parts[0] and any(parts[1:]) and type(stamp) in (int, float) and math.isfinite(stamp)):
            yield _binding_key(*parts), stamp, tid


# 函数用途: 一条有范围的查询逐行读压缩正文，按绑定的活跃时间取最新，同一时刻指向不同会话就不猜。
def _scan_bindings(threads, ref, owner_id):
    prefix = ref.key_prefix
    sql = ('SELECT key, body, (SELECT changes FROM kept_families WHERE family=?) '
           'FROM kept_files WHERE family=?')
    params = (ref.family.name, ref.family.name)
    if prefix:
        sql += ' AND key>=? AND key<?'
        params += (prefix, prefix[:-1] + chr(ord(prefix[-1]) + 1))
    winners, changes = {}, None
    with kept_files.read_connection(ref.root, scope='user') as conn, closing(conn.execute(sql, params)) as rows:
        for key, body, changes in rows:
            try:
                if not isinstance(body, bytes):
                    raise ValueError('会话正文不是字节串')
                name = key[len(prefix):]
                for entry, stamp, tid in _published_bindings(threads, owner_id, str(ref.root), name, ref.family.plain(body)):
                    prior = winners.get(entry)
                    if prior is None or stamp > prior[0]:
                        winners[entry] = stamp, tid
                    elif stamp == prior[0] and tid != prior[1]:
                        winners[entry] = stamp, None
            # keep: BINDING_REBUILD_SKIPPED 记录坏行的路径和原因，保留原行并继续核对其余会话。
            except (DataCorruptionError, ValueError, TypeError, KeyError, OverflowError, RecursionError) as exc:
                logger.warning('BINDING_REBUILD_SKIPPED home=%s key=%s error=%s', ref.root, key, exc)
    return {key: tid for key, (_, tid) in winners.items() if tid}, changes


# 函数用途: 扫描不持写锁，提交前在原事务里复核会话代次和索引，绝不覆盖同时建好的绑定。
def _rebuild_bindings(threads, error):
    path = threads.storage.bindings_path
    directory = threads.storage.threads_dir
    ref = resolve_kept_dir_ref(directory)
    if (ref is None or not kept_files.is_writable_process() or kept_files.current_readonly_probe_connection(ref.root)[0]
            or error and error['error_type'] not in ('JSONDecodeError', 'UnicodeDecodeError', 'DataCorruptionError')):
        return {}, error
    owner_id = ref.root.relative_to(next(parent for parent in ref.root.parents if parent.name == 'owners')).as_posix()
    mapping, changes = _scan_bindings(threads, ref, owner_id)
    if changes is None:
        return {}, error
    with kept_files.transaction(ref.root, scope='user'):
        if kept_files.exists(path):
            current, issue = read_json_object_report(path, context='conversation.bindings.read')
            if not issue or not error or issue['error_type'] != error['error_type']:
                return current, issue
        if kept_files.change_token(directory) != changes:
            raise BlockingIOError(f'重建绑定时会话有变动，未写入，请重新读取 {path}')
        kept_files.write(path, json.dumps(mapping, ensure_ascii=False, sort_keys=True).encode('utf-8'))
        kept_files.after_commit(ref.root, lambda: _evict_binding_cache_for_path(str(path)), scope='user')
    logger.warning('CHANNEL_BINDINGS_REBUILT path=%s entries=%d reason=%s',
                   path, len(mapping), error['error_type'] if error else 'missing')
    return mapping, None


# LLM: store_threads 的持久化合同：从请求构造通道绑定记录，不写索引或改变已有会话；修改须同步本领域调用方与存储回归。
# 函数用途: 从请求构造通道绑定记录，不写索引或改变已有会话。
def _channel_binding(thread_id: str, current: float, kwargs: dict) -> ChannelBinding:
    return ChannelBinding(
        channel=kwargs.get("channel", ""),
        channel_conversation_id=kwargs.get("channel_conversation_id", ""),
        channel_user_id=kwargs.get("channel_user_id", ""),
        canonical_user_id=kwargs.get("canonical_user_id", ""),
        thread_id=thread_id,
        last_active_at=current,
    )


# LLM: store_threads 的持久化合同：仅替换身份相同的绑定，保留其它通道连接；修改须同步本领域调用方与存储回归。
# 函数用途: 仅替换身份相同的绑定，保留其它通道连接。
def _replace_binding(
    thread: ConversationThread, binding: ChannelBinding
) -> tuple[ChannelBinding, ...]:
    key = _binding_key(binding.channel, binding.channel_conversation_id, binding.channel_user_id)
    old = (
        item
        for item in thread.channel_bindings
        if _binding_key(item.channel, item.channel_conversation_id, item.channel_user_id) != key
    )
    return (*old, binding)


# LLM: 原JSON锁内重验才归档；已隔离的普通缺失可重绑，身份/权限/链接仍拒绝，兄弟已修复绑定则返回False重读。
# 函数用途: 保存确认不可解析的坏记录及锁，不让迟到错误隔离刚修好的绑定索引。
def _quarantine_thread_resolution_error(store, error, *, blocking=True):
    context, thread_id = error.get("context"), error.get("thread_id")
    if context == "conversation.thread.read" and thread_id:
        path = store.storage.thread_path(thread_id)
        archive = store.storage.threads_dir / LEDGER_ARCHIVE_DIR
    elif context == "conversation.bindings.read":
        path = store.storage.bindings_path
        archive = path.parent / LEDGER_ARCHIVE_DIR
    else:
        raise DataCorruptionError(str(error))
    with locked_json_path(path, **({} if blocking else {"blocking": False})):
        _, current_error = read_json_object_report(path, context=context)
        if current_error is None and context == "conversation.bindings.read":
            return False
        is_kept = kept_files.active_ref(path) is not None
        present = kept_files.exists(path) if is_kept else (path.exists() or path.is_symlink())
        if current_error is None and not present:
            _drop_thread_overlay(path)
            _drop_cached_thread(path)
            return True
        if ((not is_kept and path.is_symlink()) or current_error is None
                or current_error.get("error_type") not in {"JSONDecodeError", "UnicodeDecodeError", "DataCorruptionError"}):
            raise DataCorruptionError(str(error))
        if context == "conversation.thread.read":
            root_key = store._dir_key() if isinstance(store, ThreadStore) else _dir_mutation_key(store.storage.threads_dir)
            _enter_non_display_mutation(root_key)
            try:
                archived = archive_ledger_file(path, archive)
            finally:
                _exit_non_display_mutation(root_key, mutated=True)
        else:
            archived = archive_ledger_file(path, archive)
            _evict_binding_cache_for_path(str(path))
        if not archived:
            raise DataCorruptionError(str(error))
        _drop_thread_overlay(path)
        _drop_cached_thread(path)
        logger.warning("THREAD_RECORD_QUARANTINED thread=%s path=%s", thread_id or "-", path)
        return True


# 函数用途: 这个会话的正文文件在不在；路径不安全就拒绝。
def _transcript_there(path: Path, thread_id: str) -> bool:
    try:
        hot = path.lstat()
    except FileNotFoundError:  # absent: 新会话还没有正文文件，按没有正文处理
        hot = None
    if hot is not None and not stat.S_ISREG(hot.st_mode) or step_looks.kind(path.with_suffix(".manifest.json")) == stat.S_IFLNK:
        raise DataCorruptionError(f"conversation transcript backing path is invalid: {thread_id}")
    return hot is not None


# LLM: bound/latest共用；每候选至多两次不跟随链接的stat，无正文读取；悬链拒绝而非删除，新空线程仍可无正文。
#   “正文丢了”会让人换到一个新会话：这一步里记住的“没有”可能是别的线程写第一句以前看的，下这个结论前现在再看一眼。
# 函数用途: 拒绝不安全的正文路径，过滤已丢历史正文的候选，不改旧记录。
def _usable_thread(store, thread):
    if thread is None:
        return False
    path = store.storage.message_path(thread.thread_id)
    key = "thread transcript", str(path)
    hot = step_looks.once(key, lambda: _transcript_there(path, thread.thread_id))
    if (not hot and (thread.compact_generation > 0 or thread.compacted_through_byte_offset > 0
                     or thread.compacted_through_message_id or thread.model_context_usage)
            and not step_looks.look_again(key, lambda: _transcript_there(path, thread.thread_id))):
        logger.warning("THREAD_REBOUND_AFTER_DELETION old=%s reason=transcript_missing", thread.thread_id)
        return False
    return True


# LLM: C首次模型元数据仅显式blocking=False透传原锁链；删除/坏账只沿原_create绑定新线程，旧可读记录不改。
# LLM: 仅由同通道事务入口调用；已修复绑定只重读一次，bound/latest均过可用性校验，显式复用健康候选不变。
# 函数用途: 在短事务内查找、显式复用或创建会话并提交索引，不持有模型执行锁。
def _get_or_create_bound_thread(store, request: dict, *, blocking: bool = True, validate_existing=None,
                                precheck_existing=None, metadata_workspace_unbound: bool = False) -> ConversationThread:
    identity = {key: request.get(key, "") for key in ("channel", "channel_conversation_id", "channel_user_id")}
    existing, binding_error = store.resolve_report(**identity)
    had_binding_error = binding_error is not None
    if had_binding_error:
        if _quarantine_thread_resolution_error(store, binding_error, **({} if blocking else {"blocking": False})):
            recovered = store._create(request, **({} if blocking else {"blocking": False}))
            logger.warning("CONVERSATION_THREAD_REBOUND thread=%s reason=%s", recovered.thread_id, binding_error["context"])
            return recovered
        existing, binding_error = store.resolve_report(**identity)
        if binding_error is not None:
            raise DataCorruptionError(str(binding_error))
    bind_options = {} if blocking else {"blocking": False}
    if validate_existing is not None:
        bind_options["validate"] = validate_existing

    def reusable(thread):
        # 进入绑定前先筛掉不匹配的候选。转去新建时不会再进绑定锁，必须在此完成全部核验。
        if validate_existing is not None:
            (precheck_existing or validate_existing)(thread)
        if _usable_thread(store, thread):
            return True
        if precheck_existing is not None:
            validate_existing(thread)
        return False

    if existing is not None:
        if not reusable(existing):
            return store._create(request, **({} if blocking else {"blocking": False}))
        return store._bind_existing(existing.thread_id, request, **bind_options)
    latest = None
    if request.get("reuse_latest_for_user"):
        latest, latest_error = store.latest_for_user_report(request.get("canonical_user_id", ""))
        if latest_error is not None:
            _quarantine_thread_resolution_error(store, latest_error, **({} if blocking else {"blocking": False}))
            latest = None
    if latest is not None and reusable(latest):
        return store._bind_existing(latest.thread_id, request, **bind_options)
    options = {} if blocking else {"blocking": False}
    if metadata_workspace_unbound and not had_binding_error and not request.get("reuse_latest_for_user"):
        # resolve_report 遇到已删的线程可能返回空；规范绑定仍存在时不能签发首次绑定标记。
        bound_id, bound_error = store._read_binding_report(_binding_key(
            identity["channel"], identity["channel_conversation_id"], identity["channel_user_id"],
        ))
        if not bound_id and bound_error is None:
            options["metadata_workspace_unbound"] = True
    return store._create(request, **options)


def _normalized_workspace_key(value: str) -> str:
    if not value:
        return ""
    return str(_resolve_root_path(Path(value).expanduser(), strict=False))


def _thread_index_keys_preserved(previous: ConversationThread, updated: ConversationThread) -> bool:
    if _thread_predecessor(previous) is not None or _thread_predecessor(updated) is not None:
        return False
    if float(previous.updated_at or 0) != float(updated.updated_at or 0):
        return False
    if previous.workspace_root == updated.workspace_root:
        return True
    return _normalized_workspace_key(previous.workspace_root) == _normalized_workspace_key(updated.workspace_root)


def _is_display_only_thread_change(previous: ConversationThread, updated: ConversationThread) -> bool:
    stripped = replace(
        updated,
        model_context_usage=previous.model_context_usage,
        model_metrics=previous.model_metrics,
        provider_context_observation=previous.provider_context_observation,
    )
    if stripped == previous:
        return True
    if _METADATA_WORKSPACE_UNBOUND in previous.metadata and _METADATA_WORKSPACE_UNBOUND not in stripped.metadata:
        meta_without_marker = dict(previous.metadata)
        meta_without_marker.pop(_METADATA_WORKSPACE_UNBOUND, None)
        return stripped == replace(previous, metadata=meta_without_marker)
    return False


# LLM: 原文件事务内校验身份与选择版本；omit_empty 的已知字段清空时移除旧键，未知扩展仍保持原样。
#   由 ThreadStore.update_atomic 在原锁内调用；不读写独立状态，不让扩展合并复活已移除的会话方法。联测 store/commands。
# 函数用途: 校验并合并线程更新；拒绝迟到目录版本，模型选择时间仅随原选择版本提交。
# LLM: updater与B1公共修订/原回执合并同在canonical文件锁内；未接入插件的线程不增加元数据或改变旧写入规则。
# 函数用途: 合并原子线程更新并保住既有宿主CAS与插件幂等字段。
def _apply_thread_update(
    payload: dict,
    thread_id: str,
    updater: Callable,
    *,
    publish_index: bool = True,
    on_publish_decision: Callable[[bool, bool], None] | None = None,
) -> dict:
    thread = ConversationThread.from_dict(payload)
    if not thread.thread_id:
        raise DataCorruptionError(f"conversation thread is unreadable: {thread_id}")
    if thread.thread_id != thread_id:
        raise DataCorruptionError(f"conversation thread identity is invalid: {thread_id}")
    before = copy.deepcopy(thread.to_dict()) if "plugin_host_v2" in thread.metadata else None
    updated = updater(thread)
    if updated.thread_id != thread_id:
        raise DataCorruptionError(f"conversation thread updater changed identity: {thread_id}")
    _validate_model_selection_update(thread, updated)
    updated = _validate_workspace_update(thread, updated)
    is_display_only = _is_display_only_thread_change(thread, updated)
    updated = replace(updated, model_selection_selected_at=(
        now() if updated.model_selection_revision != thread.model_selection_revision else thread.model_selection_selected_at
    ))
    updated = _preserve_plugin_thread_state(before, updated)
    if on_publish_decision is not None:
        noop = updated == thread
        skip_publish = noop or (
            _thread_index_keys_preserved(thread, updated) and (not publish_index or is_display_only)
        )
        on_publish_decision(not skip_publish, noop)
    serialized = updated.to_dict()
    omitted = {item.name for item in fields(updated) if item.metadata.get("omit_empty") and item.name not in serialized}
    return {**{key: value for key, value in payload.items() if key not in omitted}, **serialized}


# LLM: 在原线程文件锁中统一守住目录CAS，兼容旧入口不显式递增的最新状态更新；不授权路径或新建索引。
# 函数用途: 拒绝回退/跳跃的目录修订，并为实际目录变化递增版本。
def _validate_workspace_update(previous: ConversationThread, updated: ConversationThread) -> ConversationThread:
    if updated.revision < previous.revision or updated.revision > previous.revision + 1:
        raise RuntimeError("WORKSPACE_REVISION_CONFLICT")
    fields = ("cwd", "workspace_root", "runtime_workspace_roots")
    changed = any(getattr(previous, name) != getattr(updated, name) for name in fields)
    if updated.revision == previous.revision and changed:
        updated = replace(updated, revision=previous.revision + 1)
    if _METADATA_WORKSPACE_UNBOUND in updated.metadata and (changed or not metadata_workspace_is_unbound(updated)):
        updated = _without_metadata_workspace_marker(updated)
    return updated


# 仅由真实的元数据线程创建入口签发，绑定工作区或登记真实用户活动后消费。
_METADATA_WORKSPACE_UNBOUND = "metadata_workspace_unbound"


def metadata_workspace_is_unbound(thread: ConversationThread) -> bool:
    metadata = getattr(thread, "metadata", None)
    return (
        isinstance(metadata, dict) and metadata.get(_METADATA_WORKSPACE_UNBOUND) is True
        and not (thread.cwd or thread.workspace_root or thread.runtime_workspace_roots or thread.workspace_task_id)
        and metadata.get("user_activity_generation", 0) == 0
        and not metadata.get("last_user_activity_request_id")
        and not (thread.compact_generation or thread.compacted_through_message_id
                 or thread.compacted_through_byte_offset or thread.model_context_usage)
    )


def _without_metadata_workspace_marker(thread: ConversationThread) -> ConversationThread:
    metadata = dict(thread.metadata)
    metadata.pop(_METADATA_WORKSPACE_UNBOUND, None)
    return replace(thread, metadata=metadata)


def _workspace_thread_for_binding(store, thread: ConversationThread) -> ConversationThread:
    if not metadata_workspace_is_unbound(thread):
        return thread
    messages = store.storage.message_path(thread.thread_id)
    for path in (messages, messages.with_suffix(".manifest.json")):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return _without_metadata_workspace_marker(thread)
        if not stat.S_ISREG(info.st_mode) or info.st_size:
            return _without_metadata_workspace_marker(thread)
    return thread


# LLM: 只对已登记插件状态启用且revision不得缺省；普通metadata替换保留来源/回执，实际变更单步推进原修订。
# 函数用途: 防止原宿主入口清除幂等回执或让旧插件修订继续有效。
def _preserve_plugin_thread_state(before: dict | None, updated: ConversationThread) -> ConversationThread:
    if before is None:
        return updated
    previous = before["metadata"]["plugin_host_v2"]
    current = updated.metadata.get("plugin_host_v2", previous)
    if not isinstance(previous, dict) or not isinstance(current, dict):
        raise DataCorruptionError("invalid plugin conversation state")
    for key in ("installation_ref", "workspace_ref"):
        if key in current and current[key] != previous.get(key):
            raise DataCorruptionError("plugin conversation source changed")
    old_receipts, new_receipts = previous.get("receipts", {}), current.get("receipts", {})
    if (not isinstance(old_receipts, dict) or not isinstance(new_receipts, dict)
            or any(key in new_receipts and new_receipts[key] != value for key, value in old_receipts.items())):
        raise DataCorruptionError("plugin conversation receipt changed")
    revision = previous.get("revision")
    if type(revision) is not int or revision < 1:
        raise DataCorruptionError("invalid plugin conversation revision")
    state = {**previous, **current, "receipts": {**old_receipts, **new_receipts},
             "revision": revision + (updated.to_dict() != before)}
    return replace(updated, metadata={**updated.metadata, "plugin_host_v2": state})


# LLM: 活动冲突仅表示旧闲置候选让位，不计模型失败；供原CAS与闲置维护做类型化处理。
# 类用途: 表示用户发言或同代闲置压缩已经完成。
class IdleCompactActivityChanged(RuntimeError):
    pass


# LLM: 原线程元数据与通道绑定唯一存储；身份校验与扩展合并在类外小函数，仍在同一文件锁内守住 CAS，不建立第二状态源。
# 类用途: 保存线程、目录与通道绑定，防止迟到更新回退模型/目录；默认模型只初始化新线程。
class ThreadStore:
    # LLM: /new 只创建空白线程并发表同owner/同绑定继任；不关闭TaskLink、Goal、子代理或托管进程。
    # 函数用途: 在原通道事务与线程原子写内继任，重复旧ID返回已发表的最新后继。
    def succeed(self, thread_id: str, *, title: str = "", binding: ChannelBinding | None = None, validate=None) -> ConversationThread:
        return _succeed_thread(self, thread_id, title=title, binding=binding, validate=validate)

    # LLM: 同一 ConversationStorage 与默认解析器由组装入口注入；构造不读写线程或通道索引。
    # 函数用途: 绑定线程文件目录和新会话模型来源，已有会话不会因构造重新选择模型。
    def __init__(
        self, storage: ConversationStorage, *, model_default: Callable[[], str] | None = None
    ) -> None:
        self.storage = storage
        self.model_default = model_default
        self._threads_dir_resolved_path = _resolve_root_path(storage.threads_dir, strict=False)
        self._threads_dir_resolved = str(self._threads_dir_resolved_path)
        self._read_index: Any = None

    def _dir_key(self) -> str:
        return self._threads_dir_resolved

    def _get_read_index(self):
        from . import thread_read_index

        cls = thread_read_index.ThreadReadIndex
        current = self._read_index
        if current is None or type(current) is not cls:
            current = cls(self, resolved_root=self._threads_dir_resolved_path)
            self._read_index = current
        return current

    # LLM: 创建无通道绑定的主线程，沿原原子创建钩子；上层负责授权，索引不会切走源会话。
    # 函数用途: 创建目录独立线程并冻结默认模型，不创建项目文件。
    def create(self, *, canonical_user_id: str = "", title: str = "", workspace_root: str = "",
               cwd: str = "", owner_id: str = "", owner_home: str = "",
               runtime_workspace_roots: tuple[str, ...] = ()) -> ConversationThread:
        return _create_workspace_thread(self, canonical_user_id=canonical_user_id, title=title,
            workspace_root=workspace_root, cwd=cwd, owner_id=owner_id, owner_home=owner_home,
            runtime_workspace_roots=runtime_workspace_roots)

    # LLM: 上层负责owner授权；此入口检查现存目录，在原锁内核目录revision，不修改其它线程或索引。
    # 函数用途: 同时切换cwd、workspace_root与运行根，迟到目录更新明确报冲突。
    def switch_workspace(self, thread_id: str, workspace_dir: str, *,
                         expected_revision: int | None = None) -> ConversationThread:
        return _switch_thread_workspace(self, thread_id, workspace_dir, expected_revision=expected_revision)

    def channel_transition(self, *, channel: str, channel_conversation_id: str, channel_user_id: str,
                           blocking: bool = True):
        """复用同一通道的原建档和继任锁，调用方可在锁内重新解析绑定。"""
        identity = _binding_key(channel, channel_conversation_id, channel_user_id)
        digest = hashlib.sha256(identity.encode()).hexdigest()
        kept_lock = self.storage.threads_dir / "transitions" / f"channel-{digest}.transition"
        target = kept_lock if kept_files.will_use_kept(kept_lock) else (self.storage.threads_dir / f".channel-{digest}")
        return locked_file_transition(target, blocking=blocking)

    # LLM: C首次模型元数据仅显式blocking=False透传原锁链；默认True不改调用形状、规范路径、创建/绑定次序或CAS。
    # LLM: 通道绑定的查找与创建共用短事务锁；不能与单文件索引锁同路径，不锁模型执行或串行不同会话。
    # 函数用途: 两个窗口首次同时打开同一 session 时只生成一个 thread，避免之后模型选择和消息各走一份。
    def get_or_create(self, request: dict, *, blocking: bool = True,
                      validate_existing: Callable[[ConversationThread], None] | None = None,
                      precheck_existing: Callable[[ConversationThread], None] | None = None,
                      metadata_workspace_unbound: bool = False) -> ConversationThread:
        options = {} if blocking else {"blocking": False}
        if validate_existing is not None:
            options["validate_existing"] = validate_existing
            options["precheck_existing"] = precheck_existing
        if metadata_workspace_unbound:
            options["metadata_workspace_unbound"] = True
        with self.channel_transition(channel=request.get("channel", ""),
                                     channel_conversation_id=request.get("channel_conversation_id", ""),
                                     channel_user_id=request.get("channel_user_id", ""), blocking=blocking):
            thread = _get_or_create_bound_thread(self, request, **options)
            validate = {} if validate_existing is None else {"validate": validate_existing}
            return self.adopt_verbose_default(thread, request, blocking=blocking, **validate)

    def bind_initial_workspace(self, thread_id: str, *, cwd: str, roots: tuple[str, ...],
                               validate: Callable[[ConversationThread], None]) -> ConversationThread:
        """冻结首次显式工作区，仅在同一线程锁内消费原生元数据凭据。"""
        def bind(latest):
            latest = _workspace_thread_for_binding(self, latest)
            validate(latest)
            if not metadata_workspace_is_unbound(latest):
                return latest
            return replace(latest, cwd=cwd, workspace_root=cwd, runtime_workspace_roots=roots)

        return self.update_atomic(thread_id, bind)

    # LLM: 此适配器保持精简；准确身份的创建及冲突检查属于 agent_thread_store，通道绑定存储不得吸收代理运行时策略。
    # 函数用途: 为一个确定的子代理运行创建或校验独立会话线程，不把它绑定成用户聊天会话。
    def ensure_agent(self, request: dict) -> ConversationThread:
        from .agent_thread_store import ensure_agent_thread_record

        return ensure_agent_thread_record(self, request)

    # LLM: store_threads 的持久化合同：读取精确通道绑定对应线程，延续忽略读取错误的便利接口；修改须同步本领域调用方与存储回归。
    # 函数用途: 读取精确通道绑定对应线程，延续忽略读取错误的便利接口。
    def resolve(
        self, *, channel: str, channel_conversation_id: str, channel_user_id: str
    ) -> ConversationThread | None:
        thread, _load_error = self.resolve_report(
            channel=channel,
            channel_conversation_id=channel_conversation_id,
            channel_user_id=channel_user_id,
        )
        return thread

    # LLM: store_threads 的持久化合同：通过绑定索引加载精确线程，同时返回索引或线程读取错误；修改须同步本领域调用方与存储回归。
    # 函数用途: 通过绑定索引加载精确线程并解析该绑定的后继；其它通道不跟随，坏链明确返回错误。
    def resolve_report(
        self,
        *,
        channel: str,
        channel_conversation_id: str,
        channel_user_id: str,
    ) -> tuple[ConversationThread | None, dict[str, Any] | None]:
        thread_id, error = self._read_binding_report(
            _binding_key(channel, channel_conversation_id, channel_user_id))
        if error is not None:
            return None, error
        thread, error = self.load_report(thread_id) if thread_id else (None, None)
        if error is None and thread is not None:
            scope = [channel, channel_user_id, channel_conversation_id]
            try:
                if _succession_target(thread, scope):
                    thread = self.require(resolve_thread_successor_chain(self, thread_id, binding=scope))
            except (ValueError, KeyError) as exc:
                return None, runtime_error_report(exc, context="conversation.thread.successor")
        return thread, error

    # LLM: store_threads 的持久化合同：按用户最近线程索引加载原记录，返回坏账而不猜测替代线程；修改须同步本领域调用方与存储回归。
    # 函数用途: 按用户最近线程索引加载原记录，返回坏账而不猜测替代线程。
    def latest_for_user_report(
        self, canonical_user_id: str
    ) -> tuple[ConversationThread | None, dict[str, Any] | None]:
        thread_id, error = self._read_index_entry_report(
            self.storage.user_latest_path,
            canonical_user_id,
            context="conversation.user_latest.read",
        )
        if error is not None:
            return None, error
        return self.load_report(thread_id) if thread_id else (None, None)

    # LLM: C首次模型元数据仅显式blocking=False透传原锁链；默认True不改调用形状、规范路径、创建/绑定次序或CAS。
    # LLM: 通道绑定更新必须原子合并到最新持久线程，防止迟到的适配请求回退压缩状态、任务索引或固定工作区。
    # initialize_workspace 仅补齐空目录，必须在同一原子更新中判断，不能覆盖并发绑定或既有执行目录。
    # 函数用途: 刷新通道与目录绑定并保留并发状态，只在实际改目录时前进目录修订。
    def bind_channel(self, request: dict, *, blocking: bool = True,
                     validate: Callable[[ConversationThread], None] | None = None) -> ConversationThread:
        thread_id = str(request.get("thread_id") or "")
        self.require(thread_id)
        current = now(request.get("now"))
        binding = _channel_binding(thread_id, current, request)
        requested_cwd = str(request.get("cwd") or "").strip()
        raw_runtime_roots = request.get("runtime_workspace_roots")
        requested_runtime_roots = tuple(
            str(item)
            for item in (raw_runtime_roots if isinstance(raw_runtime_roots, (list, tuple)) else [])
            if str(item or "").strip()
        )
        def apply(latest):
            # /dir 使用线程文件锁而非通道锁，提交前复核该锁内最新目录。
            if validate is not None:
                latest = _workspace_thread_for_binding(self, latest)
                validate(latest)
            return replace(
                latest,
                canonical_user_id=(request.get("canonical_user_id") or latest.canonical_user_id),
                owner_id=str(request.get("owner_id") or latest.owner_id or ""),
                owner_home=str(request.get("owner_home") or latest.owner_home or ""),
                channel_bindings=_replace_binding(latest, binding),
                cwd=(
                    latest.cwd
                    if request.get("initialize_workspace") and latest.cwd
                    else requested_cwd or latest.cwd
                ),
                workspace_root=(latest.workspace_root if request.get("initialize_workspace") and latest.cwd
                                else str(request.get("workspace_root") or requested_cwd or latest.workspace_root)),
                revision=latest.revision + bool(requested_cwd and requested_cwd != latest.cwd
                                               and not (request.get("initialize_workspace") and latest.cwd)),
                runtime_workspace_roots=(
                    latest.runtime_workspace_roots
                    if request.get("initialize_workspace") and latest.cwd
                    else requested_runtime_roots or latest.runtime_workspace_roots
                ),
                updated_at=max(latest.updated_at, current),
            )

        with _binding_write_scope(self.storage, (self.storage.thread_path(thread_id),), blocking=blocking) as held:
            options = {} if blocking else {"blocking": False}
            updated = self.update_atomic(thread_id, apply, **options, **({"thread_locked": True} if held else {}))
            self._write_binding_indexes(binding, **options, **({"rows_locked": True} if held else {}))
        return updated

    # LLM: store_threads 的持久化合同：返回按活动时间排序的线程列表，需要坏账信息时调用 list_report；修改须同步本领域调用方与存储回归。
    # 函数用途: 返回活动时间排序的线程，目录过滤先于limit；读取错误仍交list_report。
    def list(self, *, limit: int = 100, workspace_dir: str | None = None) -> list[ConversationThread]:
        threads, _load_errors = self.list_report(limit=limit, workspace_dir=workspace_dir)
        return threads

    # LLM: 公开名称与原list共享只读扫描，不产生另一套索引。
    # 函数用途: 为目录会话调用方按工作区列出线程。
    def list_threads(self, *, limit: int = 100, workspace_dir: str | None = None) -> list[ConversationThread]:
        return self.list(limit=limit, workspace_dir=workspace_dir)

    # LLM: store_threads 的持久化合同：扫描原线程目录并汇总读取错误，只排序投影，不修复或写盘；修改须同步本领域调用方与存储回归。
    # 函数用途: 扫描原线程，在limit前按规范目录筛选并保留全部坏账，不修复或写盘。
    # 函数用途: 网关启动后替这个人先把会话名单建好。
    def take_over_older(self) -> None:
        self._get_read_index().take_over_older()

    def list_report(
        self, *, limit: int = 100, workspace_dir: str | None = None
    ) -> tuple[list[ConversationThread], list[dict[str, Any]]]:
        if limit <= 0:
            return _workspace_thread_report(self, limit=limit, workspace_dir=workspace_dir)
        return self._get_read_index().report(limit=limit, workspace_dir=workspace_dir)

    # 函数用途: 最近会话按调用方原有的可见性判定补齐，返回本次检查到的读取错误。
    def visible_report(self, *, limit: int, include: Callable[[ConversationThread], bool]):
        return self._get_read_index().visible_report(limit=limit, include=include)

    # 函数用途: 工作分块按编号取候选，保留公开名单的精确计数与版本。
    def work_page(self, *, owner_home, after, limit, item, include):
        return self._get_read_index().work_page(owner_home=owner_home, after=after, limit=limit, item=item, include=include)

    # 函数用途: 按用量候选核对会话与排序，同时给出本户名单的损坏条数和是否存在会话。
    def audit_candidates(self, candidates):
        return self._get_read_index().audit_candidates(candidates)

    def page_report(self, *, cursor: dict | None = None, limit: int = 16, budget):
        """后台只分页发现规范ID；正文由同一Store的快照读口在剩余预算读取。"""
        state = dict(cursor or {})
        rows = []
        if budget.exhausted():
            return rows, [], state, False
        page_size = max(1, min(16, limit))
        if kept_dir_read_active(self.storage.threads_dir):
            after = str(state.get("kept_after") or "")
            names, _, eof = kept_files.listing_page(self.storage.threads_dir, "*.json", after=after, limit=page_size)
            idx = 0
            while idx < len(names) and len(rows) < page_size and not budget.exhausted():
                name = names[idx]
                idx += 1
                after = name
                budget.charge(entries=1)
                try:
                    validate_opaque_id(name[:-5], kind="thread_id")
                except ValueError:  # keep: noncanonical thread name skipped during discovery
                    continue
                rows.append(name[:-5])
            done = eof and idx == len(names)
            return rows, [], {"kept_after": "" if done else after, "complete": done}, done

        from ..user_space.directory_paging import directory_page

        pending = list(state.get("pending", ()))
        directory = state.get("directory", {})
        complete = bool(state.get("complete", False))
        while len(rows) < page_size and not budget.exhausted():
            if not pending:
                if complete:
                    break
                # 锁文件等目录成员也记入原预算，但不挤占线程名额或提前切开同一小批。
                pending, directory, complete = directory_page(
                    self.storage.root, ("threads",), directory,
                    min(page_size - len(rows), budget.max_entries - budget.entries), require_dir_fd=False,
                )
                if not pending:
                    break  # 便携目录后端可先偿还旧游标；空物理页不等于读取完成。
            name = pending.pop(0)
            budget.charge(entries=1)
            if not name.endswith('.json'):
                continue
            try:
                validate_opaque_id(name[:-5], kind="thread_id")
            except ValueError:
                continue
            rows.append(name[:-5])
        return rows, [], {"directory": directory, "pending": pending, "complete": complete}, complete and not pending

    def record_snapshot_report(self, thread_id: str, *, max_bytes: int):
        """只读取原记录与同FD身份；返回明确的前驱义务，不能把候选记录当作已发表线程。"""
        from .store_io import json_row

        path = self.storage.thread_path(thread_id)
        parts = ("threads", path.name)
        if kept_read_active(path):
            try:
                found = kept_files.read_with_stat(path)
                if found is None:
                    return None, None
                raw_bytes, st = found
                if len(raw_bytes) > max_bytes:
                    raise ValueError("thread record exceeds read slice byte limit")
                path_key = _thread_path_key(path)
                overlay = _THREAD_OVERLAYS.get(path_key)
                if overlay is not None and overlay.base_revision == st.revision and overlay.thread_id == thread_id:
                    thread = _clone_cached_thread(overlay.thread)
                else:
                    payload, error = json_row(raw_bytes.decode("utf-8"), context="conversation.thread.read", path=path, line_number=0)
                    if error is not None:
                        return None, {"thread_id": thread_id, **error}
                    if not payload:
                        return None, None
                    thread = ConversationThread.from_dict(payload)
                if thread.thread_id != thread_id:
                    raise DataCorruptionError("conversation thread identity is invalid")
                synth_stat = SimpleNamespace(
                    st_mode=stat.S_IFREG | 0o600,
                    st_nlink=1,
                    st_size=st.st_size,
                    st_mtime_ns=st.st_mtime_ns,
                    st_ctime_ns=st.st_mtime_ns,
                    st_dev=0,
                    st_ino=st.revision,
                )
                observation = ThreadRecordObservation(parts, synth_stat, (), st.st_mtime_ns)
                return ThreadRecordSnapshot(thread, observation, _thread_predecessor(thread)), None
            except (DataCorruptionError, KeyError, OSError, TypeError, UnicodeDecodeError, ValueError) as exc:
                return None, {"thread_id": thread_id, **runtime_error_report(exc, context="conversation.thread.read", path=path)}

        from ..common.nofollow_fs import read_bytes_snapshot_beneath

        try:
            snapshot = read_bytes_snapshot_beneath(self.storage.root, parts, max_bytes=max_bytes)
            if snapshot is None:
                return None, None
            payload, error = json_row(snapshot.content.decode('utf-8'), context="conversation.thread.read", path=path, line_number=0)
            if error is not None:
                return None, {"thread_id": thread_id, **error}
            if not payload:
                return None, None
            thread = ConversationThread.from_dict(payload)
            if thread.thread_id != thread_id:
                raise DataCorruptionError("conversation thread identity is invalid")
            observation = ThreadRecordObservation(parts, snapshot.stat, snapshot.parents, snapshot.changed_ns)
            return ThreadRecordSnapshot(thread, observation, _thread_predecessor(thread)), None
        except (DataCorruptionError, KeyError, OSError, TypeError, UnicodeDecodeError, ValueError) as exc:
            return None, {"thread_id": thread_id, **runtime_error_report(exc, context="conversation.thread.read", path=path)}

    # LLM: 用户活动独立于updated_at；同请求去重，原线程锁内只更新活动字段，不把后台元数据当新输入。
    # 函数用途: 登记真实用户发言时间和单调代次，供闲置压缩提交核验。
    def record_user_activity(self, thread_id: str, *, request_id: str = "", now: float | None = None,
                             validate: Callable[[ConversationThread], None] | None = None,
                             thread_locked: bool = False) -> ConversationThread:
        if request_id:
            cached, load_error = self.load_report(thread_id)
            if load_error is None and cached is not None and (cached.metadata or {}).get("last_user_activity_request_id") == request_id:
                if validate is not None:
                    validate(cached)
                return cached
        current = float(time.time() if now is None else now)

        # LLM: 同锁合并最新metadata，保留设置、摘要及并发信息；重复请求不重置计时。
        # 函数用途: 为一次新的用户请求递增活动代次。
        def apply(thread):
            if validate is not None:
                validate(thread)
            return with_user_activity(thread, request_id, current)

        return self.update_atomic(thread_id, apply, **({"thread_locked": True} if thread_locked else {}))

    # LLM: 唯一CAS推进提交链；闲置按append锁→线程锁核指纹及活动代；冷转透传显式compact根，失败只给同head写维护事实。
    # 函数用途: 原子提交摘要及工具收缩；获胜thread可在原锁内冷转原文，维护失败不回滚摘要或另建提交权威。
    def update_compact_state(
        self, thread_id: str, *, commit: ConversationCompactCommit, expected_generation: int,
        active_loaded_tool_names: tuple[str, ...] | None = None, now: float | None = None,
        baseline_loaded_tool_names: tuple[str, ...] | None = None,
        active_tool_selector: Callable[[ConversationThread], tuple[str, ...]] | None = None,
        expected_user_activity_generation: int | None = None,
        expected_message_tail: dict[str, Any] | None = None,
        idle_compact: bool = False,
        compact_root: str | Path | None = None,
        admitted_surface: CompactSurfaceCAS | None = None,
        cold_segment_period: str | None = None,
        cold_segment_max_bytes: int = 0,
    ) -> ConversationThread:
        """原子推进摘要检查点；获胜后可把精确覆盖的消息前缀无损移到冷段。"""
        if type(commit.publish_thread_view) is not bool:
            raise ValueError("compact publication scope must be an explicit boolean")
        if idle_compact and (type(expected_user_activity_generation) is not int or expected_user_activity_generation < 0):
            raise ValueError("idle compact requires a user activity generation")
        if idle_compact and not isinstance(expected_message_tail, dict):
            raise ValueError("idle compact requires a canonical message tail marker")
        if admitted_surface is not None and (active_tool_selector is not None or active_loaded_tool_names is not None):
            raise ValueError("certified Compact surface cannot be combined with another tool selection")
        current = now if now is not None else time.time()

        from .tool_discovery import compact_discovered_tools, compact_generation_superseded

        # LLM: 先检查generation，再以同锁最新线程合并发现差集；局部摘要不成为全局权限。
        # 函数用途: 同锁提交唯一head；局部压缩保留全线程摘要时间和游标，防止其它任务跳过未覆盖原文。
        def apply(thread: ConversationThread) -> ConversationThread:
            if thread.compact_generation != expected_generation:
                if idle_compact:
                    raise IdleCompactActivityChanged("conversation user activity or compact generation superseded idle summary")
                raise compact_generation_superseded()
            metadata = dict(thread.metadata or {})
            if expected_user_activity_generation is not None:
                if (type(expected_user_activity_generation) is not int
                        or type(metadata.get("user_activity_generation", 0)) is not int
                        or metadata.get("user_activity_generation", 0) != expected_user_activity_generation):
                    raise IdleCompactActivityChanged("conversation user activity changed while idle summary was being prepared")
                if idle_compact:
                    previous = metadata.get("idle_auto_compact", {})
                    if (previous.get("last_idle_compacted_activity_gen") == expected_user_activity_generation
                            and previous.get("message_tail") == expected_message_tail):
                        raise IdleCompactActivityChanged("conversation user activity already idle compacted")
            # selector仅计算展示名，不允许I/O；旧tuple调用方维持原合同。
            if admitted_surface is not None:
                if (admitted_surface.generation != thread.compact_generation
                        or admitted_surface.baseline_names != thread.loaded_tool_names
                        or admitted_surface.exposure_revision != exposure_revision(thread)
                        or (admitted_surface.still_current is not None and not admitted_surface.still_current())
                        or not admitted_surface.scope_key or not admitted_surface.chosen_wire_digest):
                    from .compact_guard import CompactSurfaceSupersededError

                    raise CompactSurfaceSupersededError(
                        "COMPACT_REQUEST_PROJECTION_CHANGED：工具展示或授权范围已更新，候选未提交。"
                        "下一次请求须按当前线程与授权快照重新计量。",
                        code="COMPACT_REQUEST_PROJECTION_CHANGED",
                    )
                active = admitted_surface.chosen_names
                baseline = admitted_surface.baseline_names
                selected_names = frozenset(active)
                if active != tuple(name for name in baseline if name in selected_names):
                    raise ValueError("certified Compact surface must preserve the baseline order")
            else:
                active = active_tool_selector(thread) if active_tool_selector is not None else active_loaded_tool_names
                baseline = baseline_loaded_tool_names
            tool_updates = compact_discovered_tools(thread, active, baseline_loaded_tool_names=baseline)
            metadata.update(tool_updates.pop("metadata", {}))
            metadata.pop("compact_over_ceiling", None)
            metadata["last_compacted_user_activity_gen"] = metadata.get("user_activity_generation", 0)
            metadata.pop("last_compacted_message_tail", None)
            if expected_message_tail is not None:
                metadata["last_compacted_message_tail"] = dict(expected_message_tail)
            if idle_compact:
                metadata["last_idle_compacted_activity_gen"] = expected_user_activity_generation
                metadata["idle_auto_compact"] = {
                    "last_idle_compacted_activity_gen": expected_user_activity_generation,
                    "last_idle_compacted_message_id": expected_message_tail["last_message_id"],
                    "last_idle_compacted_message_count": expected_message_tail["message_count"],
                    "message_tail": dict(expected_message_tail),
                }
            import hashlib

            metadata['compact_commit_boundary'] = {
                'checkpoint_id': str(commit.checkpoint_id), 'generation': thread.compact_generation + 1,
                'boundary_message_id': str(commit.compacted_through_message_id) if commit.publish_thread_view else thread.compacted_through_message_id,
                'summary_sha256': hashlib.sha256((str(commit.summary).strip() if commit.publish_thread_view else thread.summary).encode('utf-8')).hexdigest(),
            }
            return replace(
                thread, **tool_updates,
                summary=str(commit.summary).strip() if commit.publish_thread_view else thread.summary,
                compact_operation_evidence=(dict(commit.operation_evidence) if commit.publish_thread_view
                                            else thread.compact_operation_evidence),
                compacted_through_message_id=(str(commit.compacted_through_message_id) if commit.publish_thread_view
                                             else thread.compacted_through_message_id),
                compacted_through_byte_offset=(max(0, int(commit.compacted_through_byte_offset))
                                              if commit.publish_thread_view else thread.compacted_through_byte_offset),
                compact_generation=thread.compact_generation + 1,
                compact_updated_at=current if commit.publish_thread_view else thread.compact_updated_at,
                compact_source_messages=max(0, int(commit.source_messages)),
                compact_source_tool_pairs=max(0, int(commit.source_tool_pairs)),
                compact_checkpoint_id=str(commit.checkpoint_id),
                compact_consecutive_failures=0,
                compact_failure_updated_at=0.0,
                compact_failure_code="",
                compact_vision_failed_generation=-1,
                provider_context_observation={},
                model_context_usage={},
                metadata=metadata,
                updated_at=current,
            )

        from .message_scan import (
            recover_transcript_transition,
            rotate_committed_transcript,
            transcript_write_lock,
        )
        from .store_messages import canonical_message_tail_marker

        path = self.storage.message_path(thread_id)
        if idle_compact:
            # 闲置提交仅在“复核消息尾 + 原子写 thread head”窗口内持消息锁，避免把索引/冷转 I/O 拖进外层锁。
            def guarded_apply(thread):
                recover_transcript_transition(path)
                try:
                    unchanged = canonical_message_tail_marker(path, thread_id) == expected_message_tail
                except (OSError, ValueError, TypeError, DataCorruptionError) as exc:
                    raise IdleCompactActivityChanged("canonical messages unreadable before idle commit") from exc
                if not unchanged:
                    raise IdleCompactActivityChanged("canonical messages changed before idle commit")
                return apply(thread)

            with transcript_write_lock(path):
                updated = self.update_atomic(thread_id, guarded_apply)
        else:
            updated = self.update_atomic(thread_id, apply)
        if compact_root is not None:
            try:
                from .compact_index_lifecycle import commit_index_checkpoint

                commit_index_checkpoint(compact_root, updated)
            except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
                # CAS 已提交；索引登记失败只能留下待恢复事实，不能倒称摘要提交失败。
                error_type = type(exc).__name__

                def index_maintenance_pending(latest):
                    if latest.compact_checkpoint_id != updated.compact_checkpoint_id:
                        return latest
                    metadata = dict(latest.metadata)
                    metadata['compact_index_maintenance'] = {
                        'status': 'pending', 'error_type': error_type,
                        'checkpoint_id': updated.compact_checkpoint_id,
                    }
                    return replace(latest, metadata=metadata)

                updated = self.update_atomic(thread_id, index_maintenance_pending)
        if commit.publish_thread_view:
            try:
                rotation = rotate_committed_transcript(
                    self.storage, updated, compact_root=compact_root,
                    cold_segment_period=cold_segment_period, cold_segment_max_bytes=cold_segment_max_bytes,
                )
            except (OSError, ValueError, TypeError, DataCorruptionError) as exc:
                # 已发布CAS不可伪装失败；热文件或prepared布局仍完整可读，显式留下维护待重试事实。
                error_type = type(exc).__name__
                # LLM: 只给同一获胜head记录维护错误，不覆盖后来提交，也不再次推进generation。
                # 函数用途: 将冷转I/O故障与已成功摘要提交分开报告。
                def maintenance_pending(latest):
                    if latest.compact_checkpoint_id != updated.compact_checkpoint_id:
                        return latest
                    metadata = dict(latest.metadata)
                    metadata['compact_transcript_maintenance'] = {
                        'status': 'pending', 'error_type': error_type,
                        'checkpoint_id': updated.compact_checkpoint_id,
                    }
                    return replace(latest, metadata=metadata)

                updated = self.update_atomic(thread_id, maintenance_pending)
            else:
                # 缺少维护回执不代表成功，不能据此清除先前状态。
                blocked = rotation['blocked'] if rotation else None
                if rotation and (blocked is not None or (rotation['rotated_rows'] and 'compact_transcript_maintenance' in updated.metadata)):
                    # 沿用维护记录的三个字段；原因码放入现有error_type，不扩张持久化协议。
                    def maintenance_result(latest):
                        if latest.compact_checkpoint_id != updated.compact_checkpoint_id:
                            return latest
                        metadata = dict(latest.metadata)
                        if blocked is not None:
                            metadata['compact_transcript_maintenance'] = {
                                'status': 'blocked', 'error_type': blocked['reason_code'],
                                'checkpoint_id': updated.compact_checkpoint_id,
                            }
                        else:
                            metadata.pop('compact_transcript_maintenance', None)
                        return replace(latest, metadata=metadata)

                    updated = self.update_atomic(thread_id, maintenance_result)
        return updated

    # LLM: 供应商用量校准只是少量数值线程遥测，以压缩代为CAS边界；模型活动不是用户可见活跃时间，因此不得推进 updated_at。
    # 压缩提交在自己的原子转换中清除该字段。
    # 函数用途: 保存一次供应商真实输入量校准；若期间已经压缩会话则放弃旧观测，不改变会话最近活跃时间。
    def update_provider_context_observation(
        self,
        thread_id: str,
        observation: dict[str, Any],
        *,
        expected_compact_generation: int,
    ) -> ConversationThread:
        payload = dict(observation) if isinstance(observation, dict) else {}

        # LLM: store_threads 的持久化合同：只在原 Compact 代保存输入量校准，不修改会话活动时间；修改须同步本领域调用方与存储回归。
        # 函数用途: 只在原 Compact 代保存输入量校准，不修改会话活动时间。
        def apply(thread: ConversationThread) -> ConversationThread:
            if thread.compact_generation != max(0, int(expected_compact_generation)):
                return thread
            return replace(thread, provider_context_observation=payload)

        return self.update_display_atomic(thread_id, apply)

    # LLM: 失败只改原熔断账，不动摘要/游标/检查点；闲置按消息追加锁→线程锁核消息尾、活动及压缩代，竞争原样上抛。
    # 函数用途: 原子记录仍属于本次基线的失败；闲置旧候选让位，普通压缩保留原代数检查合同。
    def record_compact_failure(
        self,
        thread_id: str,
        *,
        failure_code: str,
        expected_generation: int,
        now: float | None = None,
        expected_user_activity_generation: int | None = None,
        expected_message_tail: dict[str, Any] | None = None,
        fixed_floor_proof: FloorProof | None = None,
        expected_exposure_revision: str = "",

    ) -> ConversationThread:
        current = now if now is not None else time.time()
        guarded = expected_user_activity_generation is not None or expected_message_tail is not None
        if guarded and (type(expected_user_activity_generation) is not int or expected_user_activity_generation < 0
                        or not isinstance(expected_message_tail, dict)):
            raise IdleCompactActivityChanged("idle failure recording requires a valid activity and message baseline")

        # LLM: 消息锁仍持有时进入原线程原子更新，核最新活动及压缩代；既有失败不得因旧闲置候选被增减。
        # 函数用途: 只给当前有效基线增加一次失败，竞争则抛专用让位异常。
        def apply(thread: ConversationThread) -> ConversationThread:
            if thread.compact_generation != expected_generation:
                if guarded:
                    raise IdleCompactActivityChanged("compact generation changed before idle failure recording")
                return thread
            if guarded:
                activity = (thread.metadata or {}).get("user_activity_generation", 0)
                if type(activity) is not int or activity != expected_user_activity_generation:
                    raise IdleCompactActivityChanged("user activity changed before idle failure recording")
            metadata = thread.metadata
            if (fixed_floor_proof is not None and failure_code == "COMPACT_CANDIDATE_TOO_LARGE"
                    and fixed_floor_proof.lower_bound >= fixed_floor_proof.ceiling > 0
                    and expected_exposure_revision == exposure_revision(thread)):
                metadata = {**metadata, "compact_over_ceiling": {
                    "schema": "compact_over_ceiling.v1", **asdict(fixed_floor_proof),
                }}
            return replace(
                thread, metadata=metadata,
                compact_consecutive_failures=thread.compact_consecutive_failures + 1,
                compact_failure_updated_at=current,
                compact_failure_code=str(failure_code or "COMPACT_FAILED"),
                updated_at=current,
            )

        if guarded:
            from .message_scan import transcript_write_lock
            from .store_messages import canonical_message_tail_marker

            path = self.storage.message_path(thread_id)
            def guarded_apply(thread):
                try:
                    unchanged = canonical_message_tail_marker(path, thread_id) == expected_message_tail
                except (OSError, ValueError, TypeError, DataCorruptionError) as exc:
                    raise IdleCompactActivityChanged("canonical messages unreadable before idle failure recording") from exc
                if not unchanged:
                    raise IdleCompactActivityChanged("canonical messages changed before idle failure recording")
                return apply(thread)

            with transcript_write_lock(path):
                return self.update_atomic(thread_id, guarded_apply)
        return self.update_atomic(thread_id, apply)

    # LLM: 详细输出级别是线程本地控制字段，必须只原子更新它本身，不覆盖其它线程状态。
    # 函数用途: 修改当前会话的详细输出级别，不让旧会话快照覆盖其他状态。
    def adopt_verbose_default(self, thread, settings, *, blocking=True, validate=None):
        """仅按显式飞书默认迁移无来源旧off；锁内最新手动选择永远优先。"""
        if (settings.get('verbose_level_source') != 'feishu_default' or thread.verbose_level != 'off'
                or thread.metadata.get('verbose_level_source')):
            return thread
        def adopt(latest):
            if validate is not None:
                validate(latest)
            if latest.verbose_level != 'off' or latest.metadata.get('verbose_level_source'):
                return latest
            return replace(latest, verbose_level='stream',
                           metadata={**latest.metadata, 'verbose_level_source': 'feishu_default'})
        return self.update_atomic(thread.thread_id, adopt, **({} if blocking else {'blocking': False}))

    def update_verbose_level(
        self,
        thread_id: str,
        level: str,
        *,
        now: float | None = None,
    ) -> ConversationThread:
        from ..settings.thread_setting_write import setting_updater

        normalized = str(level or "off").strip().lower()
        if normalized not in {"off", "on", "full", "stream"}:
            raise ValueError("verbose level must be one of: off, on, full, stream")
        current = now if now is not None else time.time()
        return self.update_atomic(
            thread_id,
            setting_updater(lambda latest: replace(
                latest,
                verbose_level=normalized,
                metadata={**latest.metadata, "verbose_level_source": "user"},
                updated_at=max(latest.updated_at, current),
            )),
        )

    # LLM: store_threads 的持久化合同：按线程身份读回记录，需要错误明细时调用 load_report；修改须同步本领域调用方与存储回归。
    # 函数用途: 按线程身份读回记录，需要错误明细时调用 load_report。
    def load(self, thread_id: str) -> ConversationThread | None:
        thread, _load_error = self.load_report(thread_id)
        return thread

    # LLM: store_threads 的持久化合同：读取精确线程文件并返回结构化错误，空身份保持空结果；修改须同步本领域调用方与存储回归。
    # 函数用途: 读取精确线程文件并返回结构化错误，空身份保持空结果。
    def load_report(
        self, thread_id: str
    ) -> tuple[ConversationThread | None, dict[str, Any] | None]:
        if not thread_id:
            return None, None
        return self._load_path_report(self.storage.thread_path(thread_id), thread_id=thread_id)

    def load_uncached(self, thread_id: str) -> ConversationThread | None:
        thread, _load_error = self.load_report_uncached(thread_id)
        return thread

    def load_report_uncached(
        self, thread_id: str
    ) -> tuple[ConversationThread | None, dict[str, Any] | None]:
        """与 load_report 共用解析与继任可见性校验，不读写 _THREAD_RECORD_CACHE、不做缓存深拷贝。"""
        if not thread_id:
            return None, None
        return self._load_path_report(
            self.storage.thread_path(thread_id), thread_id=thread_id, clone=False, use_cache=False
        )

    def load_published_predecessor_report(
        self, successor: ConversationThread, binding: list[str]
    ) -> tuple[ConversationThread | None, dict[str, Any] | None]:
        """从已核实的后继沿同通道回读一跳，到达目标时无需再读取更早的线程。"""
        if successor.metadata.get("predecessor_binding") != binding:
            return None, None
        prior_id = successor.metadata.get("predecessor_thread_id")
        try:
            prior, error = _read_thread_record_report(self.storage.thread_path(prior_id), thread_id=prior_id)
            if error is not None or prior is None:
                return prior, error
            if ((prior.owner_id, prior.owner_home) != (successor.owner_id, successor.owner_home)
                    or not _has_succession_binding(prior, binding)
                    or not _has_succession_binding(successor, binding)
                    or not thread_publication_matches(successor.thread_id, prior, binding)):
                raise ValueError("THREAD_PREDECESSOR_IDENTITY_MISMATCH")
        except (TypeError, ValueError) as exc:
            return None, runtime_error_report(exc, context="conversation.thread.predecessor")
        return prior, None


    def require(self, thread_id: str) -> ConversationThread:
        thread = self.load(thread_id)
        if thread is None:
            raise KeyError(f"unknown conversation thread: {thread_id}")
        return thread

    # LLM: C首次模型元数据仅显式blocking=False透传原锁链；默认True不改调用形状、规范路径、创建/绑定次序或CAS。
    # LLM: 原writer与blocking形状不变；返回时另一写者可能已提交，仅失效缓存，不给旧对象贴新文件指纹。
    # 函数用途: 原子保存线程并丢弃旧投影，下次读取从磁盘建立新缓存。
    def write(self, thread: ConversationThread, *, blocking: bool = True, prepared_path: Path | None = None) -> None:
        path = self.storage.thread_path(thread.thread_id)
        root_key = self._dir_key()
        _drop_thread_overlay(path)
        with ExitStack() as transaction:
            _enter_non_display_mutation(root_key)
            try:
                options = {} if blocking else {"blocking": False}
                if prepared_path is not None:
                    options["prepared_path"] = prepared_path
                if kept_files.will_use_kept(path):
                    def enter_writer(stage):
                        if stage == "validate":
                            transaction.enter_context(_owner_kept_tx(path, blocking=blocking))

                    options["write_stage"] = enter_writer
                dir_before = _stamp(self.storage.threads_dir)
                write_json_file_atomic(path, thread.to_dict(), **options)
            finally:
                _exit_non_display_mutation(root_key, mutated=True)
                _drop_cached_thread(path)
            from .thread_read_index import publish_thread
            publish_thread(self, path, source_before=dir_before)

    def _update_atomic_impl(
        self,
        thread_id: str,
        updater: Callable[[ConversationThread], ConversationThread],
        *,
        blocking: bool = True,
        publish_index: bool = True,
        thread_locked: bool = False,
    ) -> ConversationThread:
        path = self.storage.thread_path(thread_id)
        ref = kept_files.active_ref(path)
        if ref is not None:
            path_key = _thread_path_key(path)
            lock_scope = (
                nullcontext()
                if thread_locked
                else locked_file_transition(path, blocking=blocking)
            )
            with lock_scope:
                db_key = str(kept_files.db_path_for_root(ref.root, "user"))
                already_in_tx = kept_files._LOCAL.txn_depth.get(db_key, 0) > 0
                in_lane = _is_thread_lane_active(path_key)
                may_stage = in_lane and not publish_index and blocking and not already_in_tx
                tx_outer = (
                    nullcontext()
                    if (already_in_tx or may_stage)
                    else _owner_kept_tx(path, blocking=blocking)
                )
                with tx_outer:
                    found = read_bounded_kept_record(
                        path, GATEWAY_RECORD_MAX_BYTES, excess_reason="gateway JSON header exceeds bounded read limit",
                    )
                    if found is None:
                        if not already_in_tx:
                            _drop_thread_overlay(path)
                        _drop_cached_thread(path)
                        raise FileNotFoundError(path)
                    raw_bytes, st = found
                    overlay = _THREAD_OVERLAYS.get(path_key)
                    if overlay is not None and overlay.base_revision != st.revision:
                        if not already_in_tx:
                            _THREAD_OVERLAYS.pop(path_key, None)
                        overlay = None
                    if overlay is not None:
                        base_payload = copy.deepcopy(overlay.payload)
                        prior_publish = overlay.needs_publish
                    else:
                        try:
                            parsed = json.loads(raw_bytes.decode("utf-8"))
                        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                            _drop_cached_thread(path)
                            raise DataCorruptionError(f"conversation thread is unreadable: {thread_id}") from exc
                        if not isinstance(parsed, dict) or not parsed:
                            _drop_cached_thread(path)
                            raise DataCorruptionError(f"conversation thread is unreadable: {thread_id}")
                        base_payload = parsed
                        prior_publish = False
                    require_schema_generation(base_payload)
                    base_thread = ConversationThread.from_dict(base_payload)
                    step_publish = True
                    step_noop = False

                    def on_kept_decision(pub: bool, noop: bool) -> None:
                        nonlocal step_publish, step_noop
                        step_publish = pub
                        step_noop = noop

                    result_payload = _apply_thread_update(
                        base_payload,
                        thread_id,
                        updater,
                        publish_index=publish_index,
                        on_publish_decision=on_kept_decision,
                    )
                    require_schema_generation(result_payload)
                    updated_thread = ConversationThread.from_dict(result_payload)
                    if step_noop and overlay is None:
                        return _clone_cached_thread(updated_thread)
                    total_publish = prior_publish or step_publish
                    if in_lane and blocking and not already_in_tx and (
                        (not publish_index and _is_display_only_thread_change(base_thread, updated_thread))
                        or replace(updated_thread, updated_at=base_thread.updated_at) == base_thread
                    ):
                        staged = _StagedThreadOverlay(
                            owner_root=ref.root,
                            path=path,
                            thread_id=thread_id,
                            base_revision=st.revision,
                            payload=result_payload,
                            thread=_clone_cached_thread(updated_thread),
                            needs_publish=total_publish,
                        )
                        _THREAD_OVERLAYS[path_key] = staged
                        return _clone_cached_thread(updated_thread)
                    encoded = json.dumps(result_payload, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
                    with _owner_kept_tx(path, blocking=blocking):
                        from .thread_read_index import publish_thread

                        dir_before = _stamp(self.storage.threads_dir)
                        _mark_gateway_request_started()
                        new_rev = kept_files.write(path, encoded, durable=False)
                        def committed():
                            if overlay is not None and _THREAD_OVERLAYS.get(path_key) is overlay:
                                _THREAD_OVERLAYS.pop(path_key)
                            _store_cached_thread_version(path, new_rev, len(encoded), updated_thread)

                        kept_files.after_commit(ref.root, committed, scope="user")
                        publish_thread(self, path, source_before=dir_before)
                    return _clone_cached_thread(updated_thread)

        threads_dir = self.storage.threads_dir
        root_key = self._dir_key()
        needs_publish = True
        is_noop = False
        marked_non_display = False
        dir_stamp_before: str | None = None
        seq_before = 0
        did_write = False
        committed_thread: ConversationThread | None = None

        def record_decision(value: bool, noop: bool) -> None:
            nonlocal needs_publish, is_noop, marked_non_display, dir_stamp_before, seq_before
            needs_publish = value
            is_noop = noop
            if value:
                if not marked_non_display:
                    _enter_non_display_mutation(root_key)
                    marked_non_display = True
                return
            if not noop and path.parent == threads_dir:
                active_before, seq_before = _snapshot_dir_mutation(root_key)
                if active_before == 0:
                    try:
                        dir_stamp_before = _stamp(threads_dir)
                    except (OSError, ValueError):  # absent: 线程目录不可取戳时跳过展示转移边登记
                        dir_stamp_before = None

        def apply_and_capture(value: dict) -> dict:
            nonlocal committed_thread
            result = _apply_thread_update(
                value,
                thread_id,
                updater,
                publish_index=publish_index,
                on_publish_decision=record_decision,
            )
            committed_thread = ConversationThread.from_dict(result)
            return result

        @contextmanager
        def on_commit():
            nonlocal did_write
            yield
            did_write = True
            _drop_cached_thread(path)

        update_options: dict[str, Any] = {}
        if not blocking:
            update_options["blocking"] = False
        if update_json_file_atomic.__module__.endswith(".gateway_parts.io"):
            update_options["commit_scope"] = on_commit
        on_commit_used = "commit_scope" in update_options
        try:
            payload = update_json_file_atomic(
                path,
                apply_and_capture,
                require_existing=True,
                **update_options,
            )
        except BaseException:
            if not marked_non_display:
                _bump_dir_mutation_seq(root_key)
            _drop_cached_thread(path)
            raise
        finally:
            if marked_non_display:
                _exit_non_display_mutation(root_key, mutated=did_write or not on_commit_used)
        if not on_commit_used:
            _drop_cached_thread(path)
        if (
            (did_write or not on_commit_used)
            and not is_noop
            and not needs_publish
            and dir_stamp_before is not None
            and path.parent == threads_dir
        ):
            active_after, seq_after = _snapshot_dir_mutation(root_key)
            if active_after == 0 and seq_after == seq_before:
                try:
                    info = path.lstat()
                    if stat.S_ISREG(info.st_mode) and info.st_size <= 1024 * 1024:
                        validate_opaque_id(path.stem, kind="thread_id")
                        dir_stamp_after = _stamp(threads_dir)
                        if dir_stamp_after != dir_stamp_before:
                            record_display_dir_transition(threads_dir, dir_stamp_before, dir_stamp_after)
                except (OSError, ValueError):  # absent: 写后文件或目录状态已变化时不补记展示转移边
                    pass
        if needs_publish:
            from .thread_read_index import publish_thread
            publish_thread(self, path)
        thread = committed_thread if committed_thread is not None else ConversationThread.from_dict(payload)
        return _clone_cached_thread(thread)

    # LLM: Compact/设置/选择沿原锁与CAS，C显式非阻塞不变；锁已在writer返回时释放，只失效缓存避免并发旧值配新指纹。
    # 函数用途: 原子更新线程，返回独立对象；纯展示/无实质变更时跳过同步列表索引写入，下一次读取重新缓存真实文件。
    def update_atomic(
        self,
        thread_id: str,
        updater: Callable[[ConversationThread], ConversationThread],
        *, blocking: bool = True,
        thread_locked: bool = False,
    ) -> ConversationThread:
        return self._update_atomic_impl(
            thread_id, updater, blocking=blocking, publish_index=True, thread_locked=thread_locked,
        )

    # LLM: 供模型遥测与上下文展示调用；保留完整规范文件与代次 CAS，仅在排序键/过滤键/健康状态未变时省去列表投影同步写。
    # 函数用途: 原子更新纯展示遥测字段并在索引键未变时跳过列表索引写锁。
    def update_display_atomic(
        self,
        thread_id: str,
        updater: Callable[[ConversationThread], ConversationThread],
        *, blocking: bool = True,
    ) -> ConversationThread:
        if type(self).update_atomic is ThreadStore.update_atomic and "update_atomic" not in self.__dict__:
            return self._update_atomic_impl(thread_id, updater, blocking=blocking, publish_index=False)
        return self.update_atomic(thread_id, updater, blocking=blocking)

    def bound_threads_report(self):
        """只读当前绑定所指的精确线程；历史孤立线程不参与通知目录。"""
        bindings, error = self._read_bindings_report()
        if error:
            return [], [error]
        rows, errors = [], []
        for thread_id in dict.fromkeys(bindings.values()):
            try:
                thread, error = self.load_report(thread_id)
            except ValueError as exc:
                error = runtime_error_report(exc, context="conversation.bindings.read")
                thread = None
            if error:
                errors.append(error)
            elif thread is not None:
                rows.append(replace(thread, channel_bindings=tuple(binding for binding in thread.channel_bindings
                    if bindings.get(_binding_key(binding.channel, binding.channel_conversation_id,
                                                 binding.channel_user_id)) == thread.thread_id)))
        return rows, errors

    def _read_index_entry_report(
        self, path: Path, entry_key: str, *, context: str
    ) -> tuple[str, dict[str, Any] | None]:
        path_str = str(path)
        cache_key = (path_str, entry_key)
        is_kept = kept_read_active(path)
        if is_kept:
            try:
                before: tuple[int, int, int, int] | int | None = kept_files.lookup_version(path)
            except FileNotFoundError:  # absent: kept binding index row not created yet
                before = 0
        else:
            before = _file_fingerprint(path) if path == self.storage.bindings_path else None
        if before is not None:
            with _BINDING_LOOKUP_CACHE_LOCK:
                cached = _BINDING_LOOKUP_CACHE.get(cache_key)
                if cached is not None and cached[0] == before:
                    _BINDING_LOOKUP_CACHE.move_to_end(cache_key)
                    return cached[1], None
        if path == self.storage.bindings_path:
            mapping, error = self._read_bindings_report(revision=before if is_kept else None)
        else:
            payload, error = read_json_object_report(path, context=context)
            mapping = {str(k): str(v) for k, v in payload.items()} if error is None else {}
        thread_id = str(mapping.get(entry_key) or "") if error is None else ""
        if is_kept:
            try:
                after: tuple[int, int, int, int] | int | None = kept_files.lookup_version(path)
            except FileNotFoundError:  # absent: kept binding index row still absent after read
                after = 0
        else:
            after = _file_fingerprint(path) if path == self.storage.bindings_path else None
        with _BINDING_LOOKUP_CACHE_LOCK:
            _BINDING_LOOKUP_CACHE.pop(cache_key, None)
            if (
                error is None
                and before is not None
                and before == after
                # 只读探测看见缺表时不能补表，不能把这次空结果留给可写进程。
                and not (before == 0 and path == self.storage.bindings_path)
                and sum(len(value.encode("utf-8")) for value in (*cache_key, thread_id))
                <= _BINDING_LOOKUP_CACHE_MAX_ENTRY_BYTES
            ):
                _BINDING_LOOKUP_CACHE[cache_key] = (after, thread_id)
                while len(_BINDING_LOOKUP_CACHE) > _BINDING_LOOKUP_CACHE_MAX_ENTRIES:
                    _BINDING_LOOKUP_CACHE.popitem(last=False)
        return thread_id, error

    def _read_binding_report(self, binding_key: str) -> tuple[str, dict[str, Any] | None]:
        """缓存精确键的稳定记录版本；每次仍实时加载线程及继任指针。"""
        return self._read_index_entry_report(
            self.storage.bindings_path,
            binding_key,
            context="conversation.bindings.read",
        )

    # 函数用途: 整行缺失或损坏才重建。已有表里查不到单个键仍然是未绑定。
    def _read_bindings_report(self, *, revision: int | None = None) -> tuple[dict[str, str], dict[str, Any] | None]:
        if revision == 0:
            return _rebuild_bindings(self, None)
        payload, error = read_json_object_report(
            self.storage.bindings_path,
            context="conversation.bindings.read",
        )
        if not payload and kept_read_active(self.storage.bindings_path) and (
            error is not None or revision is None and not kept_files.exists(self.storage.bindings_path)
        ):
            return _rebuild_bindings(self, error)
        if error is not None:
            return {}, error
        return {str(key): str(value) for key, value in payload.items()}, None

    # LLM: C首次模型元数据仅显式blocking=False透传原锁链；默认True不改调用形状、规范路径、创建/绑定次序或CAS。
    # LLM: store_threads 的持久化合同：把已确认的线程身份带入通道绑定更新，保持原目录更新语义；修改须同步本领域调用方与存储回归。
    # 函数用途: 把已确认的线程身份带入通道绑定更新，保持原目录更新语义。
    def _bind_existing(self, thread_id: str, kwargs: dict, *, blocking: bool = True,
                       validate: Callable[[ConversationThread], None] | None = None) -> ConversationThread:
        bkey = _binding_key(
            kwargs.get("channel", ""),
            kwargs.get("channel_conversation_id", ""),
            kwargs.get("channel_user_id", ""),
        )
        if blocking and kwargs.get("now") is None:
            existing, load_err = self.load_report(thread_id)
            if load_err is None and existing is not None and not metadata_workspace_is_unbound(existing):
                matched = existing.channel_bindings[-1] if existing.channel_bindings else None
                requested_cwd = str(kwargs.get("cwd") or "").strip()
                raw_roots = kwargs.get("runtime_workspace_roots")
                requested_roots = tuple(
                    str(item)
                    for item in (raw_roots if isinstance(raw_roots, (list, tuple)) else [])
                    if str(item or "").strip()
                )
                activity_at = (existing.metadata or {}).get("last_user_activity_at")
                already_active = (
                    matched is not None
                    and type(activity_at) in (int, float)
                    and float(activity_at) >= matched.last_active_at > 0
                )
                if (
                    already_active
                    and matched is not None
                    and _binding_key(matched.channel, matched.channel_conversation_id, matched.channel_user_id) == bkey
                    and matched.canonical_user_id == kwargs.get("canonical_user_id", "")
                    and matched.thread_id == thread_id
                    and (kwargs.get("canonical_user_id") or existing.canonical_user_id) == existing.canonical_user_id
                    and str(kwargs.get("owner_id") or existing.owner_id or "") == existing.owner_id
                    and str(kwargs.get("owner_home") or existing.owner_home or "") == existing.owner_home
                    and (requested_cwd or existing.cwd) == existing.cwd
                    and str(kwargs.get("workspace_root") or requested_cwd or existing.workspace_root) == existing.workspace_root
                    and (requested_roots or existing.runtime_workspace_roots) == existing.runtime_workspace_roots
                ):
                    if validate is not None:
                        validate(_workspace_thread_for_binding(self, existing))
                    self._write_binding_indexes(matched, blocking=blocking)
                    return existing
        options = {} if blocking else {"blocking": False}
        if validate is not None:
            options["validate"] = validate
        return self.bind_channel(
            {
                "thread_id": thread_id,
                "canonical_user_id": kwargs.get("canonical_user_id", ""),
                "owner_id": kwargs.get("owner_id", ""),
                "owner_home": kwargs.get("owner_home", ""),
                "channel": kwargs.get("channel", ""),
                "channel_conversation_id": kwargs.get("channel_conversation_id", ""),
                "channel_user_id": kwargs.get("channel_user_id", ""),
                "cwd": kwargs.get("cwd", ""),
                "workspace_root": kwargs.get("workspace_root", ""),
                "runtime_workspace_roots": kwargs.get("runtime_workspace_roots", ()),
                "now": kwargs.get("now"),
            },
            **options,
        )

    # LLM: C首次模型元数据仅显式blocking=False透传原锁链；默认True不改调用形状、规范路径、创建/绑定次序或CAS。
    # LLM: 新 thread 同次保存真实默认绑定事件；没有默认引用仍为未知，既有线程不补造初始化或手动事件。
    # 函数用途: 创建会话并冻结初始模型和目录，再登记通道索引；既有线程不重新选择。
    def _create(self, kwargs: dict, *, blocking: bool = True,
                metadata_workspace_unbound: bool = False) -> ConversationThread:
        current = now(kwargs.get("now"))
        initial_model = self.model_default() if self.model_default is not None else ""
        metadata = ({"verbose_level_source": kwargs["verbose_level_source"]}
                    if kwargs.get("verbose_level_source") in VERBOSE_LEVEL_SOURCES else {})
        if metadata_workspace_unbound and not any(kwargs.get(key) for key in ("cwd", "workspace_root", "runtime_workspace_roots")):
            metadata[_METADATA_WORKSPACE_UNBOUND] = True
        thread_id = new_id("thread")
        binding = _channel_binding(thread_id, current, kwargs)
        cwd_val = str(kwargs.get("cwd") or kwargs.get("workspace_root") or "")
        ws_val = str(kwargs.get("workspace_root") or kwargs.get("cwd") or "")
        thread = ConversationThread(
            thread_id=thread_id,
            canonical_user_id=kwargs.get("canonical_user_id", ""),
            owner_id=str(kwargs.get("owner_id") or ""),
            owner_home=str(kwargs.get("owner_home") or ""),
            learning_source=_thread_learning_source(kwargs.get("learning_source")),
            verbose_level=kwargs.get("verbose_level", "off"),
            metadata=metadata,
            model_profile_id=initial_model,
            model_selection_revision=1 if initial_model else 0,
            model_selection_source="default" if initial_model else "unknown",
            title=kwargs.get("title", ""),
            channel_bindings=(binding,),
            cwd=cwd_val,
            workspace_root=ws_val,
            runtime_workspace_roots=normalized_runtime_workspace_roots(kwargs.get("runtime_workspace_roots"))
            or ((ws_val,) if ws_val else ()),
            created_at=current,
            updated_at=current,
        )
        options = {} if blocking else {"blocking": False}
        with _binding_write_scope(self.storage, (self.storage.thread_path(thread_id),), blocking=blocking) as held:
            if held:
                create_thread_atomic(self, thread, thread_locked=True)
            else:
                self.write(thread, **options)
            self._write_binding_indexes(binding, **options, **({"rows_locked": True} if held else {}))
        return _clone_cached_thread(thread)

    # LLM: C首次模型元数据仅显式blocking=False透传原锁链；默认True不改调用形状、规范路径、创建/绑定次序或CAS。
    # LLM: store_threads 的持久化合同：先原子更新通道索引，再更新用户最近线程索引，保持提交顺序；修改须同步本领域调用方与存储回归。
    # 函数用途: 先原子更新通道索引，再更新用户最近线程索引，保持提交顺序。
    def _write_single_binding_index(
        self,
        path: Path,
        entry_key: str,
        thread_id: str,
        *,
        blocking: bool,
        update_lookup_cache: bool,
    ) -> None:
        path_str = str(path)
        cache_key = (path_str, entry_key)
        entry_bytes = sum(len(v.encode("utf-8")) for v in (*cache_key, thread_id))
        is_kept = kept_files.active_ref(path) is not None
        use_cache = update_lookup_cache or is_kept
        if use_cache:
            before = _binding_version_token(path)
            trustworthy = is_kept or (before is not None and cache_entry_trustworthy(max(before[2], before[3])))
            if before is not None and trustworthy:
                with _BINDING_LOOKUP_CACHE_LOCK:
                    cached = _BINDING_LOOKUP_CACHE.get(cache_key)
                    if cached is not None and cached[0] == before and cached[1] == thread_id:
                        _BINDING_LOOKUP_CACHE.move_to_end(cache_key)
                        return

        def apply_binding(data: dict[str, Any]) -> dict[str, Any]:
            if data.get(entry_key) == thread_id:
                if use_cache and entry_bytes <= _BINDING_LOOKUP_CACHE_MAX_ENTRY_BYTES:
                    same_fp = _binding_version_token(path)
                    if same_fp is not None:
                        with _BINDING_LOOKUP_CACHE_LOCK:
                            _BINDING_LOOKUP_CACHE[cache_key] = (same_fp, thread_id)
                            _BINDING_LOOKUP_CACHE.move_to_end(cache_key)
                            while len(_BINDING_LOOKUP_CACHE) > _BINDING_LOOKUP_CACHE_MAX_ENTRIES:
                                _BINDING_LOOKUP_CACHE.popitem(last=False)
                return data
            return {**data, entry_key: thread_id}

        @contextmanager
        def on_commit():
            yield
            if not use_cache:
                return
            committed_fp = _binding_version_token(path) if is_kept else _file_fingerprint(path)
            with _BINDING_LOOKUP_CACHE_LOCK:
                for existing_key in [item for item in _BINDING_LOOKUP_CACHE if item[0] == path_str]:
                    _BINDING_LOOKUP_CACHE.pop(existing_key, None)
                if committed_fp is not None and entry_bytes <= _BINDING_LOOKUP_CACHE_MAX_ENTRY_BYTES:
                    _BINDING_LOOKUP_CACHE[cache_key] = (committed_fp, thread_id)
                    while len(_BINDING_LOOKUP_CACHE) > _BINDING_LOOKUP_CACHE_MAX_ENTRIES:
                        _BINDING_LOOKUP_CACHE.popitem(last=False)

        options: dict[str, Any] = {} if blocking else {"blocking": False}
        has_commit_scope = update_json_file_atomic.__module__.endswith(".gateway_parts.io")
        if has_commit_scope:
            options["commit_scope"] = on_commit
        try:
            update_json_file_atomic(path, apply_binding, **options)
        except BaseException:
            if use_cache:
                _evict_binding_cache_for_path(path_str)
            raise
        if use_cache and not has_commit_scope:
            _evict_binding_cache_for_path(path_str)

    # 函数用途: 两份索引是不是都已经指着这个会话；读不懂的一律回答"不是"，由真正的写入去报错。
    def _binding_indexes_name(self, key: str, binding: ChannelBinding) -> bool:
        wanted = ((self.storage.bindings_path, key), (self.storage.user_latest_path, binding.canonical_user_id))
        return all(
            self._read_index_entry_report(path, entry, context="conversation.bindings.read") == (binding.thread_id, None)
            for path, entry in wanted
        )

    def _write_binding_indexes(self, binding: ChannelBinding, *, blocking: bool = True, rows_locked: bool = False) -> None:
        key = _binding_key(
            binding.channel, binding.channel_conversation_id, binding.channel_user_id
        )
        if not rows_locked and self._binding_indexes_name(key, binding):
            return
        with nullcontext(True) if rows_locked else _binding_write_scope(self.storage, blocking=blocking) as held:
            if held:
                _update_locked_kept_row(self.storage.bindings_path, lambda row, _: {**row, key: binding.thread_id})
                _update_locked_kept_row(self.storage.user_latest_path,
                                        lambda row, _: {**row, binding.canonical_user_id: binding.thread_id})
                return
            self._write_single_binding_index(
                self.storage.bindings_path,
                key,
                binding.thread_id,
                blocking=blocking,
                update_lookup_cache=True,
            )
            self._write_single_binding_index(
                self.storage.user_latest_path,
                binding.canonical_user_id,
                binding.thread_id,
                blocking=blocking,
                update_lookup_cache=False,
            )

    # LLM: clone=False只供模块内部列表只读投影；公开load默认独立对象，坏账立即失效，错误上下文保持。
    # 函数用途: 复用未变化线程文件；未被原线程指针发表的新候选不可见，不把半次继任当新会话。
    def _load_path_report(
        self,
        path: Path,
        *,
        thread_id: str = "",
        clone: bool = True,
        use_cache: bool = True,
    ) -> tuple[ConversationThread | None, dict[str, Any] | None]:
        thread, error = _read_thread_record_report(
            path, thread_id=thread_id, clone=clone, use_cache=use_cache
        )
        pending = _thread_predecessor(thread)
        if pending is not None:
            predecessor, scope = pending
            try:
                prior, prior_error = _read_thread_record_report(
                    self.storage.thread_path(predecessor),
                    thread_id=predecessor,
                    clone=clone,
                    use_cache=use_cache,
                )
            except (TypeError, ValueError) as exc:
                return None, runtime_error_report(exc, context="conversation.thread.predecessor")
            if prior_error:
                return None, prior_error
            if not thread_publication_matches(thread.thread_id, prior, scope):
                return None, None
        return thread, error


# LLM: 显式继任链不提供授权；每跳复核准确owner/home及原(channel, account/actor, chat)三元组，环/缺失/越界拒绝。
# 函数用途: 找到所有已成对发表的同通道新会话（默认不限跳数，可选 max_hops 限制）；不读取最近会话、不修改任何计划。
def resolve_thread_successor_chain(store, thread_id: str, *, max_hops: int | None = None, binding=None) -> str:
    threads = getattr(store, "threads", store)
    if max_hops is not None and (isinstance(max_hops, bool) or type(max_hops) is not int or max_hops < 0):
        raise ValueError("THREAD_SUCCESSOR_HOP_LIMIT")
    current = threads.require(thread_id)
    identity = (current.owner_id, current.owner_home)
    scope = ([binding.channel, binding.channel_user_id, binding.channel_conversation_id] if isinstance(binding, ChannelBinding)
        else list(binding) if binding is not None else current.metadata.get("succession_binding"))
    visited = {current.thread_id}
    hops = 0
    while True:
        next_id = _succession_target(current, scope)
        if not next_id:
            return current.thread_id
        if max_hops is not None and hops >= max_hops:
            raise ValueError("THREAD_SUCCESSOR_HOP_LIMIT")
        if not isinstance(next_id, str) or next_id in visited:
            raise ValueError("THREAD_SUCCESSOR_CYCLE")
        try:
            following = threads.require(next_id)
        except KeyError as exc:
            raise ValueError("THREAD_SUCCESSOR_MISSING") from exc
        if not all(identity) or (following.owner_id, following.owner_home) != identity:
            raise ValueError("THREAD_SUCCESSOR_OWNER_MISMATCH")
        if (not isinstance(scope, list) or len(scope) != 3
                or following.metadata.get("predecessor_binding", following.metadata.get("succession_binding")) != scope
                or following.metadata.get("predecessor_thread_id") != current.thread_id
                or not _has_succession_binding(current, scope) or not _has_succession_binding(following, scope)):
            raise ValueError("THREAD_SUCCESSOR_CHANNEL_MISMATCH")
        visited.add(next_id)
        current = following
        hops += 1


# LLM: 空三元组仅适用于原本无绑定的Web线程；不得用空目标穿越到IM或另一chat。
# 函数用途: 对照原线程绑定验证一条继任链的固定通道范围。
def _has_succession_binding(thread, scope):
    return (not thread.channel_bindings if scope == ["", "", ""] else any(
        [row.channel, row.channel_user_id, row.channel_conversation_id] == scope for row in thread.channel_bindings))


# LLM: 每个准确三元组单独继任；旧字段仅作同范围兼容，不能用另一通道的指针作fallback。
# 函数用途: 从原记录取指定通道的显式后继编号。
def _succession_target(thread, scope):
    if not isinstance(scope, list) or len(scope) != 3 or any(not isinstance(value, str) for value in scope):
        return None
    mapping = thread.metadata.get("succession_by_binding", {})
    if not isinstance(mapping, dict):
        raise ValueError("THREAD_SUCCESSOR_CHANNEL_MISMATCH")
    key = "\x1f".join(scope)
    if key in mapping:
        return mapping[key]
    return thread.metadata.get("successor_thread_id") if thread.metadata.get("succession_binding") == scope else None


# LLM: 原线程update_atomic是唯一发表点；先私有准备带predecessor的新文件，未发表候选对load/list不可见；失败不触后台账。
# 函数用途: 同绑定锁内复核身份、前台空闲及可选CAS，原子发表空白会话；重试修复索引，只清理本次确已创建的候选。
def _succeed_thread(threads, thread_id, *, title, binding, validate=None):
    from .store import ConversationStore

    original = threads.require(thread_id)
    if not original.owner_id or not original.owner_home:
        raise ValueError("THREAD_SUCCESSOR_OWNER_REQUIRED")
    bindings = original.channel_bindings
    selected = binding or (bindings[0] if len(bindings) == 1 else None)
    if (bindings and selected is None) or selected is not None and selected not in bindings:
        raise ValueError("THREAD_SUCCESSOR_CHANNEL_AMBIGUOUS")
    scope = [selected.channel, selected.channel_user_id, selected.channel_conversation_id] if selected else ["", "", ""]
    created, created_written = None, False
    with threads.channel_transition(channel=scope[0], channel_conversation_id=scope[2], channel_user_id=scope[1]), ExitStack() as activity_locks:
        base_path = threads.storage.thread_path(thread_id)
        if kept_files.will_use_kept(base_path):
            successor_id = resolve_thread_successor_chain(threads, thread_id, binding=scope)
            if successor_id == thread_id:
                successor_id = new_id("thread")
            thread_paths = (base_path, threads.storage.thread_path(successor_id))
        else:
            successor_id, thread_paths = None, (base_path,)
        # LLM: updater只由原文件锁调用；重复提交不分叉，偏好取同锁最新值，旧运行索引完整保留。
        # 函数用途: 准备新记录，并把前后关系与旧视图归档一起写入原线程的单次提交。
        def apply(latest):
            nonlocal created, created_written
            if (latest.owner_id, latest.owner_home) != (original.owner_id, original.owner_home):
                raise ValueError("THREAD_SUCCESSOR_OWNER_MISMATCH")
            if not _has_succession_binding(latest, scope):
                raise ValueError("THREAD_SUCCESSOR_CHANNEL_MISMATCH")
            if validate is not None:
                validate(latest)
            if _succession_target(latest, scope):
                return latest
            if not held:
                activity_locks.enter_context(locked_file_transition(threads.storage.background_claim_path(thread_id)))
            claim, error = ConversationStore(threads.storage.root, initialize=False).claims.load_report(thread_id)
            if error:
                raise ValueError("THREAD_SUCCESSOR_CLAIM_UNAVAILABLE")
            if claim.get("status") in {"claimed", "running"} and claim.get("recover_same_task_only") is True:
                raise ValueError("NEW_SESSION_BUSY")
            stamp = now(None)
            metadata = {
                key: copy.deepcopy(value)
                for key, value in latest.metadata.items()
                if key in {
                    "provider",
                    "model",
                    "permission_mode",
                    "packs",
                    "verbose_level_source",
                    "route_mode.v1",
                    "session_space.v1",
                }
            }
            if not (latest.cwd or latest.workspace_root or latest.runtime_workspace_roots):
                # /new 刚创建的后继还没有消息，首次绑定凭据只签给这个新线程。
                metadata[_METADATA_WORKSPACE_UNBOUND] = True
            portal = latest.metadata.get("plugin_host_v2", {})
            if isinstance(portal, dict) and portal:
                metadata["plugin_host_v2"] = {key: copy.deepcopy(value) for key, value in portal.items()
                    if key in {"permission_mode", "preferred_pack_ids", "installation_ref", "workspace_ref"}}
                metadata["plugin_host_v2"].update(revision=1, receipts={}, msg_bytes=0)
            metadata.update(predecessor_thread_id=latest.thread_id, predecessor_binding=scope, succession_binding=scope)
            created = ConversationThread(thread_id=successor_id or new_id("thread"), canonical_user_id=latest.canonical_user_id,
                owner_id=latest.owner_id, owner_home=latest.owner_home, title=title or "新会话",
                cwd=latest.cwd, workspace_root=latest.workspace_root, runtime_workspace_roots=latest.runtime_workspace_roots,
                model_profile_id=latest.model_profile_id, model_selection_revision=latest.model_selection_revision,
                model_selection_source=latest.model_selection_source,
                model_selection_last_explicit_revision=latest.model_selection_last_explicit_revision,
                model_selection_selected_at=latest.model_selection_selected_at,
                reasoning_effort=latest.reasoning_effort, verbose_level=latest.verbose_level,
                decision_settings=copy.deepcopy(latest.decision_settings), learning_source=copy.deepcopy(latest.learning_source),
                metadata=metadata, created_at=stamp, updated_at=stamp)
            if latest.model_profile_id == "default" and latest.model_selection_source in {"default", "inherited"}:
                # 前任只有建档时的"default"占位（从未选过模型）：继任是新会话，按_create取owner当前默认；显式/自动选择原样继承。
                initial = threads.model_default() if threads.model_default is not None else ""
                if initial and initial != "default":
                    created = replace(created, model_profile_id=initial, model_selection_source="default")
            if selected is not None:
                created = replace(created, channel_bindings=(replace(selected, thread_id=created.thread_id, last_active_at=stamp),))
            create_thread_atomic(threads, created, **({"thread_locked": True} if held else {}))
            created_written = True
            links = {**latest.metadata.get("succession_by_binding", {}), "\x1f".join(scope): created.thread_id}
            compatibility = {} if latest.metadata.get("successor_thread_id") else {
                "successor_thread_id": created.thread_id, "succeeded_at": stamp, "succession_binding": scope}
            return replace(latest, status="archived", updated_at=stamp,
                metadata={**latest.metadata, **compatibility, "succession_by_binding": links})

        with _binding_write_scope(threads.storage, thread_paths, claim=threads.storage.background_claim_path(thread_id),
                                  bindings=selected is not None) as held:
            locked_update = {"thread_locked": True} if held else {}
            try:
                archived = threads.update_atomic(thread_id, apply, **locked_update)
            except BaseException:
                if not held and created is not None and created_written:
                    candidate_path = threads.storage.thread_path(created.thread_id)
                    published, _ = _read_thread_record_report(threads.storage.thread_path(thread_id), thread_id=thread_id)
                    candidate, _ = _read_thread_record_report(candidate_path, thread_id=created.thread_id)
                    if (published is not None and _succession_target(published, scope) != created.thread_id
                            and candidate is not None and candidate.to_dict() == created.to_dict()):
                        root_key = _dir_mutation_key(threads.storage.threads_dir)
                        _enter_non_display_mutation(root_key)
                        try:
                            if kept_files.active_ref(candidate_path) is not None:
                                dir_before = _stamp(threads.storage.threads_dir)
                                kept_files.remove(candidate_path, missing_ok=True, durable=False)
                                _drop_thread_overlay(candidate_path)
                                _drop_cached_thread(candidate_path)
                                from .thread_read_index import publish_thread

                                publish_thread(threads, candidate_path, source_before=dir_before)
                            else:
                                from ..common.nofollow_fs import unlink_file_beneath

                                unlink_file_beneath(threads.storage.threads_dir, (created.thread_id + ".json",))
                        finally:
                            _exit_non_display_mutation(root_key, mutated=True)
                raise
            current = threads.require(resolve_thread_successor_chain(threads, archived.thread_id, binding=scope))
            if current.metadata.get("succession_published") is not True:
                if held and current.thread_id != successor_id:
                    raise BlockingIOError("conversation successor changed before publication")
                current = threads.update_atomic(current.thread_id, lambda row: replace(row,
                    metadata={**row.metadata, "succession_published": True}), **locked_update)
            for row in current.channel_bindings:
                threads._write_binding_indexes(row, **({"rows_locked": True} if held else {}))
        return current


# LLM: 非规范副本名只记DEBUG且不读取；合法名称的坏账仍报告，目录过滤先于limit，最终切片才深拷贝。
# 函数用途: 扫描原目录并筛选同目录线程，只克隆实际返回的记录。
def _workspace_thread_report(threads: ThreadStore, *, limit: int,
                             workspace_dir: str | None) -> tuple[list[ConversationThread], list[dict[str, Any]]]:
    selected: list[ConversationThread] = []
    load_errors: list[dict[str, Any]] = []
    root = _normalized_workspace_key(workspace_dir) if workspace_dir is not None else None
    if kept_files.active_dir(threads.storage.threads_dir) is not None:
        paths = [threads.storage.threads_dir / name for name in kept_files.listing(threads.storage.threads_dir, "*.json")]
    else:
        paths = sorted(threads.storage.threads_dir.glob("*.json"))
    for path in paths:
        try:
            validate_opaque_id(path.stem, kind="thread_id")
        except ValueError:
            logger.debug("Ignoring noncanonical thread record path=%s", path)
            continue
        thread, error = threads._load_path_report(path, clone=False)
        if thread is not None and (root is None or (thread.workspace_root
                and _normalized_workspace_key(thread.workspace_root) == root)):
            selected.append(thread)
        if error is not None:
            load_errors.append(error)
    selected.sort(key=lambda item: item.updated_at)
    return [_clone_cached_thread(row) for row in (selected if limit <= 0 else selected[-limit:])], load_errors


# LLM: 无通道创建仍用原原子写钩子；实现移到类外以保持ThreadStore尺寸，不增加状态源。
# 函数用途: 验证目录并保存独立主会话，不更新通道或最近用户索引。
def _create_workspace_thread(threads: ThreadStore, *, canonical_user_id: str, title: str,
                             workspace_root: str, cwd: str, owner_id: str, owner_home: str,
                             runtime_workspace_roots: tuple[str, ...]) -> ConversationThread:
    from .workspace_context import existing_workspace_directory

    root = str(existing_workspace_directory(workspace_root or cwd)) if workspace_root or cwd else ""
    model = threads.model_default() if threads.model_default is not None else ""
    current = now(None)
    return create_thread_atomic(threads, ConversationThread(
        thread_id=new_id("thread"), canonical_user_id=canonical_user_id, title=title,
        owner_id=owner_id, owner_home=owner_home, cwd=root, workspace_root=root,
        runtime_workspace_roots=runtime_workspace_roots or ((root,) if root else ()),
        model_profile_id=model, model_selection_revision=1 if model else 0,
        model_selection_source="default" if model else "unknown", created_at=current, updated_at=current,
    ))


# LLM: 授权归上层workspace_context；原锁内读取最新目录版本，避免两个切换都持旧版本成功。
# 函数用途: 检查目录并用原线程事务提交目录修订，不修改其他线程和运行绑定。
def _switch_thread_workspace(threads: ThreadStore, thread_id: str, workspace_dir: str, *,
                             expected_revision: int | None) -> ConversationThread:
    from .workspace_context import existing_workspace_directory

    root = str(existing_workspace_directory(workspace_dir))

    # LLM: 只更新目录字段与目录修订，其它并发字段沿原记录保留。
    # 函数用途: 在同一文件锁内核对CAS并替换目录。
    def apply(thread: ConversationThread) -> ConversationThread:
        if expected_revision is not None and (type(expected_revision) is not int or thread.revision != expected_revision):
            raise RuntimeError("WORKSPACE_REVISION_CONFLICT")
        return replace(thread, cwd=root, workspace_root=root, runtime_workspace_roots=(root,),
                       revision=thread.revision + 1, updated_at=max(thread.updated_at, now(None)))

    return threads.update_atomic(thread_id, apply)


# LLM: 只在代次未推进时写 compact_vision_failed_generation=当前代次；不碰 consecutive_failures/failure_code，因此不进熔断。
#   放在类外是为了不再撑大 ThreadStore；仍走同一 update_atomic 原子更新。
# 函数用途: 记录本代次随图摘要失败过，让下一次压缩改走归档引用。
def record_thread_compact_vision_failure(
    threads: ThreadStore,
    thread_id: str,
    *,
    expected_generation: int,
    now: float | None = None,
) -> ConversationThread:
    current = now if now is not None else time.time()

    # LLM: 线程存储原子更新回调；仅原锁内消费当前代数，不覆盖并发胜出状态，联测压缩提交。
    # 函数用途: 仅在原压缩代数仍匹配时标记视觉摘要失败，沿原线程原子更新。
    def apply(thread: ConversationThread) -> ConversationThread:
        if thread.compact_generation != expected_generation:
            return thread
        return replace(thread, compact_vision_failed_generation=thread.compact_generation, updated_at=current)

    return threads.update_atomic(thread_id, apply)


# LLM: 线程来源只接受合法投影；调用方传坏值或旧入口不传时归一为空（未知、不可学），
#   辅助事实不能反过来拒绝线程创建，也不能把未知猜成用户。
# 函数用途: 归一线程创建时的宿主来源投影。
def _thread_learning_source(value: object) -> dict[str, Any]:
    from .learning_source import thread_source_projection

    return thread_source_projection(value) or {}


# LLM: 只新增无通道绑定的精确线程；复用原JSON锁/私有原子写，任何既有或损坏文件均不覆盖，调用方负责授权与幂等。
# 函数用途: 给宿主领域适配器提供不伪造channel绑定的线程创建钩子。
def create_thread_atomic(threads: ThreadStore, thread: ConversationThread, *, thread_locked: bool = False) -> ConversationThread:
    path = threads.storage.thread_path(thread.thread_id)

    # LLM: 检查与落盘在原per-path锁内，空JSON、坏JSON和链接也不是可覆盖的空槽。
    # 函数用途: 只在路径确实不存在时返回新线程内容。
    def create(payload: dict) -> dict:
        exists_now = (
            kept_files.exists(path)
            if kept_files.active_ref(path) is not None
            else (path.exists() or path.is_symlink())
        )
        if payload or exists_now:
            raise FileExistsError("conversation thread already exists")
        return thread.to_dict()

    root_key = threads._dir_key() if isinstance(threads, ThreadStore) else _dir_mutation_key(threads.storage.threads_dir)
    _drop_thread_overlay(path)
    ref = kept_files.active_ref(path)
    lock = locked_file_transition(path) if ref is not None and not thread_locked else nullcontext()
    with lock, _owner_kept_tx(path, durable=False):
        _enter_non_display_mutation(root_key)
        dir_before = _stamp(threads.storage.threads_dir)
        try:
            if ref is None:
                result = update_json_file_atomic(path, create)
            else:
                def insert(_data, exists):
                    if exists:
                        raise FileExistsError("conversation thread already exists: retained_rows=1")
                    return thread.to_dict()

                result = _update_locked_kept_row(path, insert)
        finally:
            _exit_non_display_mutation(root_key, mutated=True)
            _drop_cached_thread(path)
        from .thread_read_index import publish_thread
        publish_thread(threads, path, source_before=dir_before)
    return ConversationThread.from_dict(result)
