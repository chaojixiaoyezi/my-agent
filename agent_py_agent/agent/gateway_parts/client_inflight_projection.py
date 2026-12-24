"""从原请求事实只读发现同 owner/thread 的活动回合，不创建 Agent 或写入状态。"""
from __future__ import annotations

import hashlib
import io
import json
import math
import os
import stat
import threading
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from ..common.fast_dataclass import fast_replace
from ..common.nofollow_fs import read_bytes_beneath
from ..io.bounded_directory import directory_generation
from .control_service import (
    _GatewayRequestRecord,
    _request_accepts_active_input,
    _request_matches_scope,
    _scope_request_payload,
    _stop_request_owner_matches,
    _stop_request_thread_id,
)
from .paths import gateway_chunk_path
from .progress_reader import _request_progress_source
from .recovery_pending_index import projection_key
from .request_active_index import (
    active_request_shard,
    read_active_frontiers,
    read_active_shards,
    status_scope_shards,
)
from .request_worker import _resolve_request_owner_from_config


@dataclass
class _Cursor:
    """可丢弃的位置缓存，不保存正文，也不提供请求状态或权限。"""

    identity: tuple[int, int]
    version: tuple[int, int, int]
    offset: int = 0
    lines: int = 0
    boundary: bytes = b""


_CURSORS: OrderedDict[str, _Cursor] = OrderedDict()
_CURSOR_LOCK = threading.Lock()


def client_inflight_projection(
    server, scope, thread_id: str, *,
    max_request_files: int = 512,
    max_request_bytes: int = 1_048_576,
    max_chunk_scan_bytes: int = 1_048_576,
    max_cached_streams: int = 64,
) -> dict[str, object]:
    """history 原鉴权与读取成功后调用；覆盖不足时公开未知状态。"""
    result = _idle_projection()
    if not thread_id or not scope.user_id or not scope.channel or not scope.conversation_id:
        return result
    try:
        paths = server.paths
        agent = server.agent
        config = agent.config
        home_root = getattr(getattr(agent, "home_paths", None), "root", None)
        expected_owner = _resolve_request_owner_from_config(config, _scope_request_payload(scope), home_root)
        processing_records, inbox_records, coverage = _read_owner_requests(
            paths, expected_owner, (scope,), max_request_files, max_request_bytes,
        )
        if coverage != "complete":
            result["in_flight_status"] = "unknown"

        def allowed(record):
            payload = record.payload
            if _resolve_request_owner_from_config(config, payload, home_root) != expected_owner:
                return False
            claim = payload.get("conversation_claim")
            if claim is not None and not isinstance(claim, dict):
                return False
            # 排队请求尚无执行 claim，沿原精确 scope；已有绑定必须全部吻合。
            bindings = [payload.get("conversation_thread_id"), (claim or {}).get("thread_id")]
            return all(not value or str(value) == thread_id for value in bindings)

        processing = [record for record in processing_records
                      if _request_matches_scope(record.payload, scope)
                      and allowed(record) and str(record.payload.get("status") or "processing")
                      not in {"done", "failed", "cancelled", "stopped", "interrupted", "work_pending"}]
        # 原 helper 是开放回合权威；它排除 closing/stopping，但发现接口必须继续展示停止中。
        live_paths = {record.path for record in _live_window_requests(processing, scope)}
        active = [record for record in processing if record.path in live_paths
                  or record.payload.get("control_status") == "stopping"
                  or record.payload.get("cancel_requested") is True
                  or record.payload.get("turn_phase") == "closing"]
        pending = [record for record in inbox_records
                   if _request_matches_scope(record.payload, scope) and allowed(record)
                   and str(record.payload.get("status") or "pending") == "pending"]
        pending.sort(key=_queue_order)
        queued = [_request_id(record) for record in pending]
        result["queued_request_ids"] = list(dict.fromkeys(value for value in queued if value))
        # 多个前台回合是恢复冲突，不能凭最新时间戳臆造一个活动权威。
        if len(active) > 1:
            result["in_flight_status"] = "unknown"
        else:
            selected = active[0] if active else (pending[0] if pending else None)
            if selected is not None:
                request_id = _request_id(selected)
                if not request_id:
                    return _idle_projection("unknown")
                payload = selected.payload
                stopping = (payload.get("control_status") == "stopping"
                            or payload.get("cancel_requested") is True)
                cursor = (_stream_cursor(gateway_chunk_path(paths, request_id),
                                         max_scan_bytes=max_chunk_scan_bytes,
                                         max_cached_streams=max_cached_streams,
                                         paths=paths, request_id=request_id) if active else 0)
                result.update(
                    active_request_id=request_id,
                    in_flight_status="stopping" if stopping else ("processing" if active else "pending"),
                    turn_phase=str(payload.get("turn_phase") or ("open" if active else "")),
                    stream_cursor=cursor,
                    progress_path=f"/progress/{quote(request_id, safe='')}?since={cursor}",
                )
        if server.paths is not paths or server.agent is not agent:
            raise ValueError("http_original_source_changed")
    except Exception:  # noqa: BLE001 附加信息失败不泄露路径、异常或破坏原历史。
        return _idle_projection("unknown")
    return result


def _idle_projection(status: str = "idle") -> dict[str, object]:
    return {"active_request_id": "", "in_flight_status": status, "turn_phase": "",
            "stream_cursor": 0, "progress_path": "", "queued_request_ids": []}


def _live_window_requests(records, scope):
    """在已核对作用域的展示快照上应用原开放回合规则。"""
    selected = scope.metadata.get("selected_stop_thread_id")
    return [record for record in records
            if _request_accepts_active_input(record)
            and (not selected or _stop_request_thread_id(record.payload) == selected
                 or (not _stop_request_thread_id(record.payload)
                     and scope.metadata.get("unbound_stop_thread_id") == selected))
            and ("target_thread_ids" not in scope.metadata or _stop_request_owner_matches(record.payload, scope))]


def _hot_spool_generation(folder: Path):
    from ..user_space import kept_files

    if kept_files.active_dir(folder, for_write=False) is not None:
        return (0, 0, kept_files.change_token(folder), 0)
    return directory_generation(folder)


def _read_owner_requests(paths, owner, scopes, max_files: int, max_bytes: int):
    if max_files <= 0 or max_bytes <= 0:
        return [], [], "partial"
    # 一页可包含同 owner 的多个绑定用户，旧记录仍按各自的原用户分片。
    shards = tuple(dict.fromkeys(
        shard for scope in scopes
        for shard in (status_scope_shards(fast_replace(scope, resolved_owner=owner)) or ())
    ))
    if not shards:
        return [], [], "partial"
    folders = (paths.processing, paths.inbox)
    source = tuple(_hot_spool_generation(folder) for folder in folders)
    view = read_active_shards(paths.inbox, shards, limit=max_files)
    if view.gap in {"STATUS_ACTIVE_INDEX_MISSING", "STATUS_ACTIVE_INDEX_REBUILDING"}:
        return _read_request_window(paths, max_files, max_bytes)
    if view.gap or len(view.names) > max_files:
        return [], [], "partial"

    try:
        processing, pending, remaining, missing = _read_indexed_window(folders, view.names, max_bytes)
    except (OSError, ValueError, RecursionError):
        return [], [], "partial"

    # 归属无法预先识别的原件也影响判空，但不能耗尽正常 owner 候选的读取预算。
    anonymous_shards = ("unreadable:", "corrupt:")
    anonymous_limit = max_files - len(view.names)
    anonymous_view = read_active_shards(paths.inbox, anonymous_shards, limit=anonymous_limit)
    anonymous = None
    if (not anonymous_view.gap and anonymous_view.generation == view.generation
            and len(anonymous_view.names) <= anonymous_limit):
        try:
            candidates = _read_indexed_window(folders, anonymous_view.names, remaining)
            if not any(active_request_shard(record.payload) in anonymous_shards
                       for records in candidates[:2] for record in records):
                anonymous = candidates
        except (OSError, ValueError, RecursionError):
            pass
        if anonymous is not None and not _frontier_matches(paths, anonymous_shards, anonymous_view):
            anonymous = None

    if not _frontier_matches(paths, shards, view):
        return [], [], "partial"
    after = tuple(_hot_spool_generation(folder) for folder in folders)
    if any((left and left[:2]) != (right and right[:2]) for left, right in zip(source, after, strict=True)):
        return [], [], "partial"
    # 未找到的成员可能在点读间反复搬动，只有目录项未变化才能证明它已离开热区。
    if missing and after != source:
        return [], [], "partial"
    if anonymous is None or (anonymous[3] and after != source):
        return processing, pending, "partial"
    anonymous_processing, anonymous_pending, _, _ = anonymous
    return processing + anonymous_processing, pending + anonymous_pending, "complete"


def _frontier_matches(paths, shards, view):
    return read_active_frontiers(paths.inbox, shards) == (view.generation, view.committed)


def _read_indexed_window(folders, names, remaining: int):
    processing, pending = [], []
    missing = False
    for name in names:
        projection_key(name)
        if not name.endswith(".json"):
            raise ValueError("invalid active request name")
        # 请求可能在两个热目录之间搬动，必要时复读首个位置。
        for folder, records in zip((*folders, folders[0]), (processing, pending, processing), strict=True):
            record, remaining = _read_request_record(folder, name, remaining)
            if record is not None:
                records.append(record)
                break
        else:
            missing = True
    return processing, pending, remaining, missing


def _read_request_record(folder, name: str, remaining: int):
    from ..user_space import kept_files

    target = folder / name
    if (ref := kept_files.active_ref(target, for_write=False)) is not None:
        from .io import read_bounded_kept_record

        kept_entry = read_bounded_kept_record(target, ref, remaining, excess_reason="active request snapshot exceeds byte budget")
        if kept_entry is None:
            return None, remaining
        raw, _info = kept_entry
    else:
        raw = read_bytes_beneath(folder, (name,), max_bytes=remaining)
        if raw is None:
            return None, remaining
    payload = json.loads(raw)
    if not isinstance(payload, dict) or not payload:
        raise ValueError("invalid gateway request snapshot")
    return _GatewayRequestRecord(target, payload), remaining - len(raw)


def _read_request_window(paths, max_files: int, max_bytes: int):
    """活动索引冷启动时，只有两份热目录在有界读取前后均稳定才有完整覆盖。"""
    from ..user_space import kept_files

    count, remaining = 0, max_bytes
    folders = (paths.processing, paths.inbox)
    before = tuple(_hot_spool_generation(folder) for folder in folders)
    results = []
    for folder in folders:
        records = []
        results.append(records)
        if kept_files.active_dir(folder, for_write=False) is not None:
            names, _, _ = kept_files.listing_page(folder, "*.json", limit=max_files + 1)
            for name in names:
                count += 1
                if count > max_files:
                    return [], [], "partial"
                try:
                    record, remaining = _read_request_record(folder, name, remaining)
                except (OSError, ValueError, RecursionError):  # keep: concurrent move or oversize marks projection partial
                    return [], [], "partial"
                if record is None:
                    return [], [], "partial"
                records.append(record)
            continue
        try:
            entries = os.scandir(folder)
        except FileNotFoundError:  # absent: uncreated spool folder yields empty window
            continue
        with entries:
            for entry in entries:
                count += 1
                if count > max_files:
                    return [], [], "partial"
                if not entry.name.endswith(".json"):
                    continue
                try:
                    record, remaining = _read_request_record(folder, entry.name, remaining)
                except (OSError, ValueError, RecursionError):  # keep: concurrent move or oversize marks projection partial
                    return [], [], "partial"
                if record is None:
                    return [], [], "partial"
                records.append(record)
    if before != tuple(_hot_spool_generation(folder) for folder in folders):
        return [], [], "partial"
    return *results, "complete"


def _request_id(record) -> str:
    value = str(record.payload.get("id") or record.path.stem)
    # 损坏记录不得用 ID 逃出原文件或跳转到另一请求。
    if not value or value in {".", ".."} or "/" in value or "\\" in value or value != record.path.stem:
        return ""
    return value


def _queue_order(record) -> tuple[float, str]:
    """展示按 created_at 与稳定 ID 排序；异常时间不抢在合法请求前面。"""
    value = record.payload.get("created_at")
    try:
        timestamp = float(value)
    except (ValueError, TypeError):
        timestamp = math.inf
    if not math.isfinite(timestamp) or timestamp < 0 or isinstance(value, bool):
        timestamp = math.inf
    return timestamp, _request_id(record)


def _boundary(handle, end: int, *, sample_bytes: int = 64) -> bytes:
    size = min(sample_bytes, end)
    handle.seek(0)
    head = handle.read(size)
    handle.seek(end - size)
    return hashlib.sha256(head + handle.read(size)).digest()


def _open_chunk_file(path: Path):
    """拒绝链接与非普通文件；非阻塞打开避免坏记录把只读轮询卡在 FIFO。"""
    if path.is_symlink():
        raise OSError("chunk_symlink")
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError("chunk_not_regular")
        return os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise


@contextmanager
def _cursor_source(path, paths, request_id):
    if paths is not None:
        with _request_progress_source(paths, request_id) as source:
            yield source
    else:
        from ..user_space import kept_files

        if kept_files.active_ref(path, for_write=False) is not None:
            kept_entry = kept_files.read_with_stat(path)
            if kept_entry is not None:
                with io.BytesIO(kept_entry[0]) as handle:
                    yield handle, kept_entry[1]
                return
        with _open_chunk_file(path) as handle:
            yield handle, os.fstat(handle.fileno())


def _stream_cursor(path: Path, *, max_scan_bytes: int, max_cached_streams: int,
                   paths=None, request_id: str = "") -> int:
    """最多扫描预算字节，只计完整 LF；不足时给已确认前缀，宁可重放不跳过。"""
    if max_scan_bytes <= 0 or max_cached_streams <= 0:
        return 0
    key = str(path)
    try:
        with _cursor_source(path, paths, request_id) as (handle, info), _CURSOR_LOCK:
            if handle is None:
                return 0
            identity = (info.st_dev, info.st_ino)
            version = (info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            old = _CURSORS.get(key)
            if old is not None and (old.identity != identity or info.st_size < old.offset
                                    or (info.st_size == old.version[0] and version != old.version)
                                    or _boundary(handle, old.offset) != old.boundary):
                old = None
            index = old if old is not None else _Cursor(identity, version)
            handle.seek(index.offset)
            data = handle.read(min(max_scan_bytes, max(0, info.st_size - index.offset)))
            index.offset += len(data)
            index.lines += data.count(b"\n")
            index.version = version
            index.boundary = _boundary(handle, index.offset)
            _CURSORS[key] = index
            _CURSORS.move_to_end(key)
            while len(_CURSORS) > max_cached_streams:
                _CURSORS.popitem(last=False)
            return index.lines
    except OSError:
        with _CURSOR_LOCK:
            _CURSORS.pop(key, None)
        return 0


# LLM: 只读一次有界原请求窗口，复用原 owner/scope/claim 和开放回合规则；首末验证同一来源，不读 chunks 或创建宿主。
# 函数用途: 为一页会话批量计算运行/排队状态，恢复冲突不猜活动请求，失败只公开覆盖范围。
def client_inflight_index(
    server, owner_scope, entries, *,
    max_request_files: int = 512,
    max_request_bytes: int = 1_048_576,
) -> tuple[dict[str, dict[str, object]], str]:
    """一次有界读取 processing/inbox，按每个绑定的原 scope 规则给出 running/queued；从不抛出。"""
    try:
        paths = server.paths
        agent = server.agent
        config = agent.config
        home_root = getattr(getattr(agent, "home_paths", None), "root", None)
        expected_owner = _resolve_request_owner_from_config(config, _scope_request_payload(owner_scope), home_root)
        if not entries:
            return {}, "complete"
        processing, inbox, coverage = _read_owner_requests(
            paths, expected_owner, (scope for scope, _ in entries.values()), max_request_files, max_request_bytes,
        )
        processing = [row for row in processing
                      if _resolve_request_owner_from_config(config, row.payload, home_root) == expected_owner]
        inbox = [row for row in inbox
                 if _resolve_request_owner_from_config(config, row.payload, home_root) == expected_owner]
        result = {}
        for key, (scope, thread_id) in entries.items():
            # LLM: owner 已在窗口入口过滤；绑定校验仍与单线程投影一致，排队请求允许尚未生成 claim。
            # 函数用途: 排除线程或 claim 绑定不符的请求记录。
            def bound(record):
                payload = record.payload
                claim = payload.get("conversation_claim")
                if claim is not None and not isinstance(claim, dict):
                    return False
                bindings = [payload.get("conversation_thread_id"), (claim or {}).get("thread_id")]
                return all(not value or str(value) == thread_id for value in bindings)

            active = [record for record in processing
                      if _request_matches_scope(record.payload, scope) and bound(record)
                      and str(record.payload.get("status") or "processing")
                      not in {"done", "failed", "cancelled", "stopped", "interrupted", "work_pending"}
                      and (_request_accepts_active_input(record)
                           or record.payload.get("control_status") == "stopping"
                           or record.payload.get("cancel_requested") is True
                           or record.payload.get("turn_phase") == "closing")]
            pending = [record for record in inbox
                       if _request_matches_scope(record.payload, scope) and bound(record)
                       and str(record.payload.get("status") or "pending") == "pending"]
            pending.sort(key=_queue_order)
            if len(active) > 1:
                result[key] = {"status": "running", "active_request_id": "", "active_run_id": ""}
            elif active:
                record = active[0]
                authority = record.payload.get("runtime_authority")
                result[key] = {"status": "running", "active_request_id": _request_id(record),
                               "active_run_id": str(authority.get("run_id") or "") if isinstance(authority, dict) else ""}
            elif pending:
                result[key] = {"status": "queued", "active_request_id": _request_id(pending[0]), "active_run_id": ""}
        if server.paths is not paths or server.agent is not agent:
            raise ValueError("http_original_source_changed")
        return result, coverage
    except Exception:  # noqa: BLE001 附加信息失败不泄露路径、异常或破坏原历史。
        return {}, "unavailable"
