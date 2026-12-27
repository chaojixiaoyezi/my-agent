
from __future__ import annotations

"""LLM: 所有模型工具必须经过同一运行时准备、任务晋升、权限和审计执行缝隙。

模块用途: 在真正调用工具前冻结工作目录、活动回合和结构化运行事实，再统一记录执行结果。
"""

import errno
import json
import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

_LOGGER = logging.getLogger(__name__)

from .. import runtime_errors
from ..capability import pack_verification_hooks, skill_learning_host_feedback
from ..common import hot_json, log_redaction
from ..common.cancellation import ToolCancelled
from ..common.fast_dataclass import fast_frozen, fast_replace
from ..conversation import (
    authority,
    business_access,
    input_media,
    process_events,
    retired_business,
    task_promotion,
)
from ..gateway_parts import event_points
from ..plugin_events import points
from ..plugin_host import errors as tool_errors
from ..runtime_db import recovery_guard
from ..tooling import (
    _persona_write_guard,
    action_policy,
    executor,
    runtime_contracts,
    segment_planning,
)
from ..tooling import write_boundary as tool_write_boundary
from ..tooling.delegated_scope import delegated_tool_denial, is_delegated_read_only
from ..tooling.models import (
    ToolFailureStage,
    ToolHandlerOutcome,
    apply_tool_execution_facts,
    tool_promotes_task,
)
from ..tooling.runtime_contracts import ToolCall, ToolResult
from ..verification import runtime as verification_runtime
from . import tool_call_archive_record
from .audit_dispatch import audit_privileged_tool_call
from .orchestration import create_payload
from .parameters import (
    _one_shot_tool_call_is_duplicate,
    _one_shot_tool_call_key,
    _one_shot_tool_call_keys,
)
from .runner.stage_trace import RunnerToolStageTraceRequest, trace_runner_tool_call_finished
from .runtime import guidance, minimal_tool_audit
from .subagent.attempt_guard import stale_subagent_attempt_result
from .tool_guard.agent_budget_stage import (
    ToolAgentBudgetStageRequest,
    maybe_block_tool_agent_budget,
)
from .tool_loop import recovery, round_execution
from .tool_loop.round_execution import ToolCallExecuteParams
from .tool_runtime_ledger import write_boundary_with_runtime_ledger


# LLM: 本请求冻结工具参数和宿主运行上下文；output_observer 仅接收已归档的原始正文，不改权限或模型投影，不持久化回调。
# 类用途: 统一模型与宿主工具执行请求；只读宿主可在同一归档入口取得完整输出用于结构化比较。
@fast_frozen
@dataclass(frozen=True, slots=True)
class ToolCallRuntimeRequest:
    agent: object
    request: ToolCallExecuteParams
    call: ToolCall
    output_observer: Callable[[str], None] | None = None

    @property
    def trace_request(self) -> RunnerToolStageTraceRequest:
        return RunnerToolStageTraceRequest(
            agent=self.agent,
            params=self.request.params,
            tool_rounds=self.request.tool_rounds,
            idx=self.request.idx,
            call=self.call,
        )

    @property
    def payload(self) -> dict[str, object]:
        return {
            "tool": self.call.tool_name,
            "call_id": self.call.call_id,
            **self.call.arguments,
        }

    # LLM: Archive/provider replay retain the original call; execution has its own typed call
    # snapshot, but task changes must never rebase either snapshot's file arguments.
    # 函数用途: 取得模型最初提交的工具调用，供归档保存安全回放视图。
    @property
    def model_call(self) -> ToolCall:
        """Return the provider-authored call carried beside the executable call."""

        return self.request.model_call or self.call


# LLM: 运行时门在注册表 handler 之前拒绝调用，依次是审计来源工作者范围、一次性编排去重、携带记录没读全时的一次性编排
#   fail-closed、过期子代理 attempt 和工具预算；每个拒绝都标 RUNTIME_GATE 且 handler 未执行。只读结构化参数与宿主事实。
# 函数用途: 在真正执行工具前做运行时拦截，返回拦截结果；全部放行时交给预算门。
def guarded_tool_call_result(runtime_request: ToolCallRuntimeRequest):
    # Runtime guards reject before Registry handlers; keep that boundary explicit for recovery and audit.
    request = runtime_request.request
    payload = runtime_request.payload
    if is_delegated_read_only(getattr(request.params, "delegated_read_only", False)):
        snapshot = getattr(request.params, "tool_runtime_snapshot", None)
        runtime = snapshot.runtime(runtime_request.call.tool_name) if snapshot is not None else None
        denial = delegated_tool_denial(runtime, runtime_request.call.arguments)
        if denial is not None:
            return ToolHandlerOutcome(
                runtime_request.call.tool_name, False, str(denial.evidence["boundary_error"]),
                error_code=denial.reason_codes[0], effect_outcome="not_started",
                handler_executed=False, failure_stage=ToolFailureStage.RUNTIME_GATE.value,
                next_action=str(denial.evidence["next_action"]),
            )
    if _one_shot_tool_call_is_duplicate(payload, request.params.one_shot_tool_calls):
        result = apply_tool_execution_facts(
            _duplicate_one_shot_result(payload),
            failure_stage=ToolFailureStage.RUNTIME_GATE,
            handler_executed=False,
        )
        return result
    if _one_shot_blocked_by_incomplete_carry(request.params, payload):
        return apply_tool_execution_facts(
            _incomplete_carry_one_shot_result(payload),
            failure_stage=ToolFailureStage.RUNTIME_GATE,
            handler_executed=False,
        )
    stale_result = stale_subagent_attempt_result(runtime_request.agent, payload)
    if stale_result is not None:
        apply_tool_execution_facts(
            stale_result,
            failure_stage=ToolFailureStage.RUNTIME_GATE,
            handler_executed=False,
        )
        return stale_result
    return maybe_block_tool_agent_budget(ToolAgentBudgetStageRequest(runtime_request.agent, request, payload))


def _business_scope_preflight(runtime_request):
    """授权装配尚未进入工具；显式写前拒绝送回原executor，不让外层猜副作用。"""
    try:
        return retired_business.business_execution_policy_scope(runtime_request.agent), None
    except (tool_errors.HostAPIError, business_access.BusinessError) as error:
        effect = error.outcome if isinstance(error, tool_errors.HostAPIError) else error.effect_outcome
        if effect != 'not_started':
            raise
        code = error.code
        message = log_redaction.redact_sensitive_value(getattr(error, 'message', code))
        next_action = '核对原执行来源与已认证会话；取得原宿主授权后再调用，不替换owner或目标来绕过。'
        status = error.status if isinstance(error, tool_errors.HostAPIError) else 403
        return {}, ToolHandlerOutcome(runtime_request.call.tool_name, False,
            hot_json.dumps({'error_code': code, 'reason': message, 'next_action': next_action,
                'effect_outcome': 'not_started', 'stage': 'authorization'}, ensure_ascii=False),
            error_code=code, reported_error_code=code, effect_outcome='not_started',
            handler_executed=False, failure_stage=ToolFailureStage.AUTHORIZATION.value,
            host_error={'source': 'business_host', 'code': code, 'http_status': status, 'next_action': next_action})


@dataclass(frozen=True, slots=True)
class ScheduledScriptDispatch:
    """本轮固定脚本的私有工具副本和开工登记。只有工具执行层可访问运行边界。"""

    tool: object
    params: object
    snapshot: object
    start: Callable[[], None]

    def prepare(self, runtime_request, boundary):
        from .self_map_bootstrap import bind_scheduled_script_runtime

        request = runtime_request.request
        call = runtime_request.call
        active = request.params.tool_runtime_snapshot.runtime("scripts")
        if (request.actor != "host" or call.tool_name != "scripts" or call.arguments.get("action") != "run"
                or active is None or active.handler is not self.tool
                or call.run_id != self.params.run_id or call.attempt_id != self.params.attempt_id):
            raise ValueError("定时脚本执行身份与当前任务不一致，未启动。请核对本轮记录。")
        bind_scheduled_script_runtime(runtime_request.agent, self.tool, self.params, boundary, self.snapshot)
        self.start()


# LLM: 最终 Tool Gateway 携带同一 run 快照、宿主审批消费者存在事实和事件身份；interactive/actor 不从模型参数读，不能扩大工具宇宙。
# 首个工作工具在权限快照前登记运行身份，供归档与停止查询使用；晋升前后 cwd 和 owner 文件范围不变。
# 函数用途: 执行并审计一个已追踪工具调用，连接可选 IM 展示心跳，归档后把完整正文交给可选宿主观察者，再生成模型投影。
def execute_traced_tool_call(runtime_request: ToolCallRuntimeRequest, *, scheduled_script: ScheduledScriptDispatch | None = None):
    delegated = is_delegated_read_only(getattr(runtime_request.request.params, "delegated_read_only", False))
    runtime_request, prepared_promotion_outcome = _prepare_traced_tool_runtime_request(
        runtime_request
    )

    business_scope, business_scope_denial = _business_scope_preflight(runtime_request)

    def pre_handler_gate(call):
        if business_scope_denial is not None:
            return business_scope_denial
        # B 切片：外层 fence 已删除（authority_context 懒建/open/close 写路径
        # 由 OperationStore selector + ManagedOperationStore 权威门取代，见
        # tooling/executor._require_operation_authority 与
        # runtime_db/managed_operation_store.require_authority）。任务晋升已在 boundary
        # 冻结前完成；预算、重复调用和 runner 身份 guard 仍只在 canonical executor
        # 完成规范化/授权后运行一次，避免审批重入时重复扣减预算。
        prepared_request = fast_replace(runtime_request, call=call)
        outcome = guarded_tool_call_result(prepared_request) or prepared_promotion_outcome
        if outcome is None:
            if delegated:
                return None
            outcome = _prepare_process_delivery(prepared_request)
        if outcome is None:
            # 能力包 v2 块 3：本 run 第一次改工作区之前记基线（开关关着时零开销）。
            try:
                _pack_verification_hooks().capture_baseline_before_tool(
                    runtime_request.agent, runtime_request.request.params, call.tool_name)
            except (InterruptedError, KeyboardInterrupt):
                raise
            except Exception as exc:
                _LOGGER.warning("capture baseline before tool failed: %s", exc, exc_info=True)
            return None
        return apply_tool_execution_facts(
            outcome,
            failure_stage=ToolFailureStage.RUNTIME_GATE,
            handler_executed=False,
        )

    one_shot_keys = _one_shot_tool_call_keys(runtime_request.payload)
    run_scope = recovery.runtime_run_scope(runtime_request.agent, runtime_request.request.params)

    boundary_started_at = time.monotonic()
    try:
        write_boundary = write_boundary_with_runtime_ledger(
            runtime_request.agent, runtime_request.request.params, for_tool_dispatch=True,
            for_artifact_reconciliation=not delegated and runtime_request.call.tool_name == "run_command",
            for_attachment_lookup=(not delegated and runtime_request.call.tool_name == "send_message"
                                   and bool(runtime_request.call.arguments.get("attachments"))),
        )
    except recovery_guard.RuntimeDatabaseDeferred as error:
        if error.effect_outcome != "not_started":
            raise
        return _finish_traced_tool_call(
            runtime_request, _runtime_ledger_deferred_execution(runtime_request.call, error, boundary_started_at),
            one_shot_keys)

    if scheduled_script is not None:
        # 晋升/边界计算后沿同一事务绑定目标，先记开工再分派；审批、网络复核和操作账仍由执行器负责。
        scheduled_script.prepare(runtime_request, {
            key: value for key, value in write_boundary.items() if key != "_host_output_redaction"
        })
    execution = runtime_request.agent.tools.execute_tool(
        runtime_request.call,
        write_boundary=write_boundary,
        runtime_snapshot=runtime_request.request.params.tool_runtime_snapshot,
        **business_scope,
        trusted_run_context={
            "interactive": not delegated and _interactive_approvals(runtime_request),
            **({"delegated_read_only": True} if delegated else {}),
            **_tool_program_context(runtime_request),
            "process_completion_target": process_events.process_completion_target(runtime_request.agent, runtime_request.request.params),
            "task_attributes": dict(
                runtime_request.request.params.task_attributes
                if isinstance(runtime_request.request.params.task_attributes, dict)
                else {}
            ),
            "run_scope": run_scope.to_dict(),
            "plugin_event_context": _tool_event_context(runtime_request, run_scope),
            # 观察截图意愿（J16 第 9 节 vision2）：宿主按当前模型档案的结构化模态决定，经内部参数传给观察工具，
            # 由绑定层转成 _meta 协商字段；只读 model_input_modalities，不按模型名猜。
            "observation_screenshot": input_media.model_accepts_images(runtime_request.agent),
            **_tool_liveness_context(runtime_request),
        },
        cancellation_token=getattr(runtime_request.request.params, "cancellation_token", None),
        required_action=_required_action_for_call(runtime_request),
        pre_handler_gate=pre_handler_gate,
        output_archiver=lambda call, outcome: _archive_runtime_tool_output(runtime_request, call, outcome),
        **({} if delegated else _pending_input_wait_context(runtime_request)),
    )
    if delegated and execution.result.error_code == "DELEGATED_SCOPE_DENIED":
        return execution
    return _finish_traced_tool_call(runtime_request, execution, one_shot_keys)


# LLM: 工具前账本求值（write_boundary_with_runtime_ledger）被运行库拒绝且异常自证 not_started 时，授权与 handler
#   都没有开始；按异常自带的码分型为 not_started / handler_executed=False（S1-5，容量拒绝可退避后用同一身份重试）。
#   不进执行器：边界不全时不做授权、不弹审批；也不写输出归档——被拒的往往就是同一个库，归档只会把拒绝变成新的
#   内部错误。与同轮编排延后一样作为运行时门的合成结果进历史。只认这一个执行前求值点；handler 之后的归档或记账
#   失败不经过这里，不得标 not_started。
# 函数用途: 把工具前账本求值的运行库拒绝转成已分型、未执行的工具结果。
def _runtime_ledger_deferred_execution(call: ToolCall, error, started_at: float):
    code, reason, retryable = error.error_code, str(error.reason or ""), bool(error.retryable)
    next_action = ("工具尚未开始执行；保留现有状态，短暂退避后可用相同参数重试。" if retryable
                   else "工具尚未开始执行；运行库需要恢复，先按恢复指引处理，不要原样重试。")
    content = hot_json.dumps({
        "ok": False, "error_code": code, "effect_outcome": "not_started", "handler_executed": False,
        "retryable": retryable, "reason": reason, "next_action": next_action,
    }, ensure_ascii=False)
    result = ToolResult.failed(
        call, content, error_code=code, failure_stage=ToolFailureStage.RUNTIME_GATE.value,
        facts=runtime_contracts.ToolFailureFacts(
            effect_outcome="not_started", handler_executed=False,
            duration_ms=max(0, int((time.monotonic() - started_at) * 1000)),
            metadata={"reported_error_code": code, "retryable": retryable, "deferred_reason": reason},
        ),
    )
    decision = action_policy.ActionDecision("deny", (code,), {"failure_stage": ToolFailureStage.RUNTIME_GATE.value})
    return executor.ToolExecution(call, decision, result, ("received", "normalized", "failed", "persisted", "projected"))


# 函数用途: 对已产生的工具执行做被动校验、写后校验、特权审计、技能编辑记录、一次性键消费与收尾追踪。
def _finish_traced_tool_call(runtime_request: ToolCallRuntimeRequest, execution, one_shot_keys):
    result = execution.result
    executable_payload = {
        "tool": execution.call.tool_name,
        "call_id": execution.call.call_id,
        **execution.call.arguments,
    }
    try:
        result = _record_passive_verification(runtime_request.agent, execution.call, result)
    except (InterruptedError, KeyboardInterrupt):
        raise
    except Exception as exc:
        _LOGGER.warning("passive verification failed: %s", exc, exc_info=True)

    try:
        result = _pack_verification_hooks().attach_post_write_verification(
            runtime_request.agent, runtime_request.request.params, result)
    except (InterruptedError, KeyboardInterrupt):
        raise
    except Exception as exc:
        _LOGGER.warning("attach post write verification failed: %s", exc, exc_info=True)

    execution = fast_replace(execution, result=result)

    try:
        audit_privileged_tool_call(runtime_request.agent, executable_payload, result)  # 特权动作落审计(审计 #13)
    except (InterruptedError, KeyboardInterrupt):
        raise
    except Exception as exc:
        _LOGGER.warning("audit privileged tool call failed: %s", exc, exc_info=True)

    if execution.call.tool_name in tool_write_boundary.WRITE_TOOL_NAMES and getattr(result, "ok", False):
        try:
            written_path = execution.call.arguments.get("path")
            skill_learning_host_feedback.record_user_skill_edit_after_tool(runtime_request.agent, written_path)
        except (InterruptedError, KeyboardInterrupt):
            raise
        except Exception as exc:
            _LOGGER.warning("record user skill edit failed: %s", exc, exc_info=True)

    if one_shot_keys and _one_shot_result_consumes_key(result):
        runtime_request.request.params.one_shot_tool_calls.update(one_shot_keys)

    try:
        trace_runner_tool_call_finished(_finished_trace_request(runtime_request, result))
    except (InterruptedError, KeyboardInterrupt):
        raise
    except Exception as exc:
        _LOGGER.warning("trace runner tool call finished failed: %s", exc, exc_info=True)
    return execution


# LLM: 只给原进程等待装配当前回合探针，回调不进入模型参数或归档；调用者仍负责消费输入。
# 函数用途: 让只读wait及时归还控制，不改变原进程的执行和取消责任。
def _pending_input_wait_context(runtime_request: ToolCallRuntimeRequest) -> dict[str, object]:
    """只给后台进程等待传递当前回合的只读探针；不消费输入或改变进程。"""
    if (runtime_request.call.tool_name != "process_session"
            or runtime_request.call.arguments.get("action") != "wait"
            or getattr(runtime_request.request.params, "consume_pending_turn_input", True) is False):
        return {}

    return {"pending_input_probe": lambda: guidance.has_pending_turn_input(
        runtime_request.agent, runtime_request.request.params)}


# LLM: typed IM 回调只由宿主注入，stop 谓词经 keyword 交 writer，不进参数/JSON；0 禁用，不改工具范围或账本。
# 函数用途: 给唯一执行器装配同回合的短窗口刷新，TUI 不创建多余线程。
def _tool_liveness_context(runtime_request: ToolCallRuntimeRequest) -> dict[str, object]:
    callback = getattr(runtime_request.request.params, "effective_on_chunk", None)
    sink = getattr(callback, '__self__', None) or callback
    publish = getattr(sink, "write_tool_liveness", None)
    if not getattr(sink, "tool_liveness_enabled", False) or not callable(publish):
        return {}
    try:
        interval = float(getattr(runtime_request.agent.config, "im_stream_heartbeat_seconds", 120.0))
    except (AttributeError, TypeError, ValueError):
        interval = 120.0
    if not math.isfinite(interval):
        interval = 120.0
    if interval <= 0:
        return {}
    # LLM: 回调补宿主轮次并传同观察 stop，不访问正文或工作区；Registry 明确接 guarded 接口，不能来自模型参数。
    # 函数用途: 把运行时间事实交给原 chunk 流，继续沿原消息 ID 投递。
    def publish_liveness(event: dict[str, object], *, still_current: Callable[[], bool] | None = None) -> None:
        publish({**event, "round": runtime_request.request.tool_rounds,
                 "call_index": runtime_request.request.idx}, still_current=still_current)
    return {"tool_liveness_sink": publish_liveness, "tool_liveness_interval": min(120.0, max(1.0, interval))}


# LLM: 所有输出按实际子调用参数与父链路沿原归档入口保存；观察回调只读原始正文，不改变模型投影或持久账，失败仍归入原执行器归档错误。
# 函数用途: 为宿主结构化检查提供完整输出，防止预览截断或展示脱敏掩盖数据变化。
def _archive_runtime_tool_output(runtime_request, call, outcome):

    parent = runtime_request.call
    nested = call.call_id != parent.call_id
    if nested:
        outcome = fast_replace(outcome, result_envelope={**outcome.result_envelope,
            'tool_program_lineage':{'parent_call_id':parent.call_id,
                'step_key':call.call_id.removeprefix(parent.call_id + '/')}})
    projection = tool_call_archive_record.archive_tool_output_projection(runtime_request.agent, runtime_request.request.params,
        call, outcome, model_call=call if nested else runtime_request.model_call)
    if runtime_request.output_observer is not None:
        runtime_request.output_observer(str(outcome.output or ""))
    return projection


# LLM: 9b 必须修 2：interactive 是"这次调用有没有人能当场审批"的宿主事实，不能拿"写入器碰巧有 request_permission 方法"
#   当判据——Gateway 的流写入器总有这个方法，非管理员 IM 与没声明 tool_approval 的客户端 interactive_approvals=False，
#   后台 sink 也总有这个方法。拿方法当判据会让插件收到 interactive=true、自己选 ask，到审批时才变成无法审批；
#   设计 8.5 承诺的是插件能看到"不可交互"、可以自己选 deny。所以先读 on_chunk 上 bool 型的 interactive_approvals；
#   没有这个属性（后台 sink 要在等待期才知道有没有消费者）才沿用原 callable 判断，由结算时投影纠正。
# 函数用途: 从消费者结构化能力判断这次调用到底能不能当场收集审批意见。
def _interactive_approvals(runtime_request: ToolCallRuntimeRequest) -> bool:
    on_chunk = getattr(runtime_request.request.params, "effective_on_chunk", None)
    declared = getattr(on_chunk, "interactive_approvals", None)
    if isinstance(declared, bool):
        return declared
    return callable(getattr(on_chunk, "request_permission", None))


# LLM: 可选观察装配独立隔离；关闭零路由读取/导入/发布。启用后先备诊断再导入 Gateway，导入/装配故障均仅固定原因。
# 只读宿主不可变 actor 与 RunScope，沿 Gateway 唯一发布口装配；同步检查 Registry 接缝与 test_plugin_event_runtime。
# 函数用途: 安全传递工具观察身份，启用却装配失败时提示一次；观察不可用不改变原工具权限和执行。
def _tool_event_context(runtime_request: ToolCallRuntimeRequest, scope):
    warn = None
    try:
        agent = runtime_request.agent
        if getattr(getattr(agent, "config", None), "plugin_events_enabled", False) is not True:
            return None

        warn = points.warn_event_assembly_failure

        request = runtime_request.request
        attrs = request.params.task_attributes or {}
        actor = "subagent" if scope.agent_kind in {"subagent", "child_agent", "grandchild_agent"} else "main"
        if request.actor == "decision":
            actor = "decision"
        return event_points.gateway_event_context(agent, {"actor": actor, "thread_id": scope.session_id,
            "channel": attrs.get("plugin_event_channel") or "local"})
    except Exception:  # noqa: BLE001 只隔离可选观察，权限、核验与 handler 异常不在此范围
        if warn is not None:
            warn('PLUGIN_EVENT_TOOL_CONTEXT_FAILED')
        return None


# LLM: 工具参数是原始请求事实；任务晋升只登记运行身份，不重写路径、内容或 cwd。
# 函数用途: 在首个工作工具前建立可恢复的运行记录；停止、权限与 handler 仍走唯一执行入口。
def _prepare_traced_tool_runtime_request(
    runtime_request: ToolCallRuntimeRequest,
) -> tuple[ToolCallRuntimeRequest, ToolHandlerOutcome | None]:
    token = getattr(runtime_request.request.params, "cancellation_token", None)
    cancelled = bool(token and getattr(token, "cancelled", False))
    delegated = is_delegated_read_only(getattr(runtime_request.request.params, "delegated_read_only", False))
    promotion_outcome = (
        None
        if cancelled or delegated
        else _promote_conversation_task_for_work_tool(runtime_request)
    )
    return runtime_request, promotion_outcome


def _required_action_for_call(runtime_request: ToolCallRuntimeRequest) -> object | None:
    action_id = runtime_request.call.required_action_id
    snapshot = getattr(runtime_request.request.params, "effective_contract_snapshot", None)
    for action in tuple(getattr(snapshot, "required_actions", ()) or ()):
        if str(getattr(action, "action_id", "") or "") == action_id:
            return action
    return None


def _record_passive_verification(
    agent: object,
    call: ToolCall,
    result: ToolResult,
) -> ToolResult:
    """Record advisory verification facts at the one shared tool seam."""


    return verification_runtime.record_tool_verification(agent, call, result)


def _prepare_process_delivery(runtime_request):
    from .run_task_workspace_writer import prepare_process_output

    params = runtime_request.request.params
    call = runtime_request.call
    snapshot = params.tool_runtime_snapshot
    runtime = snapshot.runtime(call.tool_name) if snapshot is not None else None
    if runtime is None or not runtime.runtime_policy.starts_process(call.arguments):
        return None
    try:
        prepare_process_output(runtime_request.agent, params)
    except (OSError, ValueError) as exc:  # keep: 原审批已通过，交付目录不可用仍不能让进程开工。
        _LOGGER.warning("进程交付目录未就绪 tool=%s: %s", call.tool_name, exc)
        return _workspace_refusal(call.tool_name, exc)
    return None


def _workspace_refusal(tool_name, exc):
    number = exc.errno if isinstance(exc, OSError) else None
    code = errno.errorcode.get(number, type(exc).__name__)
    if number == errno.ENOSPC:
        advice = "磁盘空间不足，请释放磁盘空间后重试。"
    elif number in (errno.EMFILE, errno.ENFILE):
        advice = "可用文件句柄已耗尽，请关闭不再使用的文件或进程后重试。"
    else:
        advice = "请核对工作区的目录类型和写入权限后重试。"
    return ToolHandlerOutcome(
        tool_name, False, f"WORKSPACE_PREPARATION_FAILED ({code}) 工作区未就绪，工具未启动。{advice}",
        error_code="WORKSPACE_PREPARATION_FAILED", effect_outcome="not_started",
    )


# LLM: 局部导入，和 _record_passive_verification 一样让通用工具运行时不在模块初始化时依赖能力包子系统。
# 函数用途: 返回能力包宿主核验的工具钩子模块（执行前记基线、写后核验）。
def _pack_verification_hooks():
    return pack_verification_hooks


# LLM: 晋升条件仍只读原 ToolRuntimePolicy；实际晋升与参数同步复用 conversation.task_promotion 的活动回合事务，和宿主准备共用原身份。
# 函数用途: 首个实际工作动作沿同一受保护事务绑定持久任务；检索不晋升，停止后不重建任务或反向覆盖权威参数。
def _promote_conversation_task_for_work_tool(
    runtime_request: ToolCallRuntimeRequest,
) -> ToolHandlerOutcome | None:
    """在工具网关唯一执行缝隙按 ToolRuntimePolicy 晋升任务。"""
    tool_name = runtime_request.call.tool_name
    snapshot = runtime_request.request.params.tool_runtime_snapshot
    runtime = snapshot.runtime(tool_name) if snapshot is not None else None
    if runtime is None or not (tool_promotes_task(runtime.runtime_policy, runtime_request.call.arguments)
                               or runtime.runtime_policy.starts_process(runtime_request.call.arguments)):
        return None

    handler_root = getattr(runtime.handler, "workspace_root", None)
    persona_error = _persona_write_guard._persona_runtime_redirect_error(
        runtime_request.agent,
        runtime_request.call.arguments,
        policy=runtime.runtime_policy,
        workspace_root=(
            Path(handler_root).expanduser().resolve(strict=False)
            if handler_root
            else None
        ),
    )
    if persona_error:
        return ToolHandlerOutcome(
            tool_name,
            False,
            persona_error,
            error_code="PERSONA_WRITE_REQUIRES_TOOL",
        )
    current = getattr(runtime_request.agent, "_current_run_params", None)
    attrs = getattr(current, "task_attributes", None) if current is not None else None
    conversation_thread_id = (
        str(attrs.get("conversation_thread_id") or "").strip()
        if isinstance(attrs, dict)
        else ""
    )

    try:
        promoted = task_promotion.promote_work_tool(runtime_request.agent, runtime_request.request.params)
    except (InterruptedError, KeyboardInterrupt, ToolCancelled):
        return ToolHandlerOutcome(
            tool_name or "conversation_task_binding",
            False,
            "CANCELLED: 当前回合已停止，本次工作步骤没有启动。",
            error_code="CANCELLED",
            effect_outcome="not_started",
        )
    except task_promotion.WorkspacePreparationError as exc:
        return _workspace_refusal(tool_name, exc)
    except Exception as exc:
        # 这个步骤尚未进入工具处理器。交给原请求收口核已有账本，保留读取阶段和完整性事实。
        if (recovery_guard.is_retryable_projection_read(exc) or isinstance(exc, runtime_errors.DataCorruptionError)
                or recovery_guard.classify_sqlite_operational_error(exc) == "integrity_review"):
            raise
        _LOGGER.warning("promote conversation task failed: %s", exc, exc_info=True)
        promoted = None
    if promoted is not None:
        return None
    if not conversation_thread_id:
        return None
    return ToolHandlerOutcome(
        tool_name or "conversation_task_binding",
        False,
        "CONVERSATION_TASK_BINDING_FAILED: 当前执行请求无法可靠绑定到持久任务，已阻止本次工作步骤。",
        error_code="CONVERSATION_TASK_BINDING_FAILED",
        effect_outcome="not_started",
    )



# LLM: 生命周期续跑的携带记录没读全（task_attributes 里的结构化不完整事实）时，一次性编排去重 fail-closed：只要有一个
#   待建子代理没有有效的 replacement_for_run_ids，这次 create_subagents 就拦下，不把读不到的前台副作用当成没发生；
#   “有效”直接复用创建边界的口径（create_payload.effective_replacement_ids_per_child：item 覆盖顶层、去空白后非空），
#   不另写一套判断。全部写明接替关系的照常走原去重，非一次性工具不受影响。只读结构化字段，不看正文。
# 函数用途: 判断本次一次性编排调用是否因为本轮工具历史没读全而必须拦下。
def _one_shot_blocked_by_incomplete_carry(params: object, payload: dict[str, object]) -> bool:
    attributes = getattr(params, "task_attributes", None)
    if not isinstance(attributes, dict) or not attributes.get(authority.CONVERSATION_ACTIVE_TURN_CARRY_INCOMPLETE_ATTR):
        return False
    if not _one_shot_tool_call_key(payload):
        return False
    return any(not ids for ids in create_payload.effective_replacement_ids_per_child(payload))


# LLM: 本轮工具历史没读全时的一次性编排拦截结果；拦截只由结构化事实决定，这里的文字只是软引导。
# 函数用途: 生成因为历史读不全而拦下派工的失败结果，并说明唯一的结构化出口 replacement_for_run_ids。
def _incomplete_carry_one_shot_result(payload: dict[str, object]) -> ToolHandlerOutcome:
    tool_name = str(payload.get("tool") or "unknown")
    return ToolHandlerOutcome(
        tool_name,
        False,
        "本轮（含子代理唤醒后的续跑）的工具历史没有读全，无法证明同内容的派工没有做过，系统已拦下这次一次性编排调用。"
        "不要换个说法重复派工；确需另派子代理接替已有 run 时，在 replacement_for_run_ids 里精确写出被接替的 run_id。",
        error_code="TOOL_ONE_SHOT_HISTORY_INCOMPLETE",
    )


# LLM: 一次性编排去重的拦截结果。去重范围是整个活动回合（前台轮加子代理唤醒后的续跑片），拦截与放行只由
#   结构化去重键决定，这里的文字只是软引导；改文案时同步 test_background_active_turn_carry。
# 函数用途: 生成重复派工被拦时返回给模型的失败结果，并说明确需接替旧子代理时要在 replacement_for_run_ids 里写明。
def _duplicate_one_shot_result(payload: dict[str, object]) -> ToolHandlerOutcome:
    tool_name = str(payload.get("tool") or "unknown")
    return ToolHandlerOutcome(
        tool_name,
        False,
        "本轮（含子代理唤醒后的续跑）已经执行过相同的一次性编排工具调用，系统已阻止重复执行。"
        "请基于前面的工具结果直接给最终回答，不要再次调用同一个工具；"
        "确需另派子代理接替已有 run 时，在 replacement_for_run_ids 里精确写出被接替的 run_id。",
        error_code="TOOL_ONE_SHOT_ALREADY_EXECUTED",
    )


def _finished_trace_request(runtime_request: ToolCallRuntimeRequest, result: ToolResult):
    return _finished_trace_request_from_trace(runtime_request.trace_request, result)


def _finished_trace_request_from_trace(trace_request: RunnerToolStageTraceRequest, result: ToolResult):
    return RunnerToolStageTraceRequest(
        agent=trace_request.agent,
        params=trace_request.params,
        tool_rounds=trace_request.tool_rounds,
        idx=trace_request.idx,
        call=trace_request.call,
        result=result,
    )


def _one_shot_result_consumes_key(result: ToolResult) -> bool:
    if not result.ok:
        return False
    return not _orchestration_result_is_blocked(result.output)


def _orchestration_result_is_blocked(output: object) -> bool:
    try:
        payload = json.loads(str(output or ""))
    except (TypeError, json.JSONDecodeError):
        return False
    if not isinstance(payload, dict):
        return False
    return bool(payload.get("blocked"))


# LLM: 内层编排仍记原owner最小工具审计，批上限与普通轮共用 tooling.segment_planning 唯一纯解析器，禁止工具层反向依赖此核心模块；记录不含参数或正文，不是权限来源。
# 函数用途: 为确定只读程序提供宿主并发上限与逐调用审计接线。
def _tool_program_context(runtime_request):
    if runtime_request.call.tool_name != 'tool_program':
        return {}
    thread_context = round_execution._capture_parallel_thread_context(runtime_request.agent)
    # LLM: 只继承当前宿主已验证身份，不从子参数重建线程权限。
    # 函数用途: 在原并行线程协议中执行一次嵌套子调用并对称恢复。
    def run_child(invoke):
        return round_execution.run_with_parallel_thread_context(runtime_request.agent, thread_context, invoke)
    params = runtime_request.request.params
    attributes = params.task_attributes if isinstance(params.task_attributes, dict) else {}
    limit = segment_planning.parse_optional_batch_limit(attributes.get('max_parallel_tool_calls'))
    if limit is None:
        limit = segment_planning.parse_optional_batch_limit(getattr(runtime_request.agent.config, 'max_parallel_tool_calls', None))
    # LLM: 原执行器回调的call/result是事实，绝不把模型自报状态或参数正文写成审计。
    # 函数用途: 写一次内部调用最小事件，和原程序外层记录分别定位。
    def observe(call, result):
        minimal_tool_audit.archive_minimal_tool_audit(runtime_request.agent, params, {
            'tool':call.tool_name, 'call_id':call.call_id, 'operation_id':call.operation_id,
            'ok':result.ok, 'handler_executed':result.handler_executed,
            'error_code':result.error_code, 'reported_error_code':result.reported_error_code,
            'effect_outcome':result.effect_outcome, 'failure_stage':result.failure_stage,
            'parameters':dict(call.arguments), 'tool_result_envelope':result.metadata.get('handler_details', {})})
    return {'nested_tool_thread_runner':run_child, 'nested_tool_result_sink':observe, 'max_parallel_tool_calls':segment_planning.resolve_parallel_batch_limit(
        limit, segment_planning.parse_optional_batch_limit(attributes.get('max_tool_calls_per_round')))}
