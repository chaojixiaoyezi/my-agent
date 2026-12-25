# 回执保存首次受理的完整输入。锁忙或消费未确认时保留原记录。
# 模块用途: 保存并结算原普通消息的去向；处理来源失效时保原欠账，不重签输入或重放业务。
from __future__ import annotations

"""LLM: Own the durable disposition of one authenticated Gateway input.
首次受理的 owner 和绑定版本在计算完整摘要之前冻结；已有回执直接重放，不能以候选metadata覆盖摘要。
物化与准入须比较原回执的typed owner、owner_id和完整摘要，禁止由变更队列自洽重签归属。

模块用途: 把普通消息在“当前回合、下一轮队列、已消费、终态未知”之间的去向保存为
唯一回执；按原 guidance 的请求/任务目标对账，不用同名运输请求代替持久任务状态。
"""

import errno
import hashlib
import json
import logging
import os
import sqlite3
import stat
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Any, Literal

from ..backends.bounded_call import BoundedCallExitUnconfirmedError
from ..common import step_looks
from ..common.cache_freshness import cache_entry_trustworthy, cache_stat_signature
from ..common.json_io import check_io_deadline, locked_json_path
from ..conversation.guidance_pending_index import GuidanceIndexIncomplete
from ..conversation.observation_index import ObservationIndexIncomplete
from ..conversation.store_guidance_recovery import (
    CLOSEOUT_REPLAY_PENDING,
    CLOSEOUT_REPLAY_QUEUED,
    CLOSEOUT_REPLAY_UNAVAILABLE,
    TurnEndSettlement,
)
from ..conversation.task_state import conversation_task_link_is_terminal
from ..plugin_host.errors import HostAPIError
from ..runtime_db.recovery_guard import RuntimeDatabaseDeferred
from ..runtime_db.schema import parked_runtime_connection_reuse
from ..runtime_errors import DataCorruptionError, RecoverableRuntimeError, runtime_error_report
from ..user_space import kept_files
from ..user_space.local_user_store import LocalUserStore
from ..user_space.storage_lanes import STORAGE_LANE_SLICE_MS
from .input_turn_retention import turn_ref_birth
from .io import (
    GatewayHTTPEffectReference,
    GatewayJsonReadReport,
    GatewayLockDeadlineExpired,
    _json_file_version,
    _read_json_dict_unlocked_report,
    all_or_nothing_gateway_effect,
    bind_gateway_http_effect_reference,
    gateway_cleanup_deadline,
    gateway_post_action_commit_scope,
    gateway_record_exists,
    gateway_request_deadline_scope,
    gateway_request_remaining_seconds,
    gateway_response_path,
    gateway_turn_transition,
    read_json_file_report,
    read_json_snapshot,
    write_json_file_atomic,
)
from .loop_health import segment_stage
from .owner_retention import gateway_terminal_exists
from .paths import GatewayPaths
from .recovery_pending_index import (
    ProjectionReadUnavailableError,
    RecoveryPendingIndex,
    projection_file_stamp,
)
from .request_owner_binding import MANAGED_BUSINESS_INGRESS_KEY
from .standalone_sources import require_standalone_request
from .steer_closeout_replay import (
    SteerReplayQueue,
    notice_steer_closeout,
    queue_steer_replay,
    steer_replay_input,
)

_INPUT_RECEIPT_SCHEMA = "gateway_input_receipt.v2"
# 收下超过这么久、排队请求却不在的输入，对账不再替用户补办：周末停机后照常补办，很多天前的旧话不突然执行。
_LATE_REQUEUE_SECONDS = 3 * 86400.0  # measured: 12-25 真实旧账里这样的 35 条，34 条是 11～20 天前问的；正常的重启后几秒就排上
# 一片里的第一条回执自己最多能用的时间。一片的时间只决定还要不要再开始下一条，不打断正在办的这一条。
_FIRST_RECEIPT_SECONDS = 20.0  # measured: 12-25 真实旧账里补充过 31 条的那个回合 0.65 秒，一片只有 0.075 秒
_RECEIPT_DIR_CACHE_LOCK = threading.Lock()
# 输入回执目录扫描缓存的最大目录数量。
_RECEIPT_DIR_CACHE_MAX_COUNT = 32
# 末项只标记 keyset 页是否走完一轮；不代表已经结算，确认仍须按原页中的确切版本。
_receipt_page_versions: ContextVar[tuple[str, tuple[tuple[str, int], ...], bool | None] | None] = ContextVar(
    "receipt_page_versions", default=None,
)
_receipt_idle_count: ContextVar[int | None] = ContextVar("receipt_idle_count", default=None)
_receipt_page_quarantined: ContextVar[int | None] = ContextVar("receipt_page_quarantined", default=None)
_receipt_discovery_advanced: ContextVar[bool] = ContextVar("receipt_discovery_advanced", default=False)
_receipt_consumer_ack: ContextVar[bool] = ContextVar("receipt_consumer_ack", default=False)
_periodic_reconcile_busy_skip: ContextVar[bool] = ContextVar("periodic_reconcile_busy_skip", default=False)
_RECEIPT_DIR_CACHE: OrderedDict[str, tuple[tuple[int, int, int, int], tuple[str, ...], tuple[Path, ...]]] = OrderedDict()
_INPUT_RECEIPT_STATES = frozenset({
    "pending",
    "active_pending",
    "consumed",
    "terminal_unknown",
    "queued",
})


# LLM: This record is the sole routing authority. Inbox files and active indexes are repairable
# projections; the original prepared request remains here so rejected input can queue without a client retry.
# 类用途: 保存一条普通消息的固定身份、原始排队请求、当前去向和对账错误。
@dataclass(frozen=True)
class GatewayInputReceipt:
    request_id: str
    client_input_digest: str
    client_message_id: str
    state: str
    prepared_request: dict[str, Any]
    prepared_payload_digest: str
    guidance_dedupe_key: str
    target_turn_id: str = ""
    updated_at: float = 0.0
    reconcile_error: dict[str, Any] = field(default_factory=dict)
    migration: dict[str, Any] = field(default_factory=dict)

    # 函数用途: 把普通消息回执转换成原子 JSON 文件内容。
    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": _INPUT_RECEIPT_SCHEMA,
            "request_id": self.request_id,
            "client_input_digest": self.client_input_digest,
            "client_message_id": self.client_message_id,
            "state": self.state,
            "prepared_request": dict(self.prepared_request),
            "prepared_payload_digest": self.prepared_payload_digest,
            "guidance_dedupe_key": self.guidance_dedupe_key,
            "target_turn_id": self.target_turn_id,
            "updated_at": self.updated_at,
        }
        if self.reconcile_error:
            payload["reconcile_error"] = dict(self.reconcile_error)
        if self.migration:
            payload["migration"] = dict(self.migration)
        return payload

    # 函数用途: 校验并恢复普通消息回执。
    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GatewayInputReceipt:
        schema = str(data.get("schema_version") or "").strip()
        raw_state = str(data.get("state") or "").strip()
        if schema == _INPUT_RECEIPT_SCHEMA and "transport" in data:
            raise _receipt_corruption(
                "gateway input receipt contains an unexpected transport field",
                "INPUT_RECEIPT_TRANSPORT_REQUIRES_V3", "transport", raw_state,
            )
        if schema != _INPUT_RECEIPT_SCHEMA:
            raise _receipt_corruption(
                "gateway input receipt is invalid",
                "INPUT_RECEIPT_SCHEMA_UNSUPPORTED",
                "schema_version",
                raw_state,
            )
        state = raw_state
        prepared = data.get("prepared_request")
        prepared_request = dict(prepared) if isinstance(prepared, dict) else {}
        prepared_payload_digest = str(data.get("prepared_payload_digest") or "").strip()
        guidance_key = str(data.get("guidance_dedupe_key") or "").strip()
        client_message_id = str(data.get("client_message_id") or "").strip()
        target_turn_id = str(data.get("target_turn_id") or "").strip()
        raw_migration = data.get("migration")
        migration = dict(raw_migration) if isinstance(raw_migration, dict) else {}
        if state not in _INPUT_RECEIPT_STATES:
            raise _receipt_corruption(
                "gateway input receipt is invalid",
                "INPUT_RECEIPT_STATE_INVALID",
                "state",
            )
        request_id = str(data.get("request_id") or "").strip()
        if not request_id:
            raise _receipt_corruption(
                "gateway input receipt is invalid",
                "INPUT_RECEIPT_REQUEST_ID_MISSING",
                "request_id",
                state,
            )
        digest = str(data.get("client_input_digest") or "").strip()
        if not digest:
            raise _receipt_corruption(
                "gateway input receipt is invalid",
                "INPUT_RECEIPT_CLIENT_DIGEST_MISSING",
                "client_input_digest",
                state,
            )
        raw_error = data.get("reconcile_error")
        try:
            updated_at = float(data.get("updated_at") or 0.0)
        except (TypeError, ValueError) as exc:
            raise _receipt_corruption(
                "gateway input receipt timestamp is invalid",
                "INPUT_RECEIPT_TIMESTAMP_INVALID",
                "updated_at",
                state,
            ) from exc
        return cls(
            request_id=request_id,
            client_input_digest=digest,
            client_message_id=client_message_id,
            state=state,
            prepared_request=prepared_request,
            prepared_payload_digest=prepared_payload_digest,
            guidance_dedupe_key=guidance_key,
            target_turn_id=target_turn_id,
            updated_at=updated_at,
            reconcile_error=dict(raw_error) if isinstance(raw_error, dict) else {},
            migration=migration,
        )


# LLM: Receipt filenames reveal no channel message id and are stable across retries.
# 函数用途: 返回一条 Gateway 普通消息唯一回执文件的位置。
def gateway_input_receipt_path(paths: GatewayPaths, request_id: str) -> Path:
    return paths.root / "input_receipts" / f"{str(request_id or '').strip()}.json"


def gateway_input_transition(paths: GatewayPaths, request_id: str):
    return gateway_turn_transition(paths, request_id)


def _raise_if_exit_unconfirmed(error: BaseException) -> None:
    if isinstance(error, BoundedCallExitUnconfirmedError):
        raise error


# LLM: 入口读失败分流：锁忙（含取锁身份核对重试耗尽）是暂时竞争，按可重试的锁失败抛出；只有
#   其余 load_error 才是数据损坏。调用方绝不把锁忙拒成“损坏”。
# 函数用途: 按报告里的锁忙/读取错误分流抛出，锁忙保持可重试语义。
def _raise_for_input_read_report(report, corruption_message: str) -> None:
    error = report.load_error
    if report.lock_busy:
        number = error.get("errno") if isinstance(error, dict) else None
        raise BlockingIOError(number if type(number) is int and number > 0 else errno.EBUSY,
                              "gateway input lock is busy")
    if error is not None:
        # JSON读取报告不能把瞬时IO包装成可隔离的损坏；仅依结构化类型/类别保留重试。
        if isinstance(error, dict) and (error.get('category') == 'io' or error.get('error_type') in {
                'OSError', 'PermissionError', 'BlockingIOError', 'TimeoutError', 'FileNotFoundError',
                'InterruptedError', 'IsADirectoryError', 'NotADirectoryError'}):
            raise OSError("gateway input receipt IO unavailable")
        raise _receipt_corruption(corruption_message, "INPUT_RECEIPT_UNREADABLE", "<json>")


# 已归档consumed回执仍是同id重试的权威；只在热文件明确缺失且无读错误时按索引回落。
# LLM: 只在热文件明确缺失且无错误时按归档索引回落；显式blocking保持原读口默认及非阻塞形态。
# 函数用途: 读取输入回执的热文件或已提交的冷归档原件。
def _read_input_receipt_report(paths, path, *, blocking: bool = True, snapshot_only: bool = False, deadline=None,
                               archive_wait_deadline: float | None = None):
    reader = read_json_snapshot if snapshot_only else read_json_file_report
    cleanup_deadline = gateway_cleanup_deadline()
    if cleanup_deadline is not None:
        deadline = cleanup_deadline if deadline is None else min(deadline, cleanup_deadline)
    check_io_deadline(deadline)
    options = {} if blocking or snapshot_only else {"blocking": False}
    if deadline is not None and not snapshot_only:
        options.update(blocking=False, deadline=deadline)
    report = reader(path, context="gateway.input_receipt.read", **options)
    if ((report.load_error is None or isinstance(report.source_error, FileNotFoundError))
            and not report.lock_busy and not report.payload and not gateway_record_exists(path)):
        from .runtime_file_retention import lookup_runtime_file
        archive_deadline = deadline if archive_wait_deadline is None else (
            archive_wait_deadline if deadline is None else min(deadline, archive_wait_deadline))
        archived = lookup_runtime_file(paths, "input_receipts", path.name, deadline=archive_deadline,
                                       wait_for_segment_index=archive_wait_deadline is not None)
        if archived is not None:
            if isinstance(archived, bytes):
                payload = json.loads(archived)
                if not isinstance(payload, dict):
                    raise DataCorruptionError("gateway input segment receipt is not an object")
                report = GatewayJsonReadReport(payload)
            else:
                report = reader(archived, context="gateway.input_receipt.archive", **options)
            # 索引已经证明存在原输入；校验与实际JSON读之间消失或变空也不能转入首次prepare。
            if report.load_error is None and not report.lock_busy and not report.payload:
                raise DataCorruptionError("gateway input archive receipt is missing or invalid")
    check_io_deadline(deadline)
    return report


# 函数用途: 在原入口锁内保存首次完整输入；已有回执只复用原身份，旧版缺载荷修复才重新走可信准备。
def load_or_prepare_gateway_input_locked(
    paths: GatewayPaths,
    *,
    request_id: str,
    client_input_digest: str,
    client_message_id: str,
    guidance_dedupe_key: str,
    prepared_request: dict[str, Any],
    prepare_request: Callable | None = None,
    queue_now: Callable[[dict[str, Any]], bool] | None = None,
) -> tuple[GatewayInputReceipt, bool]:
    request = GatewayInputPreparation(request_id, client_input_digest, client_message_id,
        guidance_dedupe_key, prepared_request, prepare_request, queue_now)
    return load_or_prepare_gateway_input_request_locked(paths, request)


@dataclass(frozen=True)
class GatewayInputPreparation:
    request_id: str
    client_input_digest: str
    client_message_id: str
    guidance_dedupe_key: str
    prepared_request: dict[str, Any]
    prepare_request: Callable | None = field(default=None, repr=False, compare=False)
    # 说明这条话没有进行中的回合可接：首次受理时名额、回执和排队请求一笔提交，返回的回执已经是排队状态。
    queue_now: Callable[[dict[str, Any]], bool] | None = field(default=None, repr=False, compare=False)


def _is_retired_input_receipt(payload: dict) -> bool:
    return payload.get("schema_version") == "gateway_input_receipt.v1"


def load_or_prepare_gateway_input_request_locked(
    paths: GatewayPaths, request: GatewayInputPreparation,
) -> tuple[GatewayInputReceipt, bool]:
    request_id, client_input_digest = request.request_id, request.client_input_digest
    client_message_id, guidance_dedupe_key = request.client_message_id, request.guidance_dedupe_key
    prepared_request, prepare_request = request.prepared_request, request.prepare_request
    path = gateway_input_receipt_path(paths, request_id)
    # 首次受理须先确认同 ID 的封存回执。沿原请求预算等待 SQLite 的短暂写竞争。
    report = _read_input_receipt_report(paths, path, archive_wait_deadline=_admission_archive_wait_deadline())
    _raise_for_input_read_report(report, "gateway input receipt is unreadable")
    if not report.payload:
        if gateway_record_exists(path):
            raise _receipt_corruption(
                "gateway input receipt is empty or invalid",
                "INPUT_RECEIPT_EMPTY",
                "<file>",
            )
        receipt = GatewayInputReceipt(
            request_id=request_id,
            client_input_digest=client_input_digest,
            client_message_id=client_message_id,
            state="pending",
            prepared_request={},
            prepared_payload_digest="",
            guidance_dedupe_key=guidance_dedupe_key,
            updated_at=time.time(),
        )
        return _commit_fresh_gateway_input(
            paths, receipt, prepared_request, prepare_request, reserve_first=True, queue_now=request.queue_now,
        ), True
    if _is_retired_input_receipt(report.payload):
        # 旧记录保留原请求 ID，重试不能覆盖原回执或重复执行。
        _record_input_submission_outcome(request_id, "not_started")
        raise _receipt_corruption(
            "原输入回执属于已停用的版本，请用新的消息重新提交。",
            "INPUT_RECEIPT_LEGACY_SCHEMA", "schema_version",
        )
    receipt = GatewayInputReceipt.from_dict(report.payload)
    if (
        receipt.request_id != request_id
        or receipt.client_input_digest != client_input_digest
        or (receipt.client_message_id and receipt.client_message_id != client_message_id)
    ):
        raise ValueError("gateway client message id was reused with different input")
    if not receipt.prepared_request or not receipt.prepared_payload_digest:
        receipt = replace(
            receipt,
            client_message_id=client_message_id,
            guidance_dedupe_key=receipt.guidance_dedupe_key or guidance_dedupe_key,
            updated_at=time.time(),
        )
        receipt = _commit_fresh_gateway_input(paths, receipt, prepared_request, prepare_request)
    _validate_prepared_request(receipt)
    return receipt, False


def _admission_archive_wait_deadline() -> float | None:
    if gateway_cleanup_deadline() is not None:
        return None
    remaining = gateway_request_remaining_seconds()
    return None if remaining is None else time.monotonic() + remaining


_InputSubmissionOutcome = Literal["unknown", "not_started", "action_committed"]


@dataclass(slots=True)
class GatewayInputSubmissionProgress:
    """同一次 HTTP 提交在原入口锁内已核实的副作用状态。"""

    request_id: str
    effect_outcome: _InputSubmissionOutcome = "unknown"


_input_submission_progress: ContextVar[GatewayInputSubmissionProgress | None] = ContextVar(
    "gateway_input_submission_progress", default=None,
)


@contextmanager
def track_gateway_input_submission(request_id: str):
    progress = GatewayInputSubmissionProgress(request_id)
    token = _input_submission_progress.set(progress)
    try:
        yield progress
    finally:
        _input_submission_progress.reset(token)


def _record_input_submission_outcome(request_id: str, outcome: _InputSubmissionOutcome) -> None:
    progress = _input_submission_progress.get()
    if progress is not None and progress.request_id == request_id:
        progress.effect_outcome = outcome


def _commit_fresh_gateway_input(paths, receipt, payload, prepare_request, *, reserve_first=False, queue_now=None):
    from .inbox_fairness import reserve_gateway_inbox

    if reserve_first:
        # 只有在锁内查明原回执不存在才进入首次容量预约。
        _record_input_submission_outcome(receipt.request_id, "not_started")
    prepared = payload if prepare_request is None else prepare_request(payload)
    updated = replace(receipt, prepared_request=dict(prepared),
                      prepared_payload_digest=_prepared_payload_digest(prepared), updated_at=time.time())
    _validate_prepared_request(updated)
    direct = queue_now is not None and kept_files.is_enabled(paths.root, scope="gateway") and queue_now(updated.prepared_request)
    # 核对有没有同号请求只读不写，放在拿写权之前；同号的都在外层入口锁里排队，这中间不会再冒出一个。
    exists = direct and _prepared_request_exists(paths, updated)
    reservation = reserve_gateway_inbox(paths, prepared, source="receipt") if reserve_first else nullcontext()
    with reservation:
        if direct:
            with all_or_nothing_gateway_effect() as only_commit_left, _one_commit_in_time(paths):
                # 中途出错整笔退回，等于没有受理；写完以后只剩提交本身，那一步报错才是结果待核实。
                updated = _queue_prepared_request(paths, updated, create=not exists)
                _record_input_submission_outcome(receipt.request_id, "unknown")
                only_commit_left()
        else:
            # 原子写入可能在替换目标文件后报错，进入写入后保留未知态，等原回执对账。
            _record_input_submission_outcome(receipt.request_id, "unknown")
            write_json_file_atomic(gateway_input_receipt_path(paths, receipt.request_id), updated.to_dict(),
                                   durability="state")
    bind_gateway_http_effect_reference(GatewayHTTPEffectReference("input", receipt.request_id, "gateway_input_reconcile"))
    return updated


# LLM: Reads never infer delivery from queue filenames. The receipt remains the only projection
# exposed to HTTP, TUI and adapter reconciliation.
def read_gateway_input_receipt(
    paths: GatewayPaths,
    request_id: str,
    *,
    blocking: bool = True,
    snapshot_only: bool = False,
    deadline: float | None = None,
    require_current: bool = False,
) -> GatewayInputReceipt | None:
    path = gateway_input_receipt_path(paths, request_id)
    read_options = {} if blocking else {'blocking': False}
    if snapshot_only:
        read_options['snapshot_only'] = True
    if deadline is not None:
        read_options['deadline'] = deadline
    report = _read_input_receipt_report(paths, path, **read_options)
    _raise_for_input_read_report(report, "gateway input receipt is unreadable")
    if not report.payload:
        if gateway_record_exists(path):
            raise _receipt_corruption(
                "gateway input receipt is empty or invalid",
                "INPUT_RECEIPT_EMPTY",
                "<file>",
            )
        return None
    if _is_retired_input_receipt(report.payload):
        if require_current:
            raise _receipt_corruption(
                "原输入回执属于已停用的版本，请用新的消息重新提交。",
                "INPUT_RECEIPT_LEGACY_SCHEMA", "schema_version",
            )
        return None
    receipt = GatewayInputReceipt.from_dict(report.payload)
    _validate_prepared_request(receipt)
    if snapshot_only and receipt.request_id != request_id:
        raise _receipt_corruption("gateway input receipt identity differs from path",
                                  "INPUT_RECEIPT_PATH_IDENTITY_MISMATCH", "request_id", receipt.state)
    return receipt


# LLM: 调用方已持原T；只读原InputReceipt比较不可变完整输入和typed owner，缺回执明确沿旧无receipt合同，不补账、不重签、不从队列自洽归属授权。
# 函数用途: 在准入前核对已有原回执与队列投影；返回是否存在回执，损坏/漂移原样拒绝。
def require_gateway_prepared_identity(
    paths: GatewayPaths, payload: dict[str, Any], *, blocking: bool = True,
) -> bool:
    read_options = {} if blocking else {"blocking": False}
    receipt = read_gateway_input_receipt(paths, str(payload.get("id") or ""), require_current=True, **read_options)
    if receipt is None:
        return False
    if not _prepared_input_matches(receipt, payload):
        raise ValueError("gateway client message id was reused with different input")
    return True


# LLM: Active binding is written only after the exact target accepted or durably recorded the same
# guidance key. A per-turn ref is a bounded recovery index, not routing authority.
# 函数用途: 在已持有入口锁时把普通消息绑定到一个精确活动回合。
def bind_gateway_input_active_locked(
    paths: GatewayPaths,
    receipt: GatewayInputReceipt,
    *,
    target_turn_id: str,
    guidance_dedupe_key: str,
) -> GatewayInputReceipt:
    target = str(target_turn_id or "").strip()
    guidance_key = str(guidance_dedupe_key or receipt.guidance_dedupe_key).strip()
    if not target or not guidance_key:
        raise ValueError("active gateway input requires target turn and guidance receipt")
    if receipt.state not in {"pending", "active_pending", "terminal_unknown", "consumed"}:
        raise ValueError("queued gateway input cannot be rebound to an active turn")
    if receipt.target_turn_id and receipt.target_turn_id != target:
        raise ValueError("gateway input is already bound to another turn")
    state = "consumed" if receipt.state == "consumed" else "active_pending"
    updated = replace(
        receipt,
        state=state,
        target_turn_id=target,
        guidance_dedupe_key=guidance_key,
        updated_at=time.time(),
        reconcile_error={},
    )
    write_json_file_atomic(gateway_input_receipt_path(paths, receipt.request_id), updated.to_dict(),
                           durability="state", inbox_paths=paths)
    _write_active_turn_ref(paths, updated)
    if updated.state == "active_pending":
        from .request_event_hub import publish_request_wake

        publish_request_wake(paths, target, "input")
    return updated


# LLM: Promotion writes/repairs the inbox projection before declaring queued. A crash at either
# edge is safe because the same stable id and digest make the next reconciliation idempotent.
# 函数用途: 在已持有入口锁时把明确未消费的普通消息排入下一轮且只写一次。
def queue_gateway_input_locked(
    paths: GatewayPaths,
    receipt: GatewayInputReceipt,
) -> tuple[GatewayInputReceipt, bool]:
    if receipt.state == "consumed":
        return receipt, False
    create = not _prepared_request_exists(paths, receipt)
    return _queue_prepared_request(paths, receipt, create=create), create


# 函数用途: 把回执记成已排队；还没有排队请求的，和请求同一笔提交。
def _queue_prepared_request(paths: GatewayPaths, receipt: GatewayInputReceipt, *, create: bool) -> GatewayInputReceipt:
    updated = replace(
        receipt,
        state="queued",
        updated_at=time.time(),
        reconcile_error={},
    )

    def write_queued_receipt() -> None:
        # 请求真正提交之后才算“动作已发生”；和请求同一笔提交时，等那一笔成功。
        kept_files.after_commit(paths.root, partial(_record_input_submission_outcome, receipt.request_id, "action_committed"))
        # 规范请求已经可靠写入或核实存在，回执提交获得独立的短时窗口。
        with gateway_post_action_commit_scope(action_committed=True) as budget:
            deadline = budget.post_action_commit_deadline if budget is not None else None
            try:
                write_json_file_atomic(gateway_input_receipt_path(paths, receipt.request_id), updated.to_dict(),
                                       durability="admission", deadline=deadline)
            except BlockingIOError as exc:
                if (not isinstance(exc, GatewayLockDeadlineExpired) and exc.errno is None
                        and deadline is not None and time.monotonic() >= deadline):
                    raise GatewayLockDeadlineExpired() from exc
                raise

    if create:
        _write_prepared_request(paths, receipt, in_same_commit=write_queued_receipt)
    else:
        write_queued_receipt()
    return updated


# LLM: 请求终态只结算原 request guidance；task guidance 按自己的生命周期对账。邮箱锁必须先于入口锁释放。
#   联测前后台交接及 test_steer_closeout_replay，不能因同名运输结束拒绝活动后台任务的消息。
# 带reconcile_error的unknown仍属失败欠账；逐回执 helper 只更新原计数，不能改变异常隔离或投递状态。
# 函数用途: 请求结束后按原投递目标结算消息，保留仍属持久任务的插话与读取错误。
def settle_gateway_inputs_for_turn(
    paths: GatewayPaths,
    *,
    target_turn_id: str,
    conversation_store: object | None,
) -> dict[str, int]:
    summary = {"consumed": 0, "queued": 0, "active_pending": 0, "terminal_unknown": 0, "errors": 0}
    # 没有入口请求号的插话在收口时的两级结局计数：steer_replay_queued 已排成备用下一轮、steer_replay_unavailable 已提示重发。
    summary["steer_replay_queued"] = 0
    summary["steer_replay_unavailable"] = 0
    if conversation_store is None:
        return summary
    try:
        conversation_store.guidance.recovery.reject_pending(
            target_turn_id,
            reject_reserved=True,
            target=("request", target_turn_id),
        )
    except Exception as exc:
        _raise_if_exit_unconfirmed(exc)
        summary["errors"] += 1
    for request_id in _turn_input_request_ids(paths, target_turn_id, summary):
        try:
            _settle_bound_input_receipt(paths, conversation_store, request_id, summary)
        except Exception as exc:
            _raise_if_exit_unconfirmed(exc)
            # A corrupt ingress receipt must remain observable as unknown, but it
            # cannot stop the request's canonical terminal response from being
            # archived and published.
            summary["errors"] += 1
    _settle_steer_closeout(paths, conversation_store, str(target_turn_id or "").strip(), summary)
    return summary



# LLM: 没有入口请求号的插话（/steer 控制命令，IM 多是这种）在收口时被拒收，入口对账管不到它们，内容会丢
#   （9b 2026-10-03 复审发现，不是本机制引入的）。这里补两级：能从回执里拿到可重放的结构化输入就排成
#   “备用下一轮”，拿不到就给该会话留一条“请重新发送”的宿主提示；两条出口（TUI 灰行、IM【提示】）共用提示表。
#   判据只看回执级标记和 scope 结构化字段，不读正文。逐条包异常：一条插话处理不了不能让整段收口失败。
# 函数用途: 给本轮被收口拒收、又没有入口回执的插话定结局：排备用下一轮，或提示用户重发。
# LLM: 读取和逐条结算的普通异常仍隔离；typed来源未知不能变空回执/普通错误，也不能借机排新输入。
def _settle_steer_closeout(
    paths: GatewayPaths,
    conversation_store: object,
    turn_id: str,
    summary: dict[str, int],
) -> None:
    if not turn_id:
        return
    try:
        receipts = _closeout_replay_receipts(conversation_store, turn_id)
    except Exception as exc:
        _raise_if_exit_unconfirmed(exc)
        summary["errors"] += 1
        return
    for receipt in receipts:
        try:
            _settle_one_steer_closeout(paths, conversation_store, receipt, summary)
        except Exception as exc:
            _raise_if_exit_unconfirmed(exc)
            summary["errors"] += 1



# LLM: 可重放的判据是“回执里有会话身份与正文”之外还拿得到排队请求：原插话回执的 entry 就是排队请求的正文来源，
#   Gateway 用同一条结构化入口（load_or_prepare + queue）把它排出去，请求号由插话身份推出，重放两次只排一轮。
# 函数用途: 处理一条等收口的插话：排备用下一轮或留提示，并回标已处理。
def _settle_one_steer_closeout(
    paths: GatewayPaths,
    conversation_store: object,
    receipt: object,
    summary: dict[str, int],
) -> None:
    replay = steer_replay_input(receipt)
    disposition = "unavailable"
    if replay is not None:
        request_id, digest = replay.identity()
        payload = _replay_request_payload(receipt, request_id, digest)
        disposition = queue_steer_replay(paths, payload, replay, _steer_replay_queue())
    outcome = CLOSEOUT_REPLAY_UNAVAILABLE if disposition == "unavailable" else CLOSEOUT_REPLAY_QUEUED
    if disposition == "queued":
        summary["steer_replay_queued"] = summary.get("steer_replay_queued", 0) + 1
    elif disposition == "settled":
        summary["steer_replay_already_settled"] = summary.get("steer_replay_already_settled", 0) + 1
    else:
        thread_id = replay.thread_id if replay is not None else _receipt_thread_id(receipt)
        notice_steer_closeout(conversation_store, thread_id)
        summary["steer_replay_unavailable"] = summary.get("steer_replay_unavailable", 0) + 1
    conversation_store.guidance.recovery.mark_closeout_replay(
        str(getattr(receipt, "dedupe_key", "") or "").strip(),
        outcome,
    )


# LLM: 重放要用的入口能力就在本模块里，但重放模块不能反向 import 本模块（会成环），所以在调用点组装一次；
#   三个函数都是模块级纯引用，构造便宜且幂等。
# 函数用途: 组装插话收口重放需要的入口排队能力。
def _steer_replay_queue() -> SteerReplayQueue:
    return SteerReplayQueue(
        prepare=load_or_prepare_gateway_input_locked,
        enqueue=queue_gateway_input_locked,
        transition=gateway_input_transition,
    )


# LLM: 插入回执的 entry 就是一整份“排队请求”的结构化投影（目标、正文、发送者、投递方式、元数据），
#   所以重放不需要另写正文，只把它转成 Gateway 请求形状。入口只认服务端写的身份：请求号必须落在 id 上，
#   客户端指纹也必须写进 metadata.client_input_digest（就是 identity() 算出的那个），否则回执校验不通过。
#   只属于旧回合的派生字段（expected_turn_id、gateway_input_request_id）要去掉：重放请求是新的一轮，不绑旧回合。
#   gateway_input_transport与expected_turn_id同属旧turn派生定位，重排不携回旧fence/运输字段。
# 函数用途: 把插话回执的 entry 转成可重放的 Gateway 排队请求。
def _replay_request_payload(receipt: object, request_id: str, digest: str, *, legacy=False) -> dict[str, Any]:
    entry = getattr(receipt, "entry", None)
    metadata = getattr(entry, "metadata", None)
    metadata = dict(metadata) if isinstance(metadata, dict) else {}
    metadata.pop("expected_turn_id", None)
    metadata.pop("gateway_input_request_id", None)
    metadata.pop("gateway_input_transport", None)
    metadata["client_input_digest"] = digest
    payload = {
        "id": request_id,
        "request_id": request_id,
        "kind": "steer_closeout_replay",
        "goal": str(getattr(entry, "message", "") or ""),
        "user_id": str(getattr(entry, "sender", "") or ""),
        "metadata": metadata,
    }
    from dataclasses import asdict

    from .request_owner_binding import REQUEST_OWNER_KEY, frozen_request_owner

    owner = frozen_request_owner({REQUEST_OWNER_KEY: metadata.get(REQUEST_OWNER_KEY)})
    if owner is not None:
        payload[REQUEST_OWNER_KEY] = asdict(owner)
        if not legacy and (replay := steer_replay_input(receipt)) is not None:
            metadata["message_id"] = replay.client_message_id
            payload["conversation"] = _steer_replay_conversation(replay)
    return payload


def _steer_replay_conversation(replay) -> dict[str, str]:
    return {
        "thread_id": replay.thread_id,
        "channel": replay.channel,
        "channel_conversation_id": replay.conversation_id,
        "channel_user_id": replay.user_id,
        "canonical_user_id": replay.user_id,
    }


def validate_steer_closeout_replay(paths: GatewayPaths, request: dict, store: object) -> dict:
    """校验原回执后，只为执行投影补齐原会话，不改请求或其签名。"""
    request_id = str(request.get("id") or "")
    if not request_id.startswith("steer-replay-") or len(request_id) != 37:
        raise _steer_replay_invalid("重放请求号不是原插话派生值")
    receipt = read_gateway_input_receipt(paths, request_id)
    if (receipt is None or receipt.state not in {"pending", "queued"}
            or not _prepared_input_matches(receipt, request)):
        raise _steer_replay_invalid("入口回执不存在、已终结或与原请求摘要不匹配")
    return _verified_steer_closeout_payload(receipt, request, store)


def _verified_steer_closeout_payload(receipt: GatewayInputReceipt, request: dict, store: object) -> dict:
    from .request_owner_binding import frozen_request_owner

    owner = frozen_request_owner(request)
    guidance = store.guidance.receipt(receipt.guidance_dedupe_key) if store is not None else None
    replay = steer_replay_input(guidance)
    if owner is None or replay is None or not all((replay.channel, replay.conversation_id,
                                                   replay.user_id, replay.client_message_id)):
        raise _steer_replay_invalid("缺少原 owner、会话或消息绑定")
    key, digest = replay.identity()
    expected = _replay_request_payload(guidance, key, digest, legacy="conversation" not in receipt.prepared_request)
    if (key != receipt.request_id or digest != receipt.client_input_digest
            or guidance.status != "rejected"
            or guidance.migration.get("closeout_replay") not in {CLOSEOUT_REPLAY_PENDING, CLOSEOUT_REPLAY_QUEUED}
            or not _prepared_input_matches(receipt, expected)):
        raise _steer_replay_invalid("原插话状态、宿主归属或回执绑定不匹配")
    source = guidance.entry.metadata.get("steer_closeout_source")
    if source is not None:
        keys = {"request_id", "execution_attempt_id", "lease_epoch"}
        if (not isinstance(source, dict) or set(source) != keys
                or not isinstance(source["execution_attempt_id"], str) or not source["execution_attempt_id"]
                or type(source["lease_epoch"]) is not int or source["lease_epoch"] <= 0
                or source["request_id"] != guidance.entry.metadata.get("expected_turn_id")):
            raise _steer_replay_invalid("原请求、执行代次或租约字段不一致")
    thread, error = store.threads.load_report(replay.thread_id)
    if error is not None or thread is None:
        raise _steer_replay_invalid("原会话已无法读取")
    return {
        **request,
        "metadata": {**request["metadata"], "message_id": replay.client_message_id},
        "conversation": _steer_replay_conversation(replay),
    }


def _steer_replay_invalid(reason: str) -> DataCorruptionError:
    error = DataCorruptionError(f"原插话收口重放未执行，{reason}。请核对原消息生命周期再决定是否重发。")
    error.error_code = "STEER_REPLAY_PROVENANCE_INVALID"
    return error


# LLM: 提示要有地方送：优先用会话身份里可重放的 thread_id；重放不了的回执常常连着 thread_id 也没有，
#   这时只能留空，调用方按“没有会话就不发提示”处理，绝不猜一个会话。
# 函数用途: 从回执里取这条插话所属的会话编号。
def _receipt_thread_id(receipt: object) -> str:
    entry = getattr(receipt, "entry", None)
    metadata = getattr(entry, "metadata", None)
    metadata = metadata if isinstance(metadata, dict) else {}
    return str(metadata.get("thread_id") or "").strip()


# LLM: 会话层的读取只按回执级标记挑（closeout_replay=pending），这里再包一层异常保护：
#   会话存储读不出来时按“这一轮没有可处理的插话”继续，不影响入口对账结果。
# 函数用途: 读出本轮被收口拒收、还没定结局的插话回执。
# LLM: 空集合只代表原普通不可读语义，不能吞原typed权限未结；该事件仍交请求出口保责任。
def _closeout_replay_receipts(conversation_store: object, turn_id: str) -> list[object]:
    try:
        return list(conversation_store.guidance.recovery.closeout_replay_receipts(turn_id))
    except Exception as exc:
        _raise_if_exit_unconfirmed(exc)
        return []


# LLM: 插话持久操作经 guidance 领域组件； Guidance discovery and correlation have one implementation for initial HTTP routing and
# background reconciliation. A readable miss proves no active side effect; read failure stays unknown.
# 函数用途: 查找普通消息对应的 guidance 回执并校验入口、客户端消息和精确回合完全一致。
def gateway_input_guidance_binding(
    receipt: GatewayInputReceipt,
    conversation_store: object | None,
) -> tuple[object, str] | None:
    if conversation_store is None:
        return None
    guidance = None
    recovered_turn_id = ""
    if receipt.guidance_dedupe_key:
        guidance = conversation_store.guidance.receipt(receipt.guidance_dedupe_key)
        if guidance is not None:
            recovered_turn_id = _guidance_turn_id(guidance)
    if guidance is None:
        guidance, recovered_turn_id = conversation_store.guidance.receipt_for_input(
            receipt.request_id
        )
    if guidance is None:
        return None
    _validate_guidance_binding(receipt, guidance, recovered_turn_id)
    return guidance, recovered_turn_id


# LLM: One reconciliation reads the authoritative guidance receipt under the ingress lock. It may
# repair a missing active binding from the precomputed key but never guesses from message text.
# 函数用途: 对账一条普通消息；明确拒绝才排队，已认领但未确认则保持终态未知。
# LLM: queued且原请求已归档、无热队列时须结算；canonical终态不能单独证明消息被消费，仍以原guidance为准。
@contextmanager
def _bound_input_transition(paths, request_id, *, nonblocking=False):
    if not nonblocking:
        with gateway_input_transition(paths, request_id):
            yield
        return
    from .io import try_gateway_turn_transition
    with try_gateway_turn_transition(paths, request_id) as acquired:
        if not acquired:
            raise BlockingIOError('input reconcile target transition busy')
        yield


def reconcile_gateway_input_request(
    paths: GatewayPaths,
    *,
    request_id: str,
    conversation_store: object,
    target_terminal: bool = False,
    busy_skip: bool = False,
) -> str:
    with _bound_input_transition(paths, request_id, nonblocking=busy_skip):
        receipt = read_gateway_input_receipt(paths, request_id)
        if receipt is None:
            return ""
        if receipt.state == "queued":
            if _too_late_to_run(paths, receipt):
                return _settle_too_late(paths, receipt)
            materialized = _materialize_prepared_request_locked(paths, receipt)
            if not materialized and _terminal_request_without_hot(paths, receipt.request_id):
                return _settle_terminal_queued_input(paths, receipt, conversation_store)
            return "queued"
        if receipt.state == "consumed":
            return "consumed"
        if receipt.prepared_request.get("kind") == "steer_closeout_replay":
            # 原插话回执的入口 ID 属于上一个回合。重放只从原收口接收排队责任，从自己的历史账证实消费。
            if receipt.state == "terminal_unknown" and _terminal_request_without_hot(paths, request_id):
                return _settle_terminal_queued_input(paths, receipt, conversation_store)
            return receipt.state
        guidance = None
        recovered_turn_id = ""
        try:
            binding = gateway_input_guidance_binding(receipt, conversation_store)
            if binding is not None:
                guidance, recovered_turn_id = binding
                if receipt.state == "pending" or not receipt.target_turn_id:
                    receipt = bind_gateway_input_active_locked(
                        paths,
                        receipt,
                        target_turn_id=recovered_turn_id,
                        guidance_dedupe_key=guidance.dedupe_key,
                    )
                else:
                    # Receipt commit precedes this bounded index projection. A crash
                    # between them is repaired on every successful binding read.
                    _write_active_turn_ref(paths, receipt)
        except Exception as exc:
            _raise_if_exit_unconfirmed(exc)
            if isinstance(exc, BlockingIOError) and gateway_cleanup_deadline() is not None:
                raise
            if not target_terminal and isinstance(exc, (ObservationIndexIncomplete, GuidanceIndexIncomplete)):
                # 切片恢复尚未追平只表示本拍未知，保留原回执由下一拍继续，不提前终结活跃插话。
                return receipt.state
            _write_terminal_unknown(paths, receipt, exc)
            return "terminal_unknown"
        if guidance is None:
            if receipt.state == "pending" and not receipt.target_turn_id:
                if _too_late_to_run(paths, receipt):
                    return _settle_too_late(paths, receipt)
                queued, _created = queue_gateway_input_locked(paths, receipt)
                return queued.state
            # 本次读取未出错：已是终态未知的回执须清掉上次失败留下的对账错误（与下方 pending 分支同义），
            #   否则旧错误每轮被 _note_terminal_unknown_error 重读成新失败，坏账永远收不了口。
            if target_terminal or receipt.state == "terminal_unknown":
                if _write_terminal_unknown(paths, receipt, None) and receipt.reconcile_error:
                    _log_superseded_reconcile_error(receipt)
                return "terminal_unknown"
            return receipt.state
        if guidance.status == "consumed":
            updated = replace(
                receipt,
                state="consumed",
                updated_at=time.time(),
                reconcile_error={},
            )
            _commit_consumed_input_locked(paths, updated)
            return "consumed"
        if guidance.status == "rejected":
            # 已结算为 terminal_unknown 且热队列已不存在时不再回刷 queued，避免对账振荡。
            if receipt.state == "terminal_unknown" and _terminal_request_without_hot(paths, request_id):
                if not _materialize_prepared_request_locked(paths, receipt):
                    _write_terminal_unknown(paths, receipt, None)
                    return "terminal_unknown"
            if _too_late_to_run(paths, receipt):
                return _settle_too_late(paths, receipt)
            queued, _created = queue_gateway_input_locked(paths, receipt)
            return queued.state
        if target_terminal or receipt.state == "terminal_unknown":
            _write_terminal_unknown(paths, receipt, None)
            return "terminal_unknown"
        return "active_pending"


# LLM: 此条件只是对账提示，不授予终态写入；内层入口锁会重读并校验canonical原请求及热队列。
# 函数用途: 判断归档请求是否已离开inbox/processing，避免误结算仍在排队或处理的输入。
def _terminal_request_without_hot(paths: GatewayPaths, request_id: str) -> bool:
    name = f"{request_id}.json"
    inbox, processing = paths.inbox / name, paths.processing / name
    if gateway_record_exists(inbox) or gateway_record_exists(processing):
        return False
    # 终态未知向原输入对账错误上报，不能返回 False 触发重新排队或投递。
    # 找到终态后复核热区，覆盖归档查询期间出现热请求的情况。
    return gateway_terminal_exists(paths, name) and not gateway_record_exists(inbox) and not gateway_record_exists(processing)


# LLM: 调用方持原输入锁并已核canonical摘要；只有原guidance确认consumed才写消费，拒绝/缺失仍保终态未知。
# 函数用途: 收敛已结束运输请求的queued回执，不重排业务，也不把请求完成冒充消息已消费。
def _settle_terminal_queued_input(paths: GatewayPaths, receipt: GatewayInputReceipt, store: object) -> str:
    is_replay = receipt.prepared_request.get("kind") == "steer_closeout_replay"
    try:
        if is_replay:
            consumed = _steer_replay_user_message_committed(receipt, store)
            if receipt.state == "terminal_unknown":
                if not consumed:
                    return receipt.state
                _verified_steer_closeout_payload(receipt, receipt.prepared_request, store)
        else:
            binding = gateway_input_guidance_binding(receipt, store)
            consumed = binding is not None and binding[0].status == "consumed"
    except Exception as exc:
        if is_replay and (isinstance(exc, BlockingIOError) or (
            isinstance(exc, sqlite3.OperationalError)
            and getattr(exc, "sqlite_errorcode", 0) & 0xFF in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
        )):
            return receipt.state
        _raise_if_exit_unconfirmed(exc)
        _write_terminal_unknown(paths, receipt, exc)
        return "terminal_unknown"
    if consumed:
        updated = replace(receipt, state="consumed", updated_at=time.time(), reconcile_error={})
        _commit_consumed_input_locked(paths, updated)
        return "consumed"
    _write_unclaimed_input_settled(paths, receipt)
    return "terminal_unknown"


# LLM: 只问“要不要补办”：请求还在排队、处理中或已有终态的，不管多久都不归这里。用户自己重发同一条走入口，不受这个限制。
# 函数用途: 这条输入收下已久、排队请求又不在了，返回 True。调用方持入口锁。
def _too_late_to_run(paths: GatewayPaths, receipt: GatewayInputReceipt) -> bool:
    return _asked_long_ago(receipt) and not _prepared_request_exists(paths, receipt)


def _asked_long_ago(receipt: GatewayInputReceipt) -> bool:
    asked_at = receipt.prepared_request.get("created_at")
    return isinstance(asked_at, (int, float)) and time.time() - asked_at > _LATE_REQUEUE_SECONDS


# 函数用途: 太久以前的输入只结清回执，不执行；日志留下是哪一条、什么时候问的。
def _settle_too_late(paths: GatewayPaths, receipt: GatewayInputReceipt) -> str:
    logging.getLogger(__name__).warning(
        "GATEWAY_INPUT_TOO_LATE_TO_RUN request_id=%s asked_at=%s receipt_state=%s effect=not_started",
        receipt.request_id, receipt.prepared_request.get("created_at"), receipt.state)
    _write_unclaimed_input_settled(paths, receipt)
    return "terminal_unknown"


# 函数用途: 没有引导认领过的输入随它的请求结束。调用方持着入口锁，已核实终态在、热区空。
def _write_unclaimed_input_settled(paths: GatewayPaths, receipt: GatewayInputReceipt) -> None:
    # 这正是 _is_settled_terminal_unknown 的结清条件，写下这一版的同时就确认。
    with _one_commit_in_time(paths):
        _write_terminal_unknown(paths, receipt, None)
        written = gateway_input_receipt_path(paths, receipt.request_id)
        if kept_files.active_ref(written) is not None:
            kept_files.set_pending_cas(written, 0)


# LLM: 平常一句话答完，它自己的回执只差“结清”。账在这里看好、入口锁在这里拿着，写的那一下留给发布答复的同一笔提交，
#   对账车道就不用隔几秒再单独开一笔。只认还在排队状态、内容对得上、没有引导认领的普通回执；锁正忙或别的情况都不管，
#   对账车道照旧处理和报告。看的是这个人的另一个库，所以必须在打开网关的写事务之前看。
# 函数用途: 请求有了规范终态之后，给出结清它自己那张回执的写入动作；不归这里管时给 None。
@contextmanager
def finished_input_settlement(paths: GatewayPaths, request_id: str, conversation_store: object):
    from .io import try_gateway_turn_transition

    with try_gateway_turn_transition(paths, request_id) as acquired:
        receipt = read_gateway_input_receipt(paths, request_id) if acquired else None
        plain = (
            receipt is not None and receipt.state == "queued"
            and receipt.prepared_request.get("kind") != "steer_closeout_replay"
            and _prepared_request_exists(paths, receipt) and _terminal_request_without_hot(paths, request_id)
            and gateway_input_guidance_binding(receipt, conversation_store) is None
        )
        yield partial(_write_unclaimed_input_settled, paths, receipt) if plain else None


def _commit_consumed_input_locked(paths, receipt):
    from ..user_space import kept_files
    from .io import _return_inbox_after_receipt, _transient_read_failure
    from .runtime_file_retention import (
        consumed_input_fallback_locked,
        gateway_terminal_packing_policy,
        write_consumed_gateway_input_locked,
    )

    receipt_path = gateway_input_receipt_path(paths, receipt.request_id)
    if kept_files.active_ref(receipt_path) is not None:
        write_json_file_atomic(receipt_path, receipt.to_dict(), durability="state", inbox_paths=paths)
        return
    policy = gateway_terminal_packing_policy(paths, deadline=gateway_cleanup_deadline())
    failure = None
    try:
        if policy is not None and write_consumed_gateway_input_locked(
                paths, receipt, period=policy[0], max_bytes=policy[1]):
            return
    except (OSError, ValueError, sqlite3.Error) as exc:
        code = getattr(exc, "sqlite_errorcode", None)
        if (isinstance(exc, (TimeoutError, InterruptedError)) or _transient_read_failure(exc)
                or type(code) is int and code & 0xff in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)):
            raise
        failure = type(exc).__name__
    # 只有明确不存在已提交正文才允许使用新时间；索引忙、读取失败都由原结算链重试。
    settled, fallback = consumed_input_fallback_locked(paths, receipt)
    payload = fallback if fallback is not None else receipt.to_dict()
    if settled:
        _return_inbox_after_receipt(gateway_input_receipt_path(paths, receipt.request_id), payload, inbox_paths=paths)
        return
    if failure and fallback is None:
        logging.getLogger(__name__).warning("Gateway 输入暂留热区 request_id=%s error=%s", receipt.request_id, failure)
    if policy is not None and fallback is None:
        payload["terminal_segment_generation"] = receipt.prepared_payload_digest
    write_json_file_atomic(gateway_input_receipt_path(paths, receipt.request_id), payload,
                           durability="state", inbox_paths=paths)
    if fallback is not None:
        logging.getLogger(__name__).warning("GATEWAY_TERMINAL_INPUT_RESTORED reason=published_fallback_replay")


def _steer_replay_user_message_committed(receipt: GatewayInputReceipt, store: object | None) -> bool:
    """以原线程的历史账核对独立请求的用户消息。旧插话状态仍保留 rejected。"""
    from ..io.readonly_sqlite import readonly_sqlite_connection
    from .history_ledger import GatewayHistoryLedger

    if store is None:
        return False
    metadata = receipt.prepared_request["metadata"]
    ledger = GatewayHistoryLedger(store)
    if ledger.uses_runtime_db:
        return ledger.has_user_channel_fact(
            metadata["thread_id"], receipt.request_id, receipt.client_message_id,
        )
    path = ledger.path
    if not path.is_file():
        return False
    with readonly_sqlite_connection(path, blocking=False, require_private_directory=False) as conn:
        return bool(conn.execute(
            "SELECT 1 FROM facts WHERE thread=? AND request=? AND role='user' AND channel_message=? LIMIT 1",
            (metadata["thread_id"], receipt.request_id, receipt.client_message_id),
        ).fetchone())


_RECEIPT_NEXT_STEPS = {
    "consumed": "already_consumed_no_replay",
    "terminal_unknown": "check_message_lifecycle_before_any_replay",
}


# 函数用途: 生成带稳定原因码、出错字段与回执自身状态的损坏异常；类型名仍是 DataCorruptionError，隔离分类与上抛语义不变。
def _receipt_corruption(message: str, code: str, field: str, receipt_state: str = "") -> DataCorruptionError:
    error = DataCorruptionError(message)
    error.reason_code, error.field = code, field
    error.receipt_state = receipt_state if receipt_state in _INPUT_RECEIPT_STATES else ""
    return error


# 函数用途: 把一次回执失败投影成结构化诊断；只有本文件校验抛出的（读前、未写）才标 not_started。
def _receipt_failure_detail(exc: BaseException) -> dict[str, str]:
    state = str(getattr(exc, "receipt_state", "") or "")
    code = getattr(exc, "reason_code", "")
    return {
        "reason_code": str(code or ("INPUT_RECEIPT_IO_UNAVAILABLE" if isinstance(exc, OSError)
                                    else "INPUT_RECEIPT_UNCLASSIFIED")),
        "field": str(getattr(exc, "field", "") or ""),
        "receipt_state": state,
        "effect": "not_started" if code else "unknown",
        "next_step": _RECEIPT_NEXT_STEPS.get(state, "inspect_receipt_fields_read_only"),
    }


def _input_reconcile_stage_error(summary, stage, exc, *, effect, request_id=""):
    # 发现和计数只读取投影；原生回滚日志或代次争用留给下一轮，不增加业务对账失败数。
    if (stage in {"discovery", "quarantine_count"} and isinstance(exc, ProjectionReadUnavailableError)
            and getattr(exc, "effect_scope", None) == "projection_read" and getattr(exc, "retryable", False) is True):
        summary["deferred_busy"] += 1
        summary["last_deferred"] = {
            "stage": stage, "reason": exc.reason, "effect_scope": exc.effect_scope,
            "effect": effect, "next_step": "retry_input_projection_read_on_next_reconcile",
        }
        return
    report = runtime_error_report(exc, context=f"gateway.input.reconcile.{stage}")
    if isinstance(exc, (ProjectionReadUnavailableError, RuntimeDatabaseDeferred)):
        code = "INPUT_RECONCILE_PROJECTION_UNAVAILABLE"
    elif stage == "cursor_commit":
        code = "INPUT_RECONCILE_CURSOR_COMMIT_FAILED"
    else:
        code = "INPUT_RECONCILE_PAGE_UNAVAILABLE"
    summary["errors"] += 1
    summary["last_error"] = {
        "request_id": request_id or f"<{stage}>", "stage": stage,
        "error_type": report["error_type"], "category": report["category"], "context": report["context"],
        "reason_code": str(getattr(exc, "reason_code", "") or code),
        "reason": str(getattr(exc, "reason", "") or ""),
        "retryable": getattr(exc, "retryable", False) is True,
        "field": str(getattr(exc, "field", "") or ""),
        "effect": effect, "next_step": "check_input_recovery_projection_and_retry_receipt_reconciliation",
    }


# 隔离是有界调度提示，不改回执或结算事实；原文件变化立即重试。
@dataclass(frozen=True)
class _ReceiptFailure:
    stamp: tuple[int, int]
    count: int
    error_type: str
    quarantined: bool = False
    detail: dict[str, str] = field(default_factory=dict)


class _ReceiptFailureCache:
    max_entries = 512
    lock = threading.Lock()
    entries: OrderedDict[str, _ReceiptFailure] = OrderedDict()


def _stat_gateway_path(path: Path):
    if kept_files.active_ref(path) is not None:
        return kept_files.stat_file(path)
    return path.stat()


def _receipt_failure_stamp(path: Path) -> tuple[int, int] | None:
    try:
        status = _stat_gateway_path(path)
        return status.st_mtime_ns, status.st_size
    except OSError:
        return None


# 函数用途: 从本条已取的 stat 结果得到失败计数用的回执指纹；stat 失败时为 None，与 _receipt_failure_stamp 同义。
def _receipt_failure_stamp_from(status: os.stat_result | None) -> tuple[int, int] | None:
    return None if status is None else (status.st_mtime_ns, status.st_size)


# LLM: 周期对账每条回执只取这一次 stat：失败计数指纹、已消费与已物化快速路径都复用它；文件缺失单独标出。
# 函数用途: 取一次回执 stat，返回（stat 结果或 None，是否文件缺失）。
def _receipt_stat(path: Path) -> tuple[os.stat_result | None, bool]:
    try:
        return _stat_gateway_path(path), False
    except FileNotFoundError:
        return None, True
    except OSError:
        return None, False


# LLM: 每轮对账只取一次 inbox/processing 两个热区目录的 stat。Gateway 队列写一律原子替换，热区里任何请求文件被改名、创建、
#   删除或替换都会改目录指纹；两目录都超过缓存信任期时，指纹没变就说明核对过的“请求仍在热区”事实继续成立。
#   目录太新（同一时间片内的改名不可信）或读不到时不给指纹，快速路径回落到逐条 stat 请求文件。
# 函数用途: 返回本轮对账可用的热区目录指纹，不可信时返回 None。
def _hot_area_stamp(paths: GatewayPaths) -> tuple | None:
    stamps = []
    for folder in (paths.inbox, paths.processing):
        token = kept_files.change_token(folder)
        if token is not None:
            stamps.append((0, 0, token, 0))
            continue
        try:
            info = folder.stat()
        except OSError:
            return None
        if not cache_entry_trustworthy(info.st_mtime_ns):
            return None
        stamps.append(cache_stat_signature(info))
    return tuple(stamps)


def _receipt_is_quarantined(path: Path, stamp: tuple[int, int] | None) -> bool:
    with _ReceiptFailureCache.lock:
        previous = _ReceiptFailureCache.entries.get(str(path))
        if previous is not None and previous.stamp != stamp:
            _ReceiptFailureCache.entries.pop(str(path), None)
            return False
        if previous is not None:
            _ReceiptFailureCache.entries.move_to_end(str(path))
        return bool(previous is not None and previous.quarantined and stamp is not None)


# 明确非瞬态类型才隔离；包括无errno的OSError在内的IO失败都保留重试。
def _record_receipt_failure(
    path: Path,
    stamp: tuple[int, int] | None,
    error_type: str,
    threshold: int,
    *,
    detail: dict[str, Any] | None = None,
) -> bool:
    deterministic = error_type in {"DataCorruptionError", "ValueError", "TypeError", "JSONDecodeError"}
    key = str(path)
    normalized = {
        "reason_code": str((detail or {}).get("reason_code") or "INPUT_RECEIPT_UNCLASSIFIED"),
        "field": str((detail or {}).get("field") or ""),
        "receipt_state": str((detail or {}).get("receipt_state") or ""),
        "effect": str((detail or {}).get("effect") or "unknown"),
        "next_step": str(
            (detail or {}).get("next_step")
            or _RECEIPT_NEXT_STEPS.get(
                str((detail or {}).get("receipt_state") or ""), "inspect_receipt_fields_read_only"
            )
        ),
    }
    stored_detail = {str(k): str(v) for k, v in detail.items()} if isinstance(detail, dict) else {}
    with _ReceiptFailureCache.lock:
        previous = _ReceiptFailureCache.entries.get(key)
        if not deterministic or stamp is None or _receipt_failure_stamp(path) != stamp:
            _ReceiptFailureCache.entries.pop(key, None)
            return False
        while previous is None and len(_ReceiptFailureCache.entries) >= _ReceiptFailureCache.max_entries > 0:
            oldest_key, oldest = next(iter(_ReceiptFailureCache.entries.items()))
            if not oldest.quarantined and _receipt_failure_stamp(Path(oldest_key)) == oldest.stamp:
                return False
            _ReceiptFailureCache.entries.popitem(last=False)
        count = (previous.count if previous is not None and previous.stamp == stamp else 0) + 1
        quarantined = count >= max(1, threshold)
        _ReceiptFailureCache.entries[key] = _ReceiptFailure(
            stamp, count, error_type, quarantined, detail=stored_detail
        )
        _ReceiptFailureCache.entries.move_to_end(key)
        while len(_ReceiptFailureCache.entries) > _ReceiptFailureCache.max_entries:
            _ReceiptFailureCache.entries.popitem(last=False)
    if quarantined and not (previous is not None and previous.quarantined):
        logging.getLogger(__name__).warning(
            "GATEWAY_INPUT_RECEIPT_QUARANTINED path=%s mtime_ns=%s size=%s error_type=%s failures=%s "
            "reason_code=%s field=%s receipt_state=%s effect=%s next_step=%s",
            path,
            stamp[0],
            stamp[1],
            error_type,
            count,
            normalized["reason_code"],
            normalized["field"],
            normalized["receipt_state"],
            normalized["effect"],
            normalized["next_step"],
        )
    return quarantined


# 函数用途: 把本页领取版本的隔离事实落到原恢复投影；失败只记日志，进程内缓存仍挡住本进程重试。
def _persist_receipt_quarantine(paths: GatewayPaths, path: Path) -> bool:
    captured = _receipt_page_versions.get()
    version = dict(captured[1]).get(path.stem) if captured is not None and captured[0] == str(paths.root) else None
    if version is None:
        return False
    stamp = projection_file_stamp(path)
    if stamp in {"missing", "invalid"}:
        return False
    try:
        return RecoveryPendingIndex(paths.root, blocking=False, deadline=gateway_cleanup_deadline()).quarantine("receipt", path.stem, version, stamp)
    except (OSError, sqlite3.Error, ValueError) as exc:
        logging.getLogger(__name__).warning(
            "GATEWAY_INPUT_RECEIPT_QUARANTINE_NOT_PERSISTED error_type=%s", type(exc).__name__
        )
        return False


# LLM: 逐条恢复仍经原owner和guidance权威；完整无待办目录可按代次短路，不能只凭首批consumed跳过后页。
#   批尾finally仅提交一次最后完成扫描的位置；typed未知立即停止且不越过当前项（只提交前一项），
#   批内异常优先于提交失败；双重错误保留原异常对象，并以异常链保留游标写入失败，不伪称落盘成功。
#   普通坏账继续轮转，terminal_unknown_errors/last_terminal_unknown_error仍交原循环守卫上报，不补claim或释放。
#   领取页期间关闭共享预确认，保留逐行读序。确认锁忙时保留 pending 版本，扫描位置继续轮转。
# 函数用途: 有界扫描入口回执，跳过已收敛终态，汇总恢复结果并在本批退出时保存一次扫描位置。
def reconcile_gateway_input_receipts(
    paths: GatewayPaths,
    agent: object,
    *,
    limit: int = 64,
    quarantine_after_failures: int = 3,
    should_yield: Callable[[], bool] | None = None,
    deadline: float | None = None,
    target_ids: tuple[str, ...] = (),
) -> dict[str, Any]:
    """发现并结算一页有界输入，批尾单独保存扫描位置。"""
    settle_seconds = None if deadline is None else max(0.0, deadline - time.monotonic())
    budget = (nullcontext() if deadline is None
              else gateway_request_deadline_scope(0, enqueued_at=deadline, cleanup=True))
    # 本页领取版本只用于本次结算和确认，退出时归还给外层调用方。
    token = _receipt_page_versions.set(None)
    try:
        with budget:
            return _reconcile_input_receipt_slice(
                paths, agent, limit, quarantine_after_failures, should_yield, settle_seconds,
                target_ids=target_ids,
            )
    finally:
        _receipt_page_versions.reset(token)


def _reconcile_input_receipt_slice(paths, agent, limit, quarantine_after_failures, should_yield, settle_seconds, *, target_ids: tuple[str, ...] = ()):
    deadline = gateway_cleanup_deadline()

    def time_expired():
        return deadline is not None and time.monotonic() >= deadline

    summary: dict[str, Any] = {
        "checked": 0, "consumed": 0, "queued": 0, "terminal_unknown": 0, "errors": 0,
        # 带对账错误的终态未知：对账"试过但因坏账/IO 失败无法收口"的回执数与最近一条结构化错误，
        # 供 raise_if_input_reconcile_unsettled 抛给循环守卫，进 loop_health 与日志，不再静默。
        "terminal_unknown_errors": 0,
        "last_terminal_unknown_error": {},
        "last_error": {},
        "quarantined": 0,
        "deferred_busy": 0,
        "pending_ack": 0,
        "yielded": False,
    }
    if time_expired():
        summary["yielded"] = True
        return summary
    idle_token = _receipt_idle_count.set(None)
    quarantined_token = _receipt_page_quarantined.set(None)
    advanced_token = _receipt_discovery_advanced.set(False)
    token = _receipt_consumer_ack.set(True)
    try:
        try:
            # S1-6（V2-W11）：单进程主路径分阶段计时（candidates/settle/ack/quarantine/cursor），只在段守卫的收集作用域内
            #   生效，慢段日志据此带出 stages=；不改对账语义、返回摘要与异常。
            with segment_stage("candidates"):
                if target_ids:
                    limited_targets = tuple(target_ids)[:max(1, int(limit or 1))]
                    rows = RecoveryPendingIndex(paths.root, blocking=False, deadline=deadline).versions("receipt", limited_targets)
                    pending_rows = tuple((rid, ver) for rid, ver, pending in rows if pending == 1)
                    if not pending_rows:
                        summary["receipt_page_settled"] = True
                        return summary
                    _receipt_page_versions.set((str(paths.root), pending_rows, None))
                    page = tuple(paths.root / "input_receipts" / f"{rid}.json" for rid, _ver in pending_rows)
                else:
                    page = _reconcile_receipt_paths(paths, limit=max(1, int(limit or 1)))
                    idle_count = _receipt_idle_count.get()
                    if not page and idle_count is not None:
                        summary.update(quarantined=idle_count, receipt_domain_settled=True)
                        return summary
        except BlockingIOError:
            if time_expired():
                summary["yielded"] = True
            else:
                summary["deferred_busy"] += 1
            return summary
        except (OSError, sqlite3.Error, ValueError, DataCorruptionError) as exc:
            if (isinstance(exc, ProjectionReadUnavailableError)
                    and exc.reason == "projection_read_deadline" and time_expired()):
                summary["yielded"] = True
            else:
                _input_reconcile_stage_error(summary, "discovery", exc, effect="not_started")
            return summary
        finally:
            _receipt_consumer_ack.reset(token)
            _receipt_idle_count.reset(idle_token)
            if _receipt_discovery_advanced.get():
                summary["discovery_advanced"] = True
            _receipt_discovery_advanced.reset(advanced_token)
        if not page and time_expired():
            summary["yielded"] = True
            return summary
        # 候选扫描与结算各用原配置的一片时间；已领取的有限页不会被扫描耗尽结算机会。
        budget = (nullcontext() if not page or settle_seconds is None
                  else gateway_request_deadline_scope(settle_seconds, cleanup=True))
        with budget:
            if target_ids:
                return _settle_receipt_page(
                    paths, agent, page, summary, quarantine_after_failures, should_yield,
                    write_cursor=False, count_quarantined=False,
                )
            return _settle_receipt_page(
                paths, agent, page, summary, quarantine_after_failures, should_yield,
                every_pending=len(page) < min(max(1, int(limit or 1)), 128),
            )
    finally:
        _receipt_page_quarantined.reset(quarantined_token)


# LLM: 游标只为“待结回执多得一页装不下”而存在：一页就装下全部待结回执、又都扫到了，从哪里开始都一样，不必落盘。
def _settle_receipt_page(paths, agent, page, summary, quarantine_after_failures, should_yield, *, write_cursor: bool = True,
                         count_quarantined: bool = True, every_pending: bool = False):
    deadline = gateway_cleanup_deadline()

    def time_expired():
        return deadline is not None and time.monotonic() >= deadline

    def should_stop():
        return time_expired() or (should_yield is not None and should_yield())

    last_path: Path | None = None
    pending_error: BaseException | None = None
    cached_queued = 0
    busy_token = _periodic_reconcile_busy_skip.set(True)
    try:
        hot_stamp = _hot_area_stamp(paths)
        for path in page:
            if time_expired():
                summary["yielded"] = True
                break
            own_time = deadline is not None and last_path is None
            observed = _receipt_stat(path)
            stamp = _receipt_failure_stamp_from(observed[0])
            if _receipt_is_quarantined(path, stamp):
                summary["quarantined"] += 1
                last_path = path
                if should_stop():
                    summary["yielded"] = True
                    break
                continue
            before_errors = summary["errors"], summary["terminal_unknown_errors"]
            failure_type = ""
            failure_detail: dict[str, str] | None = None
            awaiting_ack = False
            try:
                with (gateway_request_deadline_scope(_FIRST_RECEIPT_SECONDS, cleanup=True) if own_time else nullcontext()):
                    check_io_deadline(gateway_cleanup_deadline())
                    with segment_stage("settle"):
                        cached = _reconcile_receipt_path(paths, agent, path, summary, observed=observed,
                                                         hot_stamp=hot_stamp)
                    # 已物化 queued 回执快速命中：queued 回执从不被确认，跳过确认步骤，本条只花上面那一次 stat。
                    if cached:
                        cached_queued += 1
                    elif (summary["errors"], summary["terminal_unknown_errors"]) == before_errors:
                        awaiting_ack = True
                        check_io_deadline(gateway_cleanup_deadline())
                        with segment_stage("ack"):
                            _ack_reconciled_receipt(paths, agent, path, blocking=False)
                        awaiting_ack = False
            except BoundedCallExitUnconfirmedError:
                raise
            except (BlockingIOError, ProjectionReadUnavailableError, RuntimeDatabaseDeferred) as exc:
                lock_busy = isinstance(exc, BlockingIOError)
                projection_deadline = (isinstance(exc, ProjectionReadUnavailableError)
                                       and exc.reason == "projection_read_deadline")
                if (lock_busy or projection_deadline) and time_expired():
                    if awaiting_ack:
                        # 已完成源处理，原版本仍由 pending 索引保管，下一拍可先扫描下一个键。
                        summary["pending_ack"] += 1
                    if awaiting_ack or own_time:
                        # 单独给过时间还没办完的，也让位给后面的；它仍在 pending 里，绕回来再领。
                        last_path = path
                    summary["yielded"] = True
                    break
                if lock_busy:
                    if awaiting_ack:
                        summary["pending_ack"] += 1
                    summary["deferred_busy"] += 1
                    # 锁忙的版本仍在 pending 部分索引，游标绕回时可以再次领取。
                    last_path = path
                    if should_stop():
                        summary["yielded"] = True
                        break
                    continue
                _input_reconcile_stage_error(summary, "receipt", exc, effect="unknown", request_id=path.stem)
            except Exception as exc:
                summary["errors"] += 1
                failure_detail = _receipt_failure_detail(exc)
                summary["last_error"] = {
                    "request_id": path.stem,
                    "stage": "receipt",
                    "error_type": type(exc).__name__,
                    "category": "io" if isinstance(exc, OSError) else "data_corruption",
                    "context": "gateway.input.reconcile.receipt",
                    **failure_detail,
                }
                failure_type = type(exc).__name__ if not isinstance(exc, OSError) else "OSError"
            if summary["terminal_unknown_errors"] > before_errors[1]:
                failure_type = summary["last_terminal_unknown_error"].get("error_type", "")
                if failure_detail is None:
                    failure_detail = {key: summary["last_terminal_unknown_error"][key]
                                      for key in ("reason_code", "field", "receipt_state", "effect", "next_step")}
            was_quarantined = _receipt_is_quarantined(path, stamp)
            if _record_receipt_failure(
                path, stamp, failure_type, int(quarantine_after_failures), detail=failure_detail
            ):
                summary["errors"], summary["terminal_unknown_errors"] = before_errors
                if was_quarantined or time_expired() or not _persist_receipt_quarantine(paths, path):
                    summary["quarantined"] += 1
            last_path = path
            if should_stop():
                summary["yielded"] = True
                break
        # 只有完成回执投影读页后才统计该页所在的域。终态车道可能刚创建共享库，文件存在不代表 schema 已提交。
        if count_quarantined and not time_expired() and _receipt_page_versions.get() is not None:
            prefetched_quarantined = _receipt_page_quarantined.get() if not page else None
            if prefetched_quarantined is not None:
                summary["quarantined"] += prefetched_quarantined
            else:
                try:
                    with segment_stage("quarantine"):
                        summary["quarantined"] += RecoveryPendingIndex(paths.root, blocking=False, deadline=deadline).quarantined_count("receipt")
                except BlockingIOError:
                    if not time_expired():
                        raise
                    summary["yielded"] = True
                except ProjectionReadUnavailableError as exc:
                    if exc.reason == "projection_read_deadline" and time_expired():
                        summary["yielded"] = True
                    else:
                        _input_reconcile_stage_error(summary, "quarantine_count", exc, effect="unknown")
    except BaseException as exc:
        pending_error = exc
        raise
    finally:
        _periodic_reconcile_busy_skip.reset(busy_token)
        if write_cursor and last_path is not None and not (every_pending and last_path == page[-1]):
            # 只给原子游标写入一个有界收尾窗口，保留已扫描前缀。
            cursor_budget = (nullcontext() if deadline is None else
                             gateway_request_deadline_scope(STORAGE_LANE_SLICE_MS / 1000, cleanup=True))
            try:
                with segment_stage("cursor"), cursor_budget:
                    _commit_reconcile_cursor(paths, last_path)
            except Exception as exc:
                if pending_error is not None:
                    raise pending_error from (pending_error.__cause__ if getattr(pending_error, "__cause__", None) is not None else exc)
                _raise_if_exit_unconfirmed(exc)
                if isinstance(exc, BlockingIOError):
                    if time_expired():
                        summary["yielded"] = True
                    else:
                        summary["deferred_busy"] += 1
                else:
                    _input_reconcile_stage_error(summary, "cursor_commit", exc, effect="unknown")
    # 仅整页逐条验证热区缓存命中才给车道这个提示；慢查、补物化、隔离、确认和半页均不提供。
    captured = _receipt_page_versions.get()
    if (cached_queued and cached_queued == len(page) and captured is not None
            and captured[0] == str(paths.root) and captured[2] is not None):
        summary["cached_queued_wrapped"] = captured[2]
    return summary


# LLM: 共享维护先走原公开读口，读错/忙锁不确认；再在原锁内复核codec/摘要/版本，仅确认consumed或原已结unknown。
# 函数用途: 确认本页已完成的输入恢复责任，不在cursor写者或索引中推断业务状态。
def _ack_reconciled_receipt(paths: GatewayPaths, agent: object, path: Path, *, consumed_only: bool = False, blocking: bool = True) -> None:
    captured = _receipt_page_versions.get()
    if captured is None or captured[0] != str(paths.root):
        return
    version = dict(captured[1]).get(path.stem)
    if version is None:
        return
    if kept_files.active_ref(path) is not None:
        observed, missing = _receipt_stat(path)
        if not missing and observed is not None and observed.st_ino != version:
            return  # 领取之后已经写了新的一版：没结清的由新版自己的待办再领，结清的写下时就已确认。
    if not consumed_only:
        # queued 回执永远不会被确认；指纹未变的已物化 queued 回执直接返回，不再加锁重读与重算摘要。
        try:
            stamp_now = _json_file_version(_stat_gateway_path(path))
        except OSError:
            stamp_now = None
        if _cached_queued_materialized(str(path), stamp_now) is not None:
            return
    if consumed_only:
        observed = read_gateway_input_receipt(paths, path.stem, blocking=blocking)
        if observed is None or observed.state != "consumed":
            return
    deadline = gateway_cleanup_deadline()
    check_io_deadline(deadline)
    index = RecoveryPendingIndex(paths.root, blocking=blocking, deadline=deadline)
    with locked_json_path(path, blocking=blocking):
        check_io_deadline(deadline)
        stamp = projection_file_stamp(path)
        if stamp == "missing":
            index.forget("receipt", path.stem, version)
            return
        if stamp == "invalid":
            raise DataCorruptionError("gateway input projection source is not a regular file")
        payload, readable, _raw, _version = _read_json_dict_unlocked_report(path)
        if not readable or not payload:
            raise DataCorruptionError("gateway input projection source is unreadable")
        if _is_retired_input_receipt(payload):
            index.acknowledge("receipt", path.stem, version, stamp)
            return
        receipt = GatewayInputReceipt.from_dict(payload)
        _validate_prepared_request(receipt)
        if receipt.request_id != path.stem:
            raise DataCorruptionError("gateway input projection path identity mismatch")
        if receipt.state == "consumed":
            index.acknowledge("receipt", path.stem, version, stamp)
            return
        if consumed_only or receipt.state != "terminal_unknown" or receipt.reconcile_error:
            return
    # 查 owner、guidance 和终态容器不占回执写锁。只允许同一原件、同一版本的确认。
    check_io_deadline(deadline)
    if _is_settled_terminal_unknown(paths, agent, receipt):
        check_io_deadline(deadline)
        with locked_json_path(path, blocking=blocking):
            check_io_deadline(deadline)
            if projection_file_stamp(path) != stamp:
                return
            payload, readable, _raw, _version = _read_json_dict_unlocked_report(path)
            if not readable or not payload:
                raise DataCorruptionError("gateway input projection source is unreadable")
            if GatewayInputReceipt.from_dict(payload) == receipt:
                index.acknowledge("receipt", path.stem, version, stamp)


# 已消费输入回执时间戳缓存的最大条目数。
_CONSUMED_RECEIPT_STAMP_MAX_ENTRIES = 512
_CONSUMED_RECEIPT_STAMP_CACHE: OrderedDict[str, tuple[int, int, int, int, int]] = OrderedDict()
_CONSUMED_RECEIPT_STAMP_LOCK = threading.Lock()


# 对账“已排队且已物化”回执快速路径的缓存条数上限，超过按最久未用淘汰。
_QUEUED_MATERIALIZED_MAX_ENTRIES = 4096
# 同一缓存按字节估算（回执文件大小 + 请求路径长度 + 固定开销）的总上限，超过按最久未用淘汰；单条超过上限不缓存。
_QUEUED_MATERIALIZED_MAX_BYTES = 8 * 1024 * 1024
# 每条缓存在回执文件大小之外估算的固定字节开销（对象、指纹元组与键）。
_QUEUED_MATERIALIZED_ENTRY_OVERHEAD_BYTES = 512


# 类用途: 一条已核对“回执仍 queued 且请求在热区”的事实：绑定读出回执的那个打开文件的版本、请求文件指纹与核对时的热区指纹。
@dataclass(frozen=True)
class _QueuedMaterializedEntry:
    receipt_version: tuple
    receipt: GatewayInputReceipt
    request_path: str
    request_stamp: tuple
    hot_stamp: tuple | None
    size_bytes: int


# 类用途: 已物化 queued 回执缓存的字节账，只在 _QUEUED_MATERIALIZED_LOCK 内读写。
class _QueuedMaterializedBytes:
    total = 0


_QUEUED_MATERIALIZED_CACHE: OrderedDict[str, _QueuedMaterializedEntry] = OrderedDict()
_QUEUED_MATERIALIZED_LOCK = threading.Lock()


# LLM: 60-TUI 实测：59 条 queued 回执每 0.75 秒被重读、重算两到三次完整摘要、并加锁重读请求文件，对账段单次 55-73 秒。
#   命中只复用“回执文件版本没变（键是当初读出回执那个打开文件的 fstat 版本），且请求仍在 inbox/processing 热区”时核对过的事实：
#   本轮热区目录指纹（每轮只取一次）与条目记下的相同就不再 stat 请求文件，未变的回执本轮只花调用方那一次 stat；热区变过或
#   本轮没有可信指纹时 stat 请求文件比对，仍一致就把本轮指纹记回条目。任一侧变化、请求离开热区或文件消失都回落原完整路径，
#   不改物化、终态收口与确认合同。
# 函数用途: 返回版本仍有效的已物化 queued 回执；不命中返回 None。
def _cached_queued_materialized(cache_key: str, receipt_version: tuple | None,
                                hot_stamp: tuple | None = None) -> GatewayInputReceipt | None:
    if receipt_version is None:
        return None
    with _QUEUED_MATERIALIZED_LOCK:
        entry = _QUEUED_MATERIALIZED_CACHE.get(cache_key)
    if entry is None or entry.receipt_version != receipt_version:
        return None
    refreshed = entry
    if hot_stamp is None or entry.hot_stamp != hot_stamp:
        try:
            current = cache_stat_signature(_stat_gateway_path(Path(entry.request_path)))
        except OSError:
            return None
        if current != entry.request_stamp:
            return None
        if hot_stamp is not None:
            refreshed = replace(entry, hot_stamp=hot_stamp)
    with _QUEUED_MATERIALIZED_LOCK:
        if _QUEUED_MATERIALIZED_CACHE.get(cache_key) is entry:
            _QUEUED_MATERIALIZED_CACHE[cache_key] = refreshed
            _QUEUED_MATERIALIZED_CACHE.move_to_end(cache_key)
    return entry.receipt


# LLM: 只在原完整路径刚确认“请求已在 inbox/processing 且与回执一致”之后记录。回执证据绑定到读出它的那个打开文件：经同一
#   打开句柄重新读出并解析，与刚核对过的回执完全相等才缓存，键取该句柄的 fstat 版本；回执与请求文件都须足够老（同一时间片
#   内的原子替换不可信）。条数与字节两道上限按最久未用淘汰，单条超过字节上限不缓存。
# 函数用途: 记住一条已核对匹配的 queued 回执及其热区请求文件指纹，供下一轮对账快速跳过。
def _remember_queued_materialized(paths: GatewayPaths, path: Path, cache_key: str, receipt: GatewayInputReceipt,
                                  hot_stamp: tuple | None = None) -> None:
    request_path = request_stat = None
    for folder in (paths.inbox, paths.processing):
        candidate = folder / f"{receipt.request_id}.json"
        try:
            request_stat = _stat_gateway_path(candidate)
        except OSError:
            continue
        request_path = candidate
        break
    if request_path is None or request_stat is None or not cache_entry_trustworthy(request_stat.st_mtime_ns):
        return
    try:
        payload, readable, _raw, opened = _read_json_dict_unlocked_report(path)
        if not readable or opened is None or GatewayInputReceipt.from_dict(payload) != receipt:
            return
    except (OSError, ValueError, TypeError, KeyError, DataCorruptionError):
        return
    if not cache_entry_trustworthy(opened.st_mtime_ns):
        return
    size = int(opened.st_size) + len(str(request_path)) + _QUEUED_MATERIALIZED_ENTRY_OVERHEAD_BYTES
    if size > _QUEUED_MATERIALIZED_MAX_BYTES:
        return
    entry = _QueuedMaterializedEntry(_json_file_version(opened), receipt, str(request_path),
                                     cache_stat_signature(request_stat), hot_stamp, size)
    with _QUEUED_MATERIALIZED_LOCK:
        if not _QUEUED_MATERIALIZED_CACHE:
            _QueuedMaterializedBytes.total = 0
        previous = _QUEUED_MATERIALIZED_CACHE.pop(cache_key, None)
        if previous is not None:
            _QueuedMaterializedBytes.total -= previous.size_bytes
        _QUEUED_MATERIALIZED_CACHE[cache_key] = entry
        _QueuedMaterializedBytes.total += size
        while (len(_QUEUED_MATERIALIZED_CACHE) > _QUEUED_MATERIALIZED_MAX_ENTRIES
               or _QueuedMaterializedBytes.total > _QUEUED_MATERIALIZED_MAX_BYTES):
            _evicted_key, evicted = _QUEUED_MATERIALIZED_CACHE.popitem(last=False)
            _QueuedMaterializedBytes.total -= evicted.size_bytes


# LLM: 只有原回执读前后稳定且足够老才记消费投影；单条stat失败不改变已确认的消费计数。
# 函数用途: 有界记住已消费回执的文件指纹，避免主对账函数深层嵌套。
def _remember_consumed_receipt_stamp(path: Path, cache_key: str, before_stamp: tuple | None) -> None:
    if before_stamp is None:
        return
    try:
        after_stat = _stat_gateway_path(path)
    except OSError:
        return
    if cache_stat_signature(after_stat) != before_stamp or not cache_entry_trustworthy(after_stat.st_mtime_ns):
        return
    with _CONSUMED_RECEIPT_STAMP_LOCK:
        _CONSUMED_RECEIPT_STAMP_CACHE[cache_key] = before_stamp
        _CONSUMED_RECEIPT_STAMP_CACHE.move_to_end(cache_key)
        while len(_CONSUMED_RECEIPT_STAMP_CACHE) > _CONSUMED_RECEIPT_STAMP_MAX_ENTRIES:
            _CONSUMED_RECEIPT_STAMP_CACHE.popitem(last=False)


# LLM: 只读原回执裁决短路；已消费回执按五元stat指纹跳过重复打开与JSON解析，仅当无错误且恢复责任已结清（请求已归档且无热区文件，或关联guidance非pending）时才跳过目标锁。
#   queued原物化及归档收口不变，缺失项不计checked，错误由批扫描入口原样隔离或上抛。
#   observed 是批扫描入口为本条取的那一次 stat（缺省时自取）；返回 True 表示已物化 queued 快速命中，调用方跳过确认步骤。
# 函数用途: 处理一条回执并累计状态，不逐条写批游标或把未结清的终态未知当作已收口。
def _reconcile_receipt_path(paths: GatewayPaths, agent: object, path: Path, summary: dict[str, Any], *,
                            observed: tuple[os.stat_result | None, bool] | None = None,
                            hot_stamp: tuple | None = None) -> bool:
    cache_key = str(path)
    before_stat, missing = _receipt_stat(path) if observed is None else observed
    if missing:
        with _CONSUMED_RECEIPT_STAMP_LOCK:
            _CONSUMED_RECEIPT_STAMP_CACHE.pop(cache_key, None)
        return False
    before_stamp = cache_stat_signature(before_stat) if before_stat is not None else None
    if before_stamp is not None:
        with _CONSUMED_RECEIPT_STAMP_LOCK:
            if _CONSUMED_RECEIPT_STAMP_CACHE.get(cache_key) == before_stamp:
                _CONSUMED_RECEIPT_STAMP_CACHE.move_to_end(cache_key)
                summary["checked"] += 1
                summary["consumed"] += 1
                return False
    receipt_version = _json_file_version(before_stat) if before_stat is not None else None
    if _cached_queued_materialized(cache_key, receipt_version, hot_stamp) is not None:
        summary["checked"] += 1
        summary["queued"] += 1
        return True
    receipt = read_gateway_input_receipt(paths, path.stem)
    if receipt is None:
        return False
    summary["checked"] += 1
    if receipt.state == "queued":
        with _bound_input_transition(paths, receipt.request_id, nonblocking=_periodic_reconcile_busy_skip.get()):
            too_late = _too_late_to_run(paths, receipt)
            materialized = not too_late and _materialize_prepared_request_locked(paths, receipt)
        if not materialized and (too_late or _terminal_request_without_hot(paths, receipt.request_id)):
            _reconcile_unsettled_receipt(paths, agent, receipt, summary)
            return False
        if not materialized:
            _remember_queued_materialized(paths, path, cache_key, receipt, hot_stamp)
        summary["queued"] += 1
        return False
    if receipt.state == "consumed":
        _remember_consumed_receipt_stamp(path, cache_key, before_stamp)
        summary["consumed"] += 1
        return False
    if (receipt.state == "terminal_unknown" and not receipt.reconcile_error
            and receipt.prepared_request.get("kind") != "steer_closeout_replay"
            and _is_settled_terminal_unknown(paths, agent, receipt)):
        summary["terminal_unknown"] += 1
        return False
    _reconcile_unsettled_receipt(paths, agent, receipt, summary)
    return False


# LLM: 仅做无锁只读核对：若请求已在terminal且无热文件，或关联guidance不再处于pending，才算恢复义务已结清。
# 函数用途: 区分已真正收口的终态未知与仅因短暂读错误退入unknown但目标仍在跑的回执。
def _is_settled_terminal_unknown(paths: GatewayPaths, agent: object, receipt: GatewayInputReceipt) -> bool:
    if _terminal_request_without_hot(paths, receipt.request_id):
        return True
    if receipt.prepared_request.get("kind") == "steer_closeout_replay":
        return False
    try:
        with ExitStack() as leases:
            store = _resolve_receipt_conversation_store(paths, agent, receipt, leases)
            binding = gateway_input_guidance_binding(receipt, store)
    except BlockingIOError:
        if gateway_cleanup_deadline() is not None:
            raise
        return False
    except Exception:  # noqa: BLE001
        return False
    return binding is None or str(getattr(binding[0], "status", "") or "") != "pending"


def _resolve_receipt_conversation_store(paths: GatewayPaths, agent: object, receipt: GatewayInputReceipt, leases: ExitStack):
    from ..io.verified_read_cache import resolve_directory_cached
    from ..plugin_host.owner_context import require_unmanaged_pool_owner
    from ..user_space.owner_resolver import (
        home_paths_with_owner,
        owner_identity_from_config,
        resolve_owner_home,
    )
    from .owner_conversation_store import owner_conversation_store
    from .request_worker import _resolve_request_agent, _resolve_request_owner_identity

    record = receipt.prepared_request
    if MANAGED_BUSINESS_INGRESS_KEY in record:
        return _resolve_request_agent(agent, record, leases, managed_paths=paths).conversation_store
    owner = _resolve_request_owner_identity(agent, record)
    config = getattr(agent, "config", None)
    if owner == owner_identity_from_config(config):
        return agent.conversation_store

    # 对账只需要原会话账本。若在扫描期限内启动冷 Agent，前台会共用同一个可能过期的构造 Future。
    home_root = agent.home_paths.root
    try:
        require_unmanaged_pool_owner(config, owner, home_root=home_root)
    except HostAPIError as error:
        raise _receipt_corruption(error.message, error.code, "prepared_request", receipt.state) from error
    home = home_paths_with_owner(agent.home_paths, resolve_owner_home(home_root, owner))
    store = owner_conversation_store(agent, home, initialize=False)
    root = store.storage.root
    if resolve_directory_cached(root) == root:
        try:
            if stat.S_ISDIR(root.lstat().st_mode):
                return store
        except FileNotFoundError:
            # 缺失的会话库没有可读取的插话。避免 guidance 查询创建冷 owner 的锁目录。
            return None
    raise _receipt_corruption("原 owner 会话库路径不是规范目录，请核实目录和链接后重试对账",
                              "INPUT_RECEIPT_OWNER_STORE_UNSAFE", "prepared_request", receipt.state)


def _settle_unavailable_managed_receipt(paths, agent, receipt, error, *, busy_skip):
    from .managed_portal import managed_ingress_owner

    record = receipt.prepared_request
    if MANAGED_BUSINESS_INGRESS_KEY not in record:
        raise error
    code = error.error_code
    if code == "TARGET_DENIED":
        owner = managed_ingress_owner(record)
        try:
            LocalUserStore(agent.home_paths.root).require_enabled(owner.owner_id)
        except HostAPIError as unavailable:
            code = unavailable.code
        else:
            raise BlockingIOError("managed owner changed during reconciliation") from error
    if code in {"HOST_NOT_READY", "STORE_UNAVAILABLE", "USER_REVISION_CHANGED", "MANAGED_OWNER_GENERATION_CHANGED"}:
        raise BlockingIOError(code) from error
    if code == "GATEWAY_WORKSPACE_INVALID":
        raise _receipt_corruption("managed input identity is invalid", code, MANAGED_BUSINESS_INGRESS_KEY,
                                  receipt.state) from error
    if code not in {"USER_DISABLED", "USER_NOT_FOUND"}:
        raise error
    with _bound_input_transition(paths, receipt.request_id, nonblocking=busy_skip):
        current = read_gateway_input_receipt(paths, receipt.request_id)
        if current != receipt:
            raise BlockingIOError("managed input changed before reconciliation") from error
        if not _terminal_request_without_hot(paths, receipt.request_id):
            raise _receipt_corruption("revoked managed input has no terminal witness", code,
                                      MANAGED_BUSINESS_INGRESS_KEY, receipt.state) from error
        canonical = paths.terminal / f"{receipt.request_id}.json"
        report = read_json_file_report(canonical, context="gateway.input.managed_terminal", blocking=not busy_skip)
        _raise_for_input_read_report(report, "managed input terminal record is unreadable")
        response = report.payload.get("terminal_response")
        if (report.payload.get("schema_version") != "gateway_terminal_request.v1"
                or report.payload.get("id") != receipt.request_id
                or not isinstance(response, dict) or response.get("id") != receipt.request_id
                or not _prepared_input_matches(receipt, report.payload)):
            raise _receipt_corruption("managed input terminal identity is invalid",
                                      "INPUT_RECEIPT_TERMINAL_IDENTITY_MISMATCH", "prepared_request", receipt.state)
        # Transport termination proves the request will not run again, but cannot prove input consumption.
        _write_terminal_unknown(paths, receipt, None)
    return "terminal_unknown"


# LLM: 对账先解析原 owner 和已经校验绑定的 guidance；目标类型/编号只取原账，不能从同名请求文件猜测。
#   目标已终态时拒绝未领取的 guidance 行，再走 reconcile_gateway_input_request 的结构化状态机并按返回状态计数；返回
#   terminal_unknown 时把持久化的对账错误记进 summary。异常向上抛，由调用方计入 errors。改动时同步看
#   test_steer_delivery_recovery 与 test_guidance_receipt_digest_compat。
# 函数用途: reconcile_gateway_input_receipts 的单条回执处理，把"解析目标 -> 拒绝 -> 状态迁移 -> 计数"从循环里拆出来。
def _reconcile_unsettled_receipt(
    paths: GatewayPaths,
    agent: object,
    receipt: GatewayInputReceipt,
    summary: dict[str, Any],
    *,
    busy_skip: bool = False,
) -> None:
    from .request_worker import OwnerScopeUnavailableError

    effective_busy_skip = busy_skip or _periodic_reconcile_busy_skip.get()
    with parked_runtime_connection_reuse(), ExitStack() as leases:
        try:
            store = _resolve_receipt_conversation_store(paths, agent, receipt, leases)
        except OwnerScopeUnavailableError as error:
            state = _settle_unavailable_managed_receipt(paths, agent, receipt, error, busy_skip=effective_busy_skip)
        else:
            state = _reconcile_bound_input(paths, store, receipt, busy_skip=effective_busy_skip)
    if state in summary:
        summary[state] += 1
    if state == "terminal_unknown":
        _note_terminal_unknown_error(paths, receipt.request_id, summary)


# LLM: 目标来自已校验 guidance；按 Gateway T -> guidance M -> task 锁复查终态，再仅结算该目标。
#   释放这些锁后才取入口锁，避免与模型提交及插话入口锁反转。读取损坏由原入口对账写出错误事实。
# LLM: 目标T由原通用短锁producer取得，恢复post阶段不沿用已持旧T；M/task顺序与入口锁分段原样。
# 函数用途: 周期对账与请求收尾结算同一原目标，先释放目标T/M再取入口T。
def _reconcile_bound_input(
    paths: GatewayPaths,
    store: object,
    receipt: GatewayInputReceipt,
    *,
    busy_skip: bool = False,
) -> str:
    try:
        binding = (None if receipt.prepared_request.get("kind") == "steer_closeout_replay"
                   else gateway_input_guidance_binding(receipt, store))
    except Exception as exc:
        _raise_if_exit_unconfirmed(exc)
        if isinstance(exc, BlockingIOError) and gateway_cleanup_deadline() is not None:
            raise
        # 下方原对账入口会持入口锁记录读取错误；此处证据不足不得先拒绝消息。
        binding = None
    entry = getattr(binding[0], "entry", None) if binding is not None else None
    target_type = str(getattr(entry, "target_type", "") or "")
    target_id = str(getattr(entry, "target_id", "") or "")
    turn_id = binding[1] if binding is not None else ""
    lifecycle = "unknown"
    if turn_id and target_type in {"request", "task"} and target_id:
        with ExitStack() as locks:
            locks.enter_context(_bound_input_transition(paths, turn_id, nonblocking=busy_skip))
            locks.enter_context(store.guidance.ledger.turn_guard(turn_id, blocking=not busy_skip))
            if target_type == "task":
                if not busy_skip:
                    locks.enter_context(store.tasks.transition_guard(target_id))
                else:
                    from .input_target_observation import input_background_task_guard
                    locks.enter_context(input_background_task_guard(store, target_id))
            lifecycle = _input_target_lifecycle(paths, store, target_id, target_type=target_type)
            if lifecycle == "unknown" and _asked_long_ago(receipt):
                # 活着的任务每走一步都会取补充消息；这么多天没人取、又说不清死活的，就是当时没收尾的任务，按已结束结清。
                lifecycle = "terminal"
            if lifecycle == "terminal":
                store.guidance.recovery.settle_turn_locked(
                    turn_id, TurnEndSettlement(reject_reserved=True, settle_dead_submissions=False,
                                               target=(target_type, target_id)),
                )
    return reconcile_gateway_input_request(
        paths,
        request_id=receipt.request_id,
        conversation_store=store,
        target_terminal=(lifecycle == "terminal"),
        busy_skip=busy_skip,
    )



# LLM: 只看回执里持久化的结构化 reconcile_error（error_type/category/context），不解析文字；没有错误的终态未知
#   （目标已结束、无法证明已消费）是合法状态，不计入。
# 函数用途: 把一条"带对账错误的终态未知"计进 summary，并记下最近一条错误的结构化子集。
def _note_terminal_unknown_error(paths: GatewayPaths, request_id: str, summary: dict[str, Any]) -> None:
    receipt = read_gateway_input_receipt(paths, request_id)
    error = receipt.reconcile_error if receipt is not None and isinstance(receipt.reconcile_error, dict) else {}
    if not error:
        return
    summary["terminal_unknown_errors"] += 1
    summary["last_terminal_unknown_error"] = {
        "request_id": request_id, "stage": "terminal_unknown",
        **{key: str(error.get(key) or "") for key in ("error_type", "category", "context", "field")},
        "reason_code": str(error.get("reason_code") or "INPUT_RECEIPT_UNCLASSIFIED"),
        "receipt_state": "terminal_unknown", "effect": "unknown",
        "next_step": _RECEIPT_NEXT_STEPS["terminal_unknown"],
    }
    summary["last_error"] = dict(summary["last_terminal_unknown_error"])


# LLM: 对账结果里的错误必须让循环守卫看见（loop_health 计数 + 限流打印），否则坏账回执只会每轮被静默重读。
#   category 取最近一条持久化错误的类别（data_corruption/io…），而不是笼统的 programmer_bug；派发段守卫接住它后只
#   推迟对账段自己的下次到期，不影响派发。
# 类用途: 表示一轮对账里有回执因错误无法收口，携带结构化 summary。
class GatewayInputReconcileUnsettledError(RecoverableRuntimeError):
    def __init__(self, summary: dict[str, Any]) -> None:
        last = summary.get("last_error") or summary.get("last_terminal_unknown_error") or {"request_id": "<reconcile>", "error_type": "UnclassifiedReconcileError"}
        self.summary = dict(summary)
        self.category = str(last.get("category") or "") or "recoverable_runtime"
        super().__init__(
            "gateway input receipts could not be settled: "
            f"terminal_unknown_errors={int(summary.get('terminal_unknown_errors') or 0)} "
            f"errors={int(summary.get('errors') or 0)} "
            f"last={last.get('request_id', '')}:{last.get('error_type', '')}:{last.get('reason_code') or ''}"
            + (f" reason={last['reason']}" if last.get("reason") else "")
        )


# 函数用途: 对账 summary 里有错误就抛出结构化异常，交给循环守卫记账；没有就什么都不做。
def raise_if_input_reconcile_unsettled(summary: dict[str, Any]) -> None:
    if int(summary.get("terminal_unknown_errors") or 0) or int(summary.get("errors") or 0):
        raise GatewayInputReconcileUnsettledError(summary)


# LLM: HTTP status projection exposes stable ingress identity and exact target separately. It never
# treats terminal_unknown as rejection or success. 受理时冻结的 host_path_display=full（S12）原样随回执返回，
# IM 适配层回送本请求时只转存这一事实；其它取值不出字段，不在这里重新判定。
# 函数用途: 把普通消息回执转换成 TUI、飞书和 Web 共用的结构化状态。
def gateway_input_status_payload(receipt: GatewayInputReceipt) -> dict[str, object]:
    from .request_history import gateway_request_preserves_host_paths

    delivery_status = {
        "consumed": "accepted",
        "queued": "accepted",
        "pending": "unknown",
        "active_pending": "unknown",
        "terminal_unknown": "unknown",
    }[receipt.state]
    disposition = "queued" if receipt.state == "queued" else "active_turn_input"
    payload: dict[str, object] = {
        "request_id": receipt.request_id,
        "target_turn_id": receipt.target_turn_id,
        "status": (
            "queued"
            if receipt.state == "queued"
            else "steered"
            if receipt.state == "consumed"
            else "delivery_unknown"
        ),
        "disposition": disposition,
        "delivery_status": delivery_status,
        "input_state": receipt.state,
    }
    if gateway_request_preserves_host_paths(receipt.prepared_request):
        payload["host_path_display"] = "full"
    return payload


def _write_active_turn_ref(paths: GatewayPaths, receipt: GatewayInputReceipt) -> None:
    deadline = gateway_cleanup_deadline()
    check_io_deadline(deadline)
    with turn_ref_birth(paths, blocking=deadline is None, create=True):
        turn_id = receipt.target_turn_id
        turn_digest = hashlib.sha256(turn_id.encode("utf-8")).hexdigest()
        request_digest = hashlib.sha256(receipt.request_id.encode("utf-8")).hexdigest()
        path = paths.root / "input_receipts" / "by_turn" / turn_digest / f"{request_digest}.json"
        expected = {
            "schema_version": "gateway_input_turn_ref.v1",
            "request_id": receipt.request_id,
            "target_turn_id": turn_id,
            "client_message_id": receipt.client_message_id,
        }
        options = {} if deadline is None else {"blocking": False, "deadline": deadline}
        report = read_json_file_report(path, context="gateway.input_turn_ref.read", **options)
        _raise_for_input_read_report(report, "gateway input turn index is unreadable")
        if report.payload and report.payload != expected:
            raise DataCorruptionError("gateway input turn index conflicts")
        if not report.payload:
            write_json_file_atomic(path, expected)


# LLM: Turn refs只发现本回合输入，不授权执行；逐引用读取错误记入原summary，不能把发现失败当空账。
# 函数用途: 返回精确回合的可读请求ID，并保留坏引用的补交欠账。
# LLM: 原by_turn只是查找投影；坏行计原errors，不能因为漏读输入就宣布结算追平，不新建索引权威。
def _turn_input_request_ids(paths: GatewayPaths, target_turn_id: str, summary: dict[str, int]) -> tuple[str, ...]:
    if not os.path.lexists(paths.root / "input_receipts" / "by_turn"):
        return ()  # 从没有人往进行中的回合里补过话，不必逐级打开
    with turn_ref_birth(paths, blocking=True):
        turn_id = str(target_turn_id or "").strip()
        if not turn_id:
            return ()
        digest = hashlib.sha256(turn_id.encode("utf-8")).hexdigest()
        index_dir = paths.root / "input_receipts" / "by_turn" / digest
        result: list[str] = []
        for path in sorted(index_dir.glob("*.json")):
            report = read_json_file_report(path, context="gateway.input_turn_ref.read")
            request_id = str(report.payload.get("request_id") or "").strip()
            if report.load_error is not None or not request_id:
                summary["errors"] += 1
                continue
            if request_id not in result:
                result.append(request_id)
        return tuple(result)



# LLM: Queue replay accepts only hot request files or the canonical terminal record as lifecycle
# authority. done/failed/response are projections; an orphan projection is corruption, never proof
# that a request finished or permission to overwrite an unrelated old result.
#   顶层owner与owner_id须另比原receipt，不能因原摘要未含顶层身份就接受队列自行换属。
# 函数用途: 在入口锁内修复唯一inbox；可选不等原候选读锁，不改变原摘要或canonical校验。
def _materialize_prepared_request_locked(paths: GatewayPaths, receipt: GatewayInputReceipt) -> bool:
    if _prepared_request_exists(paths, receipt):
        return False
    _write_prepared_request(paths, receipt)
    return True


# 函数用途: 这条输入的请求已经在排队、处理中或有规范终态就返回 True；内容对不上、只剩展示件时原样报错。
def _prepared_request_exists(paths: GatewayPaths, receipt: GatewayInputReceipt) -> bool:
    _validate_prepared_request(receipt)
    archive_deadline = _admission_archive_wait_deadline()
    archive_options = {} if archive_deadline is None else {"archive_wait_deadline": archive_deadline}
    for folder in (paths.inbox, paths.processing, paths.terminal):
        candidate = folder / f"{receipt.request_id}.json"
        # 终态未知上报原物化失败，不能越过封存终态重新创建 inbox。
        if folder == paths.terminal:
            exists = gateway_terminal_exists(paths, candidate.name, **archive_options)
        elif kept_files.active_ref(candidate) is not None:
            exists = kept_files.exists(candidate)
        else:
            exists = candidate.is_file()
        if not exists:
            continue
        report = read_json_file_report(candidate, context="gateway.input_request.read")
        _raise_for_input_read_report(report, "existing gateway input request is unreadable")
        require_standalone_request(report.payload)
        if not _prepared_input_matches(receipt, report.payload):
            raise ValueError("gateway client message id was reused with different input")
        return True
    orphan_projections = (
        paths.done / f"{receipt.request_id}.json",
        paths.failed / f"{receipt.request_id}.json",
        gateway_response_path(paths, receipt.request_id),
    )
    if any(
        kept_files.exists(path) if kept_files.active_ref(path) is not None else path.exists()
        for path in orphan_projections
    ):
        raise DataCorruptionError(
            "gateway terminal projection exists without canonical authority"
        )
    return False


# 函数用途: 开一笔网关提交；等写权最多等到这次请求的时限，等不到就答“没有执行，请稍后再试”。
@contextmanager
def _one_commit_in_time(paths: GatewayPaths) -> Iterator[None]:
    armed_remaining = gateway_request_remaining_seconds()
    wait_ms = None if armed_remaining is None else max(0, int(armed_remaining * 1000))
    try:
        with kept_files.one_commit(paths.root, wait_ms=wait_ms):
            yield
    except BlockingIOError as exc:
        if armed_remaining is not None and not isinstance(exc, GatewayLockDeadlineExpired):
            raise GatewayLockDeadlineExpired() from exc
        raise


# 函数用途: 写下排队请求；给了 in_same_commit 就和它同一笔提交。调用方已核对过没有同号请求。
def _write_prepared_request(
    paths: GatewayPaths, receipt: GatewayInputReceipt, *, in_same_commit: Callable[[], None] | None = None,
) -> None:
    target = paths.inbox / f"{receipt.request_id}.json"
    with _one_commit_in_time(paths):
        write_json_file_atomic(target, receipt.prepared_request, durability="state")
        if in_same_commit is not None:
            in_same_commit()
    if receipt.state != "pending":
        from .inbox_fairness import track_gateway_inbox_requeue

        # 回执证明该输入已受理；重建 pending 只能补实际存量，不能再次启用首次拒绝。
        track_gateway_inbox_requeue(paths, receipt.prepared_request)
    from ..observability.concurrency_metrics import gateway_request_enqueued

    kept_files.after_commit(paths.root, gateway_request_enqueued)


# LLM: 原摘要/协议不换版；原宿主metadata断言若存在必须与顶层typed owner一致，旧无断言仍按原完整摘要验证，不补默认身份。
# 函数用途: 校验回执里的完整排队请求属于同一个固定请求和内容指纹。
def _validate_prepared_request(receipt: GatewayInputReceipt) -> None:
    from .request_owner_binding import REQUEST_OWNER_KEY, frozen_request_owner

    require_standalone_request(receipt.prepared_request)
    metadata = receipt.prepared_request.get("metadata")
    if isinstance(metadata, dict) and metadata.get(REQUEST_OWNER_KEY) is not None:
        try:
            top_owner = frozen_request_owner(receipt.prepared_request)
            meta_owner = frozen_request_owner({REQUEST_OWNER_KEY: metadata[REQUEST_OWNER_KEY]})
        except DataCorruptionError as exc:
            raise _receipt_corruption(
                "gateway input prepared owner identity is invalid",
                "INPUT_RECEIPT_OWNER_BINDING_INVALID",
                "prepared_request.host_request_owner.v1",
                receipt.state,
            ) from exc
        if top_owner != meta_owner:
            raise _receipt_corruption(
                "gateway input prepared owner identity is invalid",
                "INPUT_RECEIPT_OWNER_BINDING_MISMATCH",
                "prepared_request.host_request_owner.v1",
                receipt.state,
            )
    if str(receipt.prepared_request.get("id") or "") != receipt.request_id:
        raise _receipt_corruption(
            "gateway input prepared request identity is invalid",
            "INPUT_RECEIPT_PREPARED_ID_MISMATCH",
            "prepared_request.id",
            receipt.state,
        )
    if _prepared_request_digest(receipt.prepared_request) != receipt.client_input_digest:
        raise _receipt_corruption(
            "gateway input prepared request identity is invalid",
            "INPUT_RECEIPT_CLIENT_DIGEST_MISMATCH",
            "prepared_request.metadata.client_input_digest",
            receipt.state,
        )
    if _prepared_payload_digest(receipt.prepared_request) != receipt.prepared_payload_digest:
        raise _receipt_corruption(
            "gateway input prepared request identity is invalid",
            "INPUT_RECEIPT_PAYLOAD_DIGEST_MISMATCH",
            "prepared_payload_digest",
            receipt.state,
        )


# LLM: 唯一比较基准是原receipt已保存的输入；owner由main codec解码，owner_id逐类型/值核对，完整metadata/actor/media仍用原摘要，运行字段不参与。
# 函数用途: 检查队列或终态投影是否仍属于同一原输入，不修改任何记录。
def _prepared_input_matches(receipt: GatewayInputReceipt, payload: dict[str, Any]) -> bool:
    from .request_owner_binding import frozen_request_owner

    original = receipt.prepared_request
    return (frozen_request_owner(payload) == frozen_request_owner(original)
            and type(payload.get("owner_id")) is type(original.get("owner_id"))
            and payload.get("owner_id") == original.get("owner_id")
            and _prepared_request_digest(payload) == receipt.client_input_digest
            and _prepared_payload_digest(payload) == receipt.prepared_payload_digest)


# LLM: Guidance metadata is the exact-turn authority after an append-before-bind crash. Every
# correlation field must agree with the ingress receipt before delivery can be promoted.
# 函数用途: 校验 guidance 确实属于这条普通消息和首次选中的回合，防止跨回合误认。
def _validate_guidance_binding(
    receipt: GatewayInputReceipt,
    guidance: object,
    recovered_turn_id: str,
) -> None:
    entry = getattr(guidance, "entry", None)
    metadata = getattr(entry, "metadata", None)
    metadata = metadata if isinstance(metadata, dict) else {}
    guidance_turn_id = str(metadata.get("expected_turn_id") or "").strip()
    input_request_id = str(metadata.get("gateway_input_request_id") or "").strip()
    client_message_id = str(metadata.get("channel_message_id") or "").strip()
    actual_turn_id = str(recovered_turn_id or guidance_turn_id).strip()
    guidance_key = str(getattr(guidance, "dedupe_key", "") or "").strip()
    if (
        not actual_turn_id
        or guidance_turn_id != actual_turn_id
        or input_request_id != receipt.request_id
        or guidance_key != receipt.guidance_dedupe_key
        or (receipt.client_message_id and client_message_id != receipt.client_message_id)
        or (receipt.target_turn_id and receipt.target_turn_id != actual_turn_id)
    ):
        raise DataCorruptionError("gateway input guidance binding conflicts")


# LLM: Guidance receipts expose their exact target only through structured entry metadata; callers
# must never infer it from the current active request or queue ordering.
# 函数用途: 从 guidance 回执读取首次绑定的精确 Gateway 回合 ID。
def _guidance_turn_id(guidance: object) -> str:
    entry = getattr(guidance, "entry", None)
    metadata = getattr(entry, "metadata", None)
    metadata = metadata if isinstance(metadata, dict) else {}
    return str(metadata.get("expected_turn_id") or "").strip()


# LLM: The digest is an authenticated HTTP ingress fact copied into the prepared request metadata.
# 函数用途: 读取排队请求中的稳定客户端输入指纹。
def _prepared_request_digest(payload: dict[str, Any]) -> str:
    metadata = payload.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    return str(metadata.get("client_input_digest") or "").strip()


# LLM: Recompute immutable prepared-request facts instead of trusting the copied client digest.
# Runtime lease/status fields are excluded because queue workers legitimately add them later.
# 函数用途: 计算排队请求身份、正文、附件 refs 的服务端指纹，防止重试替换附件。
def _prepared_payload_digest(payload: dict[str, Any]) -> str:
    immutable = {
        key: payload.get(key)
        for key in (
            "id",
            "request_id",
            "kind",
            "goal",
            "metadata",
            "source",
            "user_id",
            "conversation",
            "system_task",
            "inject",
            "prompt_files",
            "input_media",
            "save",
            "include_prompt",
            "resume_context",
            "client_capabilities",
        )
        if key in payload
    }
    encoded = json.dumps(immutable, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


# LLM: terminal_unknown is a durable no-guess state. It preserves possible provider delivery and
# records structured reconciliation failure without creating a duplicate queued request.
#   已经是终态未知、且错误的结构化字段（error_type/category/context）没变时不重写：否则每轮对账都会刷新
#   updated_at 把同一条坏账回执改写一遍（09-29 生产实锤：一条 09-27 的插话回执每 15 秒被重写一次）。
# 函数用途: 把无法证明已消费或未消费的消息保存为终态未知；状态与错误都没变时原样保留，返回是否写了。
def _write_terminal_unknown(
    paths: GatewayPaths,
    receipt: GatewayInputReceipt,
    error: BaseException | None,
) -> bool:
    report = (
        runtime_error_report(error, context="gateway.input_receipt.reconcile")
        if error is not None
        else {}
    )
    if error is not None:
        report.update(_receipt_failure_detail(error), receipt_state="terminal_unknown", effect="unknown",
                      next_step=_RECEIPT_NEXT_STEPS["terminal_unknown"])
    if receipt.state == "terminal_unknown" and _same_reconcile_error(receipt.reconcile_error, report):
        return False
    updated = replace(
        receipt,
        state="terminal_unknown",
        updated_at=time.time(),
        reconcile_error=report,
    )
    write_json_file_atomic(gateway_input_receipt_path(paths, receipt.request_id), updated.to_dict(), durability="state")
    return True


# LLM: 只在清掉旧错误的那一次写入后调用，所以每条回执至多记一行；只带结构化字段，不带 message 文字。
# 函数用途: 记录一条终态未知回执的旧对账错误已被无错对账取代，留下可追溯的结构化回执。
def _log_superseded_reconcile_error(receipt: GatewayInputReceipt) -> None:
    error = receipt.reconcile_error if isinstance(receipt.reconcile_error, dict) else {}
    logging.getLogger(__name__).info(
        "GATEWAY_INPUT_RECEIPT_STALE_ERROR_SETTLED request_id=%s error_type=%s category=%s reason_code=%s "
        "receipt_state=terminal_unknown next_step=%s",
        receipt.request_id,
        str(error.get("error_type") or ""),
        str(error.get("category") or ""),
        str(error.get("reason_code") or "INPUT_RECEIPT_UNCLASSIFIED"),
        _RECEIPT_NEXT_STEPS["terminal_unknown"],
    )


# LLM: 只比较结构化字段，不比较 message 文字（文字里可能带路径或计数，每次都不同）；两边都空也算相同。
# 函数用途: 判断两份对账错误报告是否是同一种错误。
def _same_reconcile_error(previous: object, current: dict[str, Any]) -> bool:
    before = previous if isinstance(previous, dict) else {}
    keys = ("error_type", "category", "context", "reason_code", "field")
    return all(str(before.get(key) or "") == str(current.get(key) or "") for key in keys)


# LLM: 生命周期只按已验证 guidance 的 target_type/target_id 查询；task 与 request 可同名且状态不同。
#   task 非终态、缺失或不可读均不证明可结算，也不授予执行权；新输入准入仍由控制入口核对 claim。
#   本函数只读；修改时联测 test_gateway_input_target_lifecycle 与 test_steer_delivery_recovery。
# 函数用途: 分别读取原请求或持久任务的生命周期，避免前台结束误拒后台插话。
# LLM: 普通任务账不可读仍unknown，typed原执行源未知须保持同对象上抛，不能以unknown状态吞掉请求责任。
def _input_target_lifecycle(
    paths: GatewayPaths, store: object, target_id: str, *, target_type: str,
) -> str:
    if not target_id:
        return "unknown"
    if target_type == "request":
        return _gateway_turn_lifecycle_locked(paths, target_id)
    if target_type != "task":
        return "unknown"
    try:
        link = store.tasks.load(target_id)
    except Exception as exc:
        _raise_if_exit_unconfirmed(exc)
        return "unknown"
    return "terminal" if link is not None and conversation_task_link_is_terminal(link.status) else "unknown"


# LLM: 调用方已经持精确 Gateway 回合锁；本函数不重入文件锁，只读规范终态、处理中或待恢复的请求事实。
# 函数用途: 在原请求锁内读取生命周期，避免把待恢复请求误当作已结束。
def _gateway_turn_lifecycle_locked(paths: GatewayPaths, target_turn_id: str) -> str:
    turn_id = str(target_turn_id or "").strip()
    if not turn_id:
        return "unknown"
    canonical = paths.terminal / f"{turn_id}.json"
    try:
        terminal_exists = gateway_terminal_exists(paths, canonical.name)
    except DataCorruptionError:
        # 终态未知保持原 unknown 生命周期，不能按残余 processing 重新投递。
        return "unknown"
    if terminal_exists:
        report = read_json_file_report(
            canonical,
            context="gateway.input_target.terminal",
        )
        return "terminal" if report.load_error is None and report.payload else "unknown"
    processing = paths.processing / f"{turn_id}.json"
    if gateway_record_exists(processing):
        report = read_json_file_report(processing, context="gateway.input_target.processing")
        if report.load_error is not None or not report.payload:
            return "unknown"
        phase = str(report.payload.get("turn_phase") or "open").strip().lower()
        status = str(report.payload.get("status") or "processing").strip().lower()
        if phase == "open" and status not in {
            "done",
            "failed",
            "cancelled",
            "stopped",
        }:
            return "live"
        return "terminal"
    inbox = paths.inbox / f"{turn_id}.json"
    if gateway_record_exists(inbox):
        report = read_json_file_report(inbox, context="gateway.input_target.inbox")
        return "recoverable" if report.load_error is None and report.payload else "unknown"
    return "unknown"


# LLM: 仅复用可信且完整结构指纹未变的回执目录；游标仍逐次读原文件，二分取有界页，不复制全目录。
# LLM: 原last_name仅定位；有界共享维护核实规范consumed后CAS确认，原页仍交consumer；不借cursor结算或改其writer来源。
#   已有逐行确认的普通consumer在其原读序中确认；冻结C consumer仍由本共享入口维护，不重复提前读整个普通页。
# 函数用途: 从pending部分索引领取有界回执页，按原持久位置避免新前缀饿死旧积压。
def _reconcile_receipt_paths(paths: GatewayPaths, *, limit: int) -> tuple[Path, ...]:
    _receipt_page_versions.set(None)
    receipt_dir = paths.root / "input_receipts"
    kept_active = kept_files.active_dir(receipt_dir) is not None
    if (not kept_active and not receipt_dir.is_dir()) or limit <= 0:
        return ()
    cursor_path = receipt_dir / "state" / "reconcile_cursor.json"
    deadline = gateway_cleanup_deadline()
    check_io_deadline(deadline)
    previous = ""
    # 只有待结回执多得一页装不下时才写过这个游标
    if step_looks.entry(cursor_path) is not None:
        report = read_json_snapshot(cursor_path, context="gateway.input_reconcile_cursor.read", deadline=deadline)
        check_io_deadline(deadline)
        _raise_for_input_read_report(report, "gateway input reconcile cursor is unreadable")
        previous = report.payload.get("last_name", "")
    if (not isinstance(previous, str) or previous and
            ("/" in previous or "\\" in previous or not previous.endswith(".json"))):
        raise _receipt_corruption("gateway input reconcile cursor has an invalid last_name",
                                  "INPUT_RECONCILE_CURSOR_INVALID", "last_name")
    _names, candidates = _cached_receipt_candidates(receipt_dir, after=Path(previous).stem if previous else "", limit=limit)
    if not _receipt_consumer_ack.get():
        for path in candidates:
            try:
                _ack_reconciled_receipt(paths, None, path, consumed_only=True, blocking=False)
            except (OSError, ValueError, UnicodeError, DataCorruptionError) as exc:
                # 原消费者继续负责坏行隔离及busy/typed错误处理；维护失败绝不清掉它的pending。
                _raise_if_exit_unconfirmed(exc)
                continue
    return candidates


# LLM: 目录失踪/拒读不使用旧投影；原glob仍决定读取错误语义，ctime和inode捕捉同名替换。
# 函数用途: 读取回执目录的设备/inode/mtime/ctime结构指纹，不stat每条回执。
def _receipt_directory_stamp(directory: Path) -> tuple[int, int, int, int] | None:
    token = kept_files.change_token(directory)
    if token is not None:
        return 0, 0, token, 0
    try:
        st = directory.stat()
    except OSError:
        return None
    return st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns


# LLM: 每拍仅有界发现/审计和pending keyset查询；LRU只存这一页最多128个引用，不缓存完整目录或回执正文。
# 函数用途: 领取变化/未结回执，并保存单页版本以确认本拍责任。
def _cached_receipt_candidates(directory: Path, *, after: str = "", limit: int = 128) -> tuple[tuple[str, ...], tuple[Path, ...]]:
    key, stamp = str(directory), _receipt_directory_stamp(directory)
    trustworthy = stamp is not None
    index = RecoveryPendingIndex(directory.parent, blocking=not _receipt_consumer_ack.get(),
                                 deadline=gateway_cleanup_deadline())
    if index.deadline is not None and _receipt_consumer_ack.get() and limit > 0:
        try:
            page, idle_count = index.maintenance_page("receipt", directory, after=after, limit=limit)
        finally:
            _receipt_discovery_advanced.set(index.discovery_advanced)
        _receipt_idle_count.set(idle_count)
        _receipt_page_quarantined.set(getattr(index, "_last_quarantined_count", None))
    else:
        index.refresh("receipt", directory)
        page = index.page("receipt", after=after, limit=limit)
    candidates = tuple(directory / f"{request_id}.json" for request_id, _version in page)
    names = tuple(path.name for path in candidates)
    stable = trustworthy and _receipt_directory_stamp(directory) == stamp
    # _page 按大于 after、再小于等于 after 的顺序领取。短页覆盖全域，满页尾键回绕才算越过边界。
    wrapped = None
    if stable and page and index.deadline is not None and _receipt_consumer_ack.get():
        wrapped = len(page) < min(limit, 128) or page[-1][0] <= after
    _receipt_page_versions.set((str(directory.parent), page, wrapped))
    if stable:
        with _RECEIPT_DIR_CACHE_LOCK:
            _RECEIPT_DIR_CACHE[key] = (stamp, names, candidates)
            _RECEIPT_DIR_CACHE.move_to_end(key)
            while len(_RECEIPT_DIR_CACHE) > _RECEIPT_DIR_CACHE_MAX_COUNT:
                _RECEIPT_DIR_CACHE.popitem(last=False)
    return names, candidates


# LLM: 保存调用方最后扫描的回执位置，崩溃可重复扫描幂等批次；位置不代表业务已结算，不能跳过本批未扫描行。
# 函数用途: 在批次退出或原producer安全点，原子保存下一轮回执扫描起点。
def _commit_reconcile_cursor(paths: GatewayPaths, processed_path: Path) -> None:
    cursor_path = paths.root / "input_receipts" / "state" / "reconcile_cursor.json"
    write_json_file_atomic(
        cursor_path,
        {
            "schema_version": "gateway_input_reconcile_cursor.v1",
            "last_name": processed_path.name,
            "updated_at": time.time(),
        },
        blocking=False,
    )


__all__ = [
    "GatewayInputReceipt",
    "bind_gateway_input_active_locked",
    "gateway_input_receipt_path",
    "gateway_input_status_payload",
    "gateway_input_transition",
    "load_or_prepare_gateway_input_locked",
    "queue_gateway_input_locked",
    "read_gateway_input_receipt",
    "reconcile_gateway_input_receipts",
    "reconcile_gateway_input_request",
    "require_gateway_prepared_identity",
    "settle_gateway_inputs_for_turn",
]


# LLM: 只在原终态结算循环内调用；复用原回执对账和重读，不新建投递状态。异常由外层逐条隔离。
# 函数用途: 结算一个已绑定输入并统计未知回执的真实读取错误。
def _settle_bound_input_receipt(paths, conversation_store, request_id, summary):
    receipt = read_gateway_input_receipt(paths, request_id)
    if receipt is None:
        return
    state = _reconcile_bound_input(paths, conversation_store, receipt)
    if state not in summary:
        if state:
            summary["errors"] += 1
        return
    summary[state] += 1
    if state == "terminal_unknown":
        updated = read_gateway_input_receipt(paths, request_id)
        if updated is None or updated.reconcile_error:
            summary["errors"] += 1
