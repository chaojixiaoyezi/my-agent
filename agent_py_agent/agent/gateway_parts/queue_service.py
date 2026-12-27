# LLM: Gateway 队列与租约的结构化状态是唯一调度事实；类型导入不能引入运行时循环依赖。
# 模块用途: 扫描持久队列、领取与恢复请求，协调租约和文件状态，不从展示文案推断任务状态。
"""Queue iteration and state management for gateway processing.

The service owns queue scanning, file state transitions, and lease management.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agent_py_agent.agent.core import SimpleAgent

import json
import math
import sqlite3
import stat
import time
import uuid
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any

from ..common.bounded_read import read_at_most
from ..common.json_io import serialize_private_json_no_newline
from ..common.value_parsing import float_value
from ..runtime_errors import DataCorruptionError, RecoverableRuntimeError, runtime_error_report
from ..user_space import kept_files
from .inbox_fairness import release_gateway_inbox
from .io import (
    GATEWAY_REQUEST_FINGERPRINT_SCHEMA,
    GatewayLockDeadlineExpired,
    _mark_gateway_request_started,
    gateway_record_exists,
    gateway_request_fingerprint,
    gateway_response_path,
    gateway_turn_transition,
    read_json_file_report,
    release_moved_lock_sidecar,
    write_json_file_atomic,
)
from .logging import GatewayIndexPayloadOptions, _index_gateway_payload
from .paths import GatewayPaths, gateway_paths
from .recovery import (
    gateway_request_attempts,
    terminalize_gateway_request_file,
)
from .request_ready_index import (
    move_pending_request,
    payload_provider_backoff_fields,
    put_back_unclaimed_request,
)
from .standalone_sources import require_standalone_request

_CLAIM_MODES = frozenset({"queue_worker", "inline_direct"})
_PLUGIN_INLINE_EXECUTION_KINDS = frozenset({"tool", "script", "workflow", "workflow_resume"})
_REAL_TIME_MODULE = time


# 函数用途: 取认领资格核对使用的当前墙钟（优先显式参数与被测试替换的时钟，保证与派发扫描同源）。
def _claim_wall_now(now: float | None = None) -> float:
    if now is not None:
        return float(now)
    if time is not _REAL_TIME_MODULE:
        return float(time.time())
    from . import request_worker

    worker_time = getattr(request_worker, "time", _REAL_TIME_MODULE)
    if worker_time is not _REAL_TIME_MODULE and callable(getattr(worker_time, "time", None)):
        return float(worker_time.time())
    return float(_REAL_TIME_MODULE.time())


# 函数用途: 安全解析待派发请求的 not_before_at 墙钟时刻，坏值或非正数按 0 处理。
def _pending_not_before(payload: dict) -> float:
    try:
        value = float(payload.get("not_before_at") or 0.0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return value if math.isfinite(value) and value > 0.0 else 0.0


def _is_inline_plugin_execution_record(record: object) -> bool:
    """判断队列记录是否为 Plugin Host 同步直领的四类执行请求。"""
    if not isinstance(record, dict) or record.get("source") != "plugin" or record.get("kind") != "ask":
        return False
    metadata = record.get("metadata")
    provenance = metadata.get("plugin_provenance") if isinstance(metadata, dict) else None
    return isinstance(provenance, dict) and provenance.get("kind") in _PLUGIN_INLINE_EXECUTION_KINDS


@dataclass(frozen=True)
class GatewayIndexRebuildReport:
    indexed_count: int
    load_errors: list[dict[str, Any]]


# LLM: A claimed path is insufficient because request ids are reused after recovery. This value
# carries the immutable execution fence from the T-locked claim into worker and error closeout.
# 类用途: 保存一次 Gateway 认领的文件、执行 ID、租约代次和所有者，防止旧 worker 误收口。
@dataclass(frozen=True)
class GatewayClaim:
    path: Path
    request_id: str
    execution_attempt_id: str
    lease_epoch: int
    lease_owner: str
    source_identity: tuple[int, int, int] | None = field(default=None, compare=False, repr=False)
    source_payload: dict | None = field(default=None, compare=False, repr=False)
    # 认领途中就绪索引投影锁或入箱账本忙、走了补偿路径；只供派发窗口收缩，不参与身份比较。
    contended: bool = field(default=False, compare=False, repr=False)

    @property
    def stem(self) -> str:
        return self.path.stem

    @property
    def name(self) -> str:
        return self.path.name


def claimed_file_identity(path: Path) -> tuple[int, int, int] | None:
    if kept_files.active_ref(path) is not None:
        try:
            info = kept_files.stat_file(path)
        except FileNotFoundError:  # absent: kept record missing when sampling claim identity
            return None
        return (0, 0, info.revision)
    try:
        source = path.lstat()
    except OSError:  # absent: source file missing or inaccessible when sampling claim identity
        return None
    if not stat.S_ISREG(source.st_mode):
        return None
    # Darwin 部分 Python 构建只提供秒数。统一为纳秒单位，保留平台已有精度。
    generation = getattr(source, "st_birthtime_ns", None)
    if generation is None:
        birth_time = getattr(source, "st_birthtime", None)
        # 缺出生代次时用 ctime 保守拒绝发生变化的原件。
        generation = round(birth_time * 1_000_000_000) if birth_time is not None else source.st_ctime_ns
    return source.st_dev, source.st_ino, generation


# LLM: Worker closeout must distinguish a stale execution fence from a committed terminal fact,
# corruption, and retryable IO. Callers may publish projections only for committed dispositions.
# 类用途: 表示一次请求归档的结构化结果，避免旧 worker 把失败原因混成一个 False。
class GatewayArchiveDisposition(str, Enum):
    COMMITTED = "committed"
    ALREADY_COMMITTED = "already_committed"
    STALE_CLAIM = "stale_claim"
    CONFLICT = "conflict"
    RETRYABLE_IO = "retryable_io"


# LLM: The terminal path is present only when canonical authority is known to exist. Error text is
# operator evidence and never changes state-machine routing by prose parsing.
# 类用途: 携带归档状态、唯一终态路径和诊断信息，供 worker 决定是否发布结果投影。
@dataclass(frozen=True)
class GatewayArchiveResult:
    disposition: GatewayArchiveDisposition
    terminal_path: Path | None = None
    error: str = ""
    # 这一回合的插话输入还没全部结清；由随后写完成标记的调用方一起落盘。
    settlement_pending: bool = False

    @property
    def terminal_committed(self) -> bool:
        return self.disposition in {
            GatewayArchiveDisposition.COMMITTED,
            GatewayArchiveDisposition.ALREADY_COMMITTED,
        }


def rebuild_gateway_index(agent: SimpleAgent) -> int:
    paths = gateway_paths(agent)
    return rebuild_gateway_index_report(agent, paths).indexed_count


def rebuild_gateway_index_report(agent: SimpleAgent, paths: GatewayPaths | None = None) -> GatewayIndexRebuildReport:
    resolved_paths = paths or gateway_paths(agent)
    history = _rebuild_gateway_history_index_report(agent, resolved_paths)
    requests = _rebuild_gateway_request_file_index_report(agent, resolved_paths)
    responses = _rebuild_gateway_response_index_report(agent, resolved_paths)
    return GatewayIndexRebuildReport(
        indexed_count=history.indexed_count + requests.indexed_count + responses.indexed_count,
        load_errors=[*history.load_errors, *requests.load_errors, *responses.load_errors],
    )


# LLM: doctor离线重建按持久游标迁移旧源，再keyset读固定128条；不改变完成权威或公开入口。
# 函数用途: 从可恢复历史投影分批重建检索记录，保留坏旧行的错误报告。
def _rebuild_gateway_history_index_report(agent: SimpleAgent, paths: GatewayPaths) -> GatewayIndexRebuildReport:
    from .gateway_history_index import GatewayHistoryIndex

    count = 0
    load_errors: list[dict[str, Any]] = []
    index = GatewayHistoryIndex(paths)
    try:
        while not index.migrate_batch()["complete"]:
            pass
        after_error = 0
        while errors := index.migration_errors(after=after_error):
            load_errors.extend(errors)
            after_error = errors[-1]["line_number"]
        after = ""
        while batch := index.page(after=after, limit=128):
            for payload in batch:
                request_id = str(payload.get("id") or payload.get("request_id") or "").strip()
                response_path = gateway_response_path(paths, request_id)
                if _index_gateway_payload(agent, payload, GatewayIndexPayloadOptions(response_path=response_path)):
                    count += 1
                after = request_id
    except (OSError, UnicodeDecodeError) as exc:
        load_errors.append(_gateway_index_load_error(paths.history, exc, "gateway.index.history.read"))
    except sqlite3.Error as exc:
        load_errors.append(_gateway_index_load_error(index.path, exc, "gateway.index.history.read"))
    except ValueError as exc:
        load_errors.append(_gateway_index_load_error(paths.history, exc, "gateway.index.history.read"))
    return GatewayIndexRebuildReport(count, load_errors)


def _rebuild_gateway_request_file_index_report(agent: SimpleAgent, paths: GatewayPaths) -> GatewayIndexRebuildReport:
    count = 0
    load_errors: list[dict[str, Any]] = []
    for request_path in _iter_gateway_request_files(paths):
        indexed, errors = _index_gateway_request_file_report(agent, paths, request_path)
        load_errors.extend(errors)
        if indexed:
            count += 1
    return GatewayIndexRebuildReport(count, load_errors)


def _iter_gateway_request_files(paths: GatewayPaths):
    from ..user_space import kept_files

    for folder in (paths.inbox, paths.processing, paths.done, paths.failed):
        if kept_files.active_dir(folder) is not None:
            for name in kept_files.listing(folder, "*.json"):
                yield folder / name
        else:
            yield from sorted(folder.glob("*.json"))


def _index_gateway_request_file_report(
    agent: SimpleAgent,
    paths: GatewayPaths,
    request_path: Path,
) -> tuple[bool, list[dict[str, Any]]]:
    load_errors: list[dict[str, Any]] = []
    payload_report = read_json_file_report(request_path, context="gateway.index.request.read")
    if payload_report.load_error:
        load_errors.append(payload_report.load_error)
    payload = payload_report.payload
    if not payload:
        return False, load_errors
    request_id = str(payload.get("id") or request_path.stem)
    response_path = gateway_response_path(paths, request_id)
    response_report = read_json_file_report(response_path, context="gateway.index.response_for_request.read")
    if response_report.load_error:
        load_errors.append(response_report.load_error)
    response_payload = response_report.payload
    merged = {**payload, **response_payload} if response_payload else payload
    indexed = _index_gateway_payload(
        agent,
        merged,
        GatewayIndexPayloadOptions(request_path=request_path, response_path=response_path),
    )
    return indexed, load_errors


def _rebuild_gateway_response_index_report(agent: SimpleAgent, paths: GatewayPaths) -> GatewayIndexRebuildReport:
    from ..user_space import kept_files

    count = 0
    load_errors: list[dict[str, Any]] = []
    response_paths = (
        [paths.responses / name for name in kept_files.listing(paths.responses, "*.json")]
        if kept_files.active_dir(paths.responses) is not None
        else sorted(paths.responses.glob("*.json"))
    )
    for response_path in response_paths:
        payload_report = read_json_file_report(response_path, context="gateway.index.response.read")
        if payload_report.load_error:
            load_errors.append(payload_report.load_error)
        payload = payload_report.payload
        if not payload:
            continue
        if _index_gateway_payload(agent, payload, GatewayIndexPayloadOptions(response_path=response_path)):
            count += 1
    return GatewayIndexRebuildReport(count, load_errors)


def _gateway_index_load_error(
    path: Path | None,
    exc: BaseException,
    context: str,
    *,
    line_number: int = 0,
) -> dict[str, Any]:
    report = runtime_error_report(exc, context=context)
    if path is not None:
        report["path"] = str(path)
    if line_number:
        report["line_number"] = line_number
    return report


def ensure_gateway_folders(paths: GatewayPaths) -> None:
    from ..common.json_io import ensure_durable_private_dir
    from ..user_space import kept_files

    for path in (paths.inbox, paths.processing, paths.terminal):
        if kept_files.active_dir(path) is None and not path.is_dir():
            ensure_durable_private_dir(path)
    for path in (paths.done, paths.failed, paths.responses):
        if kept_files.active_dir(path) is None:
            path.mkdir(parents=True, exist_ok=True)


class QueuedStopCleanupPending(RecoverableRuntimeError):
    error_code = "GATEWAY_QUEUED_STOP_CLEANUP_PENDING"


def mark_request_stopping_payload(payload: dict, *, user_id: str, now: float) -> dict:
    """生成原取消记录，由各调用者在原回合锁内核对身份并提交。"""
    return {
        **payload,
        "cancel_requested": True,
        "cancel_requested_at": now,
        "cancel_requested_by": user_id,
        "control_status": "stopping",
        "turn_phase": "closing",
        "updated_at": now,
    }


def finish_settled_pending_stop_locked(payload: dict, request_id: str, conversation_store: object | None) -> None:
    """以调用方在原 T 内核实的排队终态重试原车道清理。"""
    from .recovery import _finish_gateway_conversation_claim
    from .request_worker import release_gateway_conversation_pin

    try:
        _finish_gateway_conversation_claim(payload, request_id, conversation_store, release_pin=False)
    except (OSError, RuntimeError, ValueError) as exc:
        raise QueuedStopCleanupPending(
            f"排队取消已提交，原车道清理待确认（{type(exc).__name__}）。请刷新该回合状态或重新请求停止原回合。"
        ) from exc
    release_gateway_conversation_pin(payload, request_id)


def settle_pending_stop_locked(
    paths: GatewayPaths, path: Path, payload: dict, *, conversation_store: object | None = None,
) -> bool:
    """在原 T 内发表唯一排队终态，并同步清理原执行车道。"""
    if (path.parent != paths.inbox or payload.get("id") != path.stem
            or payload.get("status", "pending") != "pending" or payload.get("cancel_requested") is not True
            or payload.get("turn_phase") != "closing" or payload.get("execution_attempt_id")
            or gateway_record_exists(paths.processing / path.name)):
        return False
    if payload.get("conversation_claim") is not None and conversation_store is None:
        # 缺原 owner 的存储时由原停止入口重新解析归属后收口。
        return False
    from .recovery import (
        _commit_gateway_terminal_request,
        _terminal_gateway_request_payload,
        gateway_terminal_projection_folder,
    )
    from .request_event_hub import notify_committed
    from .request_history import silent_user_stop_delivery

    stopped_at = payload.get("cancel_requested_at")
    response = {
        "id": path.stem, "ok": False, "status": "cancelled", "response": "",
        "error_code": "CANCELLED", "error": "已取消排队中的回合。",
        "cancel_stage": "queued",
        "ended_at": stopped_at, "updated_at": stopped_at,
        "channel_delivery": silent_user_stop_delivery(),
    }
    terminal = _terminal_gateway_request_payload(path.stem, payload, response)
    # 终态先发表。进程若在车道清理前退出，既有终态可证明请求不会再执行；后继或原停止重试可安全收回车道。
    _commit_gateway_terminal_request(paths, path, gateway_terminal_projection_folder(paths, response), path.stem, terminal)
    finish_settled_pending_stop_locked(terminal, path.stem, conversation_store)
    notify_committed(paths, path.stem, "terminal")
    return True


# 领取原队列请求并返回同一执行围栏；普通派发不领取由 Plugin Host 同步执行的请求。
def claim_request(
    paths: GatewayPaths,
    request_path: Path,
    *,
    claim_mode: str = "queue_worker",
    admission_snapshot: dict | None = None,
) -> GatewayClaim | None:
    from .durable_commit import sync_moved_source
    from .logging import _report_gateway_side_effect_error

    if claim_mode not in _CLAIM_MODES:
        raise ValueError(
            f"INVALID_CLAIM_MODE: unsupported claim_mode={claim_mode!r}; "
            "effect_outcome=not_started; next_action=pass 'queue_worker' or 'inline_direct'"
        )
    processing_path = paths.processing / request_path.name
    claim: GatewayClaim | None = None
    malformed_response = None
    # Per-request serialization is enforced by gateway_turn_transition (LockLevel.T:
    # per-request weak path_thread_lock -> OS flock) before any request JSON body lock;
    # unrelated requests never wait on a shared process-global claim lock.
    with gateway_turn_transition(paths, request_path.stem):
        canonical = paths.terminal / request_path.name
        if not gateway_record_exists(request_path) or gateway_record_exists(processing_path):
            return None
        options = {} if admission_snapshot is None else {"blocking": False}
        report = read_json_file_report(request_path, context="gateway.claim.request.read", **options)
        if report.lock_busy and admission_snapshot is not None:
            raise GatewayLockDeadlineExpired("队列记录正在被更新，本次未领取；稍后重新核对同一请求。")
        if report.lock_busy or report.transient:
            return None
        if report.load_error is not None or not report.payload:
            malformed_response = _terminalize_unreadable_pending(paths, request_path)
        else:
            if admission_snapshot is not None:
                from .request_worker import gateway_admission_snapshot_matches

                if not gateway_admission_snapshot_matches(request_path, admission_snapshot, report.payload):
                    return None
            pending_payload = report.payload
            require_standalone_request(pending_payload)
            if claim_mode == "queue_worker" and _is_inline_plugin_execution_record(pending_payload):
                return None
            observation = _observe_pending_request_payload(
                paths, request_path, payload=pending_payload, claim_mode=claim_mode,
            )
            if observation['status'] == 'duplicate_terminal':
                from .recovery import (
                    _commit_gateway_terminal_request,
                    gateway_terminal_projection_folder,
                )
                from .response_renderer import read_gateway_terminal_envelope_report
                terminal = read_gateway_terminal_envelope_report(canonical, request_id=request_path.stem,
                                                               include_sealed=True)
                if terminal.load_error is not None:
                    return None
                row = terminal.payload
                _commit_gateway_terminal_request(paths, request_path,
                    gateway_terminal_projection_folder(paths, row['terminal_response']), request_path.stem, row)
                return None
            if observation['status'] == 'protected':
                return None
            if (pending_payload.get("tool_stop_fence") and pending_payload.get("cancel_requested") is True
                    and pending_payload.get("turn_phase") == "closing"):
                # 已登记的原停止负责结清和计数，认领车道不能同时归档或开启新租约。
                return None
            if settle_pending_stop_locked(paths, request_path, pending_payload):
                return None
            from .recovery import history_preparation_waiting

            if history_preparation_waiting(pending_payload):
                return None
            if pending_payload.get("cancel_requested") is not True:
                claim_now = _claim_wall_now()
                _backoff_key, _backoff_gen, _backoff_deferred, retry_deadline = payload_provider_backoff_fields(
                    pending_payload
                )
                deadline_expired = bool(retry_deadline > 0.0 and claim_now >= retry_deadline)
                not_before = _pending_not_before(pending_payload)
                if not_before > claim_now and not deadline_expired:
                    return None
            inbox_released = False
            if kept_files.is_enabled(paths.root, scope="gateway"):
                try:
                    claimed_payload = _gateway_claim_payload(paths, report.payload, processing_path)
                    claimed_bytes = serialize_private_json_no_newline(claimed_payload, sort_keys=True).encode("utf-8")
                    # 个人库接下来会登记执行。若这里断电退回普通收件，已答的问题也会被当成首问再跑。
                    with kept_files.transaction(paths.root, scope="gateway", durable=True, single_record=True):
                        # 回合锁只管本进程。别的进程可能刚在这条请求上写了停止，或者已经领走：开着写事务再看一眼，变了就留给下一轮。
                        if (report.kept_stamp is None or kept_files.stat_file(request_path).revision != report.kept_stamp[2]
                                or kept_files.exists(processing_path)):
                            return None
                        _mark_gateway_request_started()  # 写进库就归本进程了，后面的收尾不能再按派发那一点时间等锁
                        kept_files.move(request_path, processing_path, data=claimed_bytes, durable=False)
                        inbox_released = release_gateway_inbox(paths, request_path.stem)
                        source_identity = claimed_file_identity(processing_path)
                    indexed = True
                except (OSError, sqlite3.Error) as exc:
                    _report_gateway_side_effect_error("claim_gateway_request", request_path.stem, exc)
                    return None
            else:
                try:
                    indexed = move_pending_request(request_path, processing_path, pending_payload)
                    claimed_payload = _gateway_claim_payload(paths, report.payload, processing_path)
                    write_json_file_atomic(processing_path, claimed_payload, durability="state")
                    sync_moved_source(request_path)
                except OSError as exc:
                    _report_gateway_side_effect_error(
                        "claim_gateway_request",
                        request_path.stem,
                        exc,
                    )
                    try:
                        if processing_path.exists() and not request_path.exists():
                            move_pending_request(processing_path, request_path, report.payload, inbox_paths=paths)
                            sync_moved_source(request_path)
                            sync_moved_source(processing_path)
                    except OSError as rollback_exc:
                        _report_gateway_side_effect_error(
                            "rollback_gateway_request_claim",
                            request_path.stem,
                            rollback_exc,
                        )
                        if processing_path.exists() and not request_path.exists():
                            put_back_unclaimed_request(processing_path, request_path)
                    return None
                source_identity = claimed_file_identity(processing_path)
            claim = GatewayClaim(
                path=processing_path,
                request_id=str(claimed_payload.get("id") or processing_path.stem),
                execution_attempt_id=str(
                    claimed_payload.get("execution_attempt_id") or ""
                ).strip(),
                lease_epoch=_gateway_claim_epoch(claimed_payload),
                lease_owner=str(claimed_payload.get("lease_owner") or "").strip(),
                source_identity=source_identity,
                source_payload=claimed_payload,
                contended=indexed is False,
            )
        if claim is not None and not inbox_released and release_gateway_inbox(paths, claim.request_id) is False and not claim.contended:
            claim = replace(claim, contended=True)
    if malformed_response is not None:
        from . import request_timeline
        from .request_event_hub import notify_committed
        from .request_worker import _publish_claimed_terminal_projections

        request_timeline.complete(request_path.stem)
        notify_committed(paths, request_path.stem, "terminal")
        _publish_claimed_terminal_projections(paths, request_path.stem, malformed_response)
    if claim is not None:
        try:
            _note_claimed(paths, request_path, claim, claimed_payload)
        except (OSError, sqlite3.Error) as exc:  # keep: 已经写成“处理中”，记账和通知没做成也要交给执行器，否则这句话没人接手
            _report_gateway_side_effect_error("note_claimed_gateway_request", request_path.stem, exc)
    return claim


# LLM: 走到这里请求已经写成“处理中”，租约跟着本进程。这里只记数、清旧锁文件、通知看进度的人，没有一件决定它归谁做；
#   这里出错时由调用方照常把它交给执行器。
# 函数用途: 领到一条请求以后的记账和通知。
def _note_claimed(paths: GatewayPaths, request_path: Path, claim: GatewayClaim, claimed_payload: dict) -> None:
    from ..observability.concurrency_metrics import (
        gateway_request_claimed,
        record_gateway_queue_wait,
    )
    from . import request_timeline
    from .request_event_hub import notify_committed

    # §6-A 认领计数(enqueued 涨而这个不跟=worker 槽饿死排队)。只计真实领取；claimed 与 enqueued 同为"每请求一次"：
    # 首次领取(lease_epoch<=1)计 claimed，退避延期/恢复/车道让路重排后的再次领取计 reclaimed——重排不经入队计数，
    # 否则同一请求每次重领都让 claimed 涨（60-TUI 2026-11-27：claimed 89 > enqueued 70，w39 单请求领取 47 次）。
    gateway_request_claimed(reclaim=claim.lease_epoch > 1)
    release_moved_lock_sidecar(request_path)
    if _claim_created_at(claimed_payload) > 0:
        record_gateway_queue_wait(claimed_payload["lease_started_at"] - claimed_payload["attempt_ready_at"])
    request_timeline.stamp_claim(claim.request_id, claimed_payload)
    notify_committed(paths, claim.request_id, "claimed", payload=claimed_payload,
                     ref={"attempt_id": claim.execution_attempt_id})


def _terminalize_unreadable_pending(paths: GatewayPaths, request_path: Path) -> dict | None:
    """调用方持原回合锁，直接封存从未领取的坏件。"""
    from .io import _gateway_json_load_error
    from .owner_retention import gateway_terminal_exists
    from .recovery import _commit_gateway_terminal_request, _terminal_gateway_request_payload
    from .request_errors import gateway_request_load_error_response

    if request_path != paths.inbox / request_path.name or gateway_terminal_exists(paths, request_path.name):
        return None
    if gateway_record_exists(paths.processing / request_path.name):
        return None
    identity = claimed_file_identity(request_path)
    if identity is None:
        return None
    context = "gateway.claim.request.recheck"
    report = read_json_file_report(request_path, context=context, blocking=False)
    if report.lock_busy or report.transient or report.payload or claimed_file_identity(request_path) != identity:
        return None
    load_error = report.load_error or _gateway_json_load_error(
        request_path, DataCorruptionError("gateway pending request does not contain a request object"), context,
    )
    response = gateway_request_load_error_response(request_path, load_error)
    response["final_request_load_error"] = load_error
    terminal = _terminal_gateway_request_payload(request_path.stem, {}, response)
    _commit_gateway_terminal_request(paths, request_path, paths.failed, request_path.stem, terminal)
    return response


def _claim_created_at(claimed: dict) -> float:
    return float_value(claimed.get("created_at") or claimed.get("submitted_at"))


# 此围栏与搬运共用请求锁，保留单进程身份、租约代次与初次心跳。
def _gateway_claim_payload(paths: GatewayPaths, payload: dict, processing_path: Path) -> dict:
    from .daemon_metadata import build_process_identity
    from .process_lease import claim_process_lease

    claimed = dict(payload)
    claimed.pop("lease_process", None)
    identity_error = _gateway_request_identity_error(payload, processing_path)
    now = time.time()
    try:
        previous_epoch = max(0, int(claimed.get("lease_epoch") or 0))
    except (TypeError, ValueError):
        previous_epoch = 0
    created_at = _claim_created_at(claimed)
    ready_at = max((value for value in (created_at, claimed.get("not_before_at"), claimed.get("deferred_at"),
                                       claimed.get("requeued_at")) if type(value) in (int, float) and 0 < value <= now),
                   default=now)
    claimed["attempt_ready_at"] = ready_at
    claimed.setdefault("first_claimed_at", claimed.get("lease_started_at") or now)
    claim_id = f"gateway-attempt-{uuid.uuid4().hex}"
    claimed.update(
        {
            # 文件名是队列、锁和终态归档共同使用的唯一请求标识。发现冲突时保留
            # 诊断事实，但绝不能把 payload 内的另一个 ID 带进 worker。
            "id": processing_path.stem,
            "status": "processing",
            "turn_phase": "open",
            "attempts": gateway_request_attempts(claimed) + 1,
            "lease_owner": claim_id,
            "lease_started_at": now,
            "lease_heartbeat_at": now,
            "lease_epoch": previous_epoch + 1,
            "execution_attempt_id": claim_id,
            "lease_process_identity": build_process_identity(),
            "updated_at": now,
        }
    )
    process_lease = claim_process_lease(paths, claimed["lease_process_identity"])
    if process_lease is not None:
        claimed["lease_process"] = process_lease
    if "request_id" in claimed:
        claimed["request_id"] = processing_path.stem
    if identity_error is not None:
        claimed["request_identity_error"] = identity_error
    claimed["request_fingerprint_schema"] = GATEWAY_REQUEST_FINGERPRINT_SCHEMA
    claimed["request_fingerprint"] = gateway_request_fingerprint(
        claimed,
        processing_path.stem,
    )
    return claimed


# LLM: Queue filename is the request/turn authority used by T locks and terminal archives. A
# payload may never redirect an already claimed file to another id; missing/conflicting ids are
# persisted as a structured fail-closed marker for the worker to terminalize without provider IO.
# 函数用途: 校验队列文件名与请求正文中的 ID 是否完全一致，并生成可审计的损坏报告。
def _gateway_request_identity_error(payload: dict, processing_path: Path) -> dict | None:
    path_request_id = processing_path.stem
    payload_id = payload.get("id")
    payload_request_id = payload.get("request_id")
    declared_id = payload_id.strip() if isinstance(payload_id, str) else ""
    declared_request_id = (
        payload_request_id.strip() if isinstance(payload_request_id, str) else ""
    )
    invalid_id = declared_id != path_request_id
    invalid_alias = payload_request_id is not None and declared_request_id != path_request_id
    if not invalid_id and not invalid_alias:
        return None
    return {
        "schema_version": "gateway_request_identity_error.v1",
        "context": "gateway.claim.request.identity",
        "message": "gateway request filename and payload identity conflict",
        "path_request_id": path_request_id,
        "payload_id": payload_id,
        "payload_request_id": payload_request_id,
    }


# LLM: The fenced claim result never trusts Python truthiness for persisted numeric state.
# 函数用途: 从认领后的请求中读取非负租约代次，坏值按零处理。
def _gateway_claim_epoch(payload: dict) -> int:
    try:
        return max(0, int(payload.get("lease_epoch") or 0))
    except (TypeError, ValueError):
        return 0


# LLM: The canonical terminal transaction remains the only completion authority; notify after its locks have exited, never on a failed/stale commit.
# 函数用途: 原样提交终态归档，成功后额外唤醒观察者，不改变围栏和回执。
def archive_request(
    paths: GatewayPaths,
    processing_path: Path,
    target_folder: Path,
    request_id: str,
    *,
    conversation_store: object | None = None,
    terminal_response: dict | None = None,
    expected_execution_attempt_id: str = "",
    expected_lease_epoch: int = 0,
    expected_lease_heartbeat_at: float | None = None,
    capability_closeout: dict | None = None,
) -> GatewayArchiveResult:
    from .logging import _report_gateway_side_effect_error

    canonical = paths.terminal / f"{request_id}.json"
    already_committed = gateway_record_exists(canonical)
    settlement: list[bool] = []
    try:
        terminal_path = terminalize_gateway_request_file(
            paths,
            processing_path,
            target_folder,
            request_id,
            conversation_store=conversation_store,
            terminal_response=terminal_response,
            expected_execution_attempt_id=expected_execution_attempt_id,
            expected_lease_epoch=expected_lease_epoch,
            expected_lease_heartbeat_at=expected_lease_heartbeat_at,
            capability_closeout=capability_closeout,
            settlement=settlement,
        )
        from .request_event_hub import notify_committed

        notify_committed(paths, request_id, "terminal", ref={"attempt_id": expected_execution_attempt_id})
        if not already_committed:
            from . import request_timeline
            request_timeline.complete(request_id)
        return GatewayArchiveResult(
            (
                GatewayArchiveDisposition.ALREADY_COMMITTED
                if already_committed
                else GatewayArchiveDisposition.COMMITTED
            ),
            terminal_path=terminal_path,
            settlement_pending=not all(settlement),
        )
    except InterruptedError as exc:
        return GatewayArchiveResult(
            GatewayArchiveDisposition.STALE_CLAIM,
            error=str(exc),
        )
    except FileNotFoundError as exc:
        disposition = (
            GatewayArchiveDisposition.STALE_CLAIM
            if expected_execution_attempt_id or expected_lease_epoch
            else GatewayArchiveDisposition.RETRYABLE_IO
        )
        if disposition is GatewayArchiveDisposition.RETRYABLE_IO:
            _report_gateway_side_effect_error("archive_gateway_request", request_id, exc)
        return GatewayArchiveResult(disposition, error=str(exc))
    except (DataCorruptionError, RuntimeError) as exc:
        _report_gateway_side_effect_error("archive_gateway_request_conflict", request_id, exc)
        return GatewayArchiveResult(
            GatewayArchiveDisposition.CONFLICT,
            error=str(exc),
        )
    except OSError as exc:
        _report_gateway_side_effect_error("archive_gateway_request", request_id, exc)
        return GatewayArchiveResult(
            GatewayArchiveDisposition.RETRYABLE_IO,
            error=str(exc),
        )


def _observe_pending_request_payload(paths, request_path, *, payload=None, blocking=False, deadline=None,
                                     claim_mode="queue_worker"):
    """只读精确单条待办元数据；不领取、修复、返回正文或依赖 age。"""
    from .recovery import _same_gateway_request_identity, history_preparation_waiting
    request_path = Path(request_path)
    result = {'request_id': request_path.stem, 'status': 'pending',
              'reason': 'no_terminal_proof', 'coverage': 'exact'}
    if gateway_record_exists(paths.processing / request_path.name):
        return {**result, 'status': 'protected', 'reason': 'active_processing'}
    if payload is None:
        report = _pending_observation_report(request_path, deadline=deadline)
        if report.load_error is not None or not report.payload:
            return {**result, 'status': 'protected', 'reason': 'pending_unreadable', 'coverage': 'unavailable'}
        payload = report.payload
    if not payload:
        return {**result, 'status': 'protected', 'reason': 'pending_unreadable', 'coverage': 'unavailable'}
    if claim_mode != "inline_direct" and _is_inline_plugin_execution_record(payload):
        return {**result, 'status': 'protected', 'reason': 'inline_only'}
    from .response_renderer import validate_gateway_terminal_envelope_report
    raw = _pending_observation_report(paths.terminal / request_path.name, deadline=deadline)
    if not raw.payload and raw.load_error is None:
        if history_preparation_waiting(payload):
            result["reason"] = "history_preparation_waiting"
        return result
    report = raw if raw.load_error else validate_gateway_terminal_envelope_report(
        raw.payload, request_id=request_path.stem)
    if report.load_error is not None or not report.payload:
        return {**result, 'status': 'protected', 'reason': 'terminal_unreadable', 'coverage': 'unavailable'}
    from .request_owner_binding import frozen_request_owner
    try:
        owner_matches = frozen_request_owner(report.payload) == frozen_request_owner(payload)
    except DataCorruptionError:
        owner_matches = False
    if not owner_matches:
        return {**result, 'status': 'protected', 'reason': 'immutable_identity_mismatch'}
    if not _same_gateway_request_identity(report.payload, payload, request_id=request_path.stem):
        return {**result, 'status': 'protected', 'reason': 'immutable_identity_mismatch'}
    return {**result, 'status': 'duplicate_terminal', 'reason': 'canonical_terminal_identity'}


def observe_pending_request(paths: GatewayPaths, request_id: str, *, blocking: bool = False,
                            deadline: float | None = None) -> dict[str, object]:
    """展示精确已知待办的归属和等待原因，不返回请求正文或初始化目录。"""
    from .recovery_pending_index import projection_key
    request_id = projection_key(request_id)
    path = paths.inbox / (request_id + '.json')
    report = _pending_observation_report(path, deadline=deadline)
    row = report.payload if report.load_error is None else {}
    observed = _observe_pending_request_payload(paths, path, payload=row, blocking=blocking, deadline=deadline)
    reasons = {'active_processing': 'processing_active', 'inline_only': 'inline_execution_only',
               'terminal_unreadable': 'authority_unavailable', 'pending_unreadable': 'authority_unavailable',
               'immutable_identity_mismatch': 'identity_mismatch'}
    reason = reasons.get(observed['reason'], observed['reason'])
    from .request_owner_binding import frozen_request_owner
    try:
        owner = frozen_request_owner(row) if row else None
    except DataCorruptionError:
        owner = None
        observed.update(status='protected', coverage='unavailable')
        reason = 'identity_mismatch'
    conversation = row.get('conversation') if isinstance(row.get('conversation'), dict) else {}
    return {'request_id': request_id, 'owner_id': owner.owner_id if owner else '',
            'thread_id': str(conversation.get('thread_id') or ''), 'request_ref': str(path),
            'state': observed['status'], 'wait_reason': reason,
            'orphan_reason': reason if observed['status'] == 'protected' else '',
            'coverage': observed['coverage']}


# 函数用途: 观察一份在库里的排队记录：读不出、解不开或者是空的都如实报出来，库里没有再问封存件。
def _kept_observation_report(path: Path, deadline):
    from .io import (
        GatewayJsonReadReport,
        _gateway_json_load_error,
        _transient_read_failure,
        lookup_gateway_receipt_bytes,
    )

    try:
        found = kept_files.read_with_stat(path)
        raw = found[0] if found is not None else lookup_gateway_receipt_bytes(path, no_repair=True, deadline=deadline)
        if raw is None:
            return GatewayJsonReadReport({})
        payload = json.loads(raw)
        if not isinstance(payload, dict) or not payload:
            raise ValueError("pending observation JSON root must be a non-empty object")
    except (OSError, sqlite3.Error, ValueError, DataCorruptionError) as exc:
        return GatewayJsonReadReport({}, _gateway_json_load_error(path, exc, "gateway.pending.observe"),
                                     lock_busy=isinstance(exc, BlockingIOError),
                                     transient=_transient_read_failure(exc), source_error=exc)
    return GatewayJsonReadReport(payload)


def _pending_observation_report(path, *, deadline=None):
    """原子 JSON 的只读快照；不创建读锁侧车，单条过大或换代返回不可观察。"""
    import os
    import stat

    from ..common.json_io import check_io_deadline
    from .io import GatewayJsonReadReport, lookup_gateway_receipt_bytes
    check_io_deadline(deadline)
    if kept_files.active_ref(Path(path)) is not None:
        return _kept_observation_report(Path(path), deadline)
    try:
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            raw = lookup_gateway_receipt_bytes(path, no_repair=True)
            if raw is None:
                return GatewayJsonReadReport({})
            payload = json.loads(raw)
            if not isinstance(payload, dict) or not payload:
                raise ValueError('archived pending observation JSON root must be a non-empty object') from None
            return GatewayJsonReadReport(payload)
        try:
            before = os.fstat(descriptor)
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > 8 * 1024 * 1024:
                raise ValueError('pending observation requires bounded single-link regular JSON')
            with os.fdopen(os.dup(descriptor), 'rb') as stream:
                raw = read_at_most(stream, 8 * 1024 * 1024 + 1)
            after = path.lstat()
            if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
                    after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
                raise ValueError('pending observation identity changed')
            payload = json.loads(raw)
            # 已存在的空对象也是坏记录；只有普通文件与归档均缺失才可表示没有终态证明。
            if not isinstance(payload, dict) or not payload:
                raise ValueError('pending observation JSON root must be a non-empty object')
            check_io_deadline(deadline)
            return GatewayJsonReadReport(payload)
        finally:
            os.close(descriptor)
    except (OSError, ValueError, UnicodeError, DataCorruptionError) as exc:
        return GatewayJsonReadReport({}, {'error_type': type(exc).__name__,
            'category': 'observation_unavailable', 'context': 'gateway.pending.observe'})
