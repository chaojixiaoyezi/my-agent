# LLM: 原审批纯退休未结只同对象传播和核收；普通同码不升级，物理未知优先，不以清理完成签发终态或释放资源。
# LLM: 这里只编排单个已领取请求：身份先绑定再领取车道，随后准备上下文、执行、提交历史与响应。
# 上下文、绑定、历史、输入渲染分别归 request_context/request_binding/request_history/request_prompt；
# 修改须联测停止、Compact、repair与重启恢复；原typed输入快照只取认证入口，保持原锁和提交顺序。
# 同turn展示及已评估事实仅由本请求局部回调持有，失效清除后本turn不再推荐，不进恢复账或结果。
# 延迟transcript Compact沿同次恢复准备提交；原CAS后的上下文必须回传至下一溢出或最终持久化。
# typed overflow携带原生IR与精确插话ID，下一轮重建权限/前缀，不能用归档preview替代原完整工具回执。
# 本轮工具排的提示（details.turn_request_id 是本请求）同批发布；别的来源中途到的仍留下一轮，联测 test_host_notices。
# 内部background只消费原canonical来源；原运输或心跳/Call停止unknown上抛至claim出口，停止本线程资源但不封终态或发续跑许可。
# LLM: Bot在receipt复验后绑定私有工具视图；原执行器守目录/离线/总预算，Compact不重置额度，不改普通会话依赖。
# 模块用途: 协调请求租约、执行与收尾；区别soft预检和provider溢出，统一恢复守住权限、额度与原CAS。
from __future__ import annotations

import builtins
import functools
import json
import logging
import math
import sqlite3
import threading
import time
from contextlib import ExitStack, contextmanager, nullcontext
from copy import deepcopy
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from time import monotonic_ns
from typing import TYPE_CHECKING

from .. import gateway_compact_recovery, path_access_policy
from ..agent_core.runtime_mixin import RunParams
from ..backends.errors import (
    ProviderConfigurationError,
    ProviderRecoverableError,
    ProviderTimeoutError,
)
from ..backends.provider_backoff import check_provider_retry_start, provider_retry_scope
from ..command_catalog import system_slash_command_name, unavailable_command_message
from ..common.continuation import finish_immediate_steps
from ..common.fast_dataclass import fast_replace
from ..contracts import model_call_ledger
from ..conversation import (
    agent_tool_approval,
    channels,
    host_actor,
    host_message_context,
    quoted_context,
    run_claim,
    workspace_context,
)
from ..conversation.authority import (
    CONVERSATION_EXECUTION_CWD_ATTR,
    CONVERSATION_RUNTIME_WORKSPACE_ROOTS_ATTR,
    CONVERSATION_TASK_TURN_ACTIVE_ATTR,
    CONVERSATION_TRANSCRIPT_AUTHORITATIVE_ATTR,
    CONVERSATION_WORKSPACE_EXECUTION_RUNNING_ATTR,
    CONVERSATION_WORKSPACE_EXECUTION_STATE_AVAILABLE_ATTR,
    CONVERSATION_WORKSPACE_TASK_ID_ATTR,
    CONVERSATION_WORKSPACE_TASK_STATUS_ATTR,
)
from ..conversation.bot_tool_policy import BotExecutionGuard, bot_execution_scope
from ..conversation.compact_carry import compact_overflow_carry, native_compact_carry_from_result
from ..conversation.compact_guard import (
    ConversationCompactCircuitOpenError,
    ConversationCompactError,
    local_compact_recovery_exhausted,
)
from ..conversation.compact_progress import COMPACT_TRIGGER_PREFLIGHT
from ..conversation.compact_tool_identity import compact_tool_ref_key
from ..conversation.goal_progress_fuse import reset_goal_progress_fuse
from ..conversation.host_notices import (
    HostNotice,
    host_notice,
    host_notices_from,
    pending_host_notices,
    queue_host_notice,
    turn_host_notices,
)

# 前台回合的来源投影与来源键共用此模块（import 顺序按 ruff I001 整理）。
from ..conversation.learning_source import LEARNING_SOURCE_KEY, thread_source_projection
from ..conversation.model_execution_scope import selected_model_scope
from ..conversation.quoted_context import gateway_message_references as _gateway_message_references
from ..conversation.turn_resume_notice import PROVIDER_RESUME_LIMIT_NOTICE, turn_resumed_notice_text
from ..gateway_compact_context import build_gateway_compact_load_request
from ..gateway_model_observation import (
    ForegroundSupplyUnavailable,
    GatewayModelObservation,
    foreground_supply,
)
from ..local_storage.diagnostics import local_store_stage_timing_scope
from ..memory_archive.compact_tool_output_refs import CARRIED_RUNTIME_ONLY_FIELD
from ..runtime_db.recovery_guard import is_retryable_projection_read
from ..runtime_errors import DataCorruptionError, fallback_error_code
from ..settings.model_profiles import capture_selected_model_read
from ..settings.runtime_guard_config import runtime_guard_data
from ..tooling import registry_workspace
from ..tooling.delegated_scope import delegated_read_only_scope
from ..tooling.mcp_client import sanitize_credentials
from ..tooling.mcp_surface import bound_run_tool_surface, recorded_surface
from ..tooling.operation_verification import public_operation_verification
from ..user_space import approval_mode, operation_grants, owner_access
from . import (
    im_task_routing,
    io,
    request_binding,
    request_context,
    request_errors,
    request_history,
    request_owner_binding,
    request_prompt,
    request_space,
    request_timeline,
    response_renderer,
    workspace_scope,
)
from . import paths as paths_module
from . import recovery as recovery_module
from .approval_session import (
    agent_tool_approval_session_cache,
    tool_approval_session_scope,
)
from .ask_surface import REQUEST_SURFACE_KEY
from .audit_service import (
    AuditRequestCompletedParams,
    audit_request_completed,
    audit_request_processing,
)
from .event_points import turn_ended, turn_started
from .foreground_transcript import GatewayForegroundTranscriptSink
from .input_delivery_service import validate_steer_closeout_replay
from .io import (
    gateway_response_path,
    read_json_file_report,
    read_json_snapshot,
)
from .lease_service import refresh_processing_lease, start_lease_heartbeat
from .logging import RequestIndexRows
from .main_activity import GatewayMainActivitySink
from .paths import (
    claimed_request_chunk_path,
    gateway_paths,
    gateway_paths_from_root,
)
from .recovery import (
    gateway_request_attempts,
    provider_resume_count,
    provider_retry_recovery_times,
)
from .request_errors import (
    PROVIDER_TRANSIENT_TURN_RESUME_CODES,
    ActiveTurnOutcomeUncertainError,
    ConversationPersistenceError,
    SystemCommandRoutingError,
    gateway_request_load_error_response,
)
from .request_pack_verification_notice import queue_pack_verification_notice
from .stream_writer import BufferedChunkStreamWriter, open_chunk_stream, write_host_notice_events
from .stream_writer import publish_gateway_compact_boundary as _publish_gateway_compact_boundary

if TYPE_CHECKING:
    from ...core import SimpleAgent
    from ..path_access_policy import DelegableScope
    from ..tooling.registry_workspace import WorkspaceRef

_EMPTY_PROMPT_MESSAGE = "gateway ask prompt/goal cannot be empty"
logger = logging.getLogger(__name__)


# LLM: 初始响应只携带队列事实；成功、结束时间和模型用量必须由后续实际结果填入。
# 类用途: 固定响应创建所需的请求身份和起始时间，不授予执行权。
@dataclass(frozen=True)
class _GatewayResponseBaseContext:
    request: dict
    request_path: Path
    request_id: str
    kind: str
    started_at: float


# LLM: 阶段计时只记请求准备/执行的关键间隔（毫秒），用于定位每轮固定开销；它不参与任何
# 业务判定，失败时静默跳过，避免测量代码反噬执行路径。
# 函数用途: 把「自某起点以来的耗时」写入可选的请求阶段字典。
def _record_gateway_stage(
    stages: dict[str, object] | None,
    key: str,
    started_mono: float,
) -> None:
    if stages is None:
        return
    try:
        stages[key] = round((time.monotonic() - started_mono) * 1000, 1)
    except Exception:  # 诊断失败不替换原执行错误，也不阻断租约和输入收口。
        pass


@contextmanager
def _measure_gateway_stage(stages: dict[str, object] | None, key: str):
    """只细分原请求的局部耗时，异常仍交给原收口，数字不参与状态裁决。"""
    try:
        started_mono = time.monotonic()
    except Exception:
        started_mono = None
    try:
        yield
    finally:
        if started_mono is not None:
            _record_gateway_stage(stages, key, started_mono)


class _ModelRequestStageTiming:
    """记录同一请求的模型区间，合计时只计算一次重叠部分。"""

    def __init__(self, *, attempt_id: str = "") -> None:
        self._attempt_id = attempt_id
        self._lock = threading.Lock()
        self._stages: dict[str, object] | None = None
        self._agent: object = None
        self._request_id = ""
        self._segments: list[dict[str, int | None]] = []
        self._closed = False
        self._run_started = 0
        self._active = 0
        self._wait_started = 0
        self._settled_wait = 0
        self._last_checkpoint_ms = 0
        self._steps: dict[str, int] = {}
        self._detail_ns: dict[str, tuple[int, int]] = {}

    def __enter__(self) -> _ModelRequestStageTiming:
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        with self._lock:
            self._closed = True
            if self._stages is not None and self._segments:
                # 已离开原请求的流可能还在收尾，终态阶段快照此后不再改变。
                self._stages["model_wait_segments_ms"] = self._segments

    def bind(self, agent: object, stages: dict[str, object] | None, *, request_id: str) -> None:
        with self._lock:
            if self._stages is None and stages is not None:
                self._run_started = monotonic_ns()
                self._agent, self._request_id, self._stages = agent, request_id, stages

    def _before_first(self, agent, request_id):
        return (not self._closed and self._stages is not None and not self._segments
                and self._agent is agent and self._request_id == request_id)

    def checkpoint(self, agent, request_id, stage):
        if stage not in {"run_setup", "tools_prepare", "tools_snapshot", "protocol",
                         "memory", "context", "prompt", "preflight"}:
            return
        with self._lock:
            if not self._before_first(agent, request_id):
                return
            # 相邻整数偏移之差能准确加回原 first_model_request_ms；同请求重入累加，不重置起点。
            offset = (monotonic_ns() - self._run_started) // 1_000_000
            self._steps[stage] = self._steps.get(stage, 0) + offset - self._last_checkpoint_ms
            self._last_checkpoint_ms = offset

    def detail(self, agent, request_id, name, calls, elapsed_ns):
        if name not in {"mcp_dependencies", "probe_native", "probe_shallow", "probe_off_list"}:
            return
        with self._lock:
            if self._before_first(agent, request_id):
                count, total = self._detail_ns.get(name, (0, 0))
                self._detail_ns[name] = count + calls, total + elapsed_ns

    def start(self, agent: object, request_id: str) -> dict[str, int | None] | None:
        with self._lock:
            stages = self._stages
            if self._closed or stages is None or self._agent is not agent or self._request_id != request_id:
                return None
            now = monotonic_ns()
            offset = (now - self._run_started) // 1_000_000
            if not self._segments:
                stages.setdefault("first_model_request_ms", offset)
                if self._steps:
                    stages["first_model_steps_ms"] = {**self._steps, "dispatch": offset - self._last_checkpoint_ms}
                if self._detail_ns:
                    # 嵌套细项已包含在上面的分段中；不再加到总墙钟。
                    stages["first_model_detail"] = {
                        name: {"count": count, "ms": round(total / 1_000_000, 1)}
                        for name, (count, total) in self._detail_ns.items()
                    }
            request_timeline.stamp(request_id, "first_model_call", attempt_id=self._attempt_id)
            if not self._active:
                self._wait_started = now
            self._active += 1
            segment = {"started_ms": offset, "ended_ms": None}
            self._segments.append(segment)
            return segment

    def finish(self, segment: dict[str, int | None]) -> None:
        with self._lock:
            if self._closed or self._stages is None:
                return
            now = monotonic_ns()
            segment["ended_ms"] = (now - self._run_started) // 1_000_000
            wait = self._settled_wait + now - self._wait_started
            self._stages["model_wait_ms"] = wait // 1_000_000
            self._active -= 1
            if not self._active:
                self._settled_wait = wait


# LLM: 同一请求跨 Compact 重试继续使用当前上下文与完整归档；本包不拥有独立状态。
# 类用途: 将本轮已准备的历史和溢出携带数据交给运行参数构造器。
@dataclass(frozen=True)
class _GatewayRunParamsRequest:
    request: dict
    context: request_context.GatewayAskRunContext
    conversation: request_context.GatewayConversationContext
    prompt: str
    carried_archive_tool_calls: tuple[dict[str, object], ...] = ()
    carried_active_turn_user_inputs: tuple[dict[str, object], ...] = ()
    delegable_scope: DelegableScope | None = field(default=None, kw_only=True, repr=False)
    workspace_ref: WorkspaceRef | None = field(default=None, kw_only=True, repr=False)


@dataclass
class _RestartProof:
    # RuntimeDB 已核准的前任和原请求实际绑定的操作代次；只在未发布新绑定的无工具代次上有区别。
    predecessor: tuple[str, str] | None = None
    verified_writes: list[str] = field(default_factory=list)


@dataclass
class _GatewayRunParams(RunParams):
    restart_predecessor: tuple[str, str] | None = field(default=None, kw_only=True, repr=False)
    restart_recovery: bool = field(default=False, kw_only=True, repr=False)
    # 阶段计时只沿宿主运行参数传递，不写入任务属性或恢复记录。
    stages: dict[str, object] | None = field(default=None, kw_only=True, repr=False, compare=False)


# LLM: 策略只由本worker校验receipt后构造，非模型attrs；同栈replace保留，底层循环不从它恢复额外权限。
# 类用途: 携带本次Bot已核执行约束，让宿主在真实agent.run周围安装执行门。
@dataclass
class _BotGatewayRunParams(_GatewayRunParams):
    bot_execution_policy: dict | None = field(default=None, repr=False, compare=False)


# LLM: 请求租约与会话执行车道是不同边界；只能按本包的精确 request/worker/attempt 刷新队列租约。
# 类用途: 汇集启动请求心跳所需的宿主与队列记录。
@dataclass(frozen=True)
class _GatewayLeaseStartContext:
    agent: SimpleAgent
    request: dict
    request_path: Path
    request_id: str
    refresh_lease: bool
    worker_id: str


# LLM: 响应默认失败，后续执行结果才能改终态；字段协议需与客户端和恢复读取联测。
# 函数用途: 创建尚未执行的响应容器，保留原请求和租约事实。
def _build_gateway_response_base(context: _GatewayResponseBaseContext) -> dict:
    request = context.request
    return {
        "id": context.request_id,
        "kind": context.kind or "unknown",
        "ok": False,
        "status": "failed",
        "created_at": request.get("created_at", 0),
        "started_at": context.started_at,
        "ended_at": 0,
        "duration_seconds": 0,
        "response": "",
        "error_code": "",
        "error": "",
        "backend": "",
        "used_memories": 0,
        "tool_rounds": 0,
        "prompt": "",
        "request_file": str(context.request_path),
        "attempts": gateway_request_attempts(request),
        "lease_owner": request.get("lease_owner", ""),
        "lease_started_at": request.get("lease_started_at", 0),
        "lease_heartbeat_at": request.get("lease_heartbeat_at", 0),
    }


# LLM: Gateway 对外 response 只放 user-facing projection；模型 token 只转发结构化账本，供应商错误和空正文截断保持 typed 终态。
# 函数用途: 整理最终响应和 canonical 工具调用数；失败保持 typed 终态，不拿工具轮数冒充调用数。
def _update_response_from_result(response: dict, result, request: dict, *, prior_user_stop: bool = False) -> None:
    channel_delivery = dict(getattr(result, "channel_delivery", {}) or {})
    public_delivery = _public_channel_delivery(channel_delivery)
    if notice := _turn_resumed_host_notice(request, str(response.get("id") or "")):
        public_delivery["host_notices"] = [notice.to_dict(), *public_delivery.get("host_notices", [])]
    # An empty projected body is authoritative: it means the channel boundary
    # intentionally suppressed an internal/runtime payload.  Falling back to
    # the raw model response here would undo that safety decision.
    public_response = (
        str(channel_delivery.get("content") or "")
        if channel_delivery
        else str(result.response or "")
    )
    response.update(
        {
            "backend": result.backend,
            "used_memories": result.used_memories,
            "tool_rounds": result.tool_rounds,
            "tool_calls": len(getattr(result, 'archive_tool_calls', ()) or ()),
            "prompt": result.prompt if request.get("include_prompt") else "",
            "current_context_token_estimate": result.prompt_token_estimate,
            "prompt_token_estimate": result.prompt_token_estimate,
            "runtime_injection_token_estimate": result.runtime_injection_token_estimate,
            "turn_token_estimate": result.turn_token_estimate,
            "cumulative_token_estimate": result.cumulative_token_estimate,
            "logical_model_turn_count": int(getattr(result, "logical_model_turn_count", 0) or 0),
            "physical_model_attempt_count": int(
                getattr(result, "physical_model_attempt_count", 0) or 0
            ),
            "model_retry_count": int(getattr(result, "model_retry_count", 0) or 0),
            "provider_http_attempt_count": int(
                getattr(result, "provider_http_attempt_count", 0) or 0
            ),
            "provider_http_retry_count": int(getattr(result, "provider_http_retry_count", 0) or 0),
            "model_call_status_counts": dict(
                getattr(result, "model_call_status_counts", None) or {}
            ),
            "model_accounted_input_tokens": int(
                getattr(result, "model_accounted_input_tokens", 0) or 0
            ),
            "model_output_tokens": int(getattr(result, "model_output_tokens", 0) or 0),
            "model_total_tokens": int(getattr(result, "model_total_tokens", 0) or 0),
            "model_cached_input_tokens": int(getattr(result, "model_cached_input_tokens", 0) or 0),
            "model_cache_creation_input_tokens": int(
                getattr(result, "model_cache_creation_input_tokens", 0) or 0
            ),
            "model_provider_usage_call_count": int(
                getattr(result, "model_provider_usage_call_count", 0) or 0
            ),
            "model_estimated_usage_call_count": int(
                getattr(result, "model_estimated_usage_call_count", 0) or 0
            ),
            # LLM: 这是累计模型账本的冻结分栏投影；不从 Context 行或响应正文重新估算。
            "model_usage_breakdown": dict(getattr(result, "model_usage_breakdown", None) or {}),
            "memory_resume_context_injected": result.memory_resume_context_injected,
            "memory_resume_context_query": result.memory_resume_context_query,
            "memory_resume_context_matches": result.memory_resume_context_matches,
            "memory_resume_context_token_estimate": result.memory_resume_context_token_estimate,
            "memory_resume_context_error": result.memory_resume_context_error,
            "conversation_persist_degraded": bool(
                getattr(result, "conversation_persist_degraded", False)
            ),
            "conversation_persist_error": str(
                getattr(result, "conversation_persist_error", "") or ""
            ),
        }
    )
    evidence = getattr(result, "tool_runtime_evidence", None)
    if isinstance(evidence, dict) and isinstance(evidence.get("declared_file_delivery"), dict):
        response["declared_file_delivery"] = evidence["declared_file_delivery"]
    # 保留已完成的调用与计量，但不把稍后的供应商失败文案、重试或诊断混进用户停止。
    if prior_user_stop and request_errors.gateway_model_response_error_projection(result):
        _apply_cancelled_gateway_response(response)
        response["interruption_reason"] = "request_cancelled"
        return
    response.update(response_renderer.project_gateway_run_terminal_outcome(
        result, public_response=public_response, channel_delivery=public_delivery,
    ))

    if getattr(result, "runtime_source", "") == "gateway_restart_check":
        response.update(side_effect_state="unknown", effect_outcome="unknown")
    if response_renderer.is_silent_user_stop(result):
        _apply_cancelled_gateway_response(response, delivery=public_delivery)
        if getattr(result, "runtime_source", "") == "input_dependency":
            response["runtime_source"] = "input_dependency"


# LLM: 续跑回合（gateway_request_is_active_turn_recovery，只认 recovery 写下的结构化标记）在最终结果 channel_delivery.host_notices
#   的最前面补一条提示，IM 把它渲染在回复正文前（I4：用户看得出来这一轮被打断过、进入过恢复流程）。TUI 已在续跑边界（turn_resumed 事件）
#   显示同一句话，且不读 channel_delivery，不会重复。文案按 cause 查 conversation.turn_resume_notice 的共用表。
# 函数用途: 给重启后续跑完成的回合生成一条给 IM 看的宿主提示；不是续跑回合返回 None。
def _turn_resumed_host_notice(request: dict, request_id: str) -> HostNotice | None:
    if not request_binding.gateway_request_is_active_turn_recovery(request, request_id):
        return None
    marker = request.get("active_turn_recovery")
    if isinstance(marker, dict) and marker.get("update_notice") is False:
        return None
    cause = str(marker.get("cause") or "").strip() if isinstance(marker, dict) else ""
    display = "gateway_shutdown" if request.get("interruption_reason") == "gateway_shutdown" else cause
    return host_notice("gateway_turn_resume", cause or "resumed", turn_resumed_notice_text(display))


# LLM: Gateway 客户端不需要服务器 path；跨轮复用引用只进 owner transcript metadata，不进公开响应。
# 函数用途: 生成不含绝对路径和验收细节的通道交付响应字段。
def _public_channel_delivery(value: dict[str, object]) -> dict[str, object]:
    artifacts = value.get("artifacts")
    names: list[str] = []
    if isinstance(artifacts, list):
        names = [
            str(item.get("name") or "")
            for item in artifacts
            if isinstance(item, dict) and str(item.get("name") or "")
        ]
    public = {
        "content": str(value.get("content") or ""),
        "artifact_names": names,
        "internal_signal": value.get("internal_signal") is True,
        "projection_status": str(value.get("projection_status") or "plain_text"),
    }
    verification = value.get("operation_verification")
    if isinstance(verification, dict):
        public["operation_verification"] = public_operation_verification(verification)
    if notices := host_notices_from(value.get("host_notices")):
        public["host_notices"] = [notice.to_dict() for notice in notices]
    return public


# LLM: 心跳只能刷新当前 transport attempt 与 lease epoch；不能覆盖新执行者，结束必须配对停止线程。
# 函数用途: 按请求状态刷新持久租约并启动心跳，未领取的普通调用不新建心跳。
def _start_gateway_request_lease(
    context: _GatewayLeaseStartContext,
) -> tuple[threading.Event | None, threading.Thread | None]:
    should_refresh = (
        context.refresh_lease or str(context.request.get("status") or "") == "processing"
    )
    if not should_refresh:
        return None, None
    lease_worker = context.worker_id or str(context.request.get("lease_owner") or "")
    execution_attempt_id = str(context.request.get("execution_attempt_id") or "").strip()
    try:
        lease_epoch = max(0, int(context.request.get("lease_epoch") or 0))
    except (TypeError, ValueError):
        lease_epoch = 0
    lease_process = context.request.get("lease_process")
    # 领取请求时已经写过一次心跳：不在开工时马上再写一遍，下一拍从那个时刻起算，过期判定的余量不变。
    claimed_beat = context.request.get("lease_heartbeat_at")
    lease_age_seconds = max(0.0, time.time() - claimed_beat) if type(claimed_beat) in (int, float) else None
    if lease_age_seconds is None and (not isinstance(lease_process, dict) or lease_process.get("mode") != "process"):
        refresh_processing_lease(
            context.request_path,
            request_id=context.request_id,
            worker_id=lease_worker,
            execution_attempt_id=execution_attempt_id,
            lease_epoch=lease_epoch,
        )
    return start_lease_heartbeat(
        context.agent,
        context.request_path,
        request_id=context.request_id,
        worker_id=lease_worker,
        execution_attempt_id=execution_attempt_id,
        lease_epoch=lease_epoch,
        lease_process=lease_process,
        lease_age_seconds=lease_age_seconds or 0.0,
    )


# LLM: 原模型仍在排队前冻结；只捕获此次已有 owner 设置读取，退出清理。观察不能移动冻结点或改有效模型。
# 函数用途: 执行 Gateway 对话并固定本会话模型，关闭观察不增加配置读盘或改变出站输入。
def _run_gateway_ask(context: request_context.GatewayAskRunContext):
    return finish_immediate_steps(_run_gateway_ask_steps(context, park=False))


class GatewayProjectionReadDeferred(RuntimeError):
    """本次执行尚未进入正文，短暂配额故障仅影响前置投影读取。"""

    error_code = "GATEWAY_PROJECTION_READ_DEFERRED"
    effect_scope = "projection_read"
    effect_outcome = "not_started"
    retryable = True

    def __init__(self, context, *, reason):
        self.request_id = context.request_id
        self.execution_attempt_id = context.request.get("execution_attempt_id")
        self.lease_epoch = context.request.get("lease_epoch")
        self.reason = reason
        builtins.super(GatewayProjectionReadDeferred, self).__init__("前置会话投影读取暂缓，当前执行代次尚未进入正文。原请求会保留并等待重新认领。")


@contextmanager
def _gateway_preparation_read(context):
    try:
        yield
    except Exception as error:

        if is_retryable_projection_read(error):
            raise GatewayProjectionReadDeferred(context, reason=error.reason) from error
        raise


def _run_gateway_ask_steps(context: request_context.GatewayAskRunContext, *, park=True):
    prompt = str(context.request.get("prompt") or context.request.get("goal") or "").strip()
    # 旧版本已入队的 Audit 任务可能只保留了去掉斜杠命令的正文。
    command_name = "audit" if context.request.get("system_task") else system_slash_command_name(prompt)
    if command_name == "audit":
        raise SystemCommandRoutingError(unavailable_command_message(command_name) + " 本次未调用模型或工具。")
    if command_name:
        raise SystemCommandRoutingError("本次未调用模型或工具。请从控制入口发送系统命令，输入 /help 查看可用命令。")
    with _gateway_preparation_read(context):
        preflight = request_context.preflight_gateway_conversation(request_context.GatewayConversationLoadRequest(
            context.agent, context.request, context.request_id, prompt, context.on_chunk, defer_activity=True,
        ))
    _require_gateway_conversation_ready(context.request, preflight)
    # Implicit threads can be remapped; workspace receipts require their own fresh validation.
    # Reuse only a pinned ordinary identity (or the absence of a conversation).
    from .workspace_scope import GATEWAY_WORKSPACE_RECEIPT_KEY

    spec = context.request.get("conversation")
    explicit = isinstance(spec, dict) and str(spec.get("thread_id") or "").strip() == preflight.thread_id
    if (isinstance(context, request_context.GatewayAskRunContext) and (not isinstance(spec, dict) or explicit)
            and not context.request.keys() & {"workspace", GATEWAY_WORKSPACE_RECEIPT_KEY,
                                              request_context.MANAGED_BUSINESS_INGRESS_KEY, "active_turn_recovery"}):
        context = fast_replace(context, resolved_preflight=preflight)
    from ..conversation.compact_request_budget import compact_wait_notice

    with (compact_wait_notice(context.on_chunk), capture_selected_model_read() as captured,
          selected_model_scope(context.agent, thread_id=preflight.thread_id)):
        model = captured[0] if captured else None
        if park:
            return (yield from _run_gateway_ask_with_model_steps(context, captured=model))
        return _run_gateway_ask_with_model(context, captured=model)


# LLM: 原模型快照覆盖排队；首次只加载Compact来源，完整准备后先压缩再选模，发送拒绝沿新上下文回退；重复执行不重新决策。
# 没有会话来源（未绑定 thread 的请求）时不安装恢复宿主，与 overflow 入口的同一判定保持一致。
# 函数用途: 在真实会话车道获取前后记时，取得执行权后冻结来源，在原安全点压缩和选模。
def _run_gateway_ask_with_model(context: request_context.GatewayAskRunContext, *, captured=None):
    return finish_immediate_steps(_run_gateway_ask_with_model_steps(context, captured=captured, park=False))


def _run_gateway_ask_with_model_steps(context: request_context.GatewayAskRunContext, *, captured=None, park=True):

    request = context.request
    if request.get(request_space.REQUEST_SPACE_KEY) is not None:
        raise request_space.RetiredRequestSpaceError(
            started=request_binding.gateway_request_is_active_turn_recovery(request, context.request_id))
    prompt = str(request.get("prompt") or request.get("goal") or "").strip()
    if not prompt:
        raise ValueError(_EMPTY_PROMPT_MESSAGE)
    load_request = request_context.GatewayConversationLoadRequest(
        context.agent,
        request,
        context.request_id,
        prompt,
        context.on_chunk,
        defer_activity=True,
    )
    preflight = getattr(context, "resolved_preflight", None)
    if preflight is None:
        with _gateway_preparation_read(context):
            preflight = request_context.preflight_gateway_conversation(load_request)
    _require_gateway_conversation_ready(request, preflight)
    with request_binding.gateway_conversation_execution_lane(
        context,
        preflight.thread_id,
    ) as claim:
        request_binding.note_gateway_request_stage(context.request_path, request, "lock_acquired_at")
        # Reserve the thread before reading compact/history/task state.  A turn
        # queued behind another turn must see that prior turn's final transcript,
        # not the stale snapshot from the time it entered the Gateway.
        _conversation_prep_started = time.monotonic()
        observer = GatewayModelObservation(context, captured, claim)
        with observer.scope():
            try:
                try:
                    with _gateway_preparation_read(context):
                        conversation = request_context.gateway_conversation_context(
                            fast_replace(load_request, defer_compact=True, allow_history_defer=True))
                finally:
                    _record_gateway_stage(context.stages, "conversation_prep_ms", _conversation_prep_started)
                if isinstance(context.stages, dict):
                    prep_steps = getattr(conversation, "prep_steps_ms", None)
                    if isinstance(prep_steps, dict):
                        context.stages["conversation_prep_steps_ms"] = dict(prep_steps)
                _note_gateway_context_build(context, request, conversation)
                _require_gateway_conversation_ready(request, conversation)
                _require_gateway_history_coverage(context, conversation, deferred=True)
                _acknowledge_gateway_history_preparation(context, conversation)
                _configure_gateway_main_activity(context, conversation)
                if conversation.compact_generation > preflight.compact_generation:
                    _publish_gateway_compact_boundary(context.on_chunk, conversation.compact_generation)
                if park:
                    return (yield from _execute_gateway_conversation_turn_steps(context, prompt, conversation, observer=observer))
                return _execute_gateway_conversation_turn(context, prompt, conversation, observer=observer)
            except BaseException:
                observer.settle_preparation_failure()
                raise


# LLM: IC-R3-TIMELINE-STEPS：分项只从会话上下文对象的结构化属性读取（context_prep_steps_ms / compact_cache_hit），
#   总耗时取本段实测的 conversation_prep_ms；纯诊断，读取失败不影响执行。
# 函数用途: 把本次上下文构建分项登记到请求时间线。
def _note_gateway_context_build(context: request_context.GatewayAskRunContext, request: dict, conversation: object) -> None:
    try:
        stages = context.stages if isinstance(context.stages, dict) else {}
        request_timeline.note_context_build(
            context.request_id, conversation, stages.get("conversation_prep_ms"),
            attempt_id=str(request.get("execution_attempt_id") or ""),
        )
    except Exception:
        logger.debug("GATEWAY_REQUEST_TIMELINE context build unavailable", exc_info=True)


# LLM: 只累计本请求自己的落盘耗时（审计/终态前持久化），请求编号与执行尝试编号取自宿主请求记录。
# 函数用途: 把一次请求记录持久化耗时登记到时间线 db_write_ms。
def _note_gateway_db_write(context: dict, kind: str, started: float) -> None:
    request = context.get("request") if isinstance(context, dict) else None
    request_id = str(context.get("request_id") or "") if isinstance(context, dict) else ""
    if not isinstance(request, dict) or not request_id:
        return
    request_timeline.add_db_write(
        request_id, (time.monotonic() - started) * 1000.0, kind=kind,
        attempt_id=str(request.get("execution_attempt_id") or ""),
    )


# LLM: 终态响应交给 worker 落盘的时刻；终态记录持久化耗时 = terminal_visible - 本时刻（只在会写终态的出口调用）。
# 函数用途: 在请求时间线上标记终态交接点。
def _stamp_gateway_terminal_handoff(context: dict) -> None:
    request = context.get("request") if isinstance(context, dict) else None
    if isinstance(request, dict):
        request_timeline.stamp_handoff(str(context.get("request_id") or ""),
                                       attempt_id=str(request.get("execution_attempt_id") or ""))


# LLM: 只在取得会话执行车道后调用，绑定宿主解析的 owner/thread/task，普通客户端不扩展公开范围。
# 函数用途: 将富 TUI 前台接到同会话标量与公开过程流，后续任务晋升仍读原请求的结构化绑定。
def _configure_gateway_main_activity(context: request_context.GatewayAskRunContext, conversation: request_context.GatewayConversationContext) -> None:
    writer = context.on_chunk
    if not isinstance(writer, BufferedChunkStreamWriter) or not writer.rich_transcript or not conversation.thread_id:
        return

    progress_writer = None
    request_path = getattr(context, "request_path", None)
    if request_path is not None:
        progress_writer = partial(
            request_binding.record_gateway_request_progress, request_path, context.request,
            thread_id=conversation.thread_id,
            transition=request_binding.GatewayActiveTurnTransition(
                request_path, context.request_id, str(context.request.get("execution_attempt_id") or "")),
        )
    writer.main_activity_sink = GatewayMainActivitySink(
        context.agent, thread_id=conversation.thread_id, request_id=context.request_id, request=context.request,
        task_id=str(getattr(conversation.workspace_task, "task_id", "") or ""),
        progress_writer=progress_writer,
    )
    writer.transcript_sink = GatewayForegroundTranscriptSink(
        context.agent, thread_id=conversation.thread_id, request_id=context.request_id, request=context.request,
        task_id=str(getattr(conversation.workspace_task, "task_id", "") or ""),
    )


# LLM: 仅在车道内运行；observer只沿内部调用传入，恢复上下文须回到最终持久化；公共命令判据先于用户历史和模型。
#   模型回合正常返回后先做决策实验收尾（补写实际工具用量、apply 授权内晋升检查），再持久化答复；收尾不改变结果。
#   开轮先发布待送达提示；收尾新晋升提示沿同一出口追加并并入当轮提交，不重发开轮提示，不捎带其它后台新提示。
#   用户消息落账成功后清零持续目标的空片计数（与 ChannelMessageRuntime.receive、CLI 入口同口径：保留熔断暂停原因）；
#   Goal 自动续跑片走后台 wake，不经过这里，所以不会被这次重置清零。改动同步 test_gateway_goal_fuse_reset.py。
# 函数用途: 配置流和审批；真实派工后短受理轮只发model final，系统命令/历史或派工失败不制造成功ack。
def _execute_gateway_conversation_turn(
    context: request_context.GatewayAskRunContext,
    prompt: str,
    conversation: request_context.GatewayConversationContext,
    *, observer=None,
):
    return finish_immediate_steps(_execute_gateway_conversation_turn_steps(context, prompt, conversation, observer=observer, park=False))


def _execute_gateway_conversation_turn_steps(
    context: request_context.GatewayAskRunContext,
    prompt: str,
    conversation: request_context.GatewayConversationContext,
    *, observer=None, park=True,
):
    request = context.request
    delegated_read_only = request_context.gateway_request_delegated_read_only(request)
    confirmed_workspace = _revalidate_gateway_execution_workspace(context, conversation)
    if confirmed_workspace is not None:
        _accepted_gateway_workspace_ref(context, confirmed_workspace, None)
    _set_gateway_identifier_redactions(
        context.on_chunk,
        request_history.gateway_identifier_redactions(context, conversation),
    )
    requested_level = request.get("verbose_level")
    # 请求覆盖仅配置本轮 writer，不能写回线程上的持久详细档位。
    level = requested_level if isinstance(requested_level, str) and requested_level in {"off", "on", "full", "stream"} else conversation.verbose_level
    _set_gateway_verbose_level(context.on_chunk, level, context.agent.config.im_stream_preview_max_chars,
                               timezone=context.agent.config.timezone)
    _configure_gateway_approval_session(context, conversation)
    try:
        persisted = request_history.append_gateway_conversation_message(
            context.agent,
            request,
            conversation,
            request_id=context.request_id,
            role="user",
            content=prompt,
            defer_index_pending=True,
            index_rows=context.index_rows,
        )
    except (OSError, sqlite3.Error, DataCorruptionError) as exc:
        # 索引在正常推进时有专用准备中信号；真正的读写故障保持旧调用方可识别的会话错误。
        # OSError 的完整文本可能包含个人文件路径，优先展示系统原因并在截取前脱敏。
        reason = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
        summary = sanitize_credentials(reason)[:160] or type(exc).__name__
        raise ConversationPersistenceError(
            f"首次模型调用前写入会话历史失败（{type(exc).__name__}，{summary}）。"
            "没有启动本轮模型或工具。请核对原请求的消息记录并修复存储后继续。"
        ) from exc
    if not persisted:
        raise ConversationPersistenceError(
            "首次模型调用前未确认会话消息写入，本轮模型和工具均未启动。"
            "请核对原请求的会话记录及存储状态后继续。"
        )
    if observer is not None and conversation.thread_id:

        thread = context.agent.conversation_store.threads.require(conversation.thread_id)
        observer(thread)
        if conversation.compact_source is not None:
            observer.compact_recovery = gateway_compact_recovery.prepare_gateway_compact_recovery(
                context, conversation, force=False, trigger_source=COMPACT_TRIGGER_PREFLIGHT,
                reload_checkpoint=partial(_load_refused_compact_checkpoint, context, prompt))
    if not delegated_read_only:
        reset_goal_progress_fuse(getattr(context.agent, "conversation_store", None), conversation.thread_id)
        if conversation.thread_id and not request.get("system_task") and request.get("source") != "plugin":
            from ..scheduler.monitor_attention import request_attention_flush
            request_attention_flush(context.agent)
    notices = _publish_gateway_host_notices(context, conversation)

    with _measure_gateway_stage(context.stages, "im_route_ms"):
        dispatched = None if delegated_read_only else im_task_routing.prepare_im_task_dispatch(context, conversation, prompt)
    if dispatched is not None:
        context.request["host_im_task_ack"] = {"task_id": dispatched.task_id, "status": dispatched.status}
        final_only = getattr(context.on_chunk, "set_final_only", None)
        if callable(final_only):
            final_only()
    timing_scope = (
        _ModelRequestStageTiming(attempt_id=context.request.get("execution_attempt_id", ""))
        if observer is not None and context.stages is not None else nullcontext()
    )
    with timing_scope as stage_timing:
        if stage_timing is not None:
            observer.model_request_stage_timing = stage_timing
        supply_prefix = ""
        if observer is not None and not delegated_read_only:
            observer.supply = foreground_supply(observer, conversation)
        try:
            if park:
                result, conversation = yield from _run_gateway_turn_with_conversation_compact_steps(
                    context, prompt, conversation, observer=observer,
                )
            else:
                result, conversation = _run_gateway_turn_with_conversation_compact(context, prompt, conversation, observer=observer)
        except ForegroundSupplyUnavailable as outage:
            result = outage.host_result()
        else:
            if observer is not None and observer.supply is not None:
                supply_prefix = observer.supply.prefix
    # 能力包宿主核验结论（核验账本的结构化事实）同一批发布、同一批随最终回复提交。
    promoted = queue_pack_verification_notice(context, conversation, result)
    promoted += _turn_tool_notices(context, conversation, notices + promoted)
    notices += _publish_gateway_host_notices(context, conversation, notices=promoted)
    return request_history.persist_gateway_assistant_result(
        context, conversation, result, host_notices=notices, supply_prefix=supply_prefix,
        defer_unfinished=context.defer_unfinished_assistant,
    )


# LLM: 只读；本轮工具经 queue_turn_host_notice 排的提示（details.turn_request_id 等于本请求编号），去掉本轮已发布的。
#   别的来源在回合中途排的提示不带本请求编号，照旧留给下一轮（HOST_NOTICES.md 第 3 节）。
# 函数用途: 挑出要并进收尾批次、随当轮回复一起显示的工具提示。
def _turn_tool_notices(
    context: request_context.GatewayAskRunContext,
    conversation: request_context.GatewayConversationContext,
    published: tuple[HostNotice, ...],
) -> tuple[HostNotice, ...]:
    store = getattr(context.agent, "conversation_store", None)
    seen = {notice.notice_id for notice in published}
    rows = turn_host_notices(store, conversation.thread_id, context.request_id) if store is not None else ()
    return tuple(notice for notice in rows if notice.notice_id not in seen)


def _queue_tool_policy_reset_notice(agent, store, thread_id) -> None:
    """管理员的审批文件坏了、已按最严的一档换新时，在他下一次说话的会话里告诉他一次。"""
    if not approval_mode.is_permission_admin(agent.home_paths):
        return
    kept_as = approval_mode.take_damaged_tool_policy_copy(agent.home_paths)
    if kept_as:
        queue_host_notice(store, thread_id, host_notice(
            "tool_policy", "reset_to_ask",
            f"你的工具审批设置文件坏了，已经另存为 {kept_as}；现在按最严的“每次询问”处理，"
            "以前关掉的工具名单也没有了。要改回来，请重新设置权限模式。"))


def _queue_records_lost_notice(agent, store, thread_id) -> None:
    """坏掉的运行记录换成新账以后，在这个人下一次说话的会话里告诉他一次。"""
    repo = agent.subagents.runtime_db
    kept_as = repo.records_lost()
    if kept_as and queue_host_notice(store, thread_id, host_notice(
        "runtime_db", "records_lost",
        f"你的运行记录文件坏了，已经另存为 {kept_as}；坏掉之前没做完的事不会自动重做，需要的话再说一遍。", dedupe_key=kept_as,
    )):
        repo.records_lost_told(kept_as)


# LLM: 开轮读取原队列，收尾只发布传入的新提示；不取走，最终回复提交才按编号消费，失败留下一轮。没有流也返回同批提示。
# 函数用途: 让开轮提示与收尾设置变化共用同一个前台流出口和最终交付批次。
def _publish_gateway_host_notices(
    context: request_context.GatewayAskRunContext,
    conversation: request_context.GatewayConversationContext,
    *, notices: tuple[HostNotice, ...] | None = None,
) -> tuple[HostNotice, ...]:
    if notices is None:
        store = getattr(context.agent, "conversation_store", None)
        if store is not None and conversation.thread_id:
            _queue_records_lost_notice(context.agent, store, conversation.thread_id)
            _queue_tool_policy_reset_notice(context.agent, store, conversation.thread_id)
        notices = pending_host_notices(store, conversation.thread_id) if store is not None and conversation.thread_id else ()
    if notices and isinstance(context.on_chunk, BufferedChunkStreamWriter):
        write_host_notice_events(context.on_chunk, notices)
    return notices


# LLM: Approval scope must match the same canonical execution cwd passed to model/tool execution.
# Missing owner, thread, or cwd disables reuse; the mode provider is bound to the same authenticated owner, never model arguments.
# 函数用途: 在模型开始前绑定“本会话允许”的生命周期和本用户自主模式，支持当前精确审批原地续跑。
def _configure_gateway_approval_session(
    context: request_context.GatewayAskRunContext,
    conversation: request_context.GatewayConversationContext,
) -> None:


    if isinstance(context.on_chunk, BufferedChunkStreamWriter):
        context.on_chunk.approval_mode_decision_provider = functools.partial(approval_mode.autonomous_tool_decision, context.agent)
    configure = getattr(context.on_chunk, "configure_approval_session", None)
    if not callable(configure):
        return
    scope = conversation.scope
    owner_id = str(getattr(scope, "owner_id", "") or "").strip()
    conversation_id = str(getattr(scope, "channel_conversation_id", "") or "").strip()
    execution_cwd = (
        str(conversation.workspace_task.task_path or "").strip()
        if conversation.workspace_task is not None
        else str(conversation.cwd or "").strip()
    )
    config = getattr(context.agent, "config", None)
    if not owner_id or not conversation.thread_id or not execution_cwd:
        return

    # LLM: Thread-local run workspace changes only through canonical task promotion; resolving
    # here avoids freezing the pre-promotion owner home into the whole session approval key.
    # 函数用途: 每次审批时用当前工具实际工作的任务目录生成精确作用域。
    def current_scope() -> str:
        return tool_approval_session_scope(
            owner_id=owner_id,
            thread_id=conversation.thread_id,
            conversation_id=conversation_id,
            cwd=_gateway_approval_runtime_cwd(context.agent, execution_cwd),
            access_mode=getattr(config, "access_mode", ""),
            path_access_mode=getattr(config, "path_access_mode", ""),
        )


    # 函数用途: 用户在面板选"长期允许"后，把这类操作记进本用户策略文件（唯一权威），下次同类调用不再询问。
    def remember_grant(grant_key: str) -> None:
        operation_grants.record_owner_operation_grant(context.agent.home_paths, grant_key, source="gateway_stream_approval")

    configure(
        agent_tool_approval_session_cache(context.agent),
        current_scope,
        remember_grant,
    )


# LLM: Tool execution and approval must observe the same thread-local promoted workspace. The
# immutable run attributes are a secondary source; the resolved conversation cwd is fallback only.
# 函数用途: 取得当前工具调用真正使用的任务目录，解决首轮建任务后审批作用域前后不一致。
def _gateway_approval_runtime_cwd(agent: object, fallback: str) -> str:
    current_workspace = str(getattr(agent, "_current_run_task_workspace", "") or "").strip()
    if current_workspace:
        return current_workspace
    params = getattr(agent, "_current_run_params", None)
    attributes = getattr(params, "task_attributes", None)
    if isinstance(attributes, dict):
        runtime_cwd = str(attributes.get(CONVERSATION_EXECUTION_CWD_ATTR) or "").strip()
        if runtime_cwd:
            return runtime_cwd
    return str(fallback or "").strip()


@dataclass
class _GatewayCompactProgressCursor:
    """只观察本请求工具账新增后缀；旧投影、重放和未知副作用不能给恢复计数续命。"""
    archive_count: int = 0
    boundary: tuple[str, ...] | None = None
    attempt_id: str = ''

    def advance(self, records, *, authority, request_id):
        from ..conversation.compact_tool_identity import compact_tool_ref_key

        attempt = str(authority.get('attempt_id') or '')
        fresh_attempt = bool(attempt and attempt != self.attempt_id)
        self.attempt_id = attempt
        if not isinstance(records, (list, tuple)) or not records:
            return False
        prior_count = self.archive_count
        stable_prefix = (not prior_count or
            (len(records) >= prior_count and self.boundary is not None
             and compact_tool_ref_key(records[prior_count - 1]) == self.boundary))
        self.archive_count = len(records)
        self.boundary = compact_tool_ref_key(records[-1])
        if not stable_prefix or not fresh_attempt:
            return False
        run_id = str(authority.get('run_id') or '')
        progressed = False
        unsafe_outcome = False
        for index in range(prior_count, len(records)):
            record = records[index]
            if not isinstance(record, dict):
                continue
            key = compact_tool_ref_key(record)
            if key is None or key[:2] != (run_id, attempt) or not run_id:
                continue
            if (record.get('conversation_request_id') != request_id
                    or record.get('request_id') not in (None, '', request_id)):
                continue
            if (record.get('effect_outcome') == 'unknown' or record.get('tool_operation_status') == 'unknown'):
                unsafe_outcome = True
            if (record.get('ok') is not True or record.get('handler_executed') is not True
                    or record.get('tool_operation_replayed') is True
                    or record.get('effect_outcome') in ('unknown', 'running')
                    or record.get('tool_operation_status', 'succeeded') != 'succeeded'):
                continue
            progressed = True
        return progressed and not unsafe_outcome


# 同一Gateway请求可跨多个provider切片；恢复仍沿原Compact链与容量门，已收敛的临时视图若再次溢出立即停止。
# 只限制连续无确认工具进展的恢复，不把健康任务的总切片数当失败；完整归档仍掌握副作用事实，原拒绝记忆保留，审批不继承。
# 与后台共用携带 reducer；真实工具循环已按原身份释放 mailbox，这里只按释放ID排除插话并携带原IR。
# 展示callback同步更新本turn局部值及当前宿主参数；新请求重置，失效None与已评估事实阻止额外决策。
# 能力推荐的结构化观测另走 observer，只追加到本请求记录，不改展示回调的语义；实验对照记录由同一出口拆出另写。
# 有宿主时transcript延迟到完整恢复输入就绪后提交；成功材料从同次run回传，后续overflow/最终持久化不复活旧上下文。
# Bot在同一请求共享预算和私有目录墙，覆盖并行工具及Compact重试，不以工具轮数冒充调用数。
# 函数用途: 在同一用户回合内处理上下文超限，正式压缩旧会话或本轮工具历史后继续执行。
def _run_gateway_turn_with_conversation_compact(
    context: request_context.GatewayAskRunContext,
    prompt: str,
    conversation: request_context.GatewayConversationContext,
    *, observer=None,
) -> tuple[object, request_context.GatewayConversationContext]:
    return finish_immediate_steps(_run_gateway_turn_with_conversation_compact_steps(context, prompt, conversation, observer=observer, park=False))


def _run_gateway_turn_with_conversation_compact_steps(
    context: request_context.GatewayAskRunContext,
    prompt: str,
    conversation: request_context.GatewayConversationContext,
    *, observer=None, park=True,
):
    """Compact the authoritative thread inline and retry the same user turn."""
    def run_model_turn(run_params):
        if not getattr(run_params, "delegated_read_only", False):
            if park:
                return (yield from context.agent.run_steps(prompt, params=run_params))
            return context.agent.run(prompt, params=run_params)

        with delegated_read_only_scope(True):
            if park:
                return (yield from context.agent.run_steps(prompt, params=run_params))
            return context.agent.run(prompt, params=run_params)

    recorded = _recorded_final_result(context, conversation, prompt)
    if recorded is not None:
        return recorded, conversation
    request = context.request
    current = conversation
    carried_archive_tool_calls = _gateway_recovered_active_turn_tool_calls(context)
    proof = _RestartProof()
    check_receipt = _recover_gateway_active_turn_authority(
        context, carried_archive_tool_calls, conversation, proof,
    )
    if check_receipt:
        result = yield from _explain_missing_receipt_steps(context, conversation, prompt, park=park)
        return result, conversation
    carried_active_turn_user_inputs = _gateway_recovered_active_turn_user_inputs(context)
    native_compact_carry = None
    runtime_rejected_actions: list[dict[str, str]] = []
    capability_presentation = None
    presentation_evaluated = False
    bot_guard = None
    delegable_scope = None
    workspace_ref = None
    stage_timing = getattr(observer, "model_request_stage_timing", None)

    # LLM: 回调只由原运行/Compact同步调用；不持久化或改活快照，清旧值后仍保留本turn已评估事实。
    # 函数用途: 在当前请求内保存真实采用结果，让压缩和后续重试使用同一展示或基础面。
    def retain_presentation(value) -> None:
        nonlocal capability_presentation, presentation_evaluated
        capability_presentation, presentation_evaluated = value, True
        run_params.capability_presentation = value
        run_params.capability_presentation_evaluated = True


    baseline = [row for row in carried_archive_tool_calls if not row.get(CARRIED_RUNTIME_ONLY_FIELD)]
    progress = _GatewayCompactProgressCursor(len(baseline), compact_tool_ref_key(baseline[-1]) if baseline else None)
    consecutive_no_progress = 0
    last_trigger_source = ''
    while consecutive_no_progress < 8:
        run_params = _gateway_run_params(
            _GatewayRunParamsRequest(
                request,
                context,
                current,
                prompt,
                tuple(carried_archive_tool_calls),
                tuple(carried_active_turn_user_inputs),
                delegable_scope=delegable_scope,
                workspace_ref=workspace_ref,
            )
        )
        if proof.predecessor and run_params.restart_recovery:
            bound_attempt_id = request_binding.gateway_runtime_authority(request, context.request_id).get("attempt_id")
            # Compact 真正绑定过新的本轮执行后，继续从那一代继承防重记录。
            if bound_attempt_id and bound_attempt_id != proof.predecessor[1]:
                proof.predecessor = (bound_attempt_id, bound_attempt_id)
            run_params.restart_predecessor = proof.predecessor
        if proof.verified_writes:
            run_params.inject.append(
                "重启时以下 write_file 调用结果未知，不能重做：" + "、".join(proof.verified_writes)
                + "。宿主已只读核对原操作的原子发布记录和目标文件，确认已生效。"
                "如后续任务依赖具体内容，请先用 read_file 核对再继续其余步骤。"
            )
        delegable_scope = run_params.delegable_scope
        workspace_ref = run_params.workspace_ref
        run_params.runtime_rejected_actions = runtime_rejected_actions
        run_params.native_compact_carry = native_compact_carry
        run_params.conversation_turn_id = context.request_id
        run_params.capability_presentation = capability_presentation
        run_params.capability_presentation_evaluated = presentation_evaluated
        run_params.capability_presentation_turn_id = str(request.get("execution_attempt_id") or context.request_id)
        run_params.capability_presentation_callback = retain_presentation
        run_params.capability_presentation_observer = partial(
            request_binding.record_capability_presentation_observation, context)

        if isinstance(run_params, _BotGatewayRunParams) and bot_guard is None:
            bot_guard = BotExecutionGuard(run_params.bot_execution_policy, carried_archive_tool_calls)
        _run_started = time.monotonic()

        if stage_timing is not None:
            stage_timing.bind(context.agent, run_params.stages, request_id=run_params.request_id)
        try:
            with bot_execution_scope(context.agent, bot_guard):
                result = yield from run_model_turn(run_params)
        except ConversationCompactCircuitOpenError as circuit_err:
            trigger = str(getattr(run_params, "compact_trigger_source", "") or "")
            if trigger in ("", COMPACT_TRIGGER_PREFLIGHT):
                logging.getLogger(__name__).warning("Preflight compact circuit open, proceeding with degrade_without_compact: %s", circuit_err)
                if observer is not None:
                    observer.compact_recovery = None
                run_params.native_compact_carry = None
                with bot_execution_scope(context.agent, bot_guard):
                    result = yield from run_model_turn(run_params)
            else:
                raise
        if observer is not None and observer.compact_recovery is not None and observer.compact_recovery.committed:
            current = observer.compact_recovery.host_state
        _record_gateway_stage(context.stages, "run_ms", _run_started)
        if str(getattr(result, "runtime_status", "") or "").strip().lower() != "context_overflow":
            return result, current
        recovery = getattr(observer, 'compact_recovery', None) if observer is not None else None
        if recovery is not None and getattr(recovery, 'degraded', False):
            raise local_compact_recovery_exhausted(
                capacity=recovery.degraded_capacity, recovery_facts=recovery.degraded_recovery_facts)
        made_progress = progress.advance(getattr(result, 'archive_tool_calls', None),
            authority=request_binding.gateway_runtime_authority(context.request, context.request_id),
            request_id=context.request_id)

        native_compact_carry = native_compact_carry_from_result(result)
        released_input_ids = native_compact_carry.released_input_ids if native_compact_carry is not None else ()
        run_params.native_compact_carry = native_compact_carry
        carried_archive_tool_calls, carried_active_turn_user_inputs = compact_overflow_carry(
            carried_archive_tool_calls=carried_archive_tool_calls,
            carried_active_turn_user_inputs=carried_active_turn_user_inputs,
            result_archive_tool_calls=getattr(result, "archive_tool_calls", None),
            result_active_turn_user_inputs=getattr(result, "active_turn_user_inputs", None),
            released_input_ids=released_input_ids,
        )
        # 溢出结果的 runtime_source 就是结构化触发来源（preflight / provider_error / tool_context_overflow）。
        run_params.compact_trigger_source = str(getattr(result, "runtime_source", "") or "")
        last_trigger_source = run_params.compact_trigger_source
        try:
            current = _gateway_compact_overflowing_turn(
                context,
                prompt,
                current,
                run_params,
                carried_archive_tool_calls,
                observer=observer,
                made_progress=made_progress,
            )
        except ConversationCompactCircuitOpenError as circuit_err:
            if run_params.compact_trigger_source == COMPACT_TRIGGER_PREFLIGHT:
                logging.getLogger(__name__).warning("Preflight compact circuit open during overflow, proceeding with degrade_without_compact: %s", circuit_err)
                return result, current
            raise
        consecutive_no_progress = 0 if made_progress else consecutive_no_progress + 1

    raise ConversationCompactError(
        f"同一请求连续{consecutive_no_progress}次上下文恢复没有确认的新工具执行进展，仍无法安全继续；"
        f"最后触发来源={last_trigger_source or 'unknown'}。原历史、已提交检查点与工具记录保留。"
        "之前的操作可能已生效，不得原样重发或重放。",
        code="COMPACT_RECOVERY_EXHAUSTED",
    )


# 对已确认拒绝的重建沿用原会话就绪与历史覆盖检查。
def _load_refused_compact_checkpoint(context, prompt):
    load = request_context.GatewayConversationLoadRequest(context.agent, context.request, context.request_id,
                                                         prompt, context.on_chunk, defer_compact=True)
    current = request_context.gateway_conversation_context(load)
    _require_gateway_conversation_ready(context.request, current)
    _require_gateway_history_coverage(context, current, deferred=False)
    return current


# LLM: 有宿主时transcript或活动工具都只刷新来源，下一真实render/select才计量和CAS；无宿主不能粗估压活动归档。
# 每次overflow清前一恢复载体，不借持久结果重建展示选择；唯一产品调用方始终提供observer。
# 触发来源从 run_params.compact_trigger_source（调用方按溢出结果的 runtime_source 写入）透传给恢复宿主。
# LLM: soft preflight不等同provider硬溢出；降级由共享恢复分类器执行，不能在Gateway裸重放已执行工具。
#   只用 _GatewayCompactProgressCursor 的 made_progress 判断本片进展，未提交预检再次溢出且无进展时须强制裁决。
# 函数用途: 按真实触发来源安装同轮恢复，缺来源时停止，摘要瞬断交给共享两级续跑。
def _gateway_compact_overflowing_turn(
    context: request_context.GatewayAskRunContext,
    prompt: str,
    current: request_context.GatewayConversationContext,
    run_params: RunParams,
    carried_archive_tool_calls: list[dict[str, object]],
    *, observer=None, made_progress: bool = False,
) -> request_context.GatewayConversationContext:
    request = context.request
    prior_uncommitted = bool(
        observer is not None
        and observer.compact_recovery is not None
        and observer.compact_recovery.consumed
        and not observer.compact_recovery.committed
        and not made_progress
    )
    if observer is not None:
        observer.compact_recovery = None
    load = build_gateway_compact_load_request(context, prompt, run_params, carried_archive_tool_calls)
    defer_compact = observer is not None
    force_compact = observer is None
    effective_load = replace(load, defer_compact=defer_compact)
    refreshed = request_context.gateway_conversation_context(
        effective_load, force_compact=force_compact,
    )
    _require_gateway_conversation_ready(request, refreshed)
    for attempt in range(3):
        progress = refreshed.history_repair_progress
        if not progress or progress.get("verified_read_only"):
            break
        cause = progress.get("history_repair_cause") or ""
        if cause != "canonical_history_changed" and not _gateway_history_can_wait(progress):
            break
        from ..concurrency.interrupt import wait_interruptibly

        wait_interruptibly(0.05 * (attempt + 1))
        refreshed = request_context.gateway_conversation_context(
            effective_load, force_compact=force_compact,
        )
        _require_gateway_conversation_ready(request, refreshed)
    _require_gateway_history_coverage(context, refreshed, deferred=False)
    if (observer is not None and refreshed.compact_source is not None
            and (refreshed.compact_source.messages or carried_archive_tool_calls or run_params.native_compact_carry is not None)):
        from ..gateway_compact_recovery import prepare_gateway_compact_recovery

        observer.compact_recovery = prepare_gateway_compact_recovery(
            context, refreshed, trigger_source=str(getattr(run_params, "compact_trigger_source", "") or ""),
            reload_checkpoint=partial(_load_refused_compact_checkpoint, context, prompt),
            force=prior_uncommitted or str(getattr(run_params, "compact_trigger_source", "") or "") != COMPACT_TRIGGER_PREFLIGHT,
        )
        return refreshed
    if refreshed.compact_generation > current.compact_generation:
        _publish_gateway_compact_boundary(context.on_chunk, refreshed.compact_generation)
        return refreshed
    from ..conversation.compact_guard import ConversationCompactError

    raise ConversationCompactError(
        "上下文恢复没有可提交的新摘要来源或推进的检查点；当前容量未获释放，原记录保留。"
        "之前的操作可能已生效，请不要重复提交。",
        code="COMPACT_SOURCE_EMPTY",
    )


# LLM: A reclaimed Gateway request is the same active turn, not a new turn. Restore only exact
# owner-local rows carrying its structured conversation_request_id, and resolve that owner root
# through the shared low-layer user_space helper rather than importing agent-core. Never rebuild
# progress from assistant prose, scan child workspaces, or silently replay a corrupt index.
# 函数用途: Gateway 崩溃重排后恢复本轮已执行工具，避免模型重建 Todo、重复派工或重做写操作。
def _gateway_recovered_active_turn_tool_calls(
    context: request_context.GatewayAskRunContext,
) -> list[dict[str, object]]:
    if not request_binding.gateway_request_is_active_turn_recovery(context.request, context.request_id):
        return []
    from ..common.tool_output_paths import tool_output_root
    from ..memory_archive.compact_tool_output_refs import carried_tool_call_records
    from ..user_space.runtime_paths import runtime_owner_root

    try:
        owner = runtime_owner_root(context.agent).expanduser().resolve()
        roots = [owner]
        authority = request_binding.gateway_runtime_authority(context.request, context.request_id)
        binding = context.request.get("conversation_runtime")
        if isinstance(binding, dict) and binding.get("request_id") == context.request_id:
            if (binding.get("task_id") and binding.get("task_path")
                    and (not authority or binding["task_id"] == authority["task_id"])):
                roots.append(Path(binding["task_path"]) / "work")
        params = getattr(context.agent, "_current_run_params", None)
        if getattr(params, "request_id", None) == context.request_id:
            attrs = getattr(params, "task_attributes", None) or {}
            if not isinstance(attrs, dict):
                raise ValueError("invalid_recovered_tool_scope")
            workspace = attrs.get("run_workspace") or {}
            if isinstance(workspace, dict) and workspace.get("work_dir"):
                roots.append(Path(workspace["work_dir"]))
            if attrs.get("runtime_tool_output_archive_root"):
                roots.append(Path(attrs["runtime_tool_output_archive_root"]))
        roots = list(dict.fromkeys(root.expanduser().resolve() for root in roots))
        if any(not root.is_relative_to(owner) for root in roots):
            raise ValueError("recovered_tool_source_outside_owner")
        # 未创建的候选沿原隐式空索引语义；实际操作是否缺证仍由后续 RuntimeDB 核验。
        indices = tuple(tool_output_root(root) / "index.jsonl" for root in roots)
        return carried_tool_call_records(
            owner,
            {"conversation_request_id": context.request_id},
            index_paths=tuple(path for path in indices if path.exists()),
        )
    except (OSError, RuntimeError, ValueError) as exc:
        raise ConversationPersistenceError(
            "当前回合的工具历史无法可靠恢复，已停止自动重放，请稍后重试"
        ) from exc


# LLM: 只给同一回合的重跑用。模型看过的补充消息已经记成消费，不会再被认领；它的回答却随上一次执行一起没了，
#   不带回来，重跑就只答第一句。和压缩续跑用同一种携带包，编号、来源标记和图片引用不变。
# 函数用途: 取回上一次执行时已经并进这一轮的补充消息。
def _gateway_recovered_active_turn_user_inputs(
    context: request_context.GatewayAskRunContext,
) -> list[dict[str, object]]:
    from ..conversation.active_turn_input import consumed_guidance_packets

    return consumed_guidance_packets(_recovered_interjections(context))


# 函数用途: 列出重跑的这一轮上次已经看过的补充消息；不是重跑就没有。
def _recovered_interjections(context: request_context.GatewayAskRunContext) -> list:
    if not request_binding.gateway_request_is_active_turn_recovery(context.request, context.request_id):
        return []
    return context.agent.conversation_store.guidance.recovery.consumed_in_turn(context.request_id)


def verify_interrupted_writes(context, conversation, repo, binding, facts) -> list[str]:
    from ..runtime_db.managed_operation_store import publication_stamp
    from ..runtime_db.repository import confirm_publications
    from .restart_receipt import publication_checker

    request = context.request
    if (request_context.gateway_request_delegated_read_only(request) or request.get("host_im_task_ack")
            or request.get("system_task") or request.get("source") == "plugin"
            or (request.get("metadata") or {}).get("plugin_execution_policy")):
        return []
    agent = context.agent
    check = publication_checker(agent, binding, publication_stamp)
    if check is None:
        return []

    rid = context.request_id
    transition = request_binding.GatewayActiveTurnTransition(context.request_path, rid, request["execution_attempt_id"])
    with transition.scope("reserve") as row:
        if (row.get("tool_stop_fence") or row.get("runtime_authority") != binding
                or not row.get("request_fingerprint")
                or recovery_module.validated_gateway_request_fingerprint(row, rid) != request.get("request_fingerprint")
                or any(row.get(key) != request.get(key) for key in (
                    "lease_epoch", "lease_owner", "lease_process_identity", "conversation_claim", "active_turn_recovery",
                ))):
            raise InterruptedError("原请求已停止或换代，不能接管。")
        return confirm_publications(repo, binding, agent.home_paths.owner_id, conversation.thread_id, facts, check)


# LLM: 一个请求在会话里只有一条"已完成的最终回答"，它写进会话就是这一轮的结论，运行库此前已经收尾，只差写终态。断在这中间时
#   直接拿它收尾，不再调模型、不重做工具：重跑出来的第二份回答进不了会话（history_ledger.matches），用户重开窗口就看不到。
#   子代理的结果照常另起一条回来。最近的消息里找不到就按原路重跑。
# 函数用途: 重启后接手的回合，取回上次已经写进会话的最终回答；没有就返回 None。
def _recorded_final_result(context, conversation, prompt):
    from ..core import AgentRunResult

    if not (request_binding.gateway_request_is_active_turn_recovery(context.request, context.request_id)
            and conversation.thread_id):
        return None
    for row in reversed(context.agent.conversation_store.messages.recent(conversation.thread_id)):
        facts = row.metadata
        if (row.role == "assistant" and facts.get("gateway_request_id") == context.request_id
                and facts.get("assistant_part_id") == "final" and facts.get("turn_end_reason") == "completed"):
            return AgentRunResult(
                prompt, row.content, "host", 0, runtime_source="gateway_recorded_answer",
                delivery_artifacts=facts.get("delivery_artifacts"),
                operation_verification=facts.get("operation_verification"),
            )
    return None


def _explain_missing_receipt_steps(context, conversation, prompt, *, park):
    """沿当前会话和模型解释已保存的事实；即使模型提出调用，也没有工具、重放、派工或释放旧执行权的出口。"""
    from ..conversation.auxiliary_model_call import (
        AuxiliaryModelCallRequest,
        auxiliary_outer_wall_limits,
        generate_auxiliary_model_response,
        park_auxiliary_call_steps,
    )
    from ..core import AgentRunResult

    rid = context.request_id
    binding = request_binding.gateway_runtime_authority(context.request, rid)
    transport = context.request["execution_attempt_id"]
    transition = request_binding.GatewayActiveTurnTransition(context.request_path, rid, transport)

    def check_claim():
        # 与正常入口用同一请求事务。只在原车道提交模型与接收文本，不持锁等待。
        with transition.scope("reserve") as row:
            if (row.get("tool_stop_fence") or row.get("runtime_authority") != binding
                    or row.get("lease_epoch") != context.request.get("lease_epoch")
                    or row.get("lease_owner") != context.request.get("lease_owner")
                    or row.get("conversation_claim") != context.request.get("conversation_claim")):
                raise InterruptedError("服务重启后的核对已停止。")

    check_claim()
    repo = context.agent.subagents.runtime_db
    operations = repo.unsettled_attempt_operations(binding["attempt_id"])
    later = [packet["text"] for packet in _gateway_recovered_active_turn_user_inputs(context)]
    request = AuxiliaryModelCallRequest(
        context.agent, json.dumps({
            "原请求": prompt, "做的过程中又补充的消息": later, "已保存摘要": conversation.compact_summary,
            "正在核对的操作": [{"工具": item["operation_type"], "调用": item["operation_id"]} for item in operations],
        }, ensure_ascii=False),
        system_instruction="服务重启时上一步结果未知，不能假设成功或失败。你可以核对已保存的信息。"
                           "补充的消息和原请求同样算数，还没办的要一起说明。"
                           "不可重做、调用工具或派工。此处没有可用的只读凭据。只说明进度和需要用户决定的事项，不要让用户输入命令。",
        request_id=rid, thread_id=conversation.thread_id, task_id=binding["task_id"],
        run_id=binding["run_id"], attempt_id=transport, purpose="gateway_restart_check",
    )
    if park:
        timeout, bounded = auxiliary_outer_wall_limits(context.agent)
        reply = yield from park_auxiliary_call_steps(
            "restart-check:" + transport, partial(generate_auxiliary_model_response, request),
            agent=context.agent, timeout=timeout, has_deadline=bounded,
        )
    else:
        reply = generate_auxiliary_model_response(request)
    check_claim()
    text = "服务重启时，上一步的结果未知。我没有重复操作。"
    if (reply.runtime_status == "ok" and not reply.tool_use_blocks and not reply.truncated
            and not reply.tool_protocol_violations and reply.text.strip()):
        text += "\n" + reply.text.strip()
    else:
        text += "目前没有足够的记录确认是否生效，已暂停。"
    return AgentRunResult(prompt, text, reply.backend, 0, runtime_source="gateway_restart_check")


# LLM: The transport marker only identifies the reclaimed request. RuntimeDB independently proves
# exact task+run ownership and complete terminal operation records before releasing UNKNOWN. Keep
# this bridge before agent.run so generic authority binding remains fail-closed for every other case.
#   New requests carry actual DB identity, distinct from the conversation display binding;
# RuntimeDB also reconciles a provably dead current runner for this exact owner/run only.
# 函数用途: 按真实执行绑定核对原回合工具与进程死亡；结果未确认时返回专用错误，不猜身份或放宽 UNKNOWN。
def _recover_gateway_active_turn_authority(
    context: request_context.GatewayAskRunContext,
    carried_archive_tool_calls: list[dict[str, object]],
    conversation=None,
    proof: _RestartProof | None = None,
) -> bool | None:
    if not request_binding.gateway_request_is_active_turn_recovery(context.request, context.request_id):
        return None
    repo = getattr(getattr(context.agent, "subagents", None), "runtime_db", None)
    recover = getattr(repo, "recover_recorded_active_turn_attempt", None)
    if not callable(recover):
        if _restart_recovery(context.request) and context.request.get("runtime_authority"):
            raise ConversationPersistenceError("找不到原操作记录，已暂停，不会重复操作。")
        return None
    runtime = request_binding.gateway_runtime_authority(context.request, context.request_id)
    restart_binding = runtime if _restart_recovery(context.request) else None
    if not runtime:
        # 旧请求只沿用其原有精确 task+request 证明，不能按最新 run 或展示路径猜另一个执行。
        runtime = context.request.get("conversation_runtime")
    runtime = runtime if isinstance(runtime, dict) else {}
    task_id = str(runtime.get("task_id") or "").strip()
    operation_facts: dict[str, dict[str, str]] = {}
    for record in carried_archive_tool_calls:
        operation_id = str(record.get("operation_id") or "").strip()
        if not operation_id:
            continue
        facts = {
            "status": str(record.get("tool_operation_status") or "").strip(),
            "operation_type": str(record.get("tool") or "").strip(),
        }
        previous = operation_facts.get(operation_id)
        if previous is not None and previous != facts:
            raise ConversationPersistenceError("当前回合工具记录互相冲突，已停止自动续跑")
        operation_facts[operation_id] = facts
    if restart_binding and conversation is not None:
        if recovery_module.restart_needs_receipt_check(context, conversation, repo, restart_binding, operation_facts):
            verified = verify_interrupted_writes(context, conversation, repo, restart_binding, operation_facts)
            if not verified or recovery_module.restart_needs_receipt_check(
                context, conversation, repo, restart_binding, operation_facts,
            ):
                # 无法自证的操作保留原账；核对分支不能接手旧执行。
                return True
            if proof is not None:
                proof.verified_writes.extend(verified)
    result = recover(
        task_id=task_id,
        run_id=str(runtime.get("run_id") or context.request_id),
        recorded_operation_facts=operation_facts,
        operator="gateway-active-turn-recovery",
        expected_attempt_id=str(runtime.get("attempt_id") or ""),
        expected_agent_run_id=str(runtime.get("agent_run_id") or ""),
    )
    recovery_status = str(result.get("status") or "")
    if recovery_status in {"recovered", "not_required"}:
        if proof is not None and restart_binding:
            original = restart_binding["attempt_id"]
            proof.predecessor = (result.get("attempt_id") or original, original)
        return None
    # 绑定过执行身份才会开工；绑定过又查不到是运行记录丢了，不能当成没有开始。
    if recovery_status == "absent" and not carried_archive_tool_calls and not context.request.get("runtime_authority"):
        return None
    # 诊断同时给出网关侧身份：发布绑定的执行代次、当前认领的执行代次与租约代次，配合 RuntimeDB 的 binding_mismatch
    # 能直接看出是哪一个 ID 变了（60-TUI w39 的回执只有 execution_binding_changed，无法区分）。
    result = {**result, "gateway_binding": _gateway_binding_diagnostics(context.request, runtime)}
    if result.get("reason") == "operation_outcome_uncertain":
        raise ActiveTurnOutcomeUncertainError(
            "上一轮操作结果未确认：" + json.dumps(result, ensure_ascii=False)
        )
    raise ConversationPersistenceError(
        "当前回合执行恢复未通过核对：" + json.dumps(result, ensure_ascii=False)
    )


# LLM: 只读请求上已有的结构化身份字段，不读正文、不改请求；缺字段按空值/None 原样报告，不猜测。
# 函数用途: 汇总恢复核对失败时网关侧的绑定身份（绑定时执行代次、当前执行代次、租约代次）。
def _gateway_binding_diagnostics(request: object, runtime: dict) -> dict[str, object]:
    request = request if isinstance(request, dict) else {}
    return {
        "bound_execution_attempt_id": str(runtime.get("gateway_execution_attempt_id") or ""),
        "current_execution_attempt_id": str(request.get("execution_attempt_id") or ""),
        "lease_epoch": request.get("lease_epoch"),
    }


# LLM: 标识替换仅作用于公开流；原生模型历史和运行权限仍读结构化身份，普通回调无需该能力。
# 函数用途: 把本轮内部编号的公开标签交给支持脱敏的输出端。
def _set_gateway_identifier_redactions(
    on_chunk: object,
    identifiers: tuple[tuple[object, str], ...],
) -> None:
    setter = getattr(on_chunk, "set_identifier_redactions", None)
    if callable(setter):
        setter(identifiers)


# LLM: verbose 和短窗口上限来自当前 owner 有效配置，只调用 writer 显式接口，不改变模型请求、工具正文或终态落账。
# 函数用途: 固定本轮可见过程档位及实际配置上限，投递端消费同一事件投影。
def _set_gateway_verbose_level(on_chunk: object, level: str, preview_max_chars: int, *, timezone: str = "") -> None:
    setter = getattr(on_chunk, "set_verbose_level", None)
    if callable(setter):
        setter(level, preview_max_chars=preview_max_chars, timezone=timezone)


# LLM: 是否续跑只认 request_binding 对 recovery 结构化标记的判定（含上一版已排队的旧形式），cause 原样取标记字段；
#   每个已认领请求只在创建 chunk writer 之后、执行本代之前调用一次，不读正文、不改变恢复核对和执行结果。
# 函数用途: 被 Gateway 重启或执行超时打断的回合在新进程里重新执行时，先在流里写一条续跑边界，供 TUI 收口上一代显示。
def _publish_gateway_turn_resumed(writer: BufferedChunkStreamWriter, request: dict, request_id: str) -> None:
    if not request_binding.gateway_request_is_active_turn_recovery(request, request_id):
        return
    marker = request.get("active_turn_recovery")
    options = {"silent": True} if isinstance(marker, dict) and marker.get("update_notice") is False else {}
    cause = str(marker.get("cause") or "") if isinstance(marker, dict) else ""
    display = "gateway_shutdown" if request.get("interruption_reason") == "gateway_shutdown" else cause
    writer.write_turn_resumed(display, **options)


def _acknowledge_gateway_history_preparation(context, conversation):
    request = context.request
    if not any(key in request for key in (
        "history_preparation_episode", "history_preparation_retry_count",
        "history_preparation_first_deferred_at",
    )):
        return

    from .paths import gateway_paths_from_root
    from .queue_service import GatewayClaim
    from .recovery import acknowledge_history_preparation
    from .request_errors import GatewayHistoryRecoveryProofUnavailable

    with _gateway_preparation_read(context):
        proof = request_history.verify_gateway_history_preparation(context.agent, request, conversation)
    claim = GatewayClaim(context.request_path, context.request_id, request.get("execution_attempt_id"),
                         request.get("lease_epoch"), request.get("lease_owner"))
    paths = gateway_paths_from_root(context.request_path.parent.parent.parent)
    if not acknowledge_history_preparation(paths, claim, proof=proof):
        raise GatewayHistoryRecoveryProofUnavailable(
            "会话历史已读，但原请求与执行租约未能确认准备完成。请核对原请求状态，模型和工具尚未开始。")


def _gateway_history_can_wait(progress):
    # 同库版本竞争时，即便通知队列已满，也可在预算内复核。只有业务前才能耐久回队补登记。
    return (progress.get("history_repair_enqueued")
            or progress.get("history_repair_cause") == progress.get("error_code") == request_context.HistoryLedgerChanged.error_code)


def _require_gateway_history_coverage(context, conversation, *, deferred):
    progress = conversation.history_repair_progress
    if not progress or progress.get("verified_read_only"):
        return
    from .request_errors import GatewayHistoryPreparationPending

    cause = progress.get("history_repair_cause") or "history_state_unreadable"
    if deferred and cause == "canonical_history_changed":
        raise GatewayHistoryPreparationPending(context.request, conversation.thread_id,
                                               {**progress, "preflight_reason": cause})
    if deferred and _gateway_history_can_wait(progress):
        raise GatewayHistoryPreparationPending(context.request, conversation.thread_id,
                                               {**progress, "preflight_reason": "background_repair_pending"})
    if deferred:
        raise ConversationPersistenceError(
            f"会话原文覆盖未核实（{cause}）。本轮用户消息、模型和工具尚未开始；请等待后台核验原线程后再试。")
    raise ConversationPersistenceError(
        f"原会话重新核验未完成（{cause}）。本轮已有的工具和模型记录保留；请核对原请求的结果，避免重复执行。")


# LLM: 声明 conversation 的请求必须拿到可读 canonical thread；加载失败不能降级成无历史的新对话。
# 函数用途: 在选模型和执行前检查会话上下文是否可靠可用。
def _require_gateway_conversation_ready(
    request: dict,
    conversation: request_context.GatewayConversationContext,
) -> None:
    if not isinstance(request.get("conversation"), dict):
        return
    if not conversation.thread_id or conversation.load_errors:
        raise ConversationPersistenceError("会话记录当前不可用，请稍后重试")


# LLM: 模型前统一 canonical task、RuntimeDB 身份与已冻结Compact view；active Goal无目录也要从原任务表验证thread后绑定。
# 函数用途: 构造精确运行参数，已发布的恢复身份优先，未发布时沿已经校验的活动任务或 Goal 绑定。
# LLM: 附件先按已解析owner校验，与引用合并到同次typed输入；attrs仅执行投影，跨owner/损坏不退化文本。
# 函数用途: 构造当前请求执行参数，并验证显式输入附件的归属与资源上限。
# 函数用途: 在原Gateway参数构造处接同一请求安全点，保留原执行选项和全部宿主事实。
# LLM: 原worker复验receipt后构造；深拷贝分离执行权威与attrs，exact读取根不继承shared例外。
# 函数用途: 冻结Bot原工具交集及目录写边界，不从模型attrs反推授权。
def _gateway_bot_execution_params(inputs, policy, attrs):
    from ..conversation.bot_tool_policy import bot_request_allowed_tools

    names = bot_request_allowed_tools(inputs.context.agent, inputs.request, inputs.conversation.thread_id, policy)
    frozen = deepcopy(policy)
    constraints = frozen["bot_execution_policy"]
    attrs = {**(attrs or {}), "bot_execution_policy": deepcopy(constraints),
             CONVERSATION_EXECUTION_CWD_ATTR: constraints["workspace_root"]}
    boundary = {"execution_cwd": constraints["workspace_root"],
        "effective_owner_scope_root": constraints["workspace_root"],
        "read_scope_mode": "exact", "allowed_read_roots": [constraints["workspace_root"]],
        "allowed_write_roots": [] if frozen["read_only_mode"] else [constraints["workspace_root"]]}
    return ([] if inputs.request.get("host_im_task_ack") else names), frozen, attrs, boundary


def _restart_recovery(request: dict) -> bool:
    """标记仅用于核对原操作和防重复，不取代原权限；租约到期不是重启。"""
    marker = request.get("active_turn_recovery")
    return (isinstance(marker, dict)
            and marker.get("cause") in ("gateway_restart", recovery_module.GATEWAY_SAFE_RESTART_CAUSE)
            and request_binding.gateway_request_is_active_turn_recovery(request, request.get("id", "")))


# LLM: 仅已核canonical owner/线程/代次的Bot策略可启用原快照交集；普通插件tool_names非空继续失败关闭。
# LLM: 离线/根/预算仅从已核receipt冻结为宿主参数；约束投影进attrs但不从模型attrs反授执行权。
# 函数用途: 在原worker参数接缝应用Bot工具与目录预算限制，不扩大handler或使用旧成员资格。
def _gateway_run_params(inputs: _GatewayRunParamsRequest) -> _GatewayRunParams:
    request = inputs.request
    context = inputs.context
    conversation = inputs.conversation
    delegated_read_only = request_context.gateway_request_delegated_read_only(request)
    attrs = _gateway_run_task_attributes(conversation, request, context.request_id)
    if isinstance(request.get("host_im_task_ack"), dict):
        attrs = {**(attrs or {}), "host_im_task_ack": dict(request["host_im_task_ack"])}
    if request.get("input_media"):
        from ..conversation.input_media import input_media_root, validate_input_media

        refs = validate_input_media(request["input_media"], root=input_media_root(context.agent),
                                    max_bytes=context.agent.config.input_media_max_bytes,
                                    max_files=context.agent.config.input_media_max_files)
        attrs = {**(attrs or {}), "input_media": list(refs)}
    task_id = str(request_binding.gateway_runtime_authority(request, context.request_id).get("task_id") or "")
    selected_task_id = str((attrs or {}).get("conversation_task_id") or "")
    goal = conversation.thread_goal or {}
    if not selected_task_id and goal.get("status") == "active":
        selected_task_id = str(goal.get("task_id") or "")
    if task_id and selected_task_id and task_id != selected_task_id:
        from .request_errors import ConversationTaskBindingError

        raise ConversationTaskBindingError("当前请求的执行身份与会话任务绑定不一致")
    task_id = task_id or selected_task_id
    if task_id and conversation.thread_id and not (attrs or {}).get("conversation_task_id"):
        from .request_errors import ConversationTaskBindingError

        link, error = context.agent.conversation_store.tasks.load_report(task_id)
        if error or (link is not None and link.thread_id != conversation.thread_id) or (selected_task_id and link is None):
            raise ConversationTaskBindingError("当前请求的原会话任务不可读或不属于本线程")
        if link is not None:
            attrs = {**(attrs or {}), "conversation_task_id": task_id}
    actor = _gateway_host_actor(context.agent, conversation, context.request_id)

    references = _gateway_message_references(request, conversation)

    injections = request_prompt.gateway_injections(request, conversation)
    quoted = quoted_context.quoted_context_facts(context.agent, request, conversation, references=references)
    if quoted:
        # 原引用身份先核验；正文只进入本轮易变输入，不进入属性、历史或固定前缀。
        injections.append(quoted_context.quoted_facts_text(quoted))
    injections.extend(filter(None, (quoted_context.interjected_quote_text(context.agent, entry)
                                    for entry in _recovered_interjections(context))))

    host_input = host_message_context.context_for_input(context.agent, actor, references, request.get('input_media') or ()) if actor is not None else None

    plugin_policy = (request.get("metadata") or {}).get("plugin_execution_policy")
    has_plugin_policy = isinstance(plugin_policy, dict) and plugin_policy.get("schema") == "plugin_execution_policy.v1"
    allowed_tools = [] if (request.get("host_im_task_ack") or request.get("source") == "plugin" or has_plugin_policy) else None
    bot_policy, boundary = None, None
    if request.get("source") == "plugin" or has_plugin_policy:
        if not has_plugin_policy or plugin_policy.get("network") is not False:
            raise RuntimeError("plugin request requires valid offline plugin_execution_policy.v1")
        if "bot_mode" in plugin_policy:
            allowed_tools, bot_policy, attrs, boundary = _gateway_bot_execution_params(inputs, plugin_policy, attrs)
        elif plugin_policy.get("tool_names"):
            raise RuntimeError("plugin chat request cannot enable tools on unrestricted worker")
    params_type = _BotGatewayRunParams if bot_policy is not None else _GatewayRunParams
    delegable_scope = inputs.delegable_scope
    if delegable_scope is None:
        delegable_scope = _gateway_delegable_scope(inputs, boundary, task_id)

    try:
        confirmed = _revalidate_gateway_execution_workspace(context, conversation)
        if confirmed is not None:
            workspace_ref = _accepted_gateway_workspace_ref(context, confirmed, boundary)
        else:
            workspace_ref = inputs.workspace_ref or _gateway_workspace_ref(inputs, boundary, delegable_scope)
    except workspace_scope.GatewayWorkspaceScopeError as error:
        # 此次检查已晚于历史写入，且恢复调用可能已有模型及工具效果。
        error.effect_outcome = "unknown"
        raise
    task_binding = request_binding.GatewayTaskBindingWriter(
        context.request_path, context.request_id, context.request,
        str(request.get("execution_attempt_id") or "").strip() or context.request_id,
        delegable_scope=delegable_scope, workspace_ref=workspace_ref,
    )
    return params_type(
        **({"bot_execution_policy": bot_policy} if bot_policy is not None else {}),
        stages=context.stages,
        restart_recovery=_restart_recovery(request),
        delegated_read_only=delegated_read_only,
        inject=injections,
        allowed_tools=allowed_tools,
        write_boundary=boundary,
        delegable_scope=delegable_scope,
        workspace_ref=workspace_ref,
        delivery_contract=task_binding.staged_delivery_contract(),
        prompt_files=[str(item) for item in request.get("prompt_files", [])],
        save=not delegated_read_only and bool(request.get("save", True)),
        request_id=context.request_id,
        task_id=task_id,
        attempt_id=str(request.get("execution_attempt_id") or "").strip() or context.request_id,
        source="gateway",
        resume_context=_gateway_resume_context(request, conversation),
        recovery_next_actions=[
            "If this gateway request must be recovered, inspect the gateway response and LocalStore gateway_request records first."
        ],
        recovery_content_paths=[str(context.request_path), str(context.response_path)],
        on_chunk=context.on_chunk,
        root_user_prompt=inputs.prompt,
        task_attributes=attrs,
        host_foreground_interactive=_gateway_foreground_interactive(inputs, actor),
        host_channel_actor=actor,
        host_message_references=references,
        host_message_context=host_input,
        context_scope="conversation" if conversation.thread_id else "default",
        carried_archive_tool_calls=[dict(item) for item in inputs.carried_archive_tool_calls],
        carried_active_turn_user_inputs=[
            dict(item) for item in inputs.carried_active_turn_user_inputs
        ],
        active_turn_transition_callback=request_binding.GatewayActiveTurnTransition(
            context.request_path,
            context.request_id,
            str(request.get("execution_attempt_id") or "").strip() or context.request_id,
        ),
        conversation_history_seed=request_prompt.gateway_conversation_history_seed(conversation),
        compact_context=conversation.compact_context,
        conversation_task_binding_callback=task_binding,
        partial_turn_callback=partial(request_history.persist_gateway_partial_result, context, conversation),
    )


# LLM: Stamp only an exact request/Goal/active workspace before the first model sample. A terminal
# link may appear here only through exact authority; a historical thread projection alone cannot.
# 函数用途: 生成本轮结构化会话参数；有精确执行权时先进入原目录，否则由首个工作工具懒建新目录。
# LLM: 专有 actor 只从入口已验证 scope 生成，不接客户端 metadata 或模型 attrs。
# 函数用途: 在原 RunParams 发送前绑定准确发起人，损坏或冲突来源立即拒绝。
def _gateway_host_actor(agent, conversation, request_id):

    return host_actor.actor_from_scope(agent, conversation.scope, conversation.thread_id, request_id)


# LLM: 会话属性只投影线程、task 与 cwd，认证身份由独立的宿主参数携带，不能放回模型可写属性。
# 函数用途: 生成本轮业务会话范围，有准确执行权时进入原目录，否则由工作工具懒建。
def _revalidate_gateway_execution_workspace(context, conversation):

    if workspace_scope.GATEWAY_WORKSPACE_RECEIPT_KEY not in context.request:
        return None
    # 换目录可能是别的进程刚提交的：执行前的复核现读，不沿用这一步早先看过的版本。
    thread, error = context.agent.conversation_store.threads.load_report_uncached(conversation.thread_id)
    if error or thread is None:
        raise workspace_scope.GatewayWorkspaceScopeError("无法核验受理工作区对应的线程。")
    return request_context.revalidated_request_workspace(context.agent, context.request, thread=thread)


def _accepted_gateway_workspace_ref(context, record, boundary):

    ref = registry_workspace.read_workspace_ref(record["workspace_ref"])
    authority = request_binding.gateway_runtime_authority(context.request, context.request_id)
    if "workspace_ref" in authority and registry_workspace.read_workspace_ref(authority["workspace_ref"]) != ref:
        raise workspace_scope.GatewayWorkspaceScopeError("恢复执行目录与受理工作区不一致。")
    if boundary and boundary.get("execution_cwd") not in (None, "", record["workspace_path"]):
        raise workspace_scope.GatewayWorkspaceScopeError("执行目录与受理工作区不一致。")
    if ref is None:
        raise workspace_scope.GatewayWorkspaceScopeError("无法核验受理工作区身份。")
    return ref


def _gateway_workspace_ref(inputs, boundary, delegable_scope):
    from ..tooling.registry_workspace import freeze_workspace_ref, read_workspace_ref

    agent = inputs.context.agent
    authority = request_binding.gateway_runtime_authority(inputs.request, inputs.context.request_id)
    if "workspace_ref" in authority:
        workspace = read_workspace_ref(authority["workspace_ref"])
        if workspace is None:
            raise ConversationPersistenceError("本轮工作目录快照不可读取，请核对原请求后恢复。")
        return workspace
    if boundary and boundary.get("execution_cwd"):
        return freeze_workspace_ref(boundary["execution_cwd"], roots=boundary.get("allowed_write_roots", ()))

    from ..conversation.workspace_context import validated_main_workspace_roots
    from ..user_space.owner_access import is_local_admin_owner

    conversation = inputs.conversation
    declared = [str(root) for root in (conversation.runtime_workspace_roots or (conversation.cwd,)) if root]
    mode = str(getattr(getattr(agent, "config", None), "access_mode", "") or "").lower().replace("_", "-")
    roots = validated_main_workspace_roots(agent, declared,
        allow_home_ancestor=is_local_admin_owner(getattr(agent, "home_paths", None)) and mode == "full-access")
    fallback = getattr(agent, "effective_workspace_root", None) or getattr(agent, "root", None)
    cwd = conversation.cwd
    if cwd and roots and any(Path(cwd).is_relative_to(Path(root)) for root in roots):
        return freeze_workspace_ref(cwd, roots=roots)
    if roots:
        return freeze_workspace_ref(roots[0], roots=roots)
    if cwd and delegable_scope is not None and delegable_scope.owner_root is not None and Path(cwd).is_relative_to(delegable_scope.owner_root):
        return freeze_workspace_ref(cwd)
    return freeze_workspace_ref(fallback)


def _gateway_delegable_scope(inputs, boundary, task_id):

    agent = inputs.context.agent
    home = getattr(agent, "home_paths", None)
    owner = str(getattr(home, "owner_id", "") or "")
    owner_root = path_access_policy.effective_owner_scope_root(agent, write_boundary=boundary) or getattr(home, "owner_home_dir", "")
    if not owner or not owner_root:
        return None
    request_id = inputs.context.request_id
    authority = request_binding.gateway_runtime_authority(inputs.request, request_id)
    if "delegable_scope" in authority:
        frozen = path_access_policy.recorded_delegable_scope(authority["delegable_scope"], owner_scope=owner_root)
        canonical_owner = Path(owner_root).expanduser().resolve(strict=False)
        if frozen is not None and frozen.owner_id == owner and frozen.owner_root == canonical_owner:
            return frozen
        return path_access_policy.DelegableScope(owner, task_id, request_id, (), "", owner_root=canonical_owner)
    if boundary is None:
        roots = getattr(getattr(agent, "config", None), "additional_write_roots", ())
        roots = list(roots) if isinstance(roots, (tuple, list)) else []
        context = inputs.conversation
        declared = [str(root) for root in (context.runtime_workspace_roots or (context.cwd,)) if root]
        access = str(getattr(getattr(agent, "config", None), "access_mode", "") or "").lower().replace("_", "-")
        roots.extend(workspace_context.validated_main_workspace_roots(
            agent, declared, allow_home_ancestor=owner_access.is_local_admin_owner(home) and access == "full-access",
        ))
        boundary = {"allowed_write_roots": roots}
    return path_access_policy.freeze_delegable_scope(boundary, owner_root, owner_id=owner, task_id=task_id,
                                  run_id=str(authority.get("run_id") or request_id))


def _gateway_task_attributes(conversation: request_context.GatewayConversationContext) -> dict | None:
    attrs: dict[str, object] = {}
    if conversation.thread_id:
        attrs["conversation_thread_id"] = conversation.thread_id
        # 结构化 thread 是当前长期 IM/TUI 对话的耐久身份。Memory recall 自行 canonicalize
        # 为 session:<thread_id>；模型和客户端都不需要也不能猜这个内部 scope key。
        attrs["session_id"] = conversation.thread_id
        attrs[CONVERSATION_TRANSCRIPT_AUTHORITATIVE_ATTR] = True
        # 来源沿入口冻结的宿主判定（与线程创建、排除名单同口径）：可学线程沿用其投影，显式不可学
        # （派活/定时/后台/排除）原样下传；缺失或坏值不写（fail-closed），spawn 子代理继承不可学。
        source = thread_source_projection(conversation.learning_source)
        if source is not None:
            attrs[LEARNING_SOURCE_KEY] = source
    if conversation.cwd:
        attrs[CONVERSATION_EXECUTION_CWD_ATTR] = conversation.cwd
        attrs[CONVERSATION_RUNTIME_WORKSPACE_ROOTS_ATTR] = list(
            conversation.runtime_workspace_roots or (conversation.cwd,)
        )
    if conversation.workspace_task is not None:
        task = conversation.workspace_task
        # exact task 选择用于运行恢复；用户 cwd 和家目录权限不随内部记录路径改变。
        attrs[CONVERSATION_WORKSPACE_TASK_ID_ATTR] = task.task_id
        attrs[CONVERSATION_WORKSPACE_TASK_STATUS_ATTR] = task.status
        attrs[CONVERSATION_WORKSPACE_EXECUTION_RUNNING_ATTR] = task.execution_running
        attrs[CONVERSATION_WORKSPACE_EXECUTION_STATE_AVAILABLE_ATTR] = (
            task.execution_state_available
        )
        # 终态任务只可能来自 exact request/Goal 选择；它不预填旧 live identity。
        # 首个 promotes_task 工具再按结构化选择决定恢复或建立 successor。
        if str(task.status or "").strip().lower() in {"active", "interrupted"}:
            attrs["conversation_task_id"] = task.task_id
            attrs["run_workspace"] = {
                "task_root": task.task_path,
                "output_dir": str(Path(task.task_path) / "output"),
                "work_dir": str(Path(task.task_path) / "work"),
            }
    return attrs or None


# LLM: 已绑定会话时，默认只使用该会话历史；归档续接必须保留调用方显式配置，不混入其他 owner 任务。
# 函数用途: 决定本轮是否额外加载历史归档，避免两套上下文重复注入。
def _gateway_resume_context(
    request: dict,
    conversation: request_context.GatewayConversationContext,
) -> bool | None:
    """会话历史已是权威上下文时，默认不再自动续接 owner 旧归档。"""
    if "resume_context" in request:
        return bool(request.get("resume_context"))
    return False if conversation.thread_id else None


# LLM: actor 由 RunParams 专有字段冻结；attributes 仅保留通道展示，不能携带认证别名。
# 函数用途: 装配会话业务属性，群内换发言人不改原任务宿主身份。
def _gateway_run_task_attributes(
    conversation: request_context.GatewayConversationContext,
    request: dict,
    request_id: str,
) -> dict | None:
    attrs = _gateway_task_attributes(conversation)
    # 只转交会话准备已冻结的通道，不读客户端额外字段或模型工具参数。
    if conversation.scope is not None:
        attrs = dict(attrs or {})
        attrs["plugin_event_channel"] = conversation.scope.channel
    if request_binding.gateway_request_owns_active_task_turn(attrs, request, request_id):
        attrs = dict(attrs or {})
        attrs[CONVERSATION_TASK_TURN_ACTIVE_ATTR] = True
    return attrs


# LLM: 所有退出路径必须停止本请求心跳；有界 join 不能替代 durable 终态提交或取消其他请求。
# 函数用途: 通知租约线程停止并等候退出，避免结束后继续续租。
def _stop_gateway_request_lease(
    lease_stop: threading.Event | None,
    lease_thread: threading.Thread | None,
) -> None:
    if lease_stop is not None:
        lease_stop.set()
    if lease_thread is not None:
        lease_thread.join(timeout=2)


# LLM: 收尾重新读取原队列记录；读错保留 typed 诊断，不能用初始副本伪造最新心跳。
# 函数用途: 将请求最终租约字段补到响应，供恢复与诊断对账。
def _copy_final_lease_fields(response: dict, request_path: Path) -> None:
    report = read_json_file_report(
        request_path, context="gateway.request_execution.final_request.read"
    )
    if report.load_error is not None:
        response["final_request_load_error"] = report.load_error
        return
    final_request = report.payload
    if not final_request:
        return
    response["lease_owner"] = final_request.get("lease_owner", response.get("lease_owner", ""))
    response["lease_started_at"] = final_request.get(
        "lease_started_at", response.get("lease_started_at", 0)
    )
    response["lease_heartbeat_at"] = final_request.get(
        "lease_heartbeat_at",
        response.get("lease_heartbeat_at", 0),
    )


def _positive_config_float(raw: object, default: float) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw) or float(raw) < 0.0:
        return default
    return float(raw)


def _positive_config_int(raw: object, default: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return default
    return raw


def _provider_transient_resume_delays(agent: object) -> tuple[float, ...]:
    raw = getattr(getattr(agent, "config", None), "provider_transient_turn_resume_delays_seconds", None)
    if isinstance(raw, (list, tuple)):
        values = [float(item) for item in raw if not isinstance(item, bool) and isinstance(item, (int, float)) and math.isfinite(item) and float(item) >= 0.0]
        if values:
            return tuple(values)
    return (30.0, 120.0)


def _resolved_tool_loop_repair_limits(agent: object) -> dict[str, int]:
    cfg = getattr(agent, "config", None)
    return {
        "cumulative_repair_limit": _positive_config_int(getattr(cfg, "tool_loop_cumulative_repair_limit", None), 10),
        "invalid_argument_repair_limit": _positive_config_int(getattr(cfg, "tool_loop_invalid_argument_repair_limit", None), 3),
        "empty_response_repair_count": _positive_config_int(getattr(cfg, "model_empty_response_repair_count", None), 3),
    }


def _provider_retry_budget(agent) -> float:
    policy = getattr(agent, "runtime_guard_policy", None)
    return float(runtime_guard_data(policy=policy)["provider_transient_auto_resume_total_budget_seconds"])


def _provider_retry_scope_for(context, *, request_eligible):

    request = context["request"]
    agent = context["agent"]
    cfg = getattr(agent, "config", None)
    path = context["request_path"]
    paths = paths_module.gateway_paths_from_root(path.parent.parent.parent)
    episode = recovery_module.provider_retry_episode(request) or {}
    first_failed_at, deadline_at = provider_retry_recovery_times(request)
    budget = _provider_retry_budget(agent)
    if deadline_at is None:
        deadline_at = first_failed_at + budget if first_failed_at and budget else 0.0
    max_count = int(getattr(cfg, "provider_transient_turn_resume_max_count", 0) or 0)
    try:
        count = provider_resume_count(request)
    except DataCorruptionError:
        count = max_count

    def acknowledge(logical_call_id, generation):
        return recovery_module.acknowledge_provider_retry_episode(
            paths, path, context["request_id"], execution_attempt_id=request.get("execution_attempt_id"),
            lease_epoch=request.get("lease_epoch"), logical_call_id=logical_call_id, episode_generation=generation,
        )

    return provider_retry_scope(
        slot_release=count < max_count, slot_release_after_success=max_count > 0, deadline_wall=deadline_at,
        resumed=bool(episode) or first_failed_at > 0 or count > 0,
        first_failed_wall=first_failed_at, budget_seconds=budget,
        request_eligible=request_eligible, logical_call_id=episode.get("logical_call_id", ""),
        episode_generation=episode.get("episode_generation", 0), acknowledge_episode=acknowledge,
        in_slot_backoff_max_seconds=_positive_config_float(getattr(cfg, "provider_in_slot_backoff_max_seconds", None), 180.0),
        retry_jitter_ratio=_positive_config_float(getattr(cfg, "model_retry_jitter_ratio", None), 0.5),
        retry_after_max_seconds=_positive_config_float(getattr(cfg, "model_retry_after_max_seconds", None), 120.0),
    )


# LLM: ask沿原会话链；内部background只消费已由原P3/P5认领的canonical来源，不从prompt分流或新增客户端kind，未知仍沿原异常出口。
# 函数用途: 将原认领请求交给会话或后台真实消费者，用结构化运行结果更新运输响应。
def _execute_gateway_request_body(context: dict, on_chunk) -> None:
    return finish_immediate_steps(_execute_gateway_request_body_steps(context, on_chunk, park=False))


def _execute_gateway_request_body_steps(context: dict, on_chunk, *, park=True):
    response = context["response"]
    kind = str(response.get("kind") or "").strip()
    ask_request = context["request"]
    if kind == "steer_closeout_replay":

        # 重放回执属于已认领队列所在的 Gateway，不能从执行 owner 工作区推导。
        original_root = context["request_path"].parent.parent.parent
        ask_request = validate_steer_closeout_replay(
            gateway_paths_from_root(original_root), ask_request, context["agent"].conversation_store)
        kind = "ask"
    if kind != "ask":
        response["error_code"] = "UNSUPPORTED_KIND"
        raise ValueError(f"unsupported gateway request kind: {kind or 'empty'}")
    try:
        def eligible():
            return not request_binding.gateway_cancel_requested(context["request_path"], context["request_id"])

        with _provider_retry_scope_for(context, request_eligible=eligible) as retry:
            try:
                # 只判当前已认领的连续失败期。后续成功可以清锚，正文和收尾不继承这个截止。
                if retry.resumed:
                    check_provider_retry_start(retry, check_eligibility=False)
                ask_context = request_context.GatewayAskRunContext(
                    context["agent"], ask_request, context["request_path"],
                    context["response_path"], context["request_id"], on_chunk, context.get("stage_timings"),
                    defer_unfinished_assistant=context.get("defer_unfinished_assistant"),
                    index_rows=context.get("index_rows"),
                )
                if park:
                    result = yield from _run_gateway_ask_steps(ask_context)
                else:
                    result = _run_gateway_ask(ask_context)
                if getattr(result, "runtime_reason", None) == "MODEL_STREAM_INCOMPLETE":
                    context["provider_result_retry_plan"] = retry.retry_plan()
            finally:
                context["provider_replay_allowed"] = getattr(retry, "replay_allowed", True)
    except ValueError as exc:
        if str(exc) == _EMPTY_PROMPT_MESSAGE:
            response["error_code"] = "EMPTY_PROMPT"
        raise
    # 在投影之前固定先后，不采信清理期间才到达的停止；正常结果不增加读取。
    if (getattr(result, "runtime_status", "") in ("error", "unfinished")
            and _provider_stop_won(_original_execution_snapshot(context))):
        _update_response_from_result(response, result, context["request"], prior_user_stop=True)
    else:
        _update_response_from_result(response, result, context["request"])


# LLM: 队列读取失败必须产生可审计响应并跳过执行；身份和响应路径只按原文件及结构化字段解析。
# 函数用途: 读取本轮持久请求、创建响应并记录 processing 审计。
def _prepare_gateway_request_context(agent: SimpleAgent, request_path: Path) -> dict:
    stages: dict[str, float] = {}
    with _measure_gateway_stage(stages, "request_json_read_ms"):
        request_report = read_json_file_report(
            request_path, context="gateway.request_execution.request.read"
        )
    build_started_mono = time.monotonic()
    if request_report.load_error is not None:
        started_at = time.time()
        response = gateway_request_load_error_response(
            request_path,
            request_report.load_error,
            started_at=started_at,
        )
        context = {
            "request": {},
            "request_id": str(request_path.stem),
            "kind": "unknown",
            "started_at": started_at,
            "request_path": request_path,
            "response_path": gateway_response_path(gateway_paths(agent), request_path.stem),
            "response": response,
            "skip_execution": True,
            "stage_timings": stages,
            "index_rows": RequestIndexRows(agent, str(request_path.stem)),
        }
        _record_gateway_stage(stages, "request_context_build_ms", build_started_mono)
        with _measure_gateway_stage(stages, "request_audit_ms"), local_store_stage_timing_scope(stages):
            audit_request_processing(agent, context)
        return context
    request = request_report.payload
    queued_ms = request.get("lane_queue_ms")
    if type(queued_ms) is int and queued_ms >= 0:
        stages["lane_queue_ms"] = queued_ms
    request_id = str(request.get("id") or request_path.stem)
    kind = str(request.get("kind") or "").strip() or ("ask" if request_id else "")
    response_path = gateway_response_path(gateway_paths(agent), request_id)
    started_at = time.time()
    response = _build_gateway_response_base(
        _GatewayResponseBaseContext(request, request_path, request_id, kind, started_at)
    )
    context = {
        "request": request,
        "request_id": request_id,
        "kind": kind,
        "started_at": started_at,
        "request_path": request_path,
        "response_path": response_path,
        "response": response,
        "stage_timings": stages,
        "index_rows": RequestIndexRows(agent, request_id),
    }
    _record_gateway_stage(stages, "request_context_build_ms", build_started_mono)
    with _measure_gateway_stage(stages, "request_audit_ms"), local_store_stage_timing_scope(stages):
        audit_request_processing(agent, context)
    return context

# LLM: 插话持久操作经 guidance 领域组件； 收尾窗口里到达的插话可能还没被任何模型安全点认领；用户消息不能因为"那一轮刚好结束"而
#   永久失联。这里只释放 pending 回执（已进提示的 reserved/submitted 不动），交给下一轮认领。
#   fail-silent：恢复动作绝不反噬回合收口，也不改交付状态。
# 函数用途: 在 Gateway 回合终态释放未被认领的补充消息。
def _release_unclaimed_turn_guidance(context: dict) -> None:
    agent = context.get("agent")
    store = getattr(agent, "conversation_store", None)
    release = getattr(getattr(getattr(store, 'guidance', None), 'recovery', None), 'release_unclaimed', None)
    if not callable(release):
        return
    try:
        release(str(context.get("request_id") or ""))
    except Exception:
        return


# LLM: 收尾先释放尚未认领的引导，再读取最终租约；阶段耗时只作诊断，不参与成功判定。
# 函数用途: 释放待续接输入并补齐响应时间和阶段日志，实际投递仍由原出口完成。
def _finalize_gateway_response(context: dict, response: dict) -> None:
    started_mono = time.monotonic()
    stages = context.get("stage_timings")
    with _measure_gateway_stage(stages, "guidance_release_ms"):
        _release_unclaimed_turn_guidance(context)
    ended_at = time.time()
    with _measure_gateway_stage(stages, "final_request_read_ms"):
        _copy_final_lease_fields(response, context["request_path"])
    response["ended_at"] = ended_at
    response["duration_seconds"] = round(ended_at - context["started_at"], 3)
    request_timeline.stamp(context.get("request_id") or "", "body_end", ended_at,
                           attempt_id=context["request"].get("execution_attempt_id", ""))
    # 原 worker 的真实结果随唯一终态一起提交，不能留下上一执行片的压缩/等待文案。
    response["updated_at"] = ended_at
    if response.get("status") in {"cancelled", "interrupted"}:
        response.update(status_phase="interrupted", status_message="已停止")
    elif response.get("status") == "work_pending" or response.get("error_code") == response_renderer.OPERATION_VERIFICATION_FAILED:
        pass  # 冻结投影已按实际前台结果填入状态和文案。
    elif response_renderer.is_gateway_turn_unfinished(
        status=response.get("status"),
        turn_end_reason=response.get("turn_end_reason") or response_renderer.result_turn_end_reason(response),
    ):
        response.update(
            turn_end_reason=response_renderer.TurnEndReason.UNFINISHED.value,
            status_phase=response_renderer.TurnEndReason.UNFINISHED.value,
            status_message="未完成",
        )
    elif response.get("ok") is True:
        response.update(status_phase="completed", status_message="已完成")
    else:
        response.update(status_phase="failed", status_message="执行失败")
    _record_gateway_stage(stages, "finalize_ms", started_mono)
    if stages:
        response["stages_ms"] = dict(stages)
        logger.info(
            "gateway request stages request_id=%s stages=%s",
            context.get("request_id") or "",
            json.dumps(stages, ensure_ascii=False),
        )


# LLM: 异常退出也保留已经观测到的工具轮数；只能合并 typed 流统计，不能据此声称工具成功。
# 函数用途: 将本轮实际工具活动补入最终响应，避免错误路径丢失执行统计。
def _project_observed_gateway_run_facts(
    response: dict,
    chunk_writer: BufferedChunkStreamWriter,
) -> None:
    """Merge structured live events into the terminal response after any exit."""
    response["tool_rounds"] = max(
        int(response.get("tool_rounds") or 0),
        chunk_writer.observed_tool_rounds,
    )


# LLM: 审计必须使用与最终响应同一份 request/path/result；保留队列出口的终态提交顺序。
# 函数用途: 将本轮已整理的响应和请求交给审计服务落账。
def _complete_gateway_request_audit(
    agent: SimpleAgent, context: dict, request_path: Path, response: dict
) -> None:
    stages = context.get("stage_timings")
    audit_started = time.monotonic()
    with _measure_gateway_stage(stages, "completed_audit_ms"):
        audit_request_completed(
            agent,
            params=AuditRequestCompletedParams(
                response=response,
                request=context["request"],
                request_path=request_path,
                response_path=context["response_path"],
            ),
            index_rows=context["index_rows"],
        )
    _note_gateway_db_write(context, "audit", audit_started)
    if stages:
        # 完成审计发生在 ended_at 之后；单列耗时，不回写业务结束时间或旧 total_ms 口径。
        response["stages_ms"] = dict(stages)


# LLM: 执行 owner 只取宿主为本请求解析出的 agent.home_paths.owner_id（规范编号，与 audit_records/admin_controls 同源），
#   写进终态响应供审计按请求归属；不从 user_id、渠道或正文推断。
# 函数用途: 返回执行本请求的用户（owner）规范编号。
def _executing_owner_id(agent: object) -> str:
    return str(getattr(getattr(agent, "home_paths", None), "owner_id", "") or "local/main")


# LLM: v2（tref2）：turn 类事件用本回合解析后的会话线程（与工具事件同源），不用渠道会话号。
#   只在插件事件开启时由 turn_started 惰性调用：回合开始前做一次只读 preflight——与执行路径同一解析入口
#   （get_or_create 幂等），取消/跳过执行的路径在调用之前就返回、不经过本函数；解析失败留空，绝不影响执行。
# 函数用途: 解析本回合的会话线程 id，供 turn_started/turn_ended 的事件使用。
def _gateway_turn_thread_id(agent: SimpleAgent, context: dict, on_chunk) -> str:
    try:
        from .request_context import GatewayConversationLoadRequest, preflight_gateway_conversation

        request = context["request"]
        prompt = str(request.get("prompt") or request.get("goal") or "").strip()
        preflight = preflight_gateway_conversation(GatewayConversationLoadRequest(
            agent, request, context["request_id"], prompt, on_chunk,
        ))
        return str(preflight.thread_id or "")
    except Exception:  # noqa: BLE001 事件身份解析失败不能阻断回合执行
        return ""


# LLM: 保原错误码/凭据清洗/供应商投影与中文提示顺序；此helper只写当前响应字典，不建立终态或改变claim。
# 函数用途: 为普通执行异常构建原失败投影，与精确未结执行分开。
def _apply_gateway_request_failure(agent, context, response, error):
    from .request_errors import (
        gateway_plain_failure,
        gateway_provider_error_projection,
        provider_rejection_user_notice,
        record_gateway_admin_failure,
    )

    # LLM: 无码异常不能把类名大写当错误码泄漏给客户端；fallback_error_code 按异常类型映射到
    #   error_taxonomy 登记码（provider timeout→PROVIDER_TIMEOUT、transient→TRANSIENT_ERROR、
    #   RuntimeConflictError→RUNTIME_CONFLICT，其余→UNKNOWN_ERROR），已有 error_code 原样保留。
    error_code = response.get("error_code") or fallback_error_code(error)
    projection = gateway_provider_error_projection(error)
    response.update(
        {
            "ok": False,
            "status": "failed",
            "error_code": error_code,
            # rejectdiag2：error 会随 response 落盘并进审计索引，先过统一凭据清洗再入账。
            "error": sanitize_credentials(f"{type(error).__name__}: {error}"),
            "user_error": _gateway_user_error(agent, context["request"], error_code),
            **projection,
        }
    )
    # 受管提示不拼接技术详情；HTTP 状态、原因码、诊断引用仍独立保留。
    if not gateway_plain_failure(error_code):
        response["user_error"] = provider_rejection_user_notice(response.get("user_error"), projection)
    repair_limits = _resolved_tool_loop_repair_limits(agent)
    if error_code in {"MODEL_EMPTY_RESPONSE", "MODEL_TOOL_ARGUMENTS_INVALID"} and repair_limits:
        # 仅在不覆盖结构化提示的前提下保证三项工具轮修复上限配置保持真实读取语义
        response.setdefault("repair_limits", repair_limits)
    from .request_errors import (
        GatewayHistoryRecoveryProofUnavailable,
        GatewayHistoryRepairUnsettledError,
    )

    if (isinstance(error, ConversationPersistenceError) and _restart_recovery(context["request"])
            and not isinstance(error.__cause__, (OSError, sqlite3.Error, DataCorruptionError))):
        response.update(user_error="服务重启后，暂时核对不上原会话或操作记录。已暂停，不会重复操作。"
                        "如果你愿意，我可以帮你核对已有结果。", effect_outcome="unknown")
    if isinstance(error, GatewayHistoryRecoveryProofUnavailable):
        response["effect_outcome"] = "unknown"
    if isinstance(error, GatewayHistoryRepairUnsettledError):
        response["user_error"] = error.user_message
    from .workspace_scope import GatewayWorkspaceScopeError

    if isinstance(error, (GatewayWorkspaceScopeError, request_context.GatewayDelegatedScopeError,
                          request_context.GatewayDelegatedControlDenied)):
        if not isinstance(error, GatewayWorkspaceScopeError):
            response["user_error"] = str(error)
        response["effect_outcome"] = getattr(error, "effect_outcome", "not_started")
    if isinstance(error, SystemCommandRoutingError):
        response["effect_outcome"] = "not_started"
    if isinstance(error, request_space.RetiredRequestSpaceError):
        response["user_error"] = str(error)
        response["effect_outcome"] = error.effect_outcome
    from ..conversation.compact_guard import ConversationCompactError
    from ..runtime_errors import runtime_error_report

    if isinstance(error, ConversationCompactError):
        compact = runtime_error_report(error)
        for field in ("compact_capacity", "compact_recovery"):
            if field in compact:
                response[field] = compact[field]
        # 容量与执行证据保留在结构化字段；不把管理员配置说明写回用户窗口。
        if _is_compact_transient_failure(error):
            from .request_errors import COMPACT_SUPPLY_ENDED

            response["user_error"] = COMPACT_SUPPLY_ENDED
    from ..conversation.compact_guard import is_provider_quota_failure

    if is_provider_quota_failure(error):
        from .request_errors import gateway_quota_message

        response["user_error"] = gateway_quota_message(error)
    if not isinstance(error, GatewayHistoryRepairUnsettledError):
        record_gateway_admin_failure(response)



# LLM: 每个 claimed request 只创建一个 chunk writer；审批只读 client_capabilities 或服务端核实的管理员 IM 私聊，失败只投影 typed HTTP 事实，不把异常正文公开或用作重试依据。
#   带续跑标记的请求在执行前经同一 writer 写一次 turn_resumed 边界；取消提前返回时不写。
# 函数用途: 执行一条 Gateway 请求并发布开始/收口观察；提前拒绝不冒充执行，观察不改 lease 和业务响应。
# LLM: IM writer 绑定实际 owner Agent，具体审批继续使用原 pending/private 卡入口。
# 函数用途: IM writer 绑定实际 owner Agent，具体审批继续使用原 pending/private 卡入口。 修改需同步原控制、恢复或权限测试。
# LLM: 精确原typed及心跳/Call出处的未知原样上抛，finally只停本线程资源；保main审批Agent/普通失败/重启合同，未知不结输入或发turn_ended。
# LLM: 纯退休未结保同对象/原Future，finally不能写普通响应或收guidance；原canonical观察仍独立核claim。
# LLM: 收尾沿原canonical请求kind区分输入归属；background自身事务已退后只保旧guidance拒绝，ask仍须原live来源。
# 函数用途: 执行原请求，只有可证正常结束才完成审计、指导输入和响应投影。
def _handle_gateway_request(
    agent: SimpleAgent,
    request_path: Path,
    *,
    refresh_lease: bool = False,
    worker_id: str = "",
) -> dict:
    return finish_immediate_steps(_handle_gateway_request_steps(agent, request_path, refresh_lease=refresh_lease, worker_id=worker_id, park=False))


# LLM: 接入面只读首次受理时由 request_owner_binding 冻结的宿主键；恢复或重放读同一落盘请求，缺失或坏值按通用接入面（只会更窄）。
# 函数用途: 返回本次 Gateway 请求冻结的工具接入面。
def _gateway_request_tool_surface(request: object) -> str:
    return recorded_surface(request.get(REQUEST_SURFACE_KEY) if isinstance(request, dict) else "")


def _handle_gateway_request_steps(
    agent: SimpleAgent,
    request_path: Path,
    *,
    refresh_lease: bool = False,
    worker_id: str = "",
    park=True,
):
    started_mono = time.monotonic()
    context = _prepare_gateway_request_context(agent, request_path)
    try:
        return (yield from _handle_prepared_gateway_request_steps(
            agent, request_path, context, started_mono, refresh_lease=refresh_lease, worker_id=worker_id, park=park,
        ))
    finally:
        # 正常收尾时完成审计已经把攒着的行一起写了；让回队列、留给恢复、出错的出口在这里补写。
        context["index_rows"].write()


def _handle_prepared_gateway_request_steps(
    agent: SimpleAgent, request_path: Path, context: dict, started_mono: float, *,
    refresh_lease: bool, worker_id: str, park: bool,
):
    request_timeline.stamp(context.get("request_id") or "", "admitted", context.get("started_at"),
                           attempt_id=context["request"].get("execution_attempt_id", ""))
    stage_timings: dict[str, object] = context.setdefault("stage_timings", {})
    _record_gateway_stage(stage_timings, "request_read_ms", started_mono)
    response = context["response"]
    response["owner_id"] = _executing_owner_id(agent)
    skip_execution = context.get("skip_execution")
    if not skip_execution and ((_restart_recovery(context["request"]) and _has_user_stop(context["request"]))
                               or request_binding.gateway_cancel_requested(request_path, context["request_id"])):
        _apply_cancelled_gateway_response(response)
        response["interruption_reason"] = "request_cancelled"
        skip_execution = True
    if skip_execution:
        _finalize_gateway_response(context, response)
        _complete_gateway_request_audit(agent, context, request_path, response)
        _stamp_gateway_terminal_handoff(context)
        return response
    runtime_setup_started_mono = time.monotonic()
    lease_stop, lease_thread = _start_gateway_request_lease(
        _GatewayLeaseStartContext(
            agent,
            context["request"],
            request_path,
            context["request_id"],
            refresh_lease,
            worker_id,
        )
    )
    # H17D-04：租约心跳一启动，到进入下方 try/finally（由它停心跳、关写者）之前的每个出口都必须停掉心跳：打开分块流、
    #   构造写者、turn_started、指纹计算或审批退休观察进入失败时，按后进先出关写者、停心跳再原样上抛，心跳线程不得泄漏续租。
    with ExitStack() as setup_cleanup:
        setup_cleanup.callback(_stop_gateway_request_lease, lease_stop, lease_thread)
        chunk_path = claimed_request_chunk_path(request_path, context["request_id"])
        chunk_path_abs, _ = open_chunk_stream(chunk_path)
        chunk_writer = BufferedChunkStreamWriter(
            chunk_path_abs,
            interactive_approvals=_gateway_request_interactive_approvals(agent, context["request"]),
            rich_transcript=_gateway_client_supports_rich_transcript(context["request"]),
            delivery_channel=request_history.gateway_request_channel(context["request"]),
            preserve_host_paths=request_history.gateway_request_preserves_host_paths(context["request"]),
            before_tool=context["index_rows"].write,
        )
        setup_cleanup.callback(chunk_writer.close)

        chunk_writer.im_approval_agent = agent
        _record_gateway_stage(stage_timings, "request_runtime_setup_ms", runtime_setup_started_mono)
        execution_started_mono = time.monotonic()
        with _measure_gateway_stage(stage_timings, "turn_started_ms"):
            event_context = turn_started(agent, context['request'],
                                         thread_id_of=lambda: _gateway_turn_thread_id(agent, context, chunk_writer))
        # 原body与catch共用只读原对象；core Params已恢复也不重挂，观察绝不授执行权。
        observation_scope = ExitStack()
        retirement_observation = observation_scope.enter_context(
            agent_tool_approval.approval_retirement_request_observation(
                agent, request_path, context["request"],
                io.gateway_request_fingerprint(context["request"], context["request_id"])))
        # 观察已进入：此后停心跳、关写者交给下方 finally，观察退出交给下方 with；这里只解除建立期的兜底。
        setup_cleanup.pop_all()
    failure: Exception | None = None
    uncertain = False
    history_preparation_pending = False
    unfinished_history = []

    with observation_scope:
        try:
            with _measure_gateway_stage(stage_timings, "execution_body_ms"):
                _publish_gateway_turn_resumed(chunk_writer, context["request"], context["request_id"])
                execution_context = {
                    **context, "agent": agent, "defer_unfinished_assistant": unfinished_history.append,
                }
                try:
                    with bound_run_tool_surface(_gateway_request_tool_surface(context["request"])):
                        if park:
                            yield from _execute_gateway_request_body_steps(execution_context, chunk_writer)
                        else:
                            _execute_gateway_request_body(execution_context, chunk_writer)
                finally:
                    context["provider_replay_allowed"] = execution_context.get("provider_replay_allowed", True)
                    context["provider_result_retry_plan"] = execution_context.get("provider_result_retry_plan")
        except Exception as exc:
            failure = exc
            # 取得车道前的让出（L01）与有进展的历史准备同属“业务未开始”：不记失败、不收口插话，交 worker 原代次回队。
            if ((type(exc) is request_errors.GatewayHistoryPreparationPending and exc.retryable)
                    or type(exc) in (run_claim.ConversationLaneDeferred, GatewayProjectionReadDeferred)):
                history_preparation_pending = True
                raise
            with _measure_gateway_stage(stage_timings, "execution_error_ms"):
                uncertain = _observe_gateway_execution_failure(agent, context, response, exc)
            if uncertain:
                raise
        finally:
            with _measure_gateway_stage(stage_timings, "lease_stop_ms"):
                _stop_gateway_request_lease(lease_stop, lease_thread)
            with _measure_gateway_stage(stage_timings, "chunk_close_ms"):
                chunk_writer.close()
            # 原Call/心跳出处已核实的unknown在本线程清理后仍未结；source随finally失效不能反向变成可结算的普通结束。
            cleanup_only = retirement_observation.pending_error is failure and failure is not None
            with _measure_gateway_stage(stage_timings, "resume_check_ms"):
                skip_resume = uncertain or cleanup_only or history_preparation_pending
                restart_marker = None if skip_resume else _checkpoint_restart(context, response, failure)
                resume_marker = None if skip_resume else restart_marker if restart_marker is not None else _provider_transient_turn_resume_marker(
                    agent, context, response, chunk_writer, failure=failure
                )
            resume_field = "restart_resume" if restart_marker is not None else "provider_transient_resume"
            # 回合结束必收口未消费的补充消息（会话运行时 语义：pending input 不得挂在已结束
            # turn 上占 conversation lane；否则同 thread 后续请求全部排队挂起——#7 实证）。
            # 留给重启/续跑的回合不收口：和进程消失一样，由恢复按死掉的 attempt 释放预留，续跑回合再认领。
            if resume_marker is None and not uncertain and not history_preparation_pending:
                with _measure_gateway_stage(stage_timings, "guidance_close_ms"):
                    _settle_pending_gateway_guidance(
                        agent, context["request_id"], failure
                    )
            _record_gateway_stage(stage_timings, "execution_ms", execution_started_mono)
            stage_timings["total_ms"] = round((time.monotonic() - started_mono) * 1000, 1)
    if resume_marker is None:
        _project_observed_gateway_run_facts(response, chunk_writer)
        # 异常在 catch 里按原代定案。清理期间的新停止不能再把先前失败改成成功中断；
        # 未投影结果的旧入口默认也是 failed，但没有失败码或诊断，仍允许正常停止。
        failed_result = response.get("status") == "failed" and (response.get("error_code") or response.get("error"))
        if failure is None and not failed_result and _original_execution_snapshot(context).get("cancel_requested") is True:
            _apply_cancelled_gateway_response(response)
    for append_final in unfinished_history:
        append_final(response, resume_marker is None and response.get("status") == "interrupted")
    if resume_marker is not None:
        # 不写终态、不记审计：重启类原样留在 processing 等恢复；供应商故障类由 worker 收尾重排回队列
        # （request_worker._finish_claimed_gateway_request → recovery.requeue_provider_transient_processing）。
        response[resume_field] = resume_marker
        turn_ended(event_context, response, (time.monotonic() - execution_started_mono) * 1000)
        return response
    _finalize_gateway_response(context, response)
    _complete_gateway_request_audit(agent, context, request_path, response)
    turn_ended(event_context, response, (time.monotonic() - execution_started_mono) * 1000)
    _stamp_gateway_terminal_handoff(context)
    return response


# LLM: 实际设施未知先核原合同；pure退休只有原词法观察可写同claim未知；不恢复Params、不替换异常，普通错误沿原response。
# 函数用途: 为原请求catch记录准确未知观察，告诉外层保同异常到原Future并跳过正常收尾。
def _observe_gateway_execution_failure(agent, context, response, error):
    from ..common.cancellation import ToolCancelled
    from ..conversation.agent_tool_approval import (
        approval_retirement_obligation,
        find_approval_retirement_error,
    )
    from .request_errors import request_resource_exit_unconfirmed

    request, path = context["request"], context["request_path"]
    retirement = approval_retirement_obligation(error) is not None
    debt = find_approval_retirement_error(error)
    # 真实physical/common未知优先；只有原ask未启动且原run已实际结算的纯清理才正常收口。
    if retirement and not request_resource_exit_unconfirmed(error):
        from ..conversation.agent_tool_approval import receive_approval_retirement
        from .io import gateway_request_fingerprint

        if receive_approval_retirement(error, agent, path, request, gateway_request_fingerprint(request, context["request_id"])):
            _apply_gateway_request_failure(agent, context, response, error)
            if error.obligation.decision.decision == "cancelled":
                response.update(status="cancelled", error_code="CANCELLED")
            return False
    if retirement:
        from .logging import _report_gateway_side_effect_error
        from .paths import gateway_paths_from_root
        from .request_worker import _record_approval_retirement_unknown

        try:
            _record_approval_retirement_unknown(gateway_paths_from_root(path.parent.parent.parent), path, error, agent=agent)
        except Exception as observation_error:
            _report_gateway_side_effect_error("observe_execution_unknown", context["request_id"], observation_error)
        return True
    if request_resource_exit_unconfirmed(error) or debt is not None:
        # 外层错误不冒充原native写诊断/收口；只保原异常链与Future，不能将清理故障洗成ordinary终态。
        return True
    from ..conversation.compact_guard import CompactInterruptedByUser
    from .request_continuation import request_host_stop_drained

    binding_stop = type(error) is request_errors.GatewayStoppedBeforeRuntimeBinding
    stop_signal = (isinstance(error, CompactInterruptedByUser)
                   or isinstance(error, (InterruptedError, ToolCancelled)) and (
                       request_host_stop_drained() or _restart_recovery(request)))
    current = {} if binding_stop else _original_execution_snapshot(context)
    provider_stop = isinstance(error, (ProviderRecoverableError, ProviderConfigurationError)) and _provider_stop_won(current)
    if (_matches_original_runtime_stop(context, error) if binding_stop else
            provider_stop or stop_signal and _has_user_stop(current)):
        _apply_cancelled_gateway_response(response)
        response["interruption_reason"] = "request_cancelled"
        return False
    interrupted = isinstance(error, (InterruptedError, ToolCancelled))
    if not binding_stop and _apply_model_wait_interruption(
            context, response, current=current, agent=agent, interrupted=interrupted):
        return False
    if not binding_stop and interrupted and request_host_stop_drained():
        _apply_host_shutdown_interruption(response)
        return False
    if model_call_ledger.find_model_call_admission_error(error) is not None:
        _apply_host_shutdown_interruption(response)
        return False
    _apply_gateway_request_failure(agent, context, response, error)
    if response.get("error_code") == "UNKNOWN_ERROR":
        # 未登记码的意外异常在终态里只剩“类型: 消息”；完整调用栈记进 gateway.log，生产事故可直接定位抛出点。
        logger.error("GATEWAY_REQUEST_UNKNOWN_ERROR request_id=%s error_type=%s", context["request_id"],
                     type(error).__name__, exc_info=error)
    if isinstance(error, ProviderTimeoutError) and error.stage == "wall_clock":
        marker = _matching_model_wait_closeout(current)
        if marker is not None and marker["phase"] == "timeout":
            response["interruption_reason"] = "provider_wall_deadline"
    return False


def _matches_original_runtime_stop(context, error: request_errors.GatewayStoppedBeforeRuntimeBinding) -> bool:
    # 围栏来自原运输的规范文件；重新核对它仍在原租约上，旧 worker 不为后继签发终态。
    request = context["request"]
    lease_owner = request.get("lease_owner")
    expected = (error.request_id, error.execution_attempt_id, error.lease_epoch)
    if (type(error.execution_attempt_id) is not str or not error.execution_attempt_id
            or type(error.stop_operation_id) is not str or not error.stop_operation_id
            or type(error.lease_epoch) is not int
            or error.lease_epoch <= 0 or context["request_id"] != error.request_id
            or (request.get("id"), request.get("execution_attempt_id"), request.get("lease_epoch")) != expected
            or type(request.get("lease_epoch")) is not int or type(lease_owner) is not str or not lease_owner):
        return False
    report = read_json_snapshot(context["request_path"], context="gateway.binding.stop_fence")
    current = report.payload
    return (report.load_error is None and current.get("status") == "processing"
            and (current.get("id"), current.get("execution_attempt_id"), current.get("lease_epoch")) == expected
            and type(current.get("lease_epoch")) is int and current.get("lease_owner") == lease_owner
            and current.get("tool_stop_fence") == error.stop_operation_id and "runtime_authority" not in current)


def _original_execution_snapshot(context) -> dict:
    """一次观察只认原运输、原租约；无代次的旧件也不能借用现代领取的停止。"""
    report = read_json_snapshot(context["request_path"], context="gateway.model_wait.interruption")
    current, request = report.payload, context["request"]
    if (report.load_error or current.get("id") != context["request_id"]
            or any(type(current.get(k)) is not type(request.get(k)) or current.get(k) != request.get(k)
                   for k in ("execution_attempt_id", "lease_epoch", "lease_owner"))):
        return {}
    return current


def _runtime_attempt_stopped(agent, context, current) -> bool:
    # publish_thread_stop 先提交原 attempt 的围栏，再唤醒物理模型；外层请求文件此时可能还没有任何停止位。
    request = context["request"]
    if (not current.get("runtime_authority") or current["runtime_authority"] != request.get("runtime_authority")
            or current.get("status") != "processing" or type(current.get("lease_epoch")) is not int
            or current["lease_epoch"] <= 0 or type(current.get("lease_owner")) is not str or not current["lease_owner"]):
        return False
    try:
        binding = request_binding.gateway_runtime_authority(current, context["request_id"])
        if binding["gateway_execution_attempt_id"] != request.get("execution_attempt_id"):
            return False
        attempt = binding["attempt_id"]
        row = agent.subagents.runtime_db.runner_attempt_stop_status(binding["run_id"], attempt)
        return row is not None and row["current_attempt_id"] == attempt and bool(row["stop_requested"])
    except (ConversationPersistenceError, OSError, sqlite3.Error, DataCorruptionError):
        # 无法核实不签发成功中断，保留原异常及其诊断。
        return False


def _matching_model_wait_closeout(current) -> dict | None:
    from .request_continuation import read_model_wait_closeout

    marker = read_model_wait_closeout(current)
    if marker and marker["phase"] == "stop" and _has_user_stop(current):
        return {**marker, "reason": "request_cancelled"}
    return marker


def _provider_stop_won(current: dict) -> bool:
    """只认原代次的用户停止；已提交的超时优先，停机中断不算用户取消。"""
    marker = _matching_model_wait_closeout(current)
    if marker and marker["phase"] != "prepared":
        return marker["phase"] == "stop" and marker.get("reason") != "gateway_shutdown"
    return _has_user_stop(current)


def _apply_host_shutdown_interruption(response):
    """服务关闭是可恢复的系统中断，不是用户停止或未分类的请求错误。"""
    response.update(ok=False, status="interrupted", error_code="INTERRUPTED", response="", error="",
                    interruption_reason="gateway_shutdown", user_error="服务正在重启，稍后会自动接着处理。")


def _apply_model_wait_interruption(context, response, *, current=None, agent=None, interrupted=True) -> bool:
    current = _original_execution_snapshot(context) if current is None else current
    marker = _matching_model_wait_closeout(current)
    # 先提交的 stop 可伴随清理异常；已提交的 timeout 不接受迟到的取消。
    # prepared 尚未变为 stop 时须有中断异常及同代停止证据，普通 EINTR 仍是失败。
    if marker and marker["phase"] == "stop":
        reason = marker.get("reason") or "request_cancelled"
        if not interrupted and reason != "request_cancelled":
            return False
    else:
        if not interrupted or (marker and marker["phase"] == "timeout"):
            return False
        cancelled = current.get("cancel_requested") is True and not context["request"].get("cancel_requested")
        fenced_wait = marker and current.get("tool_stop_fence")
        if not (cancelled or fenced_wait or (agent is not None and _runtime_attempt_stopped(agent, context, current))):
            return False
        reason = "request_cancelled"
    if reason == "gateway_shutdown":
        _apply_host_shutdown_interruption(response)
    else:
        _apply_cancelled_gateway_response(response)
    response["interruption_reason"] = reason
    return True


def _has_user_stop(current: dict) -> bool:
    from .request_continuation import user_stop_requested

    return user_stop_requested(current)


def _request_stopped(path: Path, request_id: str) -> bool:
    report = read_json_snapshot(path, context="gateway.control.stop")
    current = report.payload
    return (report.load_error is None and bool(current)
            and str(current.get("id") or path.stem) == request_id and _has_user_stop(current))


def _checkpoint_restart(context, response, failure):
    """只认原请求续片的停机或模型准入关门。成功、输入换代、用户取消和未知物理退出都不走这里。"""
    from .queue_service import GatewayClaim
    from .request_continuation import checkpoint_host_stop, request_host_stop_drained

    admission = model_call_ledger.find_model_call_admission_error(failure)
    if response.get("interruption_reason") == "request_cancelled":
        return None
    stopped_result = (failure is None and response.get("status") == "interrupted"
                      and response.get("runtime_source") != "input_dependency" and request_host_stop_drained())
    if not (admission or stopped_result or response.get("interruption_reason") == "gateway_shutdown"):
        return None
    request, path, rid = context["request"], context["request_path"], context["request_id"]
    epoch = request.get("lease_epoch")
    if type(epoch) is int and epoch > 0 and request.get("execution_attempt_id") and request.get("lease_owner"):
        claim = GatewayClaim(path, rid, request["execution_attempt_id"], epoch, request["lease_owner"])
        try:
            reason = checkpoint_host_stop(claim, request)
        except (OSError, DataCorruptionError):
            # 保持原领取，不因停机写失败改发终态或授予恢复权。接班仍核进程、指纹和工具账。
            reason = "retry"
        if reason != "gateway_shutdown":
            logger.info("GATEWAY_STOP_CHECKPOINT request_id=%s state=%s", rid, reason)
    else:
        # 旧版无代次的请求只能沿原准入关门协议留置，不能补签现代领取。
        reason = "request_cancelled" if _request_stopped(path, rid) else "legacy"
    if reason == "request_cancelled":
        _apply_cancelled_gateway_response(response)
        response["interruption_reason"] = reason
        return None
    _apply_host_shutdown_interruption(response)
    logger.info("GATEWAY_REQUEST_HOST_STOP request_id=%s reason=gateway_shutdown", rid)
    return {"schema_version": "gateway_restart_resume.v1",
            "error_code": admission.error_code if admission else "INTERRUPTED",
            "reason_code": admission.closure.error_code if admission else "gateway_shutdown"}


def _is_compact_transient_failure(exc: BaseException | None) -> bool:
    # 只使用会话层判据。额度判定为否后不能再沿旧的异常上下文把它改判为可重试。
    from ..conversation.compact_guard import (
        is_compact_transient_provider_failure,
        is_provider_quota_failure,
    )
    from ..conversation.compact_request_budget import compact_retryable_error

    if exc is None or is_provider_quota_failure(exc):
        return False
    if is_compact_transient_provider_failure(exc):
        return True
    # 个别后端只在原异常上保留结构化 HTTP 状态；压缩包装不一定带回该字段。
    for _ in range(6):
        if exc is None:
            break
        if compact_retryable_error(exc):
            return True
        exc = exc.__cause__
    return False


# LLM: 供应商临时故障的回合级自动续跑判定：只认结构化错误码白名单（PROVIDER_TRANSIENT_TURN_RESUME_CODES）
#   + 配置开关（provider_transient_turn_resume_max_count，0=关闭）+ 未达续跑上限（provider_resume_count
#   跨 Gateway 重启累计）；MODEL_STREAM_INCOMPLETE 还要求本回合已有已完成工具往返（tool_rounds>0，
#   部分历史已由 partial 回调落盘），零产出的照旧走响应级重试；用户已停止的回合不续跑。
#   命中时回合不写失败终态，由 worker 收尾把请求重排回队列（recovery.requeue_provider_transient_processing），
#   下一轮从已落盘历史继续、不重放工具。坏计数 fail-closed 按不续跑处理。
#   用满（count >= max_count）时不再续跑，但按 TURN_RESUME_LIMIT 先例给失败答复附“发继续接着做”提示。
#   改动同步 test_provider_transient_turn_resume 与 turn_resume_notice。
# 函数用途: 判断这次失败要不要交给“供应商故障自动续跑”；要就返回结构化标记，否则 None。
def _provider_transient_turn_resume_marker(
    agent, context, response: dict, chunk_writer, *, failure: Exception | None = None
) -> dict | None:
    if response.get("ok") is not False or context.get("provider_replay_allowed") is False:
        return None
    if isinstance(failure, ProviderTimeoutError) and failure.stage == "wall_clock":
        from .request_continuation import read_model_wait_closeout

        report = read_json_file_report(context["request_path"], context="gateway.model_wait.replay_check")
        marker = read_model_wait_closeout(report.payload)
        if report.load_error is not None or (marker is not None and marker["phase"] == "timeout"):
            return None
    if request_binding.gateway_cancel_requested(context["request_path"], context["request_id"]):
        return None
    max_count = int(
        getattr(getattr(agent, "config", None), "provider_transient_turn_resume_max_count", 0) or 0
    )
    if max_count <= 0:
        return None
    error_code = str(response.get("error_code") or "").strip()
    is_transient = (
        error_code in PROVIDER_TRANSIENT_TURN_RESUME_CODES
        or (
            failure is not None
            and error_code.startswith("COMPACT")
            and _is_compact_transient_failure(failure)
        )
    )
    if not is_transient:
        return None
    tool_rounds = max(
        int(response.get("tool_rounds") or 0),
        int(getattr(chunk_writer, "observed_tool_rounds", 0) or 0),
    )
    from ..backends.provider_backoff import ProviderRetryBlocked, provider_retry_plan
    from .recovery import provider_retry_episode

    admission_deferred = isinstance(failure, ProviderRetryBlocked)

    request = context["request"]
    try:
        episode = provider_retry_episode(request)
        has_prior_episode = episode is not None or provider_resume_count(request) > 0 or bool(
            provider_retry_recovery_times(request)[0])
    except DataCorruptionError:
        return None
    if has_prior_episode:
        # 验证成功后同一轮还可继续调用模型；只有当前文件知道旧失败期是否已确认结束。
        report = read_json_file_report(context["request_path"], context="gateway.provider_episode.replay_check")
        fresh = report.payload
        identity_fields = ("id", "execution_attempt_id", "lease_epoch")
        if (report.load_error is not None or fresh.get("status") != "processing"
                or any(fresh.get(key) != request.get(key) for key in identity_fields)
                # 旧请求心跳会把未登记的 owner 显式写为空；真实 owner 仍须精确匹配。
                or fresh.get("lease_owner", "") != request.get("lease_owner", "")):
            return None
        request = fresh
    try:
        episode = provider_retry_episode(request)
        count = provider_resume_count(request)
    except DataCorruptionError:
        return None
    if count >= max_count and not admission_deferred:
        # 压缩已按供应原因给出收口提示，不能再覆盖成让用户发指令。
        if not error_code.startswith("COMPACT_"):
            response.update({"user_error": PROVIDER_RESUME_LIMIT_NOTICE, "error": PROVIDER_RESUME_LIMIT_NOTICE})
        return None

    plan = provider_retry_plan(failure)
    if plan is None and error_code == "MODEL_STREAM_INCOMPLETE":
        incomplete_plan = context.get("provider_result_retry_plan")
        if incomplete_plan is not None and incomplete_plan.first_failed_at > 0:
            plan = incomplete_plan
    if plan is not None and getattr(plan, "eligible", True) is False:
        return None
    logical_call_id = plan.logical_call_id if plan is not None else ""
    generation = plan.episode_generation if plan is not None else 0
    if episode is not None and episode.get("logical_call_id"):
        if logical_call_id and (logical_call_id, generation) != (
                episode["logical_call_id"], episode["episode_generation"]):
            # 持久失败期仍在时，异代回执不能更新预算。
            return None
        logical_call_id, generation = episode["logical_call_id"], episode["episode_generation"]
    first_failed_at, deadline_at = provider_retry_recovery_times(request)
    now = time.time()
    if not first_failed_at:
        first_failed_at = plan.first_failed_at if plan is not None else (0.0 if admission_deferred else now)
    if deadline_at is None:
        budget = _provider_retry_budget(agent)
        deadline_at = (plan.deadline_at if plan is not None and (plan.deadline_at or plan.logical_call_id)
                       else first_failed_at + budget if first_failed_at and budget else 0.0)
    not_before = plan.not_before_at if plan is not None else _provider_retry_not_before(failure)
    if (not not_before or error_code.startswith("COMPACT_")) and not admission_deferred:
        resume_delays = _provider_transient_resume_delays(agent)
        if resume_delays:
            delay_value = resume_delays[min(count, len(resume_delays) - 1)]
            if delay_value > 0:
                candidate_not_before = now + delay_value
                if error_code.startswith("COMPACT_"):
                    # 摘要限流最早重排时间同时受已有回合阶梯和服务商提示约束。
                    not_before = max(not_before, candidate_not_before)
                elif not deadline_at or candidate_not_before < deadline_at:
                    not_before = candidate_not_before
    if deadline_at and max(now, not_before) >= deadline_at:
        return None
    backoff_key = (plan.backoff_key if plan is not None else "") or str(
        getattr(failure, "provider_backoff_key", "") or getattr(failure, "key", "") or ""
    )
    raw_backoff_gen = (
        plan.backoff_generation
        if plan is not None and plan.backoff_generation > 0
        else getattr(failure, "provider_backoff_generation", 0)
    )
    backoff_generation = raw_backoff_gen if type(raw_backoff_gen) is int and raw_backoff_gen > 0 else 0
    marker = {
        "schema_version": "gateway_provider_transient_resume.v1",
        "error_code": error_code or "TRANSIENT_ERROR",
        "resume_count": count if admission_deferred else count + 1,
        "tool_rounds": tool_rounds,
        "first_failed_at": first_failed_at,
        "deadline_at": deadline_at,
        "logical_call_id": logical_call_id,
        "episode_generation": generation,
    }
    if admission_deferred:
        marker["admission_deferred"] = True
    if not_before:
        marker["not_before_at"] = not_before
    if backoff_key:
        marker["backoff_key"] = backoff_key
        if backoff_generation > 0:
            marker["backoff_generation"] = backoff_generation
        from .recovery import remember_provider_backoff_route

        try:
            lease_epoch = max(0, int(request.get("lease_epoch") or 0))
        except (TypeError, ValueError):
            lease_epoch = 0
        remember_provider_backoff_route(
            str(context.get("request_id") or request.get("id") or ""),
            str(request.get("execution_attempt_id") or ""),
            lease_epoch,
            backoff_key,
            backoff_generation,
        )
    return marker


# 函数用途: 沿异常因果链取回合级重试登记的最早持久重排时刻（墙钟），没有返回 0。
def _provider_retry_not_before(failure: Exception | None) -> float:
    current, seen = failure, set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        value = getattr(current, "provider_retry_not_before_at", None)
        if type(value) in (int, float) and math.isfinite(value) and value > 0:
            return float(value)
        current = getattr(current, "__cause__", None) or getattr(current, "__context__", None)
    return 0.0


# LLM: 插话持久操作经 guidance 领域组件； 回合结束时未消费的 steer/guidance 必须收口（reject），否则残留消息占住
# conversation lane，同一 thread 的后续请求永久排队（#7 真机实证：进行中提交的消息
# 在回合结束后挂 processing）。只有旧reject_pending失败仍静默留recovery；新活动source收口typed必须穿透，不能假结清。failure 是回合抛出的异常（正常结束为 None），
# 只决定会话消息这次释放计不计次（与后台片收尾同一判据，见 store_guidance_recovery.failure_counts_toward_release_limit）。
# 函数用途: 仅ask在终态前封原live输入窗口，所有请求仍按原规则拒绝挂起guidance；typed新收口不吞。
def _settle_pending_gateway_guidance(
    agent: SimpleAgent, request_id: str, failure: Exception | None = None
) -> None:
    store = getattr(agent, "conversation_store", None)
    if store is None or not str(request_id or "").strip():
        return
    try:
        store.guidance.recovery.reject_pending(request_id, reject_reserved=True, failure=failure)
    except Exception:  # noqa: BLE001 收口失败不阻断回合收尾，recovery 会再次处理
        pass


# LLM: capability 缺失或非布尔真值一律视为不支持，避免普通 Gateway/IM 请求在无人确认时永久挂起。
# 函数用途: 判断请求客户端是否显式支持交互工具审批。
def _gateway_client_supports_tool_approval(request: object) -> bool:
    if not isinstance(request, dict):
        return False
    capabilities = request.get("client_capabilities")
    return bool(isinstance(capabilities, dict) and capabilities.get("tool_approval") is True)


# LLM: 文案仍只按结构化 error_code 映射；尚未配置模型时，未绑定管理员的 IM 私聊追加 /admin 指引（判据见
#   request_worker.admin_binding_hint_for_request），其余错误码不变。
# 函数用途: 生成返回给客户端的失败说明，让飞书里的管理员直接知道先绑定身份。
def _gateway_user_error(agent: object, request: object, error_code: object) -> str:
    from .request_errors import gateway_client_error_message

    message = gateway_client_error_message(error_code)
    if str(error_code or "").strip().upper() != "MODEL_NOT_CONFIGURED" or not isinstance(request, dict):
        return message
    from .request_worker import admin_binding_hint_for_request

    return message + admin_binding_hint_for_request(agent, request)


# LLM: 交互审批只来自两种结构化事实：客户端显式声明 tool_approval（TUI），或服务端核实本请求来自已绑定管理员的 IM 私聊
#   且执行 owner 正是本机管理员（local/main）。IM 客户端不能自己声明这项能力；绑定和 owner 都由 Gateway 读自己的配置与文件。
# 函数用途: 决定本请求遇到需要确认的工具时是等用户决定（TUI 面板或 IM 的 /approve、/deny），还是立即按无法确认拒绝。
def _gateway_request_interactive_approvals(agent: object, request: object) -> bool:
    if _gateway_client_supports_tool_approval(request):
        return True
    if not isinstance(request, dict):
        return False

    if not approval_mode.is_permission_admin(getattr(agent, "home_paths", None)):
        return False
    return request_owner_binding.admin_channel_identity_for_request(agent, request) is not None


# LLM: 富 transcript 只接受 client_capabilities.rich_transcript 的精确布尔真值，不从 source/TTY 猜测。
# 函数用途: 判断请求客户端是否显式支持思考、逐轮说明和结构化工具结果。
def _gateway_client_supports_rich_transcript(request: object) -> bool:
    if not isinstance(request, dict):
        return False
    capabilities = request.get("client_capabilities")
    return bool(isinstance(capabilities, dict) and capabilities.get("rich_transcript") is True)


# LLM: 停止只中断当前请求，持久任务仍可恢复；保留已提交工具历史，并沿原交付协议抑制正文。
# 函数用途: 将当前响应设为已中断，向客户端报告用户停止的实际状态。
def _apply_cancelled_gateway_response(response: dict, *, delivery: dict | None = None) -> None:
    if response.get("error_code") == response_renderer.OPERATION_VERIFICATION_FAILED:
        for key in ("user_error", "category", "retryable", "effect_outcome", "next_action"):
            response.pop(key, None)
    if "turn_end_reason" in response:
        response["turn_end_reason"] = response_renderer.TurnEndReason.INTERRUPTED.value
    response.update(
        {
            "ok": True,
            "status": "interrupted",
            "response": "",
            "error_code": "INTERRUPTED",
            "error": "",
            "channel_delivery": (request_history.silent_user_stop_delivery() if delivery is None
                                 else {**delivery, "content": ""}),
        }
    )


def _gateway_foreground_interactive(inputs, actor):
    """仅原认证会话入口签发本次前台事实，后台/插件请求不能借actor升级。"""

    request, agent, scope = inputs.request, inputs.context.agent, inputs.conversation.scope
    if (not owner_access.is_complete_local_admin_owner(agent.home_paths) or scope is None
            or request.get("system_task") or request.get("host_im_task_ack")
            or request.get("source") == "plugin"
            or (request.get("metadata") or {}).get("plugin_execution_policy")):
        return False
    if actor is None:
        return scope.channel in channels.LOCAL_PRIVATE_CHANNELS
    return request_owner_binding.private_channel_identity(request) is not None and request_owner_binding._admin_channel_identity_from_config(agent.config, agent.home_paths.root, request) is not None
