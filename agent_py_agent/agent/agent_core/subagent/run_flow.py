# LLM: 原审批纯退休未结只同对象传播和核收；普通同码不升级，物理未知优先，不以清理完成签发终态或释放资源。
# LLM: 原child工作片仍走main唯一模型/attempt与收口，原运输未结不转普通失败或模型重放。
# 模块用途: 运行原子代理模型轮并保持精确执行来源，撤权后不保存迟到提示或结果。
# LLM: 同一 child turn 的 Compact 重试保留展示与已评估事实，下一 Goal turn 清零；拒绝记忆仍属原 attempt，失败沿原生命周期。
# 模块用途: 执行子代理并保存结果；overflow来源延迟到完整请求准备后压缩，同轮展示失效后不复活。

from __future__ import annotations

import logging
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass, replace
from functools import partial

from ...action_protocol import RunScope
from ...backends.bounded_call import BoundedCallExitUnconfirmedError
from ...common.nofollow_fs import NoFollowPathError
from ...common.owner_write_errors import ToolWriteContextUnavailable
from ...concurrency.interrupt import is_interrupted
from ...conversation.agent_thread import (
    AgentThreadTurnInput,
    append_subagent_thread_commentary,
    append_subagent_thread_result,
    ensure_subagent_thread,
    prepare_subagent_thread_turn,
)
from ...conversation.authority import (
    AGENT_THREAD_ID_ATTR,
    CONVERSATION_REQUEST_ID_ATTR,
    CONVERSATION_TRANSCRIPT_AUTHORITATIVE_ATTR,
)
from ...conversation.compact_progress import COMPACT_TRIGGER_PREFLIGHT
from ...conversation.host_actor import task_host_actor
from ...memory_archive.agent_run_workspace import write_agent_run_text_nofollow
from ...runtime_context import RunScopeBinding, bind_run_scope, run_scope_for_owner
from ...subagents.context_bundle_refs import runtime_task_attributes
from ...turn_end import result_turn_end_reason
from ..runtime.loop_models import RunParams, RuntimeContextRequest
from .params import (
    SubagentFinalizeParams,
    SubagentProbeParams,
    SubagentRunFailureParams,
    SubagentRunParams,
)


@dataclass(frozen=True)
class SubagentModelTurnBundle:
    options: SubagentRunParams
    active_attempt_id: str
    context: object
    prompt: str


# LLM: This immutable carrier groups only one provider iteration's changing
# transcript/carry state and the exact attempt's rejection memory; it never carries approval grants.
# 类用途: 收拢一次子代理模型调用会变化的 Compact 续接材料，避免长参数列表和字段错位。
@dataclass(frozen=True)
class SubagentModelIteration:
    current: object
    carried_archive_tool_calls: list[dict[str, object]]
    carried_active_turn_user_inputs: list[dict[str, object]]
    transcript_sink: object
    runtime_rejected_actions: list[dict[str, str]]


# LLM: 原溢出请求不产生身份或权限；run_params 仅指向同轮宿主参数，二次准备须读取失效回调清过的当前展示，不复活 frozen surface。
# 类用途: 收拢子代理压缩的代次、轨迹和缓存面；内部defer供真实恢复轮完整准备，缺原参数不补造事实。
@dataclass(frozen=True)
class SubagentOverflowCompactRequest:
    prompt: str
    attempt_id: str
    task_attributes: dict[str, object]
    current: object
    carried_archive_tool_calls: list[dict[str, object]]
    progress_callback: object
    model_surface: object
    conversation_turn_id: str = ""
    run_params: RunParams | None = None
    defer_compact: bool = False


# LLM: exact attempt 先登记真实执行器，再开启可选首次请求准备；退出同时清理范围并记录执行器退出，不新增 task/attempt。
# 函数用途: 执行并记录同一子代理工作片，干跑不登记执行器，不改变原取消和结果收口语义。
def run_subagent_flow(lifecycle, options: SubagentRunParams):
    """Run one subagent task from prompt construction through result persistence."""
    active_attempt_id = _prepare_subagent_attempt(lifecycle, options)
    if options.dry_run:
        _, prompt = _build_prompt(lifecycle, options)
        return lifecycle.record_dry_run(options.run_id, active_attempt_id, prompt)

    from ...runtime_db.executor_liveness import attempt_executor
    from .model_selection import subagent_first_request_scope

    with attempt_executor(lifecycle.agent.subagents.runtime_db, options.run_id, active_attempt_id), subagent_first_request_scope(
        lifecycle.agent, options.run_id, active_attempt_id,
    ):
        return _run_prepared_subagent(lifecycle, options, active_attempt_id)


# LLM: 本函数运行在已登记的执行器内部；结果与异常沿原生命周期入口处理，不新增业务完成裁决。
# 函数用途: 依次探测、构造提示并执行当前子代理工作片。
def _run_prepared_subagent(lifecycle, options: SubagentRunParams, active_attempt_id: str):

    probe_blocked = _probe_subagent_channel(lifecycle, options, active_attempt_id)
    if probe_blocked is not None:
        return probe_blocked

    # _build_prompt 只在确定要真跑(非 dry_run、未被 probe 拦)后构造一次。原先在函数开头
    # 无条件先调一次,非 dry_run 路径里那次结果会被这里覆盖、probe 也不用它,纯属重复构造
    # (白做一次 skill 检索 + prompt 拼装)。task1 自动审计发现,已核实首次调用结果在非
    # dry_run 路径下未被使用;dry_run 分支自带一次,语义不变。
    context, prompt = _build_prompt(lifecycle, options)
    _persist_runner_prompt_before_model(lifecycle.agent, options.run_id, prompt)
    return _run_and_finalize_subagent(
        lifecycle,
        SubagentModelTurnBundle(options, active_attempt_id, context, prompt),
    )


def _prepare_subagent_attempt(lifecycle, options: SubagentRunParams) -> str:
    active_attempt_id = str(options.attempt_id or "").strip()
    return lifecycle.prepare_attempt(
        options.run_id,
        dry_run=options.dry_run,
        active_attempt_id=active_attempt_id,
        retry_reason=options.retry_reason,
    )


def _build_prompt(lifecycle, options: SubagentRunParams):
    return lifecycle.build_prompt(options.run_id, options.max_cards, options.instruction)


def _probe_subagent_channel(lifecycle, options: SubagentRunParams, active_attempt_id: str):
    return lifecycle.probe_channel(
        SubagentProbeParams(
            options.run_id,
            active_attempt_id,
            options.max_cards,
            options.instruction,
            options.probe,
        )
    )


# LLM: 原child prompt属于已受理attempt；只在原短事务门内写文件，撤权后不得落盘迟到提示。
# 函数用途: 模型执行前保存本次原提示，保持原路径和缺省无文件行为。
def _persist_runner_prompt_before_model(agent, run_id: str, prompt: str) -> str:
    task = agent.subagents.load(run_id)
    prompt_file = str(getattr(task, "runner_prompt_file", "") or "")
    if not prompt_file:
        return ""
    manager = agent.subagents
    owner_home = (manager.owner_scope_root or manager.owner_home_dir) if "owner_home_dir" in dir(manager) else ""
    task_root = task.task_workspace_dir if "task_workspace_dir" in dir(task) else ""
    try:
        write_agent_run_text_nofollow(prompt_file, prompt, task_root=task_root, owner_home=owner_home)
    except NoFollowPathError as exc:
        reason = str(exc)
        logging.getLogger(__name__).warning("%s", reason)
        return reason
    return ""


# LLM: 同一执行轮绑定原线程；后端退出与写入来源未确认时保留原异常。
# LLM: 原审批退休异常在准备/执行两个catch保同对象，不能生成普通runner_result或重排。
# 函数用途: 在原子代理上下文执行模型轮，未结交原父请求Future，正常/普通失败沿原链。
def _run_and_finalize_subagent(lifecycle, bundle: SubagentModelTurnBundle):
    agent = lifecycle.agent
    options = bundle.options
    task_for_attrs = agent.subagents.load(options.run_id)
    task_attributes = runtime_task_attributes(task_for_attrs)
    try:
        thread = ensure_subagent_thread(agent.subagents, task_for_attrs)
        if thread is None:
            raise RuntimeError("subagent ConversationStore is unavailable")
    except (BoundedCallExitUnconfirmedError, ToolWriteContextUnavailable):
        raise
    except Exception as exc:
        propagate, result = _handle_subagent_turn_exception(lifecycle, bundle, options, exc)
        if propagate:
            raise
        return result
    task_attributes.update(
        {
            # 会话运行时 会给每个 child 新建 thread，同时单独保留 parent_thread_id 谱系。
            # 本项目继承的 conversation_thread_id 继续拥有父 workspace/task link，
            # 只有 agent_thread_id 才拥有 child 自己的模型 transcript。
            AGENT_THREAD_ID_ATTR: thread.thread_id,
            CONVERSATION_REQUEST_ID_ATTR: bundle.active_attempt_id,
            CONVERSATION_TRANSCRIPT_AUTHORITATIVE_ATTR: True,
        }
    )
    scope = RunScope(
        request_id=bundle.active_attempt_id,
        attempt_id=bundle.active_attempt_id,
        session_id=str(task_attributes.get("conversation_thread_id") or ""),
        task_id=task_for_attrs.root_id or options.run_id,
        run_id=options.run_id,
        parent_run_id=task_for_attrs.parent_id,
        root_run_id=task_attributes["root_run_id"],
        depth=task_for_attrs.depth,
        agent_kind="grandchild_agent" if task_for_attrs.depth > 1 else "child_agent",
    )
    binding = RunScopeBinding(run_scope_for_owner(agent, scope), True, task_attributes)
    with bind_run_scope(agent, binding):
        try:
            result = _run_subagent_model_turn(
                lifecycle,
                bundle.prompt,
                bundle.context,
                task_attributes,
                task=task_for_attrs,
                attempt_id=bundle.active_attempt_id,
            )
        except (BoundedCallExitUnconfirmedError, ToolWriteContextUnavailable):
            raise
        except Exception as exc:
            propagate, result = _handle_subagent_turn_exception(lifecycle, bundle, options, exc)
            if propagate:
                raise
            return result

    return lifecycle.finalize_run(
        SubagentFinalizeParams(
            options.run_id,
            bundle.active_attempt_id,
            result,
            bundle.context,
            bundle.prompt,
        )
    )


def _handle_subagent_turn_exception(lifecycle, bundle, options, exc):
    # 保留两处原始异常帧，未确认退出和审批回收异常均由调用方原地重抛。
    from ...conversation.agent_tool_approval import find_approval_retirement_error
    from ...gateway_parts.request_errors import request_resource_exit_unconfirmed

    if request_resource_exit_unconfirmed(exc):
        return True, None
    if find_approval_retirement_error(exc) is not None:
        _settle_subagent_approval_retirement(lifecycle, bundle, exc)
        return True, None
    return False, lifecycle.handle_run_failure(
        SubagentRunFailureParams(
            options.run_id,
            bundle.active_attempt_id,
            exc,
            bundle.context,
            bundle.prompt,
        )
    )


# LLM: 仅本child/孙子原scope与原canonical attempt相同且其真实core运行已结时走原failure生命周期；不借父scope、旧Context或同码异常结束其它任务。
# 函数用途: 把子代理负向调用失败与permission清理债务分开，原结果落盘后仍向原Future传同一错误。
def _settle_subagent_approval_retirement(lifecycle, bundle, error):
    from ...conversation.agent_tool_approval import (
        approval_retirement_obligation,
        approval_retirement_runs_closed,
    )
    from ...gateway_parts.request_errors import request_resource_exit_unconfirmed

    fact = approval_retirement_obligation(error)
    if (fact is None or request_resource_exit_unconfirmed(error) or fact.scope.agent_kind != "subagent"
            or fact.scope.run_id != bundle.options.run_id or fact.scope.execution_attempt_id != bundle.active_attempt_id
            or not approval_retirement_runs_closed(error)):
        return False
    task = lifecycle.agent.subagents.load(bundle.options.run_id)
    if task.runner_active_attempt_id != bundle.active_attempt_id:
        return False
    closeout = InterruptedError("原审批调用已取消") if fact.decision.decision == "cancelled" else error
    lifecycle.handle_run_failure(SubagentRunFailureParams(bundle.options.run_id, bundle.active_attempt_id,
        closeout, bundle.context, bundle.prompt))
    current = lifecycle.agent.subagents.load(bundle.options.run_id)
    return (not current.runner_active_attempt_id and current.id == bundle.options.run_id
            and current.status == "FAILED" and bool(current.runner_result_file) and current.ended_at > 0
            and approval_retirement_runs_closed(error))


# LLM: Goal persistence reuses the exact runner, permission scope and rejection list; fresh attempts allocate their own list.
# 函数用途: 子代理目标未完成时接着执行下一对话轮，普通 prompt-only 派工仍只执行原有模型循环。
def _run_subagent_model_turn(lifecycle, prompt, context, task_attributes, *, task, attempt_id):
    from ...conversation.goal_delegation import active_delegated_goal_after_turn
    from ...conversation.goal_prompting import continuation_prompt

    turn_number = 0
    runtime_rejected_actions: list[dict[str, str]] = []
    while True:
        turn_id = f"{attempt_id}-goal-{turn_number}" if turn_number else attempt_id
        result = _run_subagent_conversation_turn(
            lifecycle, AgentThreadTurnInput(prompt, attempt_id, turn_id), context, task_attributes, task=task,
            runtime_rejected_actions=runtime_rejected_actions,
        )
        goal = active_delegated_goal_after_turn(lifecycle.agent, task, result)
        if goal is None:
            return result
        turn_number += 1
        prompt = continuation_prompt(goal)


# LLM: 展示及已评估事实仅属于 AgentThreadTurnInput.turn_id；同 attempt 的下一 Goal turn 清零，回调只改本地参数，Compact/CAS/取消仍沿原合同。
# 函数用途: 使用child独立历史执行一轮，完整恢复请求与摘要同次提交和发送，同轮压缩不重复推荐。
def _run_subagent_conversation_turn(
    lifecycle,
    turn: AgentThreadTurnInput,
    context,
    task_attributes: dict[str, object],
    *,
    task: object,
    runtime_rejected_actions: list[dict[str, str]],
):
    agent = lifecycle.agent
    prompt, attempt_id, conversation_turn_id = turn.prompt, turn.attempt_id, turn.turn_id
    carried_archive_tool_calls: list[dict[str, object]] = []
    carried_active_turn_user_inputs: list[dict[str, object]] = []
    native_compact_carry = None
    run_params = None
    thread = ensure_subagent_thread(getattr(agent, "subagents", None), task)
    if thread is None:
        raise RuntimeError("subagent ConversationStore is unavailable")
    transcript_sink = _open_subagent_transcript_sink(agent, task, thread, turn)
    compact_progress = (
        transcript_sink.write_conversation_compact_progress
        if transcript_sink is not None
        else None
    )
    model_surface = _subagent_compact_model_surface(context)
    try:
        current = _prepare_initial_subagent_context(agent, task, turn, compact_progress, model_surface)
        model_iteration = 0
        # 首轮是发送前按完整请求的自动预检；之后每轮由上一轮溢出结果的 runtime_source 说明触发来源。
        compact_trigger_source = COMPACT_TRIGGER_PREFLIGHT
        while True:
            model_iteration += 1
            if transcript_sink is not None:
                transcript_sink.begin_model_attempt(model_iteration)
            previous_params = run_params
            run_params = _subagent_model_run_params(
                context=context,
                prompt=prompt,
                attempt_id=attempt_id,
                task_attributes=task_attributes,
                host_channel_actor=task_host_actor(agent, task),
                iteration=SubagentModelIteration(
                    current=current,
                    carried_archive_tool_calls=carried_archive_tool_calls,
                    carried_active_turn_user_inputs=carried_active_turn_user_inputs,
                    transcript_sink=transcript_sink,
                    runtime_rejected_actions=runtime_rejected_actions,
                ),
            )
            run_params.partial_turn_callback = partial(
                _persist_subagent_partial_result, agent, task, turn,
            )
            run_params.native_compact_carry = native_compact_carry
            run_params.conversation_turn_id = conversation_turn_id
            _bind_subagent_presentation(run_params, previous_params, conversation_turn_id)
            result, current = _run_subagent_recovery_attempt(
                agent, run_params, current, task=task, turn=turn, progress_callback=compact_progress,
                force_compact=model_iteration != 1, trigger_source=compact_trigger_source,
            )
            if str(getattr(result, "runtime_status", "") or "").strip().lower() != (
                "context_overflow"
            ):
                _complete_subagent_conversation_turn(agent, task, turn, result, transcript_sink)
                return result
            compact_trigger_source = str(getattr(result, "runtime_source", "") or "")
            (
                carried_archive_tool_calls,
                carried_active_turn_user_inputs,
                native_compact_carry,
            ) = _next_subagent_overflow_carry(
                result,
                carried_archive_tool_calls,
                carried_active_turn_user_inputs,
            )
            run_params.native_compact_carry = native_compact_carry
            refreshed = _compact_subagent_overflowing_turn(
                agent,
                task,
                SubagentOverflowCompactRequest(
                    prompt=prompt,
                    attempt_id=attempt_id,
                    conversation_turn_id=conversation_turn_id,
                    task_attributes=task_attributes,
                    current=current,
                    carried_archive_tool_calls=carried_archive_tool_calls,
                    progress_callback=compact_progress,
                    model_surface=_pending_subagent_compact_model_surface(
                        context,
                        carried_archive_tool_calls,
                        run_params=run_params,
                    ),
                    run_params=run_params, defer_compact=True,
                ),
            )
            current = refreshed
    except Exception:
        if transcript_sink is not None:
            transcript_sink.fail()
        raise
    finally:
        _trim_subagent_transcript(agent, task, enabled=transcript_sink is not None)


# LLM: 初轮只读独立child来源并保留原停止检查；真实提示和工具面必须等请求安全点冻结后才评估自动阈值。
# 函数用途: 为子代理首个模型轮记录用户输入、冻结当前历史，不提前执行压缩或重复采集提示。
def _prepare_initial_subagent_context(agent, task, turn, compact_progress, model_surface):
    return prepare_subagent_thread_turn(
        agent, task, turn=turn, progress_callback=compact_progress,
        interrupt_check=is_interrupted, model_surface=model_surface, defer_compact=True,
    )


# LLM: 首轮有历史时自动预检，溢出轮强制恢复；scope仅覆盖一次原agent.run，成功CAS后的host_state回到原循环。
#   恢复宿主按 trigger_source 区分本地预检和供应商拒绝，限制未提交时的原请求续跑。
# 函数用途: 用当前子代理完整准备执行一次模型尝试，并带回实际已提交的新历史。
def _run_subagent_recovery_attempt(agent, params, current, *, task, turn, progress_callback, force_compact=True,
                                   trigger_source=""):
    from ...model_request_selection import model_request_selection_scope
    from .compact_recovery import prepare_subagent_compact_recovery

    recovery = None
    if (current.compact_source is not None
            and (current.compact_source.messages or params.carried_archive_tool_calls
                 or params.native_compact_carry is not None)):
        recovery = prepare_subagent_compact_recovery(
            agent, current, task, turn, progress_callback=progress_callback, interrupt_check=is_interrupted,
            force=force_compact, trigger_source=trigger_source,
        )
    with model_request_selection_scope(recovery) if recovery is not None else nullcontext():
        result = agent.run(turn.prompt, params=params)
    return result, recovery.host_state if recovery is not None and recovery.committed else current


# LLM: 只在宿主明确相同 turn_id 时读取上一实际 RunParams；不从 attempt、历史或 carrier.binding 推断同轮，不持久化。
# 函数用途: 给 child 当次运行绑定原展示回传；无上次参数就未评估，失效 None 则保持已评估，避免压缩后重发推荐。
def _bind_subagent_presentation(params: RunParams, previous: RunParams | None, turn_id: str) -> None:
    same_turn = bool(turn_id) and previous is not None and previous.capability_presentation_turn_id == turn_id
    params.capability_presentation = previous.capability_presentation if same_turn else None
    params.capability_presentation_evaluated = previous.capability_presentation_evaluated if same_turn else False
    params.capability_presentation_turn_id = turn_id

    # LLM: 回调仅修改本轮原参数；清选择不清已评估事实，不改变身份、授权、工具记录或取消合同。
    # 函数用途: 让后续 Compact 和重试读取本次模型或压缩复核后的当前展示。
    def retain_presentation(value) -> None:
        params.capability_presentation = value
        params.capability_presentation_evaluated = True

    params.capability_presentation_callback = retain_presentation


# LLM: 异常与正常结果共用 child 的 canonical 出口；不能用父 thread 或 attempt 代替本次独立 turn。
# 函数用途: 在子代理异常退出前幂等保留原生历史，不投递成功正文或启动下一轮。
def _persist_subagent_partial_result(agent, task, turn, result) -> None:
    append_subagent_thread_result(agent, task, attempt_id=turn.attempt_id, turn_id=turn.turn_id, result=result)


# LLM: Normalize typed Goal stop before canonical history/display publication; completing a logical turn does not settle its runner.
# 函数用途: 保存子代理某一对话轮的完整回复并同步界面，下一 Goal 轮使用新轮次编号，不覆盖本轮。
def _complete_subagent_conversation_turn(agent, task, turn, result, transcript_sink):
    from ...conversation.goal_delegation import active_delegated_goal_after_turn

    active_delegated_goal_after_turn(agent, task, result)
    append_subagent_thread_result(agent, task, attempt_id=turn.attempt_id, result=result, turn_id=turn.turn_id)
    if transcript_sink is not None:
        transcript_sink.finish(final_text=str(getattr(result, "response", "") or ""), publish_final=True,
                               end_reason=result_turn_end_reason(result))


# LLM: Overflow retries may carry only typed tool progress and active-turn input records. These
# values prevent replay but never authorize a retry without a committed Compact generation.
# 函数用途: 复用公共归并器携带原生IR、完整工具账与插话，过滤原循环已经释放的输入后交给正式Compact。
def _next_subagent_overflow_carry(
    result: object,
    carried_archive_tool_calls: list[dict[str, object]],
    carried_active_turn_user_inputs: list[dict[str, object]],
) -> tuple[list[dict[str, object]], list[dict[str, object]], object]:
    from ...conversation.compact_carry import (
        compact_overflow_carry,
        native_compact_carry_from_result,
    )

    native_carry = native_compact_carry_from_result(result)
    released_input_ids = native_carry.released_input_ids if native_carry is not None else ()
    next_archive, next_inputs = compact_overflow_carry(
        carried_archive_tool_calls=carried_archive_tool_calls,
        carried_active_turn_user_inputs=carried_active_turn_user_inputs,
        result_archive_tool_calls=getattr(result, "archive_tool_calls", None),
        result_active_turn_user_inputs=getattr(result, "active_turn_user_inputs", None),
        released_input_ids=released_input_ids,
    )
    return next_archive, next_inputs, native_carry


# LLM: transcript与活动归档都必须在下一真实render/select完整计量后推进同一ConversationThread代次；缺来源不能重试。
# 函数用途: 子代理上下文溢出时刷新同scope来源并安排恢复，提交延迟到真实模型请求。
def _compact_subagent_overflowing_turn(
    agent: object,
    task: object,
    request: SubagentOverflowCompactRequest,
) -> object:
    from .model_selection import canonical_subagent_model_scope

    # 前一真实请求可在摘要前清除推荐；下一准备必须看当前参数，不能复活旧展示快照。
    model_surface = request.model_surface
    if request.run_params is not None:
        model_surface = replace(model_surface, capability_presentation=request.run_params.capability_presentation)
    with canonical_subagent_model_scope(agent, task.id):
        refreshed = prepare_subagent_thread_turn(
            agent,
            task,
            turn=AgentThreadTurnInput(request.prompt, request.attempt_id, request.conversation_turn_id),
            force=not request.defer_compact, defer_compact=request.defer_compact,
            progress_callback=request.progress_callback,
            interrupt_check=is_interrupted,
            model_surface=model_surface,
        )
        if (request.defer_compact and refreshed.compact_source is not None
                and (refreshed.compact_source.messages or request.carried_archive_tool_calls
                     or (request.run_params is not None and request.run_params.native_compact_carry is not None))):
            return refreshed
        if refreshed.compact_generation > request.current.compact_generation:
            return refreshed
        raise RuntimeError("subagent thread cannot compact without a prepared source")


# LLM: Public display setup is explicitly best effort and must remain separate from
# child authority. Keep the stable request identity tied to the exact run/attempt.
# 函数用途: 为本次子代理尝试建立公开过程流；展示存储不可用时安静降级，不中断真实任务。
def _open_subagent_transcript_sink(agent, task: object, current, turn: AgentThreadTurnInput):
    from ...conversation.agent_transcript import (
        append_agent_transcript_event,
        begin_agent_transcript_turn,
    )
    from ...conversation.background_transcript import BackgroundTranscriptSink

    run_id = str(getattr(task, "id", "") or "")
    try:
        return BackgroundTranscriptSink(
            agent,
            thread_id=current.thread_id,
            task_id=run_id,
            request_id=begin_agent_transcript_turn(
                agent,
                run_id=run_id,
                attempt_id=turn.turn_id or turn.attempt_id,
            ),
            event_writer=append_agent_transcript_event,
            child_commentary_writer=partial(append_subagent_thread_commentary, agent, task,
                thread_id=current.thread_id, attempt_id=turn.attempt_id, turn_id=turn.turn_id),
        )
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


# LLM: Every compact generation reuses this exact task-local RunParams contract and its applied
# Compact scope; its first injection slot exists even when empty, so recovery can replace the same frozen fragment.
# Later tool coverage must not read a different checkpoint than the seed.
# display callbacks are observers and cannot alter ids, permissions, or carry state. Rejections
# share the outer attempt's list; approvals are never promoted into this carrier.
# 函数用途: 组装子代理模型调用参数与原记录的宿主 actor，初轮和 Compact 后续轮保持同一身份。
def _subagent_model_run_params(
    *,
    context,
    prompt: str,
    attempt_id: str,
    task_attributes: dict[str, object],
    iteration: SubagentModelIteration,
    host_channel_actor=None,
) -> RunParams:
    from ..runner.prompts import subagent_runner_system_prompt

    return RunParams(
        inject=[iteration.current.injection],
        save=True,
        allowed_tools=context.allowed_tools,
        write_boundary=context.write_boundary,
        request_id=attempt_id,
        attempt_id=attempt_id,
        run_id=context.run_id,
        task_id=context.root_id or context.run_id,
        task_attributes=task_attributes,
        host_channel_actor=host_channel_actor,
        system_prompt_override=subagent_runner_system_prompt(context),
        source="subagent_run_model_turn",
        resume_context=False,
        context_scope="task_local",
        root_user_prompt=prompt,
        carried_archive_tool_calls=list(iteration.carried_archive_tool_calls),
        carried_active_turn_user_inputs=list(iteration.carried_active_turn_user_inputs),
        runtime_rejected_actions=iteration.runtime_rejected_actions,
        conversation_history_seed=iteration.current.history_seed,
        compact_context=iteration.current.compact_context,
        on_chunk=iteration.transcript_sink,
    )


# LLM: 身份及当前输入只复制原 RunParams，不取 carrier.binding；没有实际参数的预运行准备不回传已评估，当前授权和原快照仍唯一。
# 已加载工具仅按输入首见顺序去重，不能排序或先转set，不改变allowed_tools和身份。
# 函数用途: 为 child/grandchild 压缩构造与实际模型轮一致的缓存面，同步携带本轮展示的原清除回调。
def _subagent_compact_model_surface(
    context: object,
    *,
    loaded_tool_names: object = (),
    run_params: RunParams | None = None,
) -> object:
    from ...conversation.compact_provider_surface import ConversationCompactModelSurface
    from ..runner.prompts import subagent_runner_system_prompt

    allowed = getattr(context, "allowed_tools", None)
    return ConversationCompactModelSurface(
        allowed_tools=tuple(allowed) if allowed is not None else None,
        system_prompt_override=subagent_runner_system_prompt(context),
        context_scope="task_local",
        loaded_tool_names=tuple(dict.fromkeys(
            str(item).strip() for item in (loaded_tool_names or ()) if str(item).strip()
        )),
        presentation_context=(RuntimeContextRequest(
            user_prompt=run_params.root_user_prompt, inject=[], resume_context=False,
            context_scope=run_params.context_scope, allowed_tools=deepcopy(run_params.allowed_tools),
            write_boundary=deepcopy(run_params.write_boundary), request_id=run_params.request_id,
            run_id=run_params.run_id, task_id=run_params.task_id,
            task_attributes=deepcopy(run_params.task_attributes), source="conversation_compact_summary", save=False,
            workspace_ref=run_params.workspace_ref,
        ) if run_params is not None else None),
        capability_presentation=run_params.capability_presentation if run_params is not None else None,
        capability_presentation_turn_id=run_params.capability_presentation_turn_id if run_params is not None else "",
        capability_presentation_callback=run_params.capability_presentation_callback if run_params is not None else None,
    )


# LLM: 工具发现沿typed归档有序恢复，不能先走旧set入口丢序；展示只读当前RunParams，不从正文推测选择或执行权。
# 函数用途: 恢复本轮一次性 schema，并把原宿主展示交给 transcript Compact 复核。
def _pending_subagent_compact_model_surface(
    context: object,
    records: list[dict[str, object]],
    *,
    run_params: RunParams | None = None,
) -> object:
    from ...tooling.tool_search_state import ordered_carried_loaded_tool_names

    return _subagent_compact_model_surface(
        context,
        loaded_tool_names=ordered_carried_loaded_tool_names(records),
        run_params=run_params,
    )


# LLM: Trimming applies only to the lossy public event projection and is best
# effort. Never translate a trim failure into a child lifecycle failure.
# 函数用途: 子代理一轮结束后收缩公开展示文件，失败时不影响任务收口。
def _trim_subagent_transcript(agent, task: object, *, enabled: bool) -> None:
    if not enabled:
        return
    from ...conversation.agent_transcript import compact_agent_transcript_events

    try:
        compact_agent_transcript_events(
            agent,
            run_id=str(getattr(task, "id", "") or ""),
        )
    except (OSError, RuntimeError, TypeError, ValueError):
        pass
