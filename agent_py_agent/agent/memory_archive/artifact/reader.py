# LLM: 索引缓存只复用同FD元数据下的解析/字面索引，不缓存授权；匹配路径、scope与正文仍逐次严格验证。
# 模块用途: 缓存索引及已验证正文计算，避免逻辑引用触发历史路径解析风暴。
from __future__ import annotations

"""explicit refs-only-to-body reader for externalized tool output artifacts."""

import codecs
import hashlib
import io
import json
import os
import sqlite3
import stat
import threading
import time
from bisect import bisect_left, bisect_right
from collections import OrderedDict
from collections.abc import Mapping
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from errno import ELOOP
from pathlib import Path
from typing import Any

from ...artifacts.registry_projection_cache import _retained_tree_bytes
from ...common.home_paths import owner_run_storage_key
from ...common.nofollow_fs import (
    _openat_file,
    _supports_dir_fd,
    open_directory_beneath,
    open_readonly_file_beneath,
)
from ...common.step_looks import step_real_path
from ...common.tool_index_stream import (
    _verified_mark_offset,
    tool_index_prescreen_pattern,
)
from ...common.tool_output_paths import (
    TOOL_OUTPUT_INDEX_DEADLINE,
    TOOL_OUTPUT_INDEX_LOOKUP_MAX_CURSORS,
    TOOL_OUTPUT_SEALED_MANIFEST_NAME,
    TOOL_OUTPUT_SEALED_SEGMENT_RE,
    RunPackReadError,
    ToolOutputIndexLookupTimeout,
    check_tool_output_index_deadline,
    historical_tool_output_index_paths,
    revalidate_historical_tool_output_index_paths,
    sealed_tool_output_index_digests_in,
    sealed_tool_output_index_paths_in,
)
from ...settings.defaults import DEFAULT_TOOL_ARTIFACT_INDEX_LOOKUP_TIMEOUT_MS
from ...user_space import packed_run_tool_output_index_paths
from ...user_space.tool_output_index import (
    iter_decoded_tool_index_objects,
    tool_output_index_paths_for_lookup,
)
from ..tool_output_externalizer import _BLOB_BLOCK_SIZE
from ..tool_output_retention import retired_tool_output
from .offset_index import (
    ARTIFACT_OFFSET_APPEND_WITNESS_FILE,
    ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES,
    ARTIFACT_OFFSET_MIN_BYTES,
    ArtifactOffsetIndexes,
    index_generation,
    tolerant_json,
)
from .offset_pages import ArtifactOffsetPages, pages_doc_name
from .read_modes import (
    ArtifactContentReadRequest,
    ArtifactContentReadResult,
    _normalize_read_mode,
    _read_chars_limit,
    read_artifact_content_by_mode,
)

# 本次prepare仅保存已验证负命中的身份，不留源行/候选；不可变值避免复制context跨线程共享扩张。
_PREPARE_INDEX_READ: ContextVar[tuple | None] = ContextVar("artifact_prepare_index_read", default=None)


# LLM: Cache only verified content/index objects; locks guard LRU mutations, never filesystem IO, hashing or parsing.
# 类用途: 为内联正文和blob字符索引提供双上限的线程安全进程内缓存。
class _VerifiedArtifactCache:
    # LLM: Each cache has at most 32 keys; oversized values are returned by callers but never retained.
    # 函数用途: 创建独立的条目数与驻留字节预算。
    def __init__(self, max_bytes: int):
        self.max_bytes = max_bytes
        self.entries: OrderedDict = OrderedDict()
        self.bytes = 0
        self.lock = threading.Lock()

    # LLM: A hit is a computation reuse hint only, not evidence that current file bytes or scope are valid.
    # 函数用途: 取出并提升最近访问条目，不执行读取或授权。
    def get(self, key):
        with self.lock:
            entry = self.entries.get(key)
            if entry is not None:
                self.entries.move_to_end(key)
                return entry[0]
        return None

    # LLM: Measure trees outside the lock and replace/evict atomically; shared objects count once per entry.
    # 函数用途: 超预算不留存，按字节及32键上限淘汰旧结果；返回是否留存（拒存的大索引改由持久偏移页服务）。
    def put(self, key, value) -> bool:
        cost = _retained_tree_bytes((key, value), set())
        with self.lock:
            old = self.entries.pop(key, None)
            if old is not None:
                self.bytes -= old[1]
            if cost > self.max_bytes:
                return False
            while self.entries and (len(self.entries) >= 32 or self.bytes + cost > self.max_bytes):
                _, (_, removed) = self.entries.popitem(last=False)
                self.bytes -= removed
            self.entries[key] = value, cost
            self.bytes += cost
            return True


_INLINE_ARTIFACT_CACHE = _VerifiedArtifactCache(16 * 1024 * 1024)
_BLOB_INDEX_CACHE = _VerifiedArtifactCache(8 * 1024 * 1024)
_ARTIFACT_INDEX_CACHE = _VerifiedArtifactCache(16 * 1024 * 1024)
_INDEX_LITERAL_FIELDS = ("path", "sha256", "scoped_call_id", "call_id", "artifact_id", "file_path", "archive_path", "source_ref", "uri")
_ARTIFACT_OFFSETS = ArtifactOffsetIndexes(
    _INDEX_LITERAL_FIELDS, tolerant_json,
    scope_fields=("conversation_request_id", "request_id", "run_id", "task_id"),
)
# 安全锚定的索引源（owner 主索引、封存段、任务索引）走按源身份持久化的偏移页；进程内表只服务未锚定的路径源。
_ARTIFACT_PAGES = ArtifactOffsetPages(
    _INDEX_LITERAL_FIELDS, tolerant_json,
    scope_fields=("conversation_request_id", "request_id", "run_id", "task_id"),
)
# 外置blob流式解码字符偏移检查点的间隔字符数
_BLOB_CHECKPOINT_CHARS = 4096


# LLM: Index contains only verified dimensions, block hashes and UTF-8 character boundaries, never a full body string.
# 类用途: 保存可复用的blob字符到字节位置及块校验索引。
@dataclass(frozen=True)
class _BlobIndex:
    total_bytes: int
    total_chars: int
    is_ascii: bool
    char_checkpoints: tuple[tuple[int, int], ...]
    block_hashes: tuple[str, ...]


# LLM: Distinguish failed integrity verification from malformed metadata and unreadable paths/UTF-8.
# 类用途: 在内部传播正文完整性失败，统一转成artifact_hash_mismatch。
class _ArtifactHashMismatch(ValueError):
    pass


# LLM: 仅宿主构造读取身份；offset/模式是内容窗口，不授予跨run权限。
# 类用途: 描述一次显式归档读取，不接受模型提供的prepared对象。
@dataclass(frozen=True)
class ReadToolOutputArtifactRequest:
    root: str | Path
    artifact_ref: str
    offset: int = 0
    max_chars: int = -1
    mode: str = "slice"
    query: str = ""
    run_id: str = ""
    task_id: str = ""
    request_id: str = ""
    scope_mode: str = ""
    index_lookup_timeout_ms: int = DEFAULT_TOOL_ARTIFACT_INDEX_LOOKUP_TIMEOUT_MS



# 产物偏移索引正在初始化或容量受限时建议查询方等待的时间。
_ARTIFACT_INDEX_RETRY_AFTER_MS = 250


class _ArtifactIndexDeferred(Exception):
    def __init__(self, state: str, reason: str, *, resumable: bool = False, legacy_path: bool = False) -> None:
        self.state = state
        self.retry_after_ms = _ARTIFACT_INDEX_RETRY_AFTER_MS if resumable or state in {"initializing", "saturated"} else None
        action = (
            ("先核对 artifact_ref 是不是原样复制了工具结果里的 output_scoped_call_id（形如 <任务号>:<调用号>，少一个字符也找不到，"
             f"不能填文件路径）；核对无误后至少等待 {self.retry_after_ms} 毫秒，用原 artifact_ref 重试一次，不要并行重试。")
            if self.retry_after_ms is not None
            else "使用原始完整逻辑 artifact_ref 或直接读取已授权的原始来源，勿原样盲重试。"
        )
        if legacy_path and self.retry_after_ms is not None:
            action = f"至少等待 {self.retry_after_ms} 毫秒，用原已登记引用继续查找一次，不要并行重试。"
        super().__init__(f"工具产物索引覆盖未确认（{state}，{reason}），本次未读取正文，未消耗正文字符额度。{action}")


@dataclass(frozen=True)
class _PrimaryIndexBinding:
    path: Path
    directories: tuple[tuple[int, int], ...]
    generation: tuple[int, int, int, int, int]


@dataclass(frozen=True)
class _VerifiedIndexRead:
    rows: tuple[dict[str, Any], ...]
    generation: tuple[int, int, int, int, int]

# LLM: 计划只保存请求局部发现与记录浅副本；不是目录快照或授权凭证，read仍复核scope和安全打开。
# 类用途: 让预算估算和正文读取共用同一次查找结果。
@dataclass(frozen=True)
class PreparedToolOutputArtifactRead:
    request: ReadToolOutputArtifactRequest
    root: Path
    artifact_ref: str
    index_paths: tuple[Path, ...]
    record: Mapping[str, Any] | None
    read_error: str = ""
    primary_binding: _PrimaryIndexBinding | None = None
    index_state: str = ""
    retry_after_ms: int | None = None


# LLM: 正文打开必须使用认证root而非候选parent；path只是已解析的读取目标。
# 类用途: 将安全打开所需的认证根、目标和注册元数据交给正文读取器。
@dataclass(frozen=True)
class _RegisteredArtifactRead:
    root: Path
    path: Path
    record: dict[str, Any]
    request: ReadToolOutputArtifactRequest
    parent_fd: int | None = None


# LLM: 缺失根目录不等于不受信，仅在根本身为符号链接或平台缺少严格dir_fd能力时返回明确错误描述。
# 函数用途: 校验宿主归档根本身是否满足严格no-follow打开前提。
def _verify_trusted_artifact_root(trusted_root: Path) -> str:
    try:
        descriptor = open_directory_beneath(trusted_root, (), require_dir_fd=True)
    except FileNotFoundError:
        return ""
    except OSError as exc:
        return f"{type(exc).__name__}: {exc}"
    else:
        os.close(descriptor)
        return ""


class _ArtifactSourceScan:
    """仅在原索引代次内续扫，完成前不交付任何候选。"""

    def __init__(self, query):
        self.lock = threading.Lock()
        self.query = query
        self.observations = {}
        self.records = {}
        self.errors = {}
        self.owner_witness = None
        self.owner_digests = {}
        self.owner_paths = ()
        self.owner_pending = ()
        self.owner_position = 0
        self.owner_validation_position = 0
        self.history_position = 0
        self.history = None
        self.packed_after = ""
        self.packed_done = False
        self.packed_paths = set()
        self.validation_position = 0
        self.ordered_paths = None
        self.source_positions = None

    def update_owner(self, digests, witness):
        for path in self.owner_digests.keys() - digests.keys():
            self.records.pop(path, None)
            self.errors.pop(path, None)
            self.observations.pop(path, None)
        paths = tuple(digests)
        if paths != self.owner_paths:
            # 保留顺序未变的已核验前缀，历史游标独立于封存段。
            for index, (before, after) in enumerate(zip(self.owner_paths, paths)):
                if before != after:
                    self.owner_validation_position = min(index, self.owner_validation_position)
                    break
            self.owner_validation_position = min(len(paths), self.owner_validation_position)
            self.ordered_paths = None
        self.owner_pending = tuple(
            path for path, digest in digests.items()
            if path not in self.observations or self.observations[path][1] != digest
        )
        self.owner_position = 0
        self.owner_paths = paths
        self.owner_digests = digests
        self.owner_witness = witness

    def refresh(self, root, trusted_root, path, *, packed_map=None, packed_error=""):
        check_tool_output_index_deadline()
        digest = self.owner_digests.get(path)
        if packed_error and _is_under_allowed_root(path, root):
            self.records.pop(path, None)
            self.errors[path] = str(packed_error)
            self.observations[path] = (None, digest)
            return
        before = _index_path_generation(path)
        observation = (before, digest)
        if self.observations.get(path) == observation:
            return
        if before is None and packed_map is not None and not packed_map:
            # 散件缺席且本轮没有月包，不必打开空来源再取一次代次。发表前仍逐项复查新发布。
            self.records.pop(path, None)
            self.errors.pop(path, None)
            self.observations[path] = observation
            return
        query = replace(self.query, open_errors=[])
        rows = (
            _index_records(
                path, query, root=root, trusted_root=trusted_root,
                packed_map=packed_map if before is None else None,
            )
            if _is_under_allowed_root(path, root)
            else []
        )
        if _index_path_generation(path) != before:
            raise ToolOutputIndexLookupTimeout
        # 段内按当前清单验摘要，发表前再确认它仍属于本轮清单。
        if digest is not None and self.owner_witness[0] != _index_path_generation(
            path.parent / TOOL_OUTPUT_SEALED_MANIFEST_NAME
        ):
            raise ToolOutputIndexLookupTimeout
        if rows:
            self.records[path] = rows
        else:
            self.records.pop(path, None)
        if query.open_errors:
            self.errors[path] = query.open_errors[0]
        else:
            self.errors.pop(path, None)
        self.observations[path] = observation

    def scan(self, root, trusted_root, paths, position_name, *, packed_map=None):
        position = getattr(self, position_name)
        while position < len(paths):
            self.refresh(root, trusted_root, paths[position], packed_map=packed_map)
            position += 1
            setattr(self, position_name, position)

    def scan_history(self, root, trusted_root):
        if self.history_position == len(self.history) and self.packed_done:
            return

        def read_page(snapshot):
            try:
                self.scan(root, trusted_root, self.history, "history_position", packed_map=snapshot or {})
                if snapshot is not None and not self.packed_done:
                    for key, path, error in snapshot.tool_output_indexes(self.packed_after):
                        if path is not None:
                            self.refresh(root, trusted_root, path, packed_map=snapshot, packed_error=error)
                            self.packed_paths.add(path)
                        self.packed_after = key
                self.packed_done = True
            except ToolOutputIndexLookupTimeout as exc:
                # 截止只提交已看完的前缀；先正常退出快照核验户身份，再把原游标交给下一次查找。
                return exc
            return None

        deferred = packed_run_tool_output_index_paths(root, read_page=read_page)
        if deferred is not None:
            raise deferred

    def restart_packed(self):
        for path in self.packed_paths:
            self.observations.pop(path, None)
            self.records.pop(path, None)
            self.errors.pop(path, None)
        self.packed_after = ""
        self.packed_done = False
        self.packed_paths.clear()

    def validate(self, root, trusted_root):
        self.scan(root, trusted_root, self.owner_paths, "owner_validation_position")
        self.scan(root, trusted_root, self.history, "validation_position")


_ARTIFACT_SOURCE_SCANS = OrderedDict()
_ARTIFACT_SOURCE_SCANS_LOCK = threading.Lock()


def _index_path_generation(path):
    try:
        return index_generation(path.lstat())
    except FileNotFoundError:
        return None


@contextmanager
def _resume_artifact_source_scan(key, query):
    with _ARTIFACT_SOURCE_SCANS_LOCK:
        scan = _ARTIFACT_SOURCE_SCANS.get(key)
        if scan is None:
            scan = _ArtifactSourceScan(query)
            _ARTIFACT_SOURCE_SCANS[key] = scan
        _ARTIFACT_SOURCE_SCANS.move_to_end(key)
        if len(_ARTIFACT_SOURCE_SCANS) > TOOL_OUTPUT_INDEX_LOOKUP_MAX_CURSORS:
            _ARTIFACT_SOURCE_SCANS.popitem(last=False)
    if not scan.lock.acquire(blocking=False):
        raise ToolOutputIndexLookupTimeout
    try:
        yield scan
    except (ToolOutputIndexLookupTimeout, _ArtifactIndexDeferred):
        raise
    except RunPackReadError:
        _discard_artifact_source_scan(key, scan)
        raise
    else:
        _discard_artifact_source_scan(key, scan)
    finally:
        scan.lock.release()


def _discard_artifact_source_scan(key, scan):
    with _ARTIFACT_SOURCE_SCANS_LOCK:
        if _ARTIFACT_SOURCE_SCANS.get(key) is scan:
            _ARTIFACT_SOURCE_SCANS.pop(key)


# 函数用途: 仅接受本户唯一的运行绑定，按工作区写者使用的任务号和日期定位。
def _run_index_hints(scope, run_id, task_id):
    from ...user_space import kept_files
    from ...user_space.home_indexes import _read_current_task_ref

    root = scope.owner_root
    dates = set()
    with kept_files.readonly_snapshot(root, deadline=TOOL_OUTPUT_INDEX_DEADLINE.get()) as conn:
        if conn is not None:
            rows = conn.execute(
                "SELECT t.task_id,t.created_at,a.created_at FROM agent_runs a INDEXED BY idx_agent_runs_run_id "
                "CROSS JOIN task_runs r ON r.task_run_id=a.task_run_id "
                "CROSS JOIN tasks t ON t.task_id=r.task_id WHERE a.run_id=? AND t.owner_id=?",
                (run_id, scope.owner_id),
            )
            row = rows.fetchone()
            if row is not None:
                if rows.fetchone() is not None or (task_id and task_id != row[0]):
                    return None
                task_id = row[0]
                dates.update((row[1], row[2]))
            elif task_id:
                row = conn.execute("SELECT created_at FROM tasks WHERE task_id=? AND owner_id=?",
                                   (task_id, scope.owner_id)).fetchone()
                if row is not None:
                    dates.add(row[0])
    if not task_id:
        return None
    located = _read_current_task_ref(scope, task_id)
    folders = set()
    if located is not None:
        if len(located["paths"]) > 1 or located["coverage"]["index_errors_total"]:
            return None
        folders.update(root / path for path in located["paths"])
    key = owner_run_storage_key(task_id)
    for stamp in dates:
        day = datetime.fromtimestamp(stamp).date()
        for date in (day - timedelta(days=1), day, day + timedelta(days=1)):
            folders.add(root / "runs" / date.isoformat() / key)
    return task_id, folders


# 函数用途: 定位线索不授予读取权，复核原状态、户根、规范目录及唯一性后才读索引。
def _target_run_index(root, trusted_root, request, query):
    from ...conversation.task_locator import _read_candidate, validate_task_location
    from ...user_space.home_indexes import task_ref_lookup_scope

    if trusted_root != root or _verify_trusted_artifact_root(trusted_root):
        return None
    try:
        scope = task_ref_lookup_scope(trusted_root)
        if query.resolved_ref is not None:
            # 物理引用本身已有日期和任务目录，只接受原样的绝对路径；别名仍由全来源裁决。
            wrapper = query.resolved_ref
            parts = wrapper.relative_to(root).parts
            if (wrapper != Path(query.artifact_ref) or len(parts) != 7 or parts[0] not in ("runs", "tasks")
                    or parts[3:6] != ("work", "blobs", "tool_outputs")):
                return None
            folder, state, _ = _read_candidate(scope, root.joinpath(*parts[:3]), request.task_id)
            if folder is None or not state.get("run_id"):
                return None
            return wrapper.with_name("index.jsonl"), state["task_id"], state["run_id"]
        run_id = query.artifact_ref.partition(":")[0]
        task_id = request.task_id if run_id in (request.run_id, request.task_id) else ""
        hints = _run_index_hints(scope, run_id, task_id)
        if hints is None:
            return None
        task_id, folders = hints
        target = None
        for folder in folders:
            check_tool_output_index_deadline()
            relative = folder.relative_to(root)
            if len(relative.parts) != 3 or relative.parts[0] != "runs" or ".." in relative.parts:
                return None
            if validate_task_location(root, folder, task_id) is not None:
                if target is not None:
                    return None
                target = folder / "work" / "blobs" / "tool_outputs" / "index.jsonl"
        if target is not None:
            return target, task_id, run_id
    # keep: 运行绑定缺失、库不可用或日期损坏时仍由原游标逐源核验
    except (OSError, ValueError, OverflowError, TypeError, sqlite3.Error):
        return None


# 函数用途: 日期只决定先读哪个来源。只有显式指定规范物理路径才能直接核对单个包装。
def _target_run_record(scan, root, trusted_root, request):
    hint = _target_run_index(root, trusted_root, request, scan.query)
    if hint is None:
        return None
    path, task_id, run_id = hint
    scan.refresh(root, trusted_root, path)
    if scan.query.resolved_ref is None:
        # 候选留在本次续扫中，散件和月包合并后由原选择器按来源次序裁决。
        return None
    rows = scan.records.get(path, ())
    if len(rows) != 1 or scan.errors or not rows[0].exact_match or rows[0].error is not None:
        return None
    record = rows[0].record
    if (record.get("task_id") != task_id or (record.get("run_id") or task_id) != run_id
            or not _record_allowed_for_read_scope(record, request)):
        return None
    registered = Path(str(record.get("path") or ""))
    if registered.parent != path.parent:
        return None
    if registered != scan.query.resolved_ref or (_request_has_scope(request) and not _exact_scope_matches([record], request)):
        return None
    return path, deepcopy(record)


def _scan_exact_artifact_sources(root, trusted_root, primary, hint, request, artifact_ref, *, query=None):
    directory = primary.parent
    manifest = directory / TOOL_OUTPUT_SEALED_MANIFEST_NAME

    def generations_now():
        return (
            (_index_path_generation(root) or ())[:2],
            (_index_path_generation(directory) or ())[:2],
            *map(_index_path_generation, (root / "runs", root / "tasks")),
        )

    def owner_witness_now():
        return _index_path_generation(manifest), (_index_path_generation(primary) or ())[:2]

    generations = generations_now()
    query = _ArtifactIndexQuery(artifact_ref, None) if query is None else query
    key = trusted_root, root, artifact_ref, query.resolved_ref, query.physical_only, generations
    with _resume_artifact_source_scan(key, query) as scan:
        witness = owner_witness_now()
        if scan.owner_witness != witness:
            sealed = sealed_tool_output_index_digests_in(directory, trusted_root=trusted_root)
            if witness != owner_witness_now():
                raise ToolOutputIndexLookupTimeout
            scan.update_owner(sealed, witness)
        scan.scan(root, trusted_root, scan.owner_pending, "owner_position")
        absent_binding = None
        if hint is False:
            primary_before = _index_path_generation(primary)
            has_scoped, rows, binding = _probe_primary_artifact_index(
                root, artifact_ref, request, observe_directories=True,
            )
            if has_scoped and rows is not None and len(rows) == 1:
                candidate = _artifact_index_candidate(rows[0], scan.query)
                if candidate is not None and candidate.error is not None:
                    raise candidate.error
                return PreparedToolOutputArtifactRead(
                    request, root, artifact_ref, (primary,), deepcopy(rows[0]), primary_binding=binding,
                )
            if rows == () and binding is not None and (
                binding.generation == primary_before == _index_path_generation(primary)
            ):
                scan.records.pop(primary, None)
                scan.errors.pop(primary, None)
                scan.observations[primary] = primary_before, None
                absent_binding = binding
        if scan.history is None:
            if not scan.records and not scan.errors:
                scan.refresh(root, trusted_root, primary)
                if not scan.records and not scan.errors:
                    targeted = _target_run_record(scan, root, trusted_root, request)
                    if targeted is not None:
                        path, record = targeted
                        if (generations == generations_now() and witness == owner_witness_now()
                                and all(scan.observations[p][0] == _index_path_generation(p) for p in (primary, path))):
                            return PreparedToolOutputArtifactRead(request, root, artifact_ref, (path,), record)
            scan.history = historical_tool_output_index_paths(root)
        scan.scan_history(root, trusted_root)
        scan.validate(root, trusted_root)
        refreshed = revalidate_historical_tool_output_index_paths(scan.history)
        if refreshed is not scan.history:
            scan.history = refreshed
            scan.history_position = scan.validation_position = 0
            scan.restart_packed()
            scan.ordered_paths = None
            raise ToolOutputIndexLookupTimeout
        if scan.ordered_paths is None:
            history = scan.history.merge_packed(scan.packed_paths)
            scan.source_positions = {
                path: i for i, path in enumerate(dict.fromkeys((*scan.owner_paths, primary, *history)))
            }
            scan.ordered_paths = tuple(scan.source_positions)
        scan.refresh(root, trusted_root, primary)
        for path in tuple(scan.records):
            if path in scan.source_positions:
                scan.refresh(root, trusted_root, path)
        if generations != generations_now():
            _discard_artifact_source_scan(key, scan)
            raise ToolOutputIndexLookupTimeout
        if witness != owner_witness_now():
            raise ToolOutputIndexLookupTimeout
        matching_paths = sorted(scan.records.keys() & scan.source_positions.keys(), key=scan.source_positions.__getitem__)
        records = [candidate for path in matching_paths for candidate in scan.records[path]]
        record = _select_index_record(records, scan.query, request)
        error = ""
        if record is None:
            failed = scan.errors.keys() & scan.source_positions.keys()
            error = (scan.errors[min(failed, key=scan.source_positions.__getitem__)] if failed
                     else _verify_trusted_artifact_root(trusted_root))
        if (record is not None or scan.ordered_paths != (primary,)
                or (absent_binding is not None and (absent_binding.generation, None) != scan.observations.get(primary))):
            absent_binding = None
        return PreparedToolOutputArtifactRead(
            request, root, artifact_ref, scan.ordered_paths, record, read_error=error, primary_binding=absent_binding,
        )


def _legacy_paged_artifact_query(artifact_ref):
    path = _safe_expanduser(Path(artifact_ref))
    if artifact_ref.endswith(".blob"):
        if not path.is_absolute():
            # 相对 .blob 也可能是字面 call_id，旧双重匹配不接入单查询游标。
            return None
        lookup = f"{artifact_ref[:-5]}.json"
        return _ArtifactIndexQuery(lookup, _safe_expanduser(Path(lookup)).resolve(strict=False), physical_only=True)
    if not (path.is_absolute() or _looks_like_path(artifact_ref)):
        return None
    return _ArtifactIndexQuery(artifact_ref, path.resolve(strict=False))


# LLM: 主根完整 scoped 引用优先核验。短引用只查当前归档，历史身份不明时要求完整引用；其他回退共享前台截止时间。
# 函数用途: 为预算和读取生成同一次计划，主根精确命中时不展开历史目录。
def prepare_tool_output_artifact_read(request: ReadToolOutputArtifactRequest) -> PreparedToolOutputArtifactRead:
    root = Path(request.root).expanduser().resolve(strict=False)
    artifact_ref = str(request.artifact_ref or "").strip()
    if not artifact_ref:
        return PreparedToolOutputArtifactRead(request, root, "", (), None)
    token = _PREPARE_INDEX_READ.set(())
    deadline_token = TOOL_OUTPUT_INDEX_DEADLINE.set(time.monotonic() + request.index_lookup_timeout_ms / 1000)
    legacy_path = False
    resumable = True
    try:
        primary = root / "blobs" / "tool_outputs" / "index.jsonl"
        trusted_root = Path(request.root).expanduser()
        short_literal = ":" not in artifact_ref and not _looks_like_path(artifact_ref) and not artifact_ref.endswith(".blob")
        # 预测只决定发现先后。初次确认仍安全打开并绑定当前代次。
        scoped_literal = _looks_like_scoped_ref(artifact_ref)
        hint = (_ARTIFACT_PAGES.might_contain(
            _ArtifactIndexSource(trusted_root, primary, primary.relative_to(root).parts), artifact_ref,
        ) if scoped_literal else None)
        paths = ()
        has_scoped, verified_rows, primary_binding = (False, None, None) if hint is False else (
            _probe_primary_artifact_index(root, artifact_ref, request, observe_directories=hint is not None)
        )
        if has_scoped:
            paths = (primary,)
            if scoped_literal and verified_rows is not None and len(verified_rows) == 1:
                row = verified_rows[0]
                candidate = _artifact_index_candidate(row, _ArtifactIndexQuery(artifact_ref, None))
                if candidate is not None and candidate.error is not None:
                    raise candidate.error
                return PreparedToolOutputArtifactRead(
                    request, root, artifact_ref, paths, deepcopy(row), primary_binding=primary_binding,
                )
        elif scoped_literal:
            plan = _scan_exact_artifact_sources(root, trusted_root, primary, hint, request, artifact_ref)
            if plan.record is not None or not (_looks_like_path(artifact_ref) or artifact_ref.endswith(".blob")):
                return plan
            # 相对物理路径沿旧读取口回退，同时复用已经核查的历史路径。
            paths = plan.index_paths
            resumable = False
        elif short_literal:
            paths = (*sealed_tool_output_index_paths_in(primary.parent, trusted_root=trusted_root), primary)
        else:
            query = _legacy_paged_artifact_query(artifact_ref)
            if query is not None:
                legacy_path = True
                return _scan_exact_artifact_sources(root, trusted_root, primary, None, request, artifact_ref, query=query)
            resumable = False
            paths = tool_output_index_paths_for_lookup(root)
        lookup_paths = paths
        if not has_scoped and verified_rows == ():
            lookup_paths = tuple(path for path in paths if path != primary)
        open_errors: list[str] = []
        record = None
        if lookup_paths:
            try:
                record = _find_index_record(root, artifact_ref, request, index_paths=lookup_paths, open_errors=open_errors)
            except TypeError:
                record = _find_index_record(root, artifact_ref, request, index_paths=lookup_paths)
        absent_binding = primary_binding if record is None and lookup_paths == () and paths == (primary,) else None
        read_error = ""
        if record is None and absent_binding is None:
            read_error = open_errors[0] if open_errors else _verify_trusted_artifact_root(trusted_root)
        if (short_literal and not read_error and any((root / namespace).is_dir() for namespace in ("runs", "tasks"))
                and not (record is not None and request.scope_mode == "current_run" and request.run_id
                         and _record_allowed_for_read_scope(record, request))):
            raise _ArtifactIndexDeferred("lookup_incomplete", "短引用无法核实历史归档身份，请提供完整逻辑引用")
        return PreparedToolOutputArtifactRead(
            request,
            root,
            artifact_ref,
            paths,
            dict(record) if record is not None else None,
            read_error=read_error, primary_binding=absent_binding,
        )
    except RunPackReadError as exc:
        return PreparedToolOutputArtifactRead(request, root, artifact_ref, (), None, read_error=str(exc))
    except (ToolOutputIndexLookupTimeout, _ArtifactIndexDeferred) as exc:
        if isinstance(exc, ToolOutputIndexLookupTimeout):
            exc = _ArtifactIndexDeferred("lookup_incomplete", "前台索引发现或核验超过时间额度",
                                         resumable=resumable, legacy_path=legacy_path)
        return PreparedToolOutputArtifactRead(
            request, root, artifact_ref, (), None, read_error=str(exc),
            index_state=exc.state, retry_after_ms=exc.retry_after_ms,
        )
    finally:
        TOOL_OUTPUT_INDEX_DEADLINE.reset(deadline_token)
        _PREPARE_INDEX_READ.reset(token)


def _artifact_read_identity_matches(request: ReadToolOutputArtifactRequest, prepared) -> bool:
    return (isinstance(prepared, PreparedToolOutputArtifactRead)
            and prepared.artifact_ref == str(request.artifact_ref or "").strip()
            and all(getattr(prepared.request, key) == getattr(request, key)
                    for key in ("run_id", "task_id", "request_id", "scope_mode")))


def _prepared_for_request(request: ReadToolOutputArtifactRequest, prepared: PreparedToolOutputArtifactRead | None) -> PreparedToolOutputArtifactRead:
    if _artifact_read_identity_matches(request, prepared):
        root = Path(request.root).expanduser().resolve(strict=False)
        if prepared.root == root:
            return prepared
    return prepare_tool_output_artifact_read(request)


@contextmanager
def _open_bound_artifact_plan(request: ReadToolOutputArtifactRequest, prepared):
    """在消费阶段重开当前父链，同一受信父 FD 同时核索引代次和打开正文。"""
    if (not _artifact_read_identity_matches(request, prepared)
            or prepared.primary_binding is None or Path(request.root).expanduser() != prepared.root):
        yield _prepared_for_request(request, prepared), None
        return
    if prepared.record is None:
        plan = prepared if _bound_path_is_current(prepared, None) else prepare_tool_output_artifact_read(request)
        yield plan, None
        return
    binding = prepared.primary_binding
    descriptor = None
    try:
        matched = False
        try:
            descriptor = open_directory_beneath(
                request.root, binding.path.parent.relative_to(prepared.root).parts,
                require_dir_fd=True, expected_identities=binding.directories,
            )
            matched = _bound_index_is_current(binding, descriptor)
        except OSError:
            pass
        if matched:
            yield prepared, descriptor
        else:
            if descriptor is not None:
                os.close(descriptor)
                descriptor = None
            yield prepare_tool_output_artifact_read(request), None
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _bound_index_is_current(binding: _PrimaryIndexBinding, parent_fd: int | None) -> bool:
    actual = (binding.path.lstat() if parent_fd is None
              else os.stat(binding.path.name, dir_fd=parent_fd, follow_symlinks=False))
    return (stat.S_ISREG(actual.st_mode) and actual.st_nlink == 1
            and index_generation(actual) == binding.generation)


def _bound_path_is_current(plan: PreparedToolOutputArtifactRead, parent_fd: int | None) -> bool:
    # 不把旧父 FD 的可用性当作当前授权。读取完成后核原根和每级物理目录仍绑定此次观察。
    binding = plan.primary_binding
    path = plan.root
    parts = binding.path.parent.relative_to(plan.root).parts
    try:
        for depth, identity in enumerate(binding.directories):
            if depth:
                path /= parts[depth - 1]
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) != identity:
                return False
        return _bound_index_is_current(binding, parent_fd)
    except OSError:
        return False


# LLM: prepared 只复用同代次索引事实。正文仍按请求 scope、安全身份及实际摘要检验。
def read_tool_output_artifact(request: ReadToolOutputArtifactRequest, *, prepared: PreparedToolOutputArtifactRead | None = None) -> dict[str, Any]:
    with _open_bound_artifact_plan(request, prepared) as (plan, parent_fd):
        result = _read_artifact_from_plan(request, plan, parent_fd)
        if parent_fd is None or _bound_path_is_current(plan, parent_fd):
            return result
    return _read_artifact_from_plan(request, prepare_tool_output_artifact_read(request), None)


def _read_artifact_from_plan(request, plan, parent_fd) -> dict[str, Any]:
    root, artifact_ref, record = plan.root, plan.artifact_ref, plan.record
    if not artifact_ref:
        return _error_payload("missing_artifact_ref", artifact_ref, "artifact_ref is required")
    if record is None:
        if plan.read_error:
            result = _error_payload("artifact_unreadable", artifact_ref, plan.read_error)
            if plan.index_state:
                result["index_state"] = plan.index_state
                result["retry_after_ms"] = plan.retry_after_ms
            return result
        return _error_payload("artifact_not_registered", artifact_ref, "artifact ref was not found in tool output index")
    if not _record_allowed_for_read_scope(record, request):
        return _error_payload(
            "tool_permission_denied",
            artifact_ref,
            "artifact ref belongs to another run and is outside the current read scope",
        )
    registered_path = str(record.get("path", "") or "").strip()
    if not registered_path:
        # 记录命中(scoped_call_id 在 index 里)但 path 为空 —— 该工具输出从未外置成可读 blob
        # (compaction 期间 output_externalized=false / CONTEXT_COMPACT_DEFERRED,或低于外置阈值)。
        # 旧逻辑让空 path 落成 Path("")→cwd→误报 artifact_path_outside_tool_outputs,模型照
        # reducer policy"use scoped_call_id for read_artifact"反复重试同一个读不到的 ref。改为返回
        # 明确语义 + 原始来源,让模型直接 read_file 源(真机 stage4:每 compaction 周期省 ~3 轮瞎试)。
        source = _record_source_hint(record)
        message = (
            "该工具输出未外置成可读 artifact(output_externalized=false);"
            + (f"直接 read_file 原始来源:{source}" if source else "请改用直接读取(read_file/重跑工具)推进,勿重试该 ref")
        )
        return _error_payload("artifact_not_externalized", artifact_ref, message)
    registered = Path(registered_path).expanduser()
    if parent_fd is not None and registered.parent == plan.primary_binding.path.parent and registered.name not in {"", ".", ".."}:
        try:
            observed = os.stat(registered.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return _read_registered_artifact(_RegisteredArtifactRead(root, registered, record, request, parent_fd))
        except OSError:
            pass
        else:
            if stat.S_ISREG(observed.st_mode):
                return _read_registered_artifact(
                    _RegisteredArtifactRead(root, registered, record, request, parent_fd),
                    observed=observed,
                )
    path = registered.resolve(strict=False)
    allowed_roots = tuple(path.parent for path in plan.index_paths if _is_under_allowed_root(path, root))
    if not any(_is_under_allowed_root(path, allowed_root) for allowed_root in allowed_roots):
        return _error_payload("artifact_path_outside_tool_outputs", artifact_ref, "registered path is outside tool_outputs")
    return _read_registered_artifact(_RegisteredArtifactRead(root=root, path=path, record=record, request=request))


# LLM: 元数据字节数只用于预算预留，不是实际字符费用或权限证据；与read共用同身份计划。
# 函数用途: 不打开正文地估计归档大小，缺失或非法元数据返回None。
def estimate_tool_output_artifact_size(request: ReadToolOutputArtifactRequest, *, prepared: PreparedToolOutputArtifactRead | None = None) -> int | None:
    record = _prepared_for_request(request, prepared).record
    if record is None:
        return None
    try:
        return max(0, int(record.get("size_bytes") or 0))
    except (TypeError, ValueError):
        return None


# LLM: Every call safely opens and hashes raw wrapper bytes; a verified inline hit skips JSON/encoding, never scope or FD reads.
# 函数用途: 安全读取包装并按实际字节复用内联缓存，或转入blob验证读取链。
def _read_registered_artifact(
    read: _RegisteredArtifactRead, *, observed: os.stat_result | None = None,
) -> dict[str, Any]:
    path, artifact_ref = read.path, read.request.artifact_ref
    try:
        try:
            descriptor = _open_registered_leaf(read, path, observed=observed)
            with os.fdopen(descriptor, "rb") as handle:
                raw_bytes = handle.read()
        except FileNotFoundError:
            from ...user_space import read_packed_run_file

            packed_raw = read_packed_run_file(path)
            if packed_raw is None:
                raise
            raw_bytes = packed_raw
        raw_digest = hashlib.sha256(raw_bytes).hexdigest()
        key = str(read.root), str(path), raw_digest, str(read.record.get("sha256") or "")
        cached = _INLINE_ARTIFACT_CACHE.get(key)
        if cached is not None:
            return _inline_read_result(read, *cached)
        payload = json.loads(raw_bytes)
    except FileNotFoundError:
        if retired_tool_output(read.root, path, read.record):
            return _error_payload("artifact_expired", artifact_ref, "工具输出正文已按留存策略退休；请重跑工具或读取原始来源，勿重试该 ref")
        return _error_payload("artifact_missing", artifact_ref, "registered artifact file does not exist")
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        return _error_payload("artifact_unreadable", artifact_ref, f"{type(exc).__name__}: {exc}")
    if not isinstance(payload, dict) or payload.get("kind") != "tool_output":
        return _error_payload("invalid_tool_output_artifact", artifact_ref, "artifact is not a tool_output content file")
    # 声明为 blob_v1 的包装文件必须以侧文件为唯一正文来源，拒绝注入内联 content 覆盖侧文件校验。
    if payload.get("artifact_format") == "blob_v1":
        if "content" in payload:
            return _error_payload("invalid_tool_output_artifact", artifact_ref, "artifact is not a tool_output content file")
        return _read_blob_artifact(read, payload)
    content = payload.get("content")
    if not isinstance(content, str):
        return _error_payload("invalid_tool_output_artifact", artifact_ref, "artifact is not a tool_output content file")
    encoded = content.encode("utf-8")
    digest = hashlib.sha256(encoded).hexdigest()
    expected = str(payload.get("sha256") or read.record.get("sha256") or "")
    if expected and digest != expected:
        return _error_payload("artifact_hash_mismatch", artifact_ref, "artifact content hash does not match metadata")
    meta = {key: value for key, value in payload.items() if key != "content"}
    verified = meta, content, digest, len(encoded)
    if len(encoded) <= 4 * 1024 * 1024:
        _INLINE_ARTIFACT_CACHE.put(key, verified)
    return _inline_read_result(read, *verified)


# LLM: Reuse only a body verified against the current raw-wrapper digest and registry SHA; size is passed, never encoded twice.
# 函数用途: 从已验证内联正文按原模式生成结果。
def _inline_read_result(read, payload, content, digest, size_bytes):
    request = read.request
    read_result = read_artifact_content_by_mode(
        ArtifactContentReadRequest(
            content=content,
            mode=request.mode,
            offset=request.offset,
            max_chars=request.max_chars,
            query=request.query,
        )
    )
    return _verified_read_result(read, payload, digest, size_bytes, read_result)


# LLM: Both formats expose the same result/error contract and verified byte size independently from the sliced text.
# 函数用途: 将内联或blob窗口统一组装为原宿主读取协议。
def _verified_read_result(read, payload, digest, size_bytes, read_result):
    if not read_result.ok:
        return _error_payload(read_result.error_code, read.request.artifact_ref, read_result.message)
    base = _success_base_payload(read, payload, read_result.content, digest, size_bytes=size_bytes)
    base.update(_success_content_payload(read_result))
    base.update(read_result.metadata or {})
    return base


# LLM: Sidecar names are fixed siblings, never user-selected paths; optional block manifests still require full SHA verification.
# 函数用途: 校验blob包装元数据，拒绝穿越和无法解释的分块格式。
def _blob_metadata(read, payload):
    name = str(payload.get("content_blob") or "")
    if name != f"{read.path.stem}.blob" or any(mark in name for mark in ("/", "\\", "\x00")) or name in {".", ".."}:
        raise ValueError("artifact blob must be the canonical sibling basename")
    if type(payload.get("blob_block_size")) is not int or payload["blob_block_size"] != _BLOB_BLOCK_SIZE:
        raise ValueError("invalid artifact blob block size")
    hashes = payload.get("blob_block_hashes", [])
    if not isinstance(hashes, list) or any(not isinstance(value, str) for value in hashes):
        raise ValueError("invalid artifact blob block hashes")
    if "blob_block_hashes" in payload and not hashes and payload.get("size_bytes") != 0:
        raise _ArtifactHashMismatch("nonempty artifact blob has an empty block manifest")
    expected = str(payload.get("sha256") or read.record.get("sha256") or "")
    if not expected:
        raise ValueError("artifact blob requires a SHA256 digest")
    return read.path.with_name(name), expected, tuple(hashes)


# LLM: FD identity/stat is an index hint and a race barrier, never proof of bytes; warm reads also hash the entire opened FD.
# 函数用途: 提取blob索引缓存键和读中变化检查需要的稳定字段。
def _blob_stat_signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _open_registered_leaf(
    read: _RegisteredArtifactRead, path: Path, *, observed: os.stat_result | None = None,
) -> int:
    if read.parent_fd is not None:
        return _openat_file(read.parent_fd, path.name, os.O_RDONLY, 0o600, observed=observed)
    return open_readonly_file_beneath(read.request.root, path.relative_to(read.root).parts)


# LLM: Strict open uses the original authenticated root; validation, hashing and window reads share one FD, not a reopened path.
# 函数用途: 安全读取侧文件，统一处理缺失、损坏、非法UTF-8和元数据错误。
def _read_blob_artifact(read, payload):
    artifact_ref = read.request.artifact_ref
    try:
        path, expected, hashes = _blob_metadata(read, payload)
        try:
            descriptor = _open_registered_leaf(read, path)
        except FileNotFoundError:
            from ...user_space import read_packed_run_file

            packed_blob = read_packed_run_file(path)
            if packed_blob is None:
                raise
            blob_stream = io.BytesIO(packed_blob)
            index = _build_blob_index(blob_stream, expected, hashes)
            if (
                index.total_bytes != len(packed_blob)
                or payload.get("size_bytes") != index.total_bytes
                or payload.get("total_chars") != index.total_chars
            ):
                raise _ArtifactHashMismatch("artifact blob dimensions or opened file changed") from None
            result = _blob_content_result(blob_stream, index, read.request, expected)
            return _verified_read_result(read, payload, expected, index.total_bytes, result)
        with os.fdopen(descriptor, "rb") as handle:
            before = _blob_stat_signature(os.fstat(handle.fileno()))
            key = (str(read.root), str(path), *before, expected, hashes)
            logical_key = str(read.root), str(path), expected
            index = _BLOB_INDEX_CACHE.get(key)
            cold = index is None
            if cold:
                index = _build_blob_index(handle, expected, hashes)
            else:
                if _stream_blob_digest(handle) != expected:
                    raise _ArtifactHashMismatch("artifact blob content hash does not match metadata")
                index = _BLOB_INDEX_CACHE.get(logical_key) or index
            if (index.total_bytes != before[2] or payload.get("size_bytes") != index.total_bytes
                    or payload.get("total_chars") != index.total_chars
                    or _blob_stat_signature(os.fstat(handle.fileno())) != before):
                raise _ArtifactHashMismatch("artifact blob dimensions or opened file changed")
            result = _blob_content_result(handle, index, read.request, expected)
            if _blob_stat_signature(os.fstat(handle.fileno())) != before:
                raise _ArtifactHashMismatch("artifact blob changed during read")
            if cold:
                _BLOB_INDEX_CACHE.put(key, index)
                _BLOB_INDEX_CACHE.put(logical_key, index)
        return _verified_read_result(read, payload, expected, index.total_bytes, result)
    except FileNotFoundError:
        if retired_tool_output(read.root, read.path, read.record):
            return _error_payload("artifact_expired", artifact_ref, "工具输出正文已按留存策略退休；请重跑工具或读取原始来源，勿重试该 ref")
        return _error_payload("artifact_missing", artifact_ref, "registered artifact blob file does not exist")
    except _ArtifactHashMismatch as exc:
        return _error_payload("artifact_hash_mismatch", artifact_ref, str(exc))
    except (OSError, UnicodeDecodeError) as exc:
        return _error_payload("artifact_unreadable", artifact_ref, f"{type(exc).__name__}: {exc}")
    except ValueError as exc:
        return _error_payload("invalid_tool_output_artifact", artifact_ref, str(exc))


# LLM: Use OpenSSL's bounded file digest where available; Python 3.10 keeps a 256KiB fallback, never stat-only validation.
# 函数用途: 热读先对同一FD完整哈希，非返回窗口的篡改也必须失败。
def _stream_blob_digest(handle):
    handle.seek(0)
    if hasattr(hashlib, "file_digest"):
        return hashlib.file_digest(handle, "sha256").hexdigest()
    digest = hashlib.sha256()
    while block := handle.read(256 * 1024):
        digest.update(block)
    return digest.hexdigest()


# LLM: Incremental strict UTF-8 retains at most one 64KiB chunk; checkpoints point to real character starts, including split emoji.
# 函数用途: 冷读逐块验证全文和块哈希，建立每4096字符一个字节位置的索引。
def _build_blob_index(handle, expected, manifest):
    handle.seek(0)
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    digest, hashes, checkpoints = hashlib.sha256(), [], [(0, 0)]
    total_bytes, total_chars, is_ascii = 0, 0, True
    while block := handle.read(_BLOB_BLOCK_SIZE):
        digest.update(block)
        block_hash = hashlib.sha256(block).hexdigest()
        if manifest and (len(hashes) >= len(manifest) or block_hash != manifest[len(hashes)]):
            raise _ArtifactHashMismatch("artifact blob block hash does not match metadata")
        hashes.append(block_hash)
        byte_start = total_bytes - len(decoder.getstate()[0])
        text = decoder.decode(block)
        _append_char_checkpoints(checkpoints, text, total_chars, byte_start)
        total_bytes += len(block)
        total_chars += len(text)
        is_ascii = is_ascii and block.isascii()
    decoder.decode(b"", final=True)
    if digest.hexdigest() != expected or (manifest and len(hashes) != len(manifest)):
        raise _ArtifactHashMismatch("artifact blob content hash does not match metadata")
    if checkpoints[-1] != (total_chars, total_bytes):
        checkpoints.append((total_chars, total_bytes))
    return _BlobIndex(total_bytes, total_chars, is_ascii, tuple(checkpoints), tuple(hashes))


# LLM: Byte starts account for decoder-carried bytes; only disjoint segments are encoded, never the whole decoded blob.
# 函数用途: 将当前小块中的4096字符边界转换成精确UTF-8字节位置。
def _append_char_checkpoints(checkpoints, text, char_start, byte_start):
    target = checkpoints[-1][0] + _BLOB_CHECKPOINT_CHARS
    cursor = 0
    while target <= char_start + len(text):
        position = target - char_start
        byte_start += len(text[cursor:position].encode("utf-8"))
        checkpoints.append((target, byte_start))
        cursor = position
        target += _BLOB_CHECKPOINT_CHARS


# LLM: Search/unbounded reads verify the actual returned bytes again before decoding; bounded modes recheck target blocks.
# 函数用途: 保持所有原模式和分页字段，对有界窗口避免生成完整多MB字符串。
def _blob_content_result(handle, index, request, expected):
    mode, limit = _normalize_read_mode(request.mode), _read_chars_limit(request.max_chars)
    if mode == "search" or limit == 0:
        handle.seek(0)
        raw = handle.read()
        if hashlib.sha256(raw).hexdigest() != expected:
            raise _ArtifactHashMismatch("artifact blob changed before full decode")
        content = raw.decode("utf-8")
        return read_artifact_content_by_mode(ArtifactContentReadRequest(
            content, mode, request.offset, limit, request.query,
        ))
    if mode not in {"slice", "head", "tail"}:
        result = read_artifact_content_by_mode(ArtifactContentReadRequest("", mode=mode))
        return replace(result, total_chars=index.total_chars)
    start = max(0, int(request.offset or 0)) if mode == "slice" else 0
    if mode == "tail":
        start = max(0, index.total_chars - limit)
    end = min(index.total_chars, start + limit)
    content = _blob_window(handle, index, start, end)
    return ArtifactContentReadResult(
        ok=True, mode=mode, content=content, offset=start, max_chars=limit,
        total_chars=index.total_chars, has_more_before=start > 0,
        has_more_after=end < index.total_chars,
        truncated=mode != "tail" and end < index.total_chars,
    )


# LLM: Recheck returned blocks against cold-verified hashes on the same FD; decode only complete-character checkpoint boundaries.
# 函数用途: 按ASCII直达或UTF-8检查点定位窗口，只读目标附近的完整块。
def _blob_window(handle, index, start, end):
    if start >= index.total_chars or end <= start:
        return ""
    if index.is_ascii:
        base_char, byte_start, byte_end = start, start, end
    else:
        points = index.char_checkpoints
        base_char, byte_start = points[bisect_right(points, (start, index.total_bytes + 1)) - 1]
        _, byte_end = points[bisect_left(points, (end, -1))]
    first, last = byte_start // _BLOB_BLOCK_SIZE, (byte_end - 1) // _BLOB_BLOCK_SIZE
    handle.seek(first * _BLOB_BLOCK_SIZE)
    blocks = []
    for number in range(first, last + 1):
        block = handle.read(_BLOB_BLOCK_SIZE)
        if hashlib.sha256(block).hexdigest() != index.block_hashes[number]:
            raise _ArtifactHashMismatch("artifact blob window changed after verification")
        blocks.append(block)
    raw = b"".join(blocks)
    byte_base = first * _BLOB_BLOCK_SIZE
    text = raw[byte_start - byte_base:byte_end - byte_base].decode("utf-8")
    return text[start - base_char:end - base_char]


# LLM: The reader may retain host-only path/scope facts for CLI and audit, but it must also expose a
# stable logical ref; supplied verified size avoids encoding a full body for accounting again.
# 函数用途: 组装读取成功的完整宿主事实，并附上后续模型可安全复用的逻辑引用。
def _success_base_payload(
    read: _RegisteredArtifactRead,
    payload: dict[str, Any],
    content: str,
    digest: str,
    *,
    size_bytes: int | None = None,
) -> dict[str, Any]:
    record = read.record
    artifact_ref = read.request.artifact_ref
    return {
        "ok": True,
        "artifact_ref": artifact_ref,
        "canonical_artifact_ref": str(
            record.get("scoped_call_id")
            or record.get("call_id")
            or artifact_ref
        ),
        "artifact_path": str(read.path),
        "kind": "tool_output",
        "tool": str(payload.get("tool") or record.get("tool") or ""),
        "call_id": str(payload.get("call_id") or record.get("call_id") or ""),
        "request_id": str(payload.get("request_id") or record.get("request_id") or ""),
        "run_id": str(payload.get("run_id") or record.get("run_id") or ""),
        "task_id": str(payload.get("task_id") or record.get("task_id") or ""),
        "sha256": digest,
        "size_bytes": size_bytes if size_bytes is not None else len(content.encode("utf-8")),
        "content_hash_verified": True,
        "reads_artifact_body": True,
    }


# LLM: Model-facing callers need explicit window direction. Tail reads reach the real end even when
# they omit a prefix, while slice/head expose next_offset only when more content follows.
# 函数用途: 把正文读取结果转换成不含糊的窗口与续读信息。
def _success_content_payload(read_result: ArtifactContentReadResult) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "read_mode": read_result.mode,
        "content_offset": read_result.offset,
        "content_max_chars": read_result.max_chars,
        "content_chars": len(read_result.content),
        "total_chars": read_result.total_chars,
        "has_more_before": read_result.has_more_before,
        "has_more_after": read_result.has_more_after,
        "truncated": read_result.truncated,
        "content": read_result.content,
    }
    if read_result.mode != "search":
        payload["window_start"] = read_result.offset
        payload["window_end"] = read_result.offset + len(read_result.content)
        if read_result.has_more_after:
            payload["next_offset"] = payload["window_end"]
    return payload

# LLM: 安全展开波浪号前缀；非~路径保持原Path.expanduser行为，~unknownuser回退原Path对象而不抛RuntimeError中断逻辑引用查询。
# 函数用途: 兼容含~的模型引用输入，避免~unknownuser触发异常且不吞非~路径的异常合同。
def _safe_expanduser(path: Path) -> Path:
    if not str(path).startswith("~"):
        return path.expanduser()
    try:
        return path.expanduser()
    except RuntimeError:
        return path


# LLM: 全部索引扫描完成后才处理候选路径错误；非绝对引用先匹配原样逻辑身份，仅无命中时才按物理wrapper路径/唯一文件名回退.json。
# 函数用途: 复用查找结果，保留含斜杠的合法.blob逻辑call_id、冒号目录相对sidecar、原scope和唯一basename修复，并去重open_errors。
def _find_index_record(
    root: Path,
    artifact_ref: str,
    request: ReadToolOutputArtifactRequest,
    *,
    index_paths: tuple[Path, ...] | None = None,
    open_errors: list[str] | None = None,
) -> dict[str, Any] | None:
    if artifact_ref.endswith(".blob") and _safe_expanduser(Path(artifact_ref)).is_absolute():
        return _lookup_index_record(
            root,
            f"{artifact_ref[:-5]}.json",
            request,
            index_paths=index_paths,
            open_errors=open_errors,
            physical_only=True,
        )
    matched = _lookup_index_record(
        root, artifact_ref, request, index_paths=index_paths, open_errors=open_errors
    )
    if matched is not None or not artifact_ref.endswith(".blob"):
        return matched
    fallback_errors: list[str] | None = [] if open_errors is not None else None
    matched = _lookup_index_record(
        root,
        f"{artifact_ref[:-5]}.json",
        request,
        index_paths=index_paths,
        open_errors=fallback_errors,
        physical_only=True,
    )
    if open_errors is not None and fallback_errors:
        open_errors.extend(err for err in fallback_errors if err not in open_errors)
    return matched


# LLM: 缓存记录离开查找层前深复制；物理回退复用唯一basename裁决，不新增路径解析或绕过scope。
# 函数用途: 按既定作用域/物理别名优先级定位记录并隔离缓存对象。
def _lookup_index_record(
    root: Path,
    artifact_ref: str,
    request: ReadToolOutputArtifactRequest,
    *,
    index_paths: tuple[Path, ...] | None = None,
    open_errors: list[str] | None = None,
    physical_only: bool = False,
) -> dict[str, Any] | None:
    try:
        ref_path = _safe_expanduser(Path(artifact_ref))
        resolved_ref = ref_path.resolve(strict=False) if ref_path.is_absolute() or _looks_like_path(artifact_ref) else None
    except Exception:
        # 原先先读取索引再求引用路径；极端引用路径错误不能遮蔽索引的读取/解码错误。
        _index_records_for_root(root, index_paths=index_paths, trusted_root=request.root)
        raise
    query = _ArtifactIndexQuery(
        artifact_ref,
        resolved_ref,
        open_errors=open_errors if open_errors is not None else [],
        physical_only=physical_only,
    )
    records = _index_records_for_root(root, query, index_paths=index_paths, trusted_root=request.root)
    return _select_index_record(records, query, request)


def _select_index_record(records, query, request):
    artifact_ref, resolved_ref, physical_only = query.artifact_ref, query.resolved_ref, query.physical_only
    for candidate in records:
        if candidate.error is not None:
            raise candidate.error
    matches = [item.record for item in records if item.exact_match]
    scoped = _scoped_matches(matches, artifact_ref, request, physical_only=physical_only)
    if scoped:
        return deepcopy(scoped[-1])
    if matches and _request_has_scope(request):
        if resolved_ref is not None and not _request_has_strong_scope(request):
            return deepcopy(matches[-1])
        return None
    if matches:
        return deepcopy(matches[-1])
    if resolved_ref is not None:
        basename = [item.record for item in records if item.basename_match]
        matched = _unique_record_by_basename(basename, _safe_expanduser(Path(artifact_ref)).name)
        return deepcopy(matched) if matched is not None else None
    return None


# LLM: 字面匹配先于IO；无物理目标时绝不解析无关路径，命中后的验证由候选层负责。
# 函数用途: 先用纯内存字段判断逻辑引用，再按需比较物理路径。
def _record_matches_ref(
    record: dict[str, Any],
    artifact_ref: str,
    resolved_ref: Path | None,
    *,
    path_cache: _ArtifactPathCache | None = None,
    physical_only: bool = False,
) -> bool:
    literal_refs = (
        {str(record.get("path", "") or "")}
        if physical_only
        else {str(record.get(key, "") or "") for key in _INDEX_LITERAL_FIELDS}
    )
    if artifact_ref in literal_refs:
        return True
    if resolved_ref is None:
        return False
    record_path = _resolve_index_record_path(str(record.get("path", "") or ""), cache=path_cache)
    comparable_ref = str(resolved_ref) if isinstance(record_path, str) else resolved_ref
    return record_path == comparable_ref


# LLM: cache仅活在本次query；空路径精确求值一次，规范POSIX父目录只缓存解析线索，所有异常路径仍回原实现。
# 函数用途: 去重高频路径解析，不缓存授权和hash结果。
def _resolve_index_record_path(path: str, *, cache: _ArtifactPathCache | None = None) -> str | Path:
    if path == "" and cache is not None:
        if cache.empty_path is None:
            cache.empty_path = Path("").expanduser().resolve(strict=False)
        return cache.empty_path
    canonical_posix = os.name == "posix" and path.startswith("/") and not path.startswith("//") and os.path.normpath(path) == path
    if not canonical_posix:
        return Path(path).expanduser().resolve(strict=False)
    if cache is not None and _clean_index_parent(os.path.dirname(path), cache):
        try:
            if not stat.S_ISLNK(os.lstat(path).st_mode):
                return path
        except FileNotFoundError:
            return path
        except OSError:
            pass
    return _resolved_posix_index_path(path)


# LLM: 干净父目录仅是query内性能线索；只缓存最多256个已证实的干净目录，防止海量缺失路径膨胀缓存。
# 函数用途: 每次查询对相同规范父目录只做一次真实路径和目录确认。
def _clean_index_parent(parent: str, cache: _ArtifactPathCache) -> bool:
    cached = cache.clean_parents.get(parent)
    if cached is not None:
        return cached
    try:
        clean = os.path.realpath(parent, strict=False) == parent and stat.S_ISDIR(os.stat(parent).st_mode)
    except OSError:
        clean = False
    if clean and len(cache.clean_parents) < 256:
        cache.clean_parents[parent] = True
    return clean


# LLM: 与Path.resolve(strict=False)相同：realpath后stat复核环链，普通缺失/权限错误不抛，ELOOP仍RuntimeError。
# 函数用途: 复用标准库真实路径解析而不为每个历史文件名创建Path对象。
def _resolved_posix_index_path(path: str) -> str:
    try:
        resolved = os.path.realpath(path, strict=False)
    except OSError as exc:
        _raise_index_path_loop(exc)
        raise
    try:
        os.stat(resolved)
    except OSError as exc:
        _raise_index_path_loop(exc)
    return resolved


# LLM: POSIX环链的错误类别和文字沿原Path.resolve；不将其它OSError误报为环链。
# 函数用途: 保留nonstrict解析遇到真实链接循环时的错误合同。
def _raise_index_path_loop(exc: OSError) -> None:
    if exc.errno == ELOOP:
        raise RuntimeError("Symlink loop from %r" % exc.filename)


# LLM: 优先返回与请求scope按run_id->request_id->task_id层级精确匹配的记录；引用显式含冒号时优先保留带真实scope且身份命中exact的scoped_call_id记录，防止裸call_id或同task兄弟run遮蔽当前run输出。
# 函数用途: 按请求scope与显式冒号引用优先级筛选索引匹配项。
def _scoped_matches(
    matches: list[dict[str, Any]],
    artifact_ref: str,
    request: ReadToolOutputArtifactRequest,
    *,
    physical_only: bool = False,
) -> list[dict[str, Any]]:
    exact = _exact_scope_matches(matches, request)
    if not physical_only and ":" in artifact_ref:
        scoped_id_matches = [
            record
            for record in matches
            if _record_has_scope(record) and str(record.get("scoped_call_id", "") or "") == artifact_ref
        ]
        if scoped_id_matches:
            exact_scoped = [
                record for record in scoped_id_matches if any(item is record for item in exact)
            ]
            return exact_scoped or scoped_id_matches
        if exact:
            return exact
        if (
            any(str(record.get("scoped_call_id", "") or "") == artifact_ref for record in matches)
            or not _looks_like_path(artifact_ref)
        ):
            return matches
    if exact:
        return exact
    if _request_has_scope(request):
        return [] if any(_record_has_scope(record) for record in matches) else matches
    return [record for record in matches if _record_has_scope(record)]


# LLM: 按run_id、request_id、task_id由强到弱匹配请求scope；当request带run_id时优先命中同run_id记录。
# 函数用途: 为短引用与同task多run场景提供确定性的当前run优先匹配。
def _exact_scope_matches(
    matches: list[dict[str, Any]],
    request: ReadToolOutputArtifactRequest,
) -> list[dict[str, Any]]:
    req_run = str(request.run_id or "").strip()
    if req_run:
        run_matches = [record for record in matches if str(record.get("run_id") or "").strip() == req_run]
        if run_matches:
            return run_matches
    for key in ("request_id", "task_id"):
        req_val = str(getattr(request, key) or "").strip()
        if not req_val:
            continue
        key_matches = [
            record
            for record in matches
            if str(record.get(key) or "").strip() == req_val
            and (not req_run or not str(record.get("run_id") or "").strip())
        ]
        if key_matches:
            return key_matches
    return [record for record in matches if _record_scope_matches_request(record, request)]


def _request_has_scope(request: ReadToolOutputArtifactRequest) -> bool:
    return any(str(getattr(request, key) or "").strip() for key in ("run_id", "task_id", "request_id"))


def _request_has_strong_scope(request: ReadToolOutputArtifactRequest) -> bool:
    return any(str(getattr(request, key) or "").strip() for key in ("task_id", "request_id"))


def _record_scope_matches_request(
    record: dict[str, Any],
    request: ReadToolOutputArtifactRequest,
) -> bool:
    return any(
        str(getattr(request, key) or "").strip()
        and str(record.get(key) or "").strip() == str(getattr(request, key) or "").strip()
        for key in ("run_id", "task_id", "request_id")
    )


def _record_has_scope(record: dict[str, Any]) -> bool:
    return any(str(record.get(key) or "").strip() for key in ("run_id", "task_id", "request_id"))


# LLM: A current-run artifact scope accepts only records carrying the exact
# trusted run id injected by the gateway; missing scope fails closed.
# 函数用途: 防止同一任务下的来源工作者通过猜 ref 读取兄弟子代理工具输出。
def _record_allowed_for_read_scope(
    record: dict[str, Any],
    request: ReadToolOutputArtifactRequest,
) -> bool:
    if str(request.scope_mode or "").strip().lower() != "current_run":
        return True
    run_id = str(request.run_id or "").strip()
    return bool(
        run_id
        and str(record.get("run_id") or "").strip() == run_id
    )


# LLM: 生产物理路径回退的纯内存唯一性裁决；不打开文件、不解析路径或缓存scope许可，歧义一律拒绝。
# 函数用途: 从候选注册记录中选出唯一同名JSON包装，供后续读口继续核对scope与hash。
def _unique_record_by_basename(records: list[dict[str, Any]], filename: str) -> dict[str, Any] | None:
    if not filename.endswith(".json"):
        return None
    matches = [
        record
        for record in records
        if Path(str(record.get("path", "") or "")).name == filename
    ]
    return matches[0] if len(matches) == 1 else None


# LLM: 生命周期严格限于本次query，目录解析线索不是已授权/内容未变的证明。
# 类用途: 缓存空路径结果与干净父目录，减少重复系统调用。
@dataclass
class _ArtifactPathCache:
    empty_path: Path | None = None
    clean_parents: dict[str, bool] = field(default_factory=dict)


# LLM: 每行仅计算一次精确/同名匹配；异常留到所有索引读完，保留原异常优先级。
# 类用途: 保存一个候选的匹配事实或延迟路径错误。
@dataclass(frozen=True)
class _ArtifactIndexCandidate:
    record: dict[str, Any]
    exact_match: bool
    basename_match: bool
    error: Exception | None = None


# LLM: query内缓存不跨请求共享，也不改变共用流式解码器的错误合同；open_errors记录安全打开拒绝原因。
# 类用途: 将查找条件与路径计算缓存传给索引扫描。
@dataclass(frozen=True)
class _ArtifactIndexQuery:
    artifact_ref: str
    resolved_ref: Path | None
    paths: _ArtifactPathCache = field(default_factory=_ArtifactPathCache)
    open_errors: list[str] = field(default_factory=list)
    physical_only: bool = False


# LLM: 已安全打开的FD携带索引名供原读取计量识别；是整数描述符，不会再次按路径打开。
# 类用途: 将安全FD及只读展示路径交给标准Path.open/io.open流包装。
class _ArtifactIndexDescriptor(int):
    # LLM: io.open按整数FD接管关闭责任，path只供既有诊断/计量观察，不参与打开或授权。
    # 函数用途: 为一个已经nofollow验证的索引FD附上原路径元数据。
    def __new__(cls, descriptor: int, path: Path):
        instance = super().__new__(cls, descriptor)
        instance.path, instance.name, instance.parent = path, path.name, path.parent
        return instance


# LLM: 共用流式解码器只要求exists/open协议；保留未经resolve替换的认证根为锚，路径投影只给相对组件，能力不足失败关闭。
# 类用途: 让原索引解码器消费锚定FD而不是重新打开可变路径。
@dataclass(frozen=True)
class _ArtifactIndexSource:
    root: Path
    path: Path
    relative_parts: tuple[str, ...]

    # LLM: 用lexists不跟随符号链接，确保悬空链接进入open被严格拒绝而非当作缺失文件跳过。
    # 函数用途: 沿共用读取器协议报告索引路径节点是否存在。
    def exists(self) -> bool:
        return os.path.lexists(self.path)

    # LLM: 偏移页与源同目录；目录 FD 与源 FD 由偏移页层按 dev/ino 互相绑定，不按路径信任。
    # 函数用途: 以 nofollow 逐段方式打开索引所在目录并返回目录 FD。
    def open_parent(self) -> int:
        return open_directory_beneath(self.root, self.relative_parts[:-1], require_dir_fd=True)

    def open_append_witness(self):
        descriptor = open_readonly_file_beneath(
            self.root, (*self.relative_parts[:-1], ARTIFACT_OFFSET_APPEND_WITNESS_FILE),
        )
        try:
            return os.fdopen(descriptor, "rb")
        except BaseException:
            os.close(descriptor)
            raise

    # LLM: Path.open最终把整数交给io.open，复用原索引计量；流创建失败关闭未移交FD，不按路径重开。
    # 函数用途: 安全打开索引并将同一FD包装成共用解码器所需的二进制流。
    def open(self, mode: str, *, directory_observations=None):
        options = {} if directory_observations is None else {"directory_observations": directory_observations}
        descriptor = open_readonly_file_beneath(self.root, self.relative_parts, **options)
        try:
            return Path.open(_ArtifactIndexDescriptor(descriptor, self.path), mode)
        except BaseException:
            os.close(descriptor)
            raise


# LLM: 每次先安全打开再复用解析；逻辑负命中不入LRU，同名记录仍全留给scope裁决，物理别名沿原扫描。
# 函数用途: 定位索引候选而不缓存无关历史，保留完整读盘和严格解码错误合同。
def _index_records(
    index_path: Path, query: _ArtifactIndexQuery | None = None, *,
    root: Path | None = None, trusted_root: Path | None = None,
    packed_map=None,
) -> list[_ArtifactIndexCandidate]:
    source = _ArtifactIndexSource(trusted_root or root, index_path, index_path.relative_to(root).parts) if root is not None else index_path
    if query is None:
        _validate_artifact_index_file(source)
        return []
    records: list[_ArtifactIndexCandidate] = []
    if packed_map is not None:
        packed = packed_map.get(index_path)
        if isinstance(packed, RunPackReadError):
            query.open_errors.append(str(packed))
            return []
        if packed is None:
            return []
        for _, record in iter_decoded_tool_index_objects(_OpenArtifactIndex(io.BytesIO(packed))):
            check_tool_output_index_deadline()
            candidate = _artifact_index_candidate(record, query)
            if candidate is not None:
                records.append(candidate)
        return records
    try:
        literal_ref = query.artifact_ref if query.resolved_ref is None and not query.physical_only else None
        rows, by_literal = _parsed_artifact_index(
            source, literal_ref=literal_ref,
            physical_ref=str(query.resolved_ref) if query.resolved_ref is not None else None,
        )
        selected = by_literal.get(query.artifact_ref, ()) if query.resolved_ref is None and not query.physical_only else rows
        for record in selected:
            check_tool_output_index_deadline()
            candidate = _artifact_index_candidate(record, query)
            if candidate is not None:
                records.append(candidate)
    except FileNotFoundError:
        from ...user_space import read_packed_run_file

        try:
            packed = read_packed_run_file(index_path)
        except OSError as exc:
            query.open_errors.append(f"{type(exc).__name__}: {exc}")
            return []
        if packed is None:
            return []
        for _, record in iter_decoded_tool_index_objects(_OpenArtifactIndex(io.BytesIO(packed))):
            check_tool_output_index_deadline()
            candidate = _artifact_index_candidate(record, query)
            if candidate is not None:
                records.append(candidate)
        return records
    except OSError as exc:
        query.open_errors.append(f"{type(exc).__name__}: {exc}")
        return []
    return records


# LLM: 逻辑命中才验证注册路径，坏的命中不能被缓存藏掉；物理查找仍保留别名及延迟路径错误。
# 函数用途: 一次计算候选并验证命中路径，保留待报告错误。
def _artifact_index_candidate(record: dict[str, Any], query: _ArtifactIndexQuery) -> _ArtifactIndexCandidate | None:
    try:
        exact = _record_matches_ref(
            record,
            query.artifact_ref,
            query.resolved_ref,
            path_cache=query.paths,
            physical_only=query.physical_only,
        )
        if exact:
            _resolve_index_record_path(str(record.get("path", "") or ""), cache=query.paths)
        basename = bool(
            (query.resolved_ref is not None or query.physical_only)
            and Path(str(record.get("path", "") or "")).name == _safe_expanduser(Path(query.artifact_ref)).name
        )
        return _ArtifactIndexCandidate(record, exact, basename) if exact or basename else None
    except Exception as exc:
        return _ArtifactIndexCandidate(record, False, False, exc)


# LLM: 错误引用仍先读完原索引以保持异常优先级，但无查询不能退回全集列表；IO沿原逐文件忽略。
# 函数用途: 只验证索引读取和解码，不保留任何记录。
def _validate_artifact_index_file(path: Path) -> None:
    try:
        if isinstance(path, _ArtifactIndexSource):
            _parsed_artifact_index(path, literal_ref="", validation_only=True)
            return
        for _ in iter_decoded_tool_index_objects(path):
            pass
    except OSError:
        pass


# LLM: 只借用外层已打开FD，不重新打开路径；原共享解码器仍负责通用换行和晚解码异常。
# 类用途: 让索引缓存从同一个严格打开的流建立解析投影。
@dataclass(frozen=True)
class _OpenArtifactIndex:
    handle: Any

    # LLM: 外层with已经打开，存在性不再查询磁盘。
    # 函数用途: 向共享解码器报告当前流存在。
    def exists(self):
        return True

    # LLM: nullcontext不接管关闭责任，唯一外层with负责关闭FD。
    # 函数用途: 将已经打开的二进制流借给共享解码器。
    def open(self, mode):
        return nullcontext(self.handle)


# 解析时顺带计算原始字节指纹，不额外物化源文件；索引共用读取器只从0开始顺序read。
@dataclass
class _HashedArtifactIndexRead:
    handle: Any
    digest: Any = field(default_factory=hashlib.sha256)

    def seek(self, offset):
        if offset != 0:
            raise ValueError("artifact index verification must start at zero")
        self.digest = hashlib.sha256()
        return self.handle.seek(0)

    def read(self, size):
        check_tool_output_index_deadline()
        block = self.handle.read(size)
        self.digest.update(block)
        return block


# 函数用途: 仅用本户主索引及封存段的认证句柄批查运行，保留小文件和缺失原件的原读取路径。
def _verified_owner_run_rows(
    workspace: Path, path: Path, run_ids: frozenset[str],
) -> tuple[dict[str, Any], ...] | None:
    if not _supports_dir_fd() or not run_ids or "" in run_ids:
        return None
    try:
        info = path.lstat()
        if (info.st_size <= ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES
                and not os.path.lexists(path.with_name(pages_doc_name(path.name)))):
            return None
        source = _ArtifactIndexSource(workspace.expanduser(), path, ("blobs", "tool_outputs", path.name))
        with source.open("rb") as handle:
            return _ARTIFACT_PAGES.lookup_runs(source, handle, run_ids, source_stat=os.fstat(handle.fileno()))
    # absent: 索引尚未写入或已经打包，沿用原读取器对缺失文件的处理。
    except FileNotFoundError:
        return None


def _verified_scope_index_rows(
    workspace: Path, path: Path, literal: str, mark: list[int] | None = None,
) -> tuple[dict[str, Any], ...] | None:
    """复用原索引代次验证，仅给结构化 scope 查询提供候选。"""
    if not _supports_dir_fd():
        return None
    anchor = step_real_path(workspace.expanduser())
    try:
        relative = path.relative_to(anchor).parts
    except ValueError:
        return None
    source = _ArtifactIndexSource(workspace.expanduser(), path, relative)
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size <= ARTIFACT_OFFSET_MIN_BYTES:
            return None
        with source.open("rb") as handle:
            source_stat = os.fstat(handle.fileno())
            if source_stat.st_size <= ARTIFACT_OFFSET_MIN_BYTES:
                return None
            floor = _verified_mark_offset(handle, mark) if mark is not None else 0
            if mark is not None and mark != [0, 0, 0] and not floor:
                return None
            fast = _ARTIFACT_PAGES.lookup(source, handle, literal, source_stat=source_stat, offset=floor)
            return fast[0] if fast is not None else None
    except FileNotFoundError:
        return None



@contextmanager
def _schedule_on_direct_lookup_timeout(source, source_stat):
    try:
        yield
    except ToolOutputIndexLookupTimeout:
        _ARTIFACT_PAGES.schedule(source, source_stat)
        raise


# LLM: 安全锚定源超过直读门槛走持久偏移页（缺页/覆盖不足报告 initializing 并后台建页，无 512 MiB 断崖）；
#   不到直读门槛但超过直扫上限的源先用已有页，没有页才沿原整读，整读结果未能留在 16MiB 缓存时安排后台建页。
#   原32键/16MiB及FD/stat失效不变；逻辑查找只准入命中索引，负命中仍完整解析，不缓存权限或失败。
# 函数用途: 建立字面引用查找表并保留真正热索引，避免历史噪声撑大驻留内存或驱逐命中。
def _parsed_artifact_index(source, *, literal_ref: str | None = None,
                           generation_proof: list[_VerifiedIndexRead] | None = None,
                           directory_observations: list[tuple[int, int]] | None = None,
                           physical_ref: str | None = None,
                           tail_request: ReadToolOutputArtifactRequest | None = None,
                           validation_only: bool = False):
    options = {} if directory_observations is None else {"directory_observations": directory_observations}
    with source.open("rb", **options) as handle, ExitStack() as stack:
        source_stat = os.fstat(handle.fileno())
        before = _blob_stat_signature(source_stat)
        key = str(getattr(source, "root", "")), str(getattr(source, "path", source)), *before
        oversized = before[2] > _ARTIFACT_INDEX_CACHE.max_bytes
        anchored = isinstance(source, _ArtifactIndexSource)
        if before[2] > ARTIFACT_OFFSET_MIN_BYTES:
            ref = literal_ref if literal_ref is not None else physical_ref
            witness = getattr(source, "open_append_witness", None)
            if ref is not None:
                incomplete: list[bool] = []
                discarded: list[bool] = []
                fast = _offset_lookup(source, handle, ref, key, witness, source_stat, incomplete, discarded)
                if fast is None and not incomplete and not discarded:
                    # 追加可在首个观察之后发表。重采同一个认证 FD 一次；
                    # 成功时把此次覆盖水位交给后续正文绑定。
                    refreshed_stat = os.fstat(handle.fileno())
                    if (index_generation(refreshed_stat) != index_generation(source_stat)
                            or (not anchored and _ARTIFACT_OFFSETS.has_generation(key[:2], refreshed_stat))):
                        source_stat = refreshed_stat
                        fast = _offset_lookup(source, handle, ref, key, witness, source_stat, incomplete, discarded)
                if fast is not None:
                    return _offset_rows(fast, ref, physical_ref, generation_proof, source_stat)
                if anchored:
                    deadline = TOOL_OUTPUT_INDEX_DEADLINE.get()
                    if tail_request is not None and tail_request.scope_mode == "current_run" and tail_request.run_id:
                        suffix = _ARTIFACT_OFFSETS.verified_append_rows(handle, source_stat, ref, witness, deadline=deadline)
                        matched = [row for row in suffix if str(row.get("scoped_call_id") or "") == ref
                                   and _record_allowed_for_read_scope(row, tail_request)
                                   and (not tail_request.request_id or tail_request.request_id == row.get("request_id"))]
                        if matched:
                            rows = (matched[-1],)
                            if generation_proof is not None:
                                generation_proof.append(_VerifiedIndexRead(rows, index_generation(source_stat)))
                            return rows, {ref: list(rows)}
                    if (not incomplete and not discarded and deadline is not None
                            and _ARTIFACT_PAGES.wait_for_build(source, source_stat, deadline)):
                        source_stat = os.fstat(handle.fileno())
                        fast = _offset_lookup(source, handle, ref, key, witness, source_stat, incomplete, discarded,
                                              allow_build=False)
                        if fast is not None:
                            return _offset_rows(fast, ref, physical_ref, generation_proof, source_stat)
                    if incomplete:
                        raise _ArtifactIndexDeferred("lookup_incomplete", "候选条数或候选字节超过单次核验额度")
                    state, reason = _ARTIFACT_PAGES.unavailable_reason(source, source_stat)
                    raise _ArtifactIndexDeferred(state, reason)
                handle.seek(0)
            elif anchored:
                raise _ArtifactIndexDeferred("lookup_incomplete", "大索引缺少可验证的字面引用")
        elif (anchored and literal_ref is not None and not validation_only
              and before[2] > ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES):
            fast = _ARTIFACT_PAGES.lookup_existing(source, handle, literal_ref, source_stat=source_stat)
            if fast is not None:
                return _offset_rows(fast, literal_ref, None, generation_proof, source_stat)
        build_on_timeout = (
            anchored and literal_ref is not None and before[2] > ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES
        )
        if build_on_timeout:
            stack.enter_context(_schedule_on_direct_lookup_timeout(source, source_stat))
        sealed_digest = None
        if anchored and TOOL_OUTPUT_SEALED_SEGMENT_RE.fullmatch(source.path.name):
            directory = source.open_parent()
            try:
                sealed_digest = _ARTIFACT_PAGES._sealed_digest(directory, source.path.name, bounded=True)
            finally:
                os.close(directory)
            if not sealed_digest:
                raise _ArtifactIndexDeferred("lookup_incomplete", "封存段已撤下或清单代次未获验证")
        if validation_only:
            hashed_read = _HashedArtifactIndexRead(handle)
            for _ in iter_decoded_tool_index_objects(_OpenArtifactIndex(hashed_read)):
                pass
            if sealed_digest and hashed_read.digest.hexdigest() != sealed_digest:
                raise _ArtifactIndexDeferred("lookup_incomplete", "封存段正文摘要与清单不符")
            return (), {}
        prescreen = tool_index_prescreen_pattern((literal_ref,)) if oversized and literal_ref else None
        literal_only = prescreen is not None
        if literal_only:
            key = (*key, literal_ref)
        local_read = _PREPARE_INDEX_READ.get()
        witnesses = []
        if local_read and local_read[:2] == (key, literal_ref):
            witnesses.append((local_read[2], ((), {})))
        # 每个来源和查询分区只占一个槽；代次作为命中凭据而非槽位的一部分。
        # 迟到的旧读取只能导致失配；命中仍须核对同一 FD 的完整摘要。
        slot = (*key[:2], literal_ref) if literal_only else key[:2]
        cached = _ARTIFACT_INDEX_CACHE.get(slot)
        if cached is not None:
            (cached_generation, expected_digest), projection = cached
            if cached_generation == before:
                witnesses.append((expected_digest, projection))
        if witnesses:
            digest = hashlib.sha256()
            while block := handle.read(64 * 1024):
                check_tool_output_index_deadline()
                digest.update(block)
            if (_blob_stat_signature(os.fstat(handle.fileno())) == before
                    and (not sealed_digest or digest.hexdigest() == sealed_digest)):
                for expected, parsed in witnesses:
                    if digest.digest() == expected:
                        return parsed
            handle.seek(0)
        # 原解析顺序读取同FD时顺带哈希，不加第二份源文本或整表副本。
        hashed_read = _HashedArtifactIndexRead(handle)
        # 字节预筛不授予身份：无关字段包含ref或转义兜底的行仍完整解码，但立即释放假阳性。
        rows = tuple(row for _, row in iter_decoded_tool_index_objects(
            _OpenArtifactIndex(hashed_read), prescreen)
            if not literal_only or any(str(row.get(name, "") or "") == literal_ref
                                       for name in _INDEX_LITERAL_FIELDS))
        by_literal: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            check_tool_output_index_deadline()
            for ref in {str(row.get(field, "") or "") for field in _INDEX_LITERAL_FIELDS}:
                by_literal.setdefault(ref, []).append(row)
        result = rows, by_literal
        after = os.fstat(handle.fileno())
        stable = _blob_stat_signature(after) == before
        if sealed_digest and (not stable or hashed_read.digest.hexdigest() != sealed_digest):
            raise _ArtifactIndexDeferred("lookup_incomplete", "封存段正文代次或摘要与清单不符")
        if (generation_proof is not None and literal_ref is not None
                and before[2] > ARTIFACT_OFFSET_MIN_BYTES
                and index_generation(after) == index_generation(source_stat)):
            # 冷启动已经从本次授权 FD 读取完整字节，可直接复用同代次的精确候选。
            generation_proof.append(_VerifiedIndexRead(tuple(by_literal.get(literal_ref, ())), index_generation(after)))
        if (stable and local_read == () and literal_ref is not None
                and len(literal_ref) <= 4096 and len(key[0]) <= 4096 and len(key[1]) <= 4096
                and literal_ref not in by_literal):
            _PREPARE_INDEX_READ.set((key, literal_ref, hashed_read.digest.digest()))
        retained = False
        if stable and (literal_ref is None or literal_ref in by_literal):
            if not oversized or literal_only:
                # 所有驻留结果共享原16MiB/32键；拒绝缓存只影响重解码，不截断完整候选。
                retained = _ARTIFACT_INDEX_CACHE.put(slot, ((before, hashed_read.digest.digest()), result))
        if (anchored and stable and not retained and literal_ref is not None
                and before[2] > ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES):
            # 负命中不入缓存、命中又超出缓存预算：下次改用持久偏移页，不再整读整解码。
            _ARTIFACT_PAGES.schedule(source, source_stat)
        return result


# LLM: 锚定源用持久偏移页，未锚定的路径源保留进程内表；两者都只返回需逐行核验过的候选。
# 函数用途: 按源类型选择偏移查找实现。
def _offset_lookup(source, handle, ref, key, witness, source_stat, incomplete, discarded, *, allow_build=True):
    if isinstance(source, _ArtifactIndexSource):
        return _ARTIFACT_PAGES.lookup(source, handle, ref, source_stat=source_stat, incomplete=incomplete,
                                      discarded=discarded, allow_build=allow_build)
    return _ARTIFACT_OFFSETS.lookup(
        key[:2], handle, ref, lambda: source.open("rb"), witness, source_stat=source_stat, incomplete=incomplete,
    )


# LLM: 偏移命中只保留字面字段等于引用的行（scope 字段仅用于查找）；物理别名必须字面路径相同，否则显式不完整。
# 函数用途: 把偏移查找结果整理成解析表形状并记录代次证明。
def _offset_rows(fast, ref, physical_ref, generation_proof, source_stat):
    rows = tuple(row for row in fast[0] if any(
        str(row.get(name) or "") == ref for name in _INDEX_LITERAL_FIELDS
    ))
    if physical_ref is not None:
        rows = tuple(row for row in rows if str(row.get("path") or "") == physical_ref)
    if physical_ref is not None and not rows:
        raise _ArtifactIndexDeferred("lookup_incomplete", "当前偏移只覆盖字面路径，物理别名未获完整证明")
    if generation_proof is not None:
        generation_proof.append(_VerifiedIndexRead(rows, index_generation(source_stat)))
    return rows, ({ref: list(rows)} if rows else {})


# LLM: 仅完整scoped身份可绕过历史发现；主根探针也只缓存字面命中，真实查找保留安全打开、路径与scope验证。
# 函数用途: 用主根字面表判断能否避免历史发现，不用负命中污染缓存。
def _probe_primary_artifact_index(
    root: Path, artifact_ref: str, request: ReadToolOutputArtifactRequest, *, observe_directories: bool,
) -> tuple[bool, tuple[dict[str, Any], ...] | None, _PrimaryIndexBinding | None]:
    if ":" not in artifact_ref or Path(artifact_ref).is_absolute():
        return False, None, None
    index = root / "blobs" / "tool_outputs" / "index.jsonl"
    source = _ArtifactIndexSource(Path(request.root).expanduser(), index, index.relative_to(root).parts)
    proof: list[_VerifiedIndexRead] = []
    directories: list[tuple[int, int]] | None = [] if observe_directories else None
    tail_request = request if not _looks_like_path(artifact_ref) and not artifact_ref.endswith(".blob") else None
    try:
        _rows, literals = _parsed_artifact_index(
            source, literal_ref=artifact_ref, generation_proof=proof, directory_observations=directories,
            tail_request=tail_request,
        )
    except OSError:
        return False, None, None
    matches = list(literals.get(artifact_ref, ()))
    if _request_has_scope(request):
        matches = _exact_scope_matches(matches, request)
    scoped = any(str(row.get("scoped_call_id") or "") == artifact_ref
                 and _record_has_scope(row) and _record_allowed_for_read_scope(row, request) for row in matches)
    if not proof:
        return scoped, None, None
    verified = proof[0]
    binding = _PrimaryIndexBinding(index, tuple(directories), verified.generation) if directories else None
    return scoped, verified.rows, binding


def _record_source_hint(record: dict[str, Any]) -> str:
    # 未外置记录里仍留着"这条 tool output 当初读/跑的是什么"——优先 source_input,其次原始
    # 参数里的 path,给模型一个能直接 read_file 的具体来源,免去 compaction 后瞎找。
    params = record.get("parameters") if isinstance(record.get("parameters"), dict) else {}
    return str(
        record.get("source_input")
        or record.get("source_path")
        or (params.get("path") if isinstance(params, dict) else "")
        or ""
    ).strip()


def _error_payload(error_code: str, artifact_ref: str, message: str) -> dict[str, Any]:
    return {
        "ok": False,
        "artifact_ref": artifact_ref,
        "error_code": error_code,
        "message": message,
        "reads_artifact_body": False,
    }


# LLM: 发现路径不是权限源，丢弃已逃出规范root的索引；原认证根另送nofollow，保留顺序并复用prepared的发现。
# 函数用途: 沿同一次发现安全扫描候选，下一查询重新发现目录。
def _index_records_for_root(root: Path, query: _ArtifactIndexQuery | None = None, *, index_paths: tuple[Path, ...] | None = None, trusted_root: str | Path | None = None) -> list[_ArtifactIndexCandidate]:
    records: list[_ArtifactIndexCandidate] = []
    anchor = root.expanduser().resolve(strict=False)
    paths = tool_output_index_paths_for_lookup(root) if index_paths is None else index_paths
    for index_path in paths:
        check_tool_output_index_deadline()
        if _is_under_allowed_root(index_path, anchor):
            records.extend(_index_records(index_path, query, root=anchor, trusted_root=Path(trusted_root) if trusted_root is not None else root))
    return records


# LLM: 两端已由prepare/显式目标解析为规范绝对路径；这里只做包含判定，最终安全性由认证root逐段打开保证。
# 函数用途: 拒绝目录发现逃逸，不再次resolve候选目录来扩大授权。
def _is_under_allowed_root(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _looks_like_scoped_ref(value: str) -> bool:
    run_id, separator, call_id = value.partition(":")
    return bool(separator and run_id and call_id and not any(mark in run_id for mark in ("/", "\\"))
                and not Path(value).is_absolute())


def _looks_like_path(value: str) -> bool:
    return any(mark in value for mark in ("/", "\\")) or value.endswith(".json")
