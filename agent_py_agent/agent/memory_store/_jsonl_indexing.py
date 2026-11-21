# LLM: 正式文本投影只归MemoryReadIndex；删除清理显式透传仍持有的quota准入，不重入非重入配额锁。
# 模块用途: 复核冷热索引候选、保留向量CAS并执行删除后的派生正文清理。
from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..backends.bounded_call import BoundedCallExitUnconfirmedError
from ..common.global_write_commit import GlobalWriteCommitUnavailable, execute_global_write
from ..common.global_write_guard import GlobalWriteInWorkerError
from ..common.owner_write_errors import (
    LocalControlCoordinatorUnavailable,
    OwnerManagementIngressUnavailable,
)
from ..common.request_execution_ports import (
    RequestExecutionContextUnavailable,
    RequestExecutionOutcomeUncertainError,
)
from ..common.tool_write_context import ToolWriteContextUnavailable

_NATIVE_MEMORY_ERRORS = (GlobalWriteCommitUnavailable, GlobalWriteInWorkerError,
    LocalControlCoordinatorUnavailable, OwnerManagementIngressUnavailable,
    RequestExecutionContextUnavailable, RequestExecutionOutcomeUncertainError,
    ToolWriteContextUnavailable, BoundedCallExitUnconfirmedError)

if TYPE_CHECKING:
    from .jsonl import MemoryRecord


@dataclass
class _VectorIndexBatch:
    memory: object
    pid: int = field(default_factory=os.getpid)
    thread: int = field(default_factory=threading.get_ident)
    active: bool = True
    records: dict = field(default_factory=dict)


_VECTOR_INDEX_BATCH: ContextVar[_VectorIndexBatch | None] = ContextVar("memory_vector_index_batch", default=None)


# LLM: 只复用同memory/进程/线程的活栈；复制Context不延长寿命，最多32条，正式事实仍是唯一权威。
# 函数用途: 将本批已提交的非删除向量合成一次upsert_many，退出后再允许候选确认终态。
@contextmanager
def vector_index_batch(memory):
    active = _active_vector_batch(memory)
    if active is not None:
        yield
        return
    batch = _VectorIndexBatch(memory)
    token = _VECTOR_INDEX_BATCH.set(batch)
    try:
        yield
        if batch.records:
            memory._index_vectors(list(batch.records.values()))
    finally:
        batch.active = False
        _VECTOR_INDEX_BATCH.reset(token)


# LLM: 活上下文不授写权，只在原实例已经完成正式提交后聚合派生索引。
# 函数用途: 拒绝异线程、旧进程和已退出上下文的向量批次复用。
def _active_vector_batch(memory):
    batch = _VECTOR_INDEX_BATCH.get()
    return batch if (batch is not None and batch.memory is memory and batch.active
                     and batch.pid == os.getpid() and batch.thread == threading.get_ident()) else None


# LLM: 正式提交与派生清理分开报告，不得把待清理隐私副本当完整成功。
# 类用途: 表达删除已生效但仍有必要清理责任。
class RemovalCleanupError(RuntimeError):
    # LLM: formal_memory_changed只能来自本轮真实提交，历史恢复不得据已有墓碑置True。
    # 函数用途: 携带正式变更事实及清理失败信息。
    def __init__(self, message: str, *, formal_memory_changed: bool = False):
        super().__init__(message)
        self.formal_memory_changed = formal_memory_changed


# LLM: 原native异常必须同对象穿出，普通删除后清理故障保留准确partial回执。
# 函数用途: 在正式删除已提交后保护候选、日志及派生清理阶段。
@contextmanager
def removal_cleanup_phase(*, formal_memory_changed: bool, enabled: bool = True):
    try:
        yield
    except Exception as exc:
        if isinstance(exc, _NATIVE_MEMORY_ERRORS) or not enabled:
            raise
        raise RemovalCleanupError('REMOVE_CLEANUP_PENDING', formal_memory_changed=formal_memory_changed) from exc


# LLM: 此mixin没有正式正文权威或旧workspace投影读写口；向量与删除只消费同一逻辑库。
# 类用途: 集中冷热候选复核、向量版本核验及删除清理。
class JsonlMemoryIndexMixin:
    # LLM: 索引缺失/未追平返回None供权威降级，错误不能伪装完整零命中。
    # 函数用途: 查询本代冷热索引并回读当前分片，返回真实coverage。
    def _search_tier_index(self, query, top_k, *, scopes=None, include_semantic=False):
        from .read_index import MemoryReadIndex, MemoryReadIndexGenerationConflict

        index = MemoryReadIndex(self.path)
        options = {"scopes": scopes} if scopes is not None else {}
        if include_semantic:
            options["include_semantic"] = True
        for _attempt in range(2):
            try:
                candidates, coverage = index.query(query, limit=min(1000, max(1, top_k)), **options)
                if coverage["status"] not in ("complete", "partial"):
                    return None, coverage
                return index.resolve(candidates, operation_id=coverage["operation_id"]), coverage
            except MemoryReadIndexGenerationConflict:
                continue
            except Exception as exc:
                if getattr(self, "coordinator_io", False) and isinstance(exc, _NATIVE_MEMORY_ERRORS):
                    raise
                return None, {"status": "unavailable", "reason_code": type(exc).__name__}
        return None, {"status": "stale", "reason_code": "MEMORY_READ_INDEX_GENERATION_CONFLICT"}

    # LLM: 路径键只给后台向量任务隔离owner，不作为旧LocalStore memory命中转换依据。
    # 函数用途: 返回本库向量补齐任务的稳定身份键。
    def _memory_path_key(self) -> str:
        try:
            return str(self.path.resolve())
        except Exception:
            return str(self.path)

    # LLM: 正式提交后更新派生索引；清理和读索引均透传仍持有的_admission，普通独立调用保持重新准入。
    # 函数用途: 同步向量、追平读索引并清理删除副本，不重复取得晋升持有的配额锁。
    def _after_commit_indexes(self, records: list[MemoryRecord], *, _admission=None) -> None:
        removed = {record.entry_id for record in records if record.action == "remove"}
        if removed:
            try:
                _purge_removed_indexes(self, removed, admission=_admission)
            except RemovalCleanupError as exc:
                raise RemovalCleanupError("REMOVE_CLEANUP_PENDING", formal_memory_changed=True) from exc
        if _admission is None or not _admission.enabled:
            self._project_committed_vectors(records)
        if records and not removed:
            try:
                self.rebuild_read_index(**({} if _admission is None else {"_admission": _admission}))
            except Exception as exc:
                if getattr(self, "coordinator_io", False) and isinstance(exc, _NATIVE_MEMORY_ERRORS):
                    raise
                # 可重建投影失败不撤销已提交事实，下次正常写入继续按水位推进。

    def _project_committed_vectors(self, records: list[MemoryRecord]) -> None:
        """用已提交事实的身份派生向量，调用方须先释放有限配额准入。"""
        active = _active_vector_batch(self)
        if active is not None:
            for record in records:
                if record.action == "remove":
                    active.records.pop(record.entry_id, None)
                    continue
                active.records[record.entry_id] = record
                if len(active.records) >= 32 and not getattr(self.quota_enforcer, 'max_bytes', 0):
                    self._index_vectors(list(active.records.values()))
                    active.records.clear()
        else:
            pending = [record for record in records if record.action != "remove"]
            if len(pending) == 1:
                self._index_vector(pending[0])
            else:
                self._index_vectors(pending)
    # LLM: 删除与恢复共用，外层quota活准入显式复用；禁用embedding仍须清理，失败可重试。
    # 函数用途: 严格清理当前owner精确记忆身份的派生正文。
    def purge_removed_indexes(self, entry_id: str, *, _admission=None) -> None:
        _purge_removed_indexes(self, entry_id, admission=_admission)

    # LLM: 正文删除前沿原remember工具账本脱敏，保留操作身份，失败时不修改正式库。
    # 函数用途: 精确清除当前owner审计及幂等账本中的被删正文。
    def _redact_local_tool_ledgers(self, contents: set[str]) -> None:
        if not self.local_store or not contents:
            return
        redact = getattr(self.local_store, "redact_tool_ledger_content", None)
        if callable(redact):
            redact(tool="remember", contents=contents)


# LLM: 同一正式锁下计算完整冷热有效文本，保留所有模型指纹及其它仍引用的同文缓存键。
# 函数用途: 严格回收孤儿文本向量并保留native失败。
def _purge_text_vector_orphans(memory, *, admission=None) -> int:
    from ..common.json_io import locked_json_path
    from .jsonl import _quota_admission

    with _quota_admission(memory.quota_enforcer, admission) as admission, locked_json_path(memory.path, **({} if not getattr(memory, "coordinator_io", False) else {"birth_commit": _coordinator_index_write})):
        dropped, error = memory.reclaim_text_cache_orphans(**({} if admission is None else {"_admission": admission}))
        if error:
            raise RemovalCleanupError("REMOVE_CLEANUP_PENDING")
        return dropped


# LLM: 批量删除精确ID并只扫描一次孤儿缓存；透传当前quota准入，原native异常先透传。
# 函数用途: 清除冷热历史、SQLite、向量与外置正文，失败保待清理责任。
def _purge_removed_indexes(memory, entry_id: str | set[str], *, admission=None) -> None:
    from ..retrieval.vector_store import VectorStore
    from ..user_space.owner_quota import OwnerQuotaExceeded, OwnerQuotaUnavailable
    from .jsonl import _quota_admission

    try:
        with _quota_admission(memory.quota_enforcer, admission) as admission:
            from ._jsonl_maintenance import purge_tier_copies

            removed_ids = {entry_id} if isinstance(entry_id, str) else set(entry_id)
            purge_tier_copies(memory, admission=admission, entry_ids=removed_ids)
            store = memory._vector_store()
            if store is None:
                if getattr(memory, "coordinator_io", False):
                    store = memory._vector_store_cache
                    if store is None:
                        store = VectorStore(memory._vector_store_path(), coordinator_io=True)
                        memory._vector_store_cache = store
                else:
                    store = VectorStore(memory._vector_store_path())
            from .jsonl import _materialize_memory_events, _projection_quota, _strict_memory_events

            # 永久正文hash屏障可能同时遮蔽另一个ID；同formal锁内核全库（含过期事实），只清确已无权威引用的向量。
            with memory._locked_memory():
                live = {row.entry_id for row in _materialize_memory_events(
                    _strict_memory_events(memory.path), include_expired=True)}
                removed_ids.update(set(store.ids()) - live)
                options = _projection_quota(admission)
                try:
                    if len(removed_ids) == 1:
                        store.remove(next(iter(removed_ids)), **options)
                    else:
                        store.remove_many(removed_ids, purge=True, **options)
                except (OwnerQuotaExceeded, OwnerQuotaUnavailable):
                    if not options:
                        raise
                    store.discard(**options)
                if memory.local_store is not None:
                    for removed_id in removed_ids:
                        memory.local_store.delete_record(memory.local_store.make_record_id("memory", removed_id))
            _purge_text_vector_orphans(memory, admission=admission)
    except Exception as exc:
        if getattr(memory, "coordinator_io", False) and isinstance(exc, _NATIVE_MEMORY_ERRORS):
            raise
        raise RemovalCleanupError("REMOVE_CLEANUP_PENDING") from exc


# LLM: 只消费当前原global scope，不保存callback，不把扫描/锁等待搬入Root。
# 函数用途: 为现有C正式锁FD出生复用原同步末门。
def _coordinator_index_write(operation):
    return execute_global_write(operation, require_scope=True)


# LLM: 仅表示权威降级达到显式预算，不吞坏根、坏hash或nofollow权限错误。
# 类用途: 让预算耗尽返回真实partial而非全库扫描。
class _AuthorityScanLimit(Exception):
    pass


# LLM: stat只做提前预算与末尾漂移检测，实际读取仍走nofollow并设置字节硬上限。
# 函数用途: 记录一条权威路径的本次物理身份，不创建文件。
def _scan_stamp(path):
    try:
        value = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return None
    return value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns


# LLM: 仅校验内部续扫游标结构，非法或非整数游标一律忽略并退回从头扫描。
# 函数用途: 解析可选续扫游标，合法时返回 (operation_id, segment_idx, offset)。
def _parse_scan_continuation(continuation: object) -> tuple[str, int, int] | None:
    if not isinstance(continuation, dict):
        return None
    op_id = continuation.get("operation_id")
    raw_cursor = continuation.get("cursor")
    if (
        isinstance(op_id, str)
        and op_id
        and isinstance(raw_cursor, (list, tuple))
        and len(raw_cursor) == 2
        and type(raw_cursor[0]) is int
        and type(raw_cursor[1]) is int
        and raw_cursor[0] >= 0
        and raw_cursor[1] >= 0
    ):
        return op_id, raw_cursor[0], raw_cursor[1]
    return None


# LLM: 控制源、墓碑与分片累计计费；换代最多重读两次且不重置预算，真损坏拒绝，未核全屏障不暴露正文。
#   可选 continuation=(operation_id, cursor) 仅在同代同 operation_id 下跳过已扫描分片/偏移，错代或异常游标退回 [0, 0]。
# 函数用途: 有界读取当前权威候选，并报告实际解析条数/字节与停止位置。
def bounded_authority_records(memory, *, max_records, max_bytes, continuation=None):
    import hashlib
    import json
    import time

    from ..common.nofollow_fs import NoFollowPathError, read_bytes_beneath
    from ._jsonl_maintenance import require_maintenance_event
    from .generation_manifest import MemoryGenerationStore, _merge_access_stamp
    from .jsonl import (
        _materialize_memory_events,
        _memory_record_from_obj,
        _tombstone_path,
        _with_legacy_identity,
        memory_content_hash,
    )

    store = MemoryGenerationStore(memory.path)
    controls = [store.manifest_path, store.tombstones.path, _tombstone_path(memory.path), store.tombstones.index.path]
    used, scanned, examined = 0, 0, 0
    cache = {}
    parsed_cont = _parse_scan_continuation(continuation)
    resume_op_id, resume_seg, resume_off = parsed_cont if parsed_cont is not None else (None, 0, 0)

    # LLM: 预算先于正文；底层最多多读一个拒绝探测字节，只转换明确超限错误，不吞完整性错误。
    # 函数用途: 读取一个受预算约束的私有权威文件。
    def read(path):
        nonlocal used
        if path in cache:
            return cache[path]
        stamp = _scan_stamp(path)
        if stamp is not None and stamp[2] > max_bytes - used:
            raise _AuthorityScanLimit()
        try:
            value = read_bytes_beneath(path.parent, (path.name,), max_bytes=max_bytes - used, require_dir_fd=True)
        except ValueError as exc:
            if str(exc) != "managed file exceeds read limit":
                raise
            used = max_bytes
            raise _AuthorityScanLimit() from exc
        used += len(value or b"")
        cache[path] = value
        return value

    # LLM: 新账、旧墓碑及正文共用同一条数硬限，重复代次重读也累计，不凭去重后的条数少计。
    # 函数用途: 在解码下一个权威记录前扣除预算。
    def charge_record():
        nonlocal scanned
        if scanned >= max_records:
            raise _AuthorityScanLimit()
        scanned += 1

    for attempt in range(3):
        cache.clear()
        stamps = {path: _scan_stamp(path) for path in controls}
        records, barrier_ready, root, partial, cursor = [], False, None, False, None
        try:
            root = store.manifest(_read=read)
            with store.tombstones.snapshot(_read=read):
                barrier_ready = True
            if barrier_ready:
                try:
                    segments = root["segments"] if root else [{"path": memory.path.name}]
                    if root is None:
                        stamps[memory.path] = _scan_stamp(memory.path)
                    resuming = bool(root and resume_op_id and root.get("operation_id") == resume_op_id)
                    for number, segment in enumerate(segments):
                        if resuming and number < resume_seg:
                            continue
                        cursor = [number, resume_off if resuming and number == resume_seg and resume_off > 0 else 0]
                        expires = segment.get("expires_before")
                        if type(expires) in (int, float) and 0 < expires <= time.time():
                            continue
                        if examined >= max_records:
                            raise _AuthorityScanLimit()
                        body = read(memory.path.parent / segment["path"])
                        if root and (body is None or hashlib.sha256(body).hexdigest() != segment["sha256"]):
                            raise ValueError("MEMORY_GENERATION_UNREADABLE")
                        lines = [line for line in (body or b"").splitlines() if line.strip()]
                        if root and len(lines) != segment["count"]:
                            raise ValueError("MEMORY_GENERATION_UNREADABLE")
                        access = store.segment_access(segment, read=read) if root else {}
                        for offset, line in enumerate(lines):
                            if resuming and number == resume_seg and offset < resume_off:
                                continue
                            cursor = [number, offset]
                            if examined >= max_records:
                                raise _AuthorityScanLimit()
                            examined += 1
                            payload = json.loads(line)
                            _merge_access_stamp(payload, access)
                            record = _memory_record_from_obj(payload)
                            require_maintenance_event(record)
                            if root and record.expires_at and record.expires_at <= time.time():
                                continue
                            if not record.expires_at or record.expires_at > time.time():
                                charge_record()
                            records.append(_with_legacy_identity(record))
                    cursor = None
                finally:
                    records = _materialize_memory_events(records)
                    # 文件读取及并发写期间不占SQLite读锁；最终点查再取最新一致快照。
                    with store.tombstones.snapshot(_read=read) as barrier:
                        blocked = barrier.blocked((r.entry_id, memory_content_hash(r.content)) for r in records)
                    records = [r for r in records if r.entry_id not in blocked]
        except _AuthorityScanLimit:
            partial = True
            if root is None or not barrier_ready:
                records = []
        except (OSError, ValueError) as exc:
            if isinstance(exc, (*_NATIVE_MEMORY_ERRORS, NoFollowPathError)):
                raise
            if not any(_scan_stamp(path) != stamp for path, stamp in stamps.items()):
                raise
            if attempt == 2:
                raise ValueError("MEMORY_GENERATION_CHANGED") from exc
            continue
        if any(_scan_stamp(path) != stamp for path, stamp in stamps.items()):
            if attempt < 2 and used < max_bytes and scanned < max_records:
                continue
            records, partial, cursor = [], True, None
        break
    return records, {"partial": partial, "scanned_records": scanned, "scanned_bytes": used,
        "examined_records": examined,
        "max_records": max_records, "max_bytes": max_bytes,
        "continuation": {"operation_id": root["operation_id"], "cursor": cursor} if root and cursor else None}
