# LLM: Gateway只投影自己的历史与注入位置；完整准备、取消、摘要和CAS复用core共享恢复，不另建持久状态。
# 模块用途: 将Gateway的原上下文和边界事件接到完整请求压缩恢复。
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from functools import partial
from pathlib import Path

from .agent_core.compact_request_recovery import (
    CompactRecoveryMaterial,
    PreparedCompactRecovery,
    project_recovery_compact_context,
    replace_recovery_history,
)
from .agent_core.tool_request_projection import project_tool_loop_request
from .conversation.compact_guard import ConversationCompactError
from .gateway_parts import request_context, request_prompt
from .gateway_parts.stream_writer import publish_gateway_compact_boundary


# LLM: 初次自动准备和原overflow入口共用；作用域绑定准确agent/request/thread，摘要和child不能消费Gateway来源。
#   trigger_source 是调用方给出的结构化触发来源（compact_progress.COMPACT_TRIGGER_*），只透传到压缩进度事件。
# 函数用途: 为一次Gateway恢复组装原历史投影和成功边界回调，公共恢复器负责实际提交。
def prepare_gateway_compact_recovery(context, conversation, *, reload_checkpoint=None, force=True, trigger_source=""):
    # LLM: 匹配结构化身份，不从提示正文认领来源，task_local保持独立。
    # 函数用途: 把完整恢复限制到当前Gateway请求。
    def matches(params):
        return (params.request_id == context.request_id and params.context_scope != "task_local"
                and (params.task_attributes or {}).get("conversation_thread_id") == conversation.thread_id)

    return PreparedCompactRecovery(
        context.agent, conversation.compact_source, conversation, matches,
        partial(_project_recovery_candidate, context, conversation), exclude_request_id=context.request_id,
        project_active_candidate=partial(
            _project_gateway_active_candidate, (context, conversation),
        ),
        progress_callback=request_context._gateway_compact_progress_callback(
            context.on_chunk, store=context.agent.conversation_store, thread=conversation.compact_source.thread,
        ), on_commit=partial(publish_gateway_compact_boundary, context.on_chunk), force=force,
        trigger_source=str(trigger_source or ""),
        rebuild_refused=partial(_rebuild_refused_checkpoint, context, reload_checkpoint) if reload_checkpoint is not None else None,
    )


def _rebuild_refused_checkpoint(context, reload_checkpoint, params, frozen, advanced):
    # 沿 Gateway 原 owner、范围与历史入口读取；不重跑回合或任何工具。
    fresh = reload_checkpoint()
    application = fresh.compact_context
    if (application is None or fresh.compact_source is None or application.scope != params.compact_context.scope
            or application.thread_id != advanced.thread_id or (application.view.generation, application.view.checkpoint_id)
            != (advanced.compact_generation, advanced.compact_checkpoint_id)):
        raise ConversationCompactError("无法按本次拒绝核实最新会话来源；保留原记录，未重发。",
                                       code="COMPACT_SOURCE_CHANGED")
    current, request = replace_recovery_history(
        params, frozen, history_seed=request_prompt.gateway_conversation_history_seed(fresh),
        injection=request_prompt._conversation_prompt_section(fresh), injection_index=len(context.request.get("inject", [])),
        compact_context=fresh.compact_context,
    )
    projection = project_tool_loop_request(request)
    if projection.status != "ready":
        raise ConversationCompactError("新检查点完整请求不可投影，未重发。", code="COMPACT_REQUEST_PROJECTION_UNKNOWN")
    return CompactRecoveryMaterial(fresh, current, request, projection)


# LLM: 候选保留行必须完整投影给容量门，不套展示窗口；只改已有注入位置和同scope视图，CAS前不发布。
# 候选历史与普通准备共用同一只读来源规则，只在发送边界物化。
# 函数用途: 生成候选的完整下一请求和对应参数，所有更改都在副本，成功 CAS 前不安装。
def _project_recovery_candidate(context, conversation, params, frozen, view):
    if not view.is_candidate:
        return CompactRecoveryMaterial(conversation, params, frozen, project_tool_loop_request(frozen))
    from .conversation.technical_continuation import active_user_input_yield_parked_task_id

    parked = active_user_input_yield_parked_task_id(
        getattr(context.agent, "conversation_store", None),
        getattr(getattr(conversation, "compact_source", None), "thread", None),
    )
    history_source = request_context._gateway_history_source(view.messages, context.request_id,
                                                             parked_task_id=parked)
    root = str(getattr(getattr(context.agent, "home_paths", None), "owner_compact_dir", "") or "")
    if not root:
        raise ConversationCompactError("缺少原 Compact 证据地址", code="COMPACT_REQUEST_PROJECTION_UNKNOWN")
    candidate_context = project_recovery_compact_context(conversation.compact_context, view)
    candidate = replace(
        conversation, compact_summary=view.summary, compact_generation=view.compact_generation,
        compact_operation_evidence=deepcopy(view.operation_evidence),
        recent_operation_evidence=deepcopy(view.recent_operation_evidence),
        compact_operation_evidence_ref=(
            str(Path(root) / "conversations" / f"{view.thread_id}.jsonl")
            if candidate_context is None or candidate_context.scope.kind == "thread" else ""
        ),
        history_source=history_source, compact_context=candidate_context, compact_source=None,
    )
    seed = request_prompt.gateway_conversation_history_seed(candidate)
    candidate_params, prepared = replace_recovery_history(
        params, frozen, history_seed=seed, injection_index=len(context.request.get("inject", [])),
        injection=request_prompt._conversation_prompt_section(candidate),
        compact_context=candidate_context,
    )
    return CompactRecoveryMaterial(candidate, candidate_params, prepared, project_tool_loop_request(prepared))


# LLM: 绑定原host和scope/view；只替换摘要与会话注入，公共层随后按同一来源替换工具IR。
# 函数用途: 空历史但已有活动工具时，以同一候选材料计量并准备提交后的业务请求。
def _project_gateway_active_candidate(binding, params, frozen, summary, retained, generation, *, provider_compaction=None):
    from .agent_core.compact_request_recovery import active_candidate_compact_context

    context, conversation = binding
    application = conversation.compact_context
    if application is None:
        raise ConversationCompactError("缺少原 Compact 应用范围", code="COMPACT_REQUEST_PROJECTION_UNKNOWN")
    candidate_context = active_candidate_compact_context(
        application, summary=summary, generation=generation, provider_compaction=provider_compaction,
    )
    candidate = replace(
        conversation, compact_summary=summary, compact_generation=generation,
        compact_context=candidate_context, compact_source=None,
    )
    seed = request_prompt.gateway_conversation_history_seed(candidate)
    candidate_params, prepared = replace_recovery_history(
        params, frozen, history_seed=seed, compact_context=candidate_context,
        injection=request_prompt._conversation_prompt_section(candidate),
        injection_index=len(context.request.get("inject", [])),
    )
    return CompactRecoveryMaterial(candidate, candidate_params, prepared, project_tool_loop_request(prepared))
