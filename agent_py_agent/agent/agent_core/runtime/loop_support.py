# LLM: 本模块逐run装配参数并调用execute_tool_loop，工具发现复用tooling投影；包候选只消费 scoped 元数据与原能力配置，展示纯值经推荐接缝/回调传递，
# 不能写入结果、Agent共享属性或扩大原快照权限；IM媒体恢复只取原输入快照或canonical子档；禁止反向依赖Gateway。
#   后台按唤醒事实预加载展示名，不改变 allowed_tools；前台仍沿原恢复、合同及线程并集。
# 参数规范化定义归run_params；本模块只保留旧导入口的同对象别名，不重复默认值或覆盖算法。
# 模块用途: 为主链准备完整信封计费的记忆、定向工具及续跑输入，恢复同源核验与清理事实，驱动唯一循环。

from __future__ import annotations

import json
import logging
import re
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Protocol

from ...capability.config import CapabilityConfig
from ...capability.runtime_config_reload import capability_config_for_agent
from ...conversation.active_turn_input import (
    active_turn_user_input_texts,
    merge_active_turn_user_inputs,
)
from ...conversation.authority import (
    CONVERSATION_BACKGROUND_EVENT_REASON_ATTR,
)
from ...conversation.host_actor import checked_foreground_memory_scope
from ...conversation.tool_discovery import thread_loaded_tools
from ...memory_archive import build_auto_resume_context
from ...memory_archive.compact_tool_output_refs import (
    CARRIED_RUNTIME_ONLY_FIELD,
    CarriedIndexSource,
)
from ...memory_archive.tool_output_externalizer import model_visible_tool_parameters
from ...memory_routing import (
    RouteContextOptions,
    RoutedMemoryContext,
    build_routed_memory_context,
)
from ...memory_store import (
    MemoryRecallScope,
    formal_recall_suppressed,
    hot_memory_records,
    is_isolated_recall_context,
    long_term_record_matches_scope,
    routed_lesson_records,
    runtime_long_term_scope,
    runtime_recall_predicate,
)
from ...memory_store.generation_manifest import ContextBudget, MemoryPolicyV2
from ...path_access_policy import effective_owner_scope_root
from ...prompting_parts.memory_context import (
    BudgetedMemoryRecords,
    MemoryContextOptions,
    is_memory_context_admissible,
    memory_context_options,
    memory_context_text,
    memory_inspect_tool,
)
from ...runtime_context import current_subagent_run_id
from ...runtime_errors import runtime_error_report
from ...settings.defaults import context_window_or_default
from ...tooling.delegated_scope import is_delegated_read_only
from ...tooling.output_projection import project_tool_output_body, redact_tool_output_text
from ...tooling.registry_workspace import WorkspaceRef as WorkspaceRef
from ...tooling.runtime_facts import render_tool_runtime_facts
from ...tooling.tool_search_state import pending_carried_loaded_tool_names
from ...user_space.context_bundle import MainContextBundleRequest, build_main_context_bundle
from ...user_space.home_layout import runtime_route_root_and_index
from .._runtime_params import MAX_PROTOCOL_REPAIRS, ToolLoopExecuteParams
from .._tool_loop_service import ToolLoopRunResult, execute_tool_loop
from ..parameters import _one_shot_tool_call_keys
from ..tool_context.call_reducer import render_tool_payload_for_live_prompt
from .live_archive import write_runtime_fact_start_if_enabled
from .loop_models import (
    PreparedRuntimeContext,
    RunParams,
    RuntimeContextRequest,
    RuntimeLoopParams,
    RuntimeLoopResult,
    RuntimeToolLoopSeed,
)
from .run_params import run_params_from_values as run_params_from_values
from .turn_trigger import turn_trigger_recommendation

logger = logging.getLogger(__name__)


# LLM: 只允许可信宿主设置 Agent._loop_driver；接收原参数并返回原结果合同，不新增模型字段或工具权限。
# 类用途: 为宿主替换工具循环实现提供最小可调用协议，默认仍使用原循环。
class ToolLoopDriver(Protocol):
    # LLM: 调用方保留快照校验、异常历史和结算；实现必须沿原宿主执行器遵守权限及取消合同。
    # 函数用途: 用本次运行的原始参数执行工具循环并交回最终参数。
    def __call__(self, agent: object, params: ToolLoopExecuteParams) -> ToolLoopRunResult: ...


# LLM: 范围与选中 ID 仅是当前片展示输入，权限仍从原工具快照和 scoped Skill 快照读取，不可变值不写共享 Agent。
#   回合触发类型也只影响展示（推荐区是否用固定短名单）。
# 类用途: 固定本轮工具说明和包候选的渲染条件，不把自然语言建议当成授权。
@dataclass(frozen=True)
class ToolSectionsRequest:
    agent: object
    user_prompt: str
    allowed_tools: list[str] | None
    runtime_snapshot: object
    protocol_snapshot: object
    context_scope: str = "default"
    selected_skill_ids: tuple[str, ...] | None = None
    # 回合触发类型；有固定推荐短名单的类型（如生命周期唤醒）不按任务文字检索推荐。
    turn_trigger: object | None = None
    attachments: tuple[dict, ...] = field(default=(), kw_only=True)
    ocr_texts: tuple[str, ...] = field(default=(), kw_only=True)
    in_use_method_ids: tuple[str, ...] = field(default=(), kw_only=True)


# LLM: 原拒绝/展示/Compact、opaque输入source及前台事实/渠道actor只沿宿主参数链传递；不序列化或恢复身份，同片失效不得再决策，批准归原精确调用。
# 函数用途: 把已准备上下文、冻结摘要视图和宿主状态传给公共工具循环，不写盘。
def _runtime_loop_params(
    user_prompt: str,
    prepared: PreparedRuntimeContext,
    params: RunParams,
) -> RuntimeLoopParams:
    delegated = is_delegated_read_only(params.delegated_read_only)
    return RuntimeLoopParams(
        user_prompt=user_prompt,
        root_user_prompt=params.root_user_prompt or user_prompt,
        memories=prepared.memories,
        runtime_injections=prepared.runtime_injections,
        routed_context=prepared.routed_context,
        resume_context_section=prepared.resume_context_section,
        allowed_tools=params.allowed_tools,
        prompt_files=params.prompt_files,
        write_boundary=workspace_boundary(params),
        task_attributes=params.task_attributes,
        delivery_contract=params.delivery_contract,
        system_prompt_override=params.system_prompt_override,
        on_chunk=params.on_chunk,
        request_id=params.request_id,
        attempt_id=params.attempt_id,
        run_id=params.run_id,
        task_id=params.task_id,
        source=params.source,
        context_scope=params.context_scope,
        save=params.save,
        carried_archive_tool_calls=params.carried_archive_tool_calls,
        carried_active_turn_user_inputs=params.carried_active_turn_user_inputs,
        native_compact_carry=params.native_compact_carry,
        conversation_turn_id=params.conversation_turn_id,
        turn_trigger=params.turn_trigger,
        runtime_rejected_actions=params.runtime_rejected_actions,
        active_turn_transition_callback=params.active_turn_transition_callback,
        pending_turn_input_source=None if delegated else params.pending_turn_input_source,
        delegated_read_only=delegated,
        host_foreground_interactive=params.host_foreground_interactive is True,
        host_channel_actor=params.host_channel_actor,
        tool_runtime_snapshot=prepared.tool_runtime_snapshot,
        tool_protocol_snapshot=prepared.tool_protocol_snapshot,
        conversation_history_seed=params.conversation_history_seed,
        compact_context=params.compact_context,
        partial_turn_callback=params.partial_turn_callback,
        capability_presentation=params.capability_presentation,
        capability_presentation_evaluated=params.capability_presentation_evaluated,
        capability_presentation_turn_id=params.capability_presentation_turn_id,
        capability_presentation_callback=params.capability_presentation_callback,
        capability_presentation_observer=params.capability_presentation_observer,
    )


# LLM: 目录和推荐区消费同一工具快照；包建议只从当前授权目录软排序，沿能力配置开关，不重新探测、读正文或扩大权限。
#   回合触发类型有固定短名单时（生命周期唤醒）推荐区只用它，不按任务文字检索，也不加包建议。
# 函数用途: 渲染本轮工具说明，只在动态推荐尾部追加有界包与固定方法建议，空建议保持原字节。
def _resolve_tool_sections(request: ToolSectionsRequest):
    if not request.agent.config.enable_tools:
        return "", ""
    # The effective protocol is a runtime capability decision, not merely the
    # configured preference. A model that has downgraded to text must retain
    # the full text catalog; a native-capable model receives canonical schemas
    # through the provider's tools field and must not get the same schemas
    # duplicated in prompt prose.
    tool_protocol = str(getattr(request.protocol_snapshot, "source_protocol", "native") or "native")
    tool_catalog = request.agent.tools.render_catalog_section(
        allowed_tools=request.allowed_tools,
        tool_protocol=tool_protocol,
        runtime_snapshot=request.runtime_snapshot,
    )
    if (fixed := turn_trigger_recommendation(request.turn_trigger)) is not None:
        recommendations = _fixed_recommendations_section(request, fixed, tool_protocol)
        methods = _asset_recommendations(replace(request, user_prompt=""))
        return tool_catalog, "\n\n".join(part for part in (recommendations, methods) if part)
    tool_recommendations = request.agent.tools.render_recommended_tools_section(
        request.user_prompt,
        allowed_tools=request.allowed_tools,
        tool_protocol=tool_protocol,
        runtime_snapshot=request.runtime_snapshot,
    )
    if packages := _package_recommendations(request):
        tool_recommendations = "\n\n".join(part for part in (tool_recommendations, packages) if part)
    if methods := _asset_recommendations(request):
        tool_recommendations = "\n\n".join(part for part in (tool_recommendations, methods) if part)
    return tool_catalog, tool_recommendations


# LLM: 库存只消费原owner和当前工具快照；子代理/隔离/task_local不读取主线程资产或便签，纯投影不授权。
# 函数用途: 为主线程把固定方法建议及在用、入站资料放到动态尾段。
def _asset_recommendations(request: ToolSectionsRequest) -> str:
    from ...capability.method_carry import prompt_method_ids
    from ...capability.turn_recommendations import inventory_for_agent, render_turn_recommendations

    if str(request.context_scope or "").strip().lower() in {"task_local", "isolated", "control_plane"} or current_subagent_run_id(request.agent):
        return ""
    rows, monitors, home = inventory_for_agent(request.agent, runtime_snapshot=request.runtime_snapshot,
                                              allowed_tools=request.allowed_tools, preserve_descriptors=True)
    if request.selected_skill_ids is not None:
        selected = set(request.selected_skill_ids)
        from ...assets.descriptor import AssetDescriptor
        rows = [row for row in rows if (
            (row.kind != "skill" or row.metadata.get("stable_id") in selected)
            if isinstance(row, AssetDescriptor) else
            (row.get("kind") != "skill" or row.get("metadata", {}).get("stable_id") in selected))]
    return render_turn_recommendations(request.user_prompt, rows, owner_home=home, monitors=monitors,
        in_use_method_ids=request.in_use_method_ids or prompt_method_ids(request.agent),
        attachments=request.attachments, ocr_texts=request.ocr_texts)


# LLM: 名字与理由来自回合触发类型（宿主常量），只在本轮可见工具里按顺序取交集；原生协议只列名字与理由，文本协议沿用
#   名卡详情格式。不检索任务文字，也不追加能力包推荐；交集为空时给出与检索无命中相同的提示。
# 函数用途: 渲染生命周期唤醒等宿主事件回合的固定推荐节。
def _fixed_recommendations_section(
    request: ToolSectionsRequest, recommendation: tuple[tuple[str, ...], str], tool_protocol: str,
) -> str:
    names, reason = recommendation
    registry = request.agent.tools
    specs = registry.visible_specs_in_order(
        names, allowed_tools=request.allowed_tools, runtime_snapshot=request.runtime_snapshot,
    )
    if not specs:
        return "# Recommended Tools\n当前没有明显高相关的工具命中。若要动手操作，请先根据 Tool Catalog 选最接近的工具。"
    native = str(tool_protocol or "").strip().lower() == "native"
    detail_max_chars = int(getattr(registry, "tool_detail_max_chars", 0) or 0)
    blocks = [
        f"- {spec.name}：{reason}" if native
        else f"{spec.render_recommended_entry(max_chars=detail_max_chars)}\n推荐理由：{reason}"
        for spec in specs
    ]
    return "# Recommended Tools\n" + "\n\n".join(blocks)


# LLM: 这是有配置读取的宿主准备层，不能在后台纯投影重跑；task_local 需原 runner 身份，只交集工具权限/范围/已选集合，不从关键词授权。
#   窗口与静态 Skill 索引同用 settings.defaults.context_window_or_default（窗口留空时按统一兜底值），不另设默认。
# 函数用途: 在允许发现包的工作片读取原能力开关并生成建议；关闭、隔离或无 skill_search 权限时返回空字符串。
def _package_recommendations(request: ToolSectionsRequest) -> str:
    scope = str(request.context_scope or "").strip().lower()
    if scope in {"isolated", "control_plane"} or (scope == "task_local" and not current_subagent_run_id(request.agent)):
        return ""
    if request.allowed_tools is not None and "skill_search" not in request.allowed_tools:
        return ""
    router = getattr(request.agent, "capability_router", None)
    runtime = request.runtime_snapshot.runtime("skill_search")
    if router is None or runtime is None or not runtime.availability.available or not runtime.exposure.model_visible:
        return ""
    config = capability_config_for_agent(request.agent) or CapabilityConfig()
    if not config.enable_capability_package_recommendations:
        return ""
    params = getattr(request.agent, "_current_run_params", None)
    semantic_query = getattr(params, "root_user_prompt", "") or request.user_prompt
    return router.render_package_recommendations(
        semantic_query, limit=config.capability_candidate_limit,
        context_window_tokens=context_window_or_default(request.agent.config),
        selected_skill_ids=request.selected_skill_ids,
    )


# LLM: 两个前台边界共用窄异常表；native 与取消必须同对象透传，不修文件、不记录未确认访问。
# 函数用途: 长期记忆读取失败只降级本轮，告警不含正文并对 finding 去重。
def _optional_memory_read(read, routed_context):
    from ...memory_store.jsonl import _NATIVE_MEMORY_ERRORS

    try:
        return read()
    except (*_NATIVE_MEMORY_ERRORS, InterruptedError):
        raise
    except (OSError, UnicodeError, ValueError, KeyError) as exc:
        finding = f"long-term memory recall unavailable: {type(exc).__name__}"
        if finding not in routed_context.findings:
            routed_context.findings.append(finding)
        logger.warning("MEMORY_RECALL_DEGRADED type=%s", type(exc).__name__)
        return []


# 上一条用户消息那一路在融合排序里的权重占当前这一路的百分比：当前轮命中总排在只被上一轮命中的条目之前。
_PREVIOUS_TURN_RECALL_WEIGHT_PERCENT = 50


# LLM: 只认宿主冻结的 PreviousUserTurn 且身份逐项对上（同 owner、同一请求、同一发起人；群 owner 不用），
#   预览为空或与本轮原话相同时不查；不读会话历史、不解析正文语义。
# 函数用途: 返回本轮可用的上一条用户消息预览，不可用时返回空串。
def _previous_turn_recall_query(agent, request, params) -> str:
    from ...conversation.models import PreviousUserTurn

    turn = getattr(getattr(params, "conversation_history_seed", None), "previous_user_turn", None)
    if not isinstance(turn, PreviousUserTurn):
        return ""
    home = getattr(agent, "home_paths", None)
    actor = getattr(params, "host_channel_actor", None)
    if (getattr(home, "owner_kind", "") == "group"
            or turn.owner_id != str(getattr(home, "owner_id", "") or "")
            or not turn.request_id or turn.request_id != str(getattr(request, "request_id", "") or "")
            or turn.actor_id != str(getattr(actor, "actor_id", "") or "")):
        return ""
    preview = turn.preview.strip()
    if not preview or " ".join(preview.split()) == " ".join(str(getattr(request, "user_prompt", "") or "").split()):
        return ""
    return preview


# LLM: 上一轮预览只参与词面排序，沿用本轮冻结的正式记忆范围及原有预算和访问确认。
# 函数用途: 把上一条用户消息的有界词面召回并入本轮长期记忆候选。
def _fuse_previous_turn_recall(agent, request, params, recall_scope, current_hits, top_k, routed_context):
    from ...retrieval.lexical import reciprocal_rank_fusion

    query = _previous_turn_recall_query(agent, request, params)
    search = getattr(getattr(agent, "memory", None), "search_scoped_lexical_candidates", None)
    if not query or not callable(search):
        return current_hits
    predicate = runtime_recall_predicate(recall_scope, query)
    previous_hits = _optional_memory_read(lambda: search(query, top_k, predicate), routed_context)
    if not previous_hits:
        return current_hits
    by_id: dict[str, object] = {}
    for record in [*current_hits, *previous_hits]:
        by_id.setdefault(str(record.entry_id), record)
    fused = reciprocal_rank_fusion(
        [[str(record.entry_id) for record in current_hits], [str(record.entry_id) for record in previous_hits]],
        weights=(1.0, _PREVIOUS_TURN_RECALL_WEIGHT_PERCENT / 100),
    )
    return [by_id[entry_id] for entry_id, _score in fused if entry_id in by_id][:top_k]


# LLM: Runtime recall uses only active long-term plus formal lesson/HOT under structured scope;
# task-local and explicit owner memory-off never read the formal repositories or project index.
# LLM: 前台保留latency_safe正式前缀与隔离总闸；增量规则仅追加到最终runtime尾部，不进入冻结memories或bundle前缀。
# 函数用途: 准备本轮记忆候选及恢复上下文，不让预算淘汰项留下访问或等待嵌入网络。
def _prepare_runtime_context(agent, request: RuntimeContextRequest):
    tool_runtime_snapshot, tool_protocol_snapshot = _tool_snapshots_for_run(
        agent,
        request,
    )
    task_local = is_isolated_recall_context(request.context_scope)
    recall_suppressed = formal_recall_suppressed(request.context_scope, getattr(agent, "owner_policy", None))
    memory_top_k = max(1, int(agent.config.memory_top_k or 1))
    current = getattr(agent, "_current_run_params", None)
    selected_scope = None if recall_suppressed else checked_foreground_memory_scope(agent, current)
    workspace = frozen_workspace_ref(request) if not recall_suppressed else None
    recall_scope = (
        MemoryRecallScope.from_runtime(task_id=request.task_id, task_attributes=request.task_attributes)
        if recall_suppressed
        else runtime_long_term_scope(
            agent.memory, task_id=request.task_id, task_attributes=request.task_attributes,
            business_context=getattr(current, "business_context", None),
            memory_recall_scope=selected_scope, purpose="auto_inject",
            workspace_root=workspace.root if workspace is not None and workspace.is_current() else None,
            query=request.user_prompt,
        )
    )

    routed_context = _routed_memory_context_for_request(
        agent, request, skip_formal_recall=recall_suppressed, recall_scope=recall_scope,
    )
    recall_predicate = runtime_recall_predicate(recall_scope, request.user_prompt)
    long_term_memories = [] if recall_suppressed else _optional_memory_read(
        lambda: (
            agent.memory.search_scoped_candidates(
                request.user_prompt,
                memory_top_k,
                recall_predicate,
                latency_safe=True,
            )
            if hasattr(agent.memory, "search_scoped_candidates")
            else agent.memory.search_scoped(
                request.user_prompt,
                memory_top_k,
                recall_predicate,
            )
        ),
        routed_context,
    )
    if not recall_suppressed and not task_local:
        long_term_memories = _fuse_previous_turn_recall(
            agent, request, current, recall_scope, long_term_memories, memory_top_k, routed_context,
        )

    # 预算预估与最终提示构建用同一份渲染选项（同一工具快照、同一时区），省略提示的长度才对得上。
    render_options = MemoryContextOptions(
        memory_inspect_tool(tool_runtime_snapshot, getattr(request, "allowed_tools", None)),
        str(getattr(agent.config, "timezone", "") or ""),
    )
    with memory_context_options(render_options):
        memories = _formal_memories_for_request(
            agent,
            request,
            routed_context,
            recall_scope=recall_scope,
            long_term_memories=long_term_memories,
            skip_formal_recall=recall_suppressed,
        )

    resume_context_result, resume_context_section = _resume_context_for_request(
        agent,
        request,
        task_local=task_local,
    )
    base_runtime_injections = _base_runtime_injections(
        request, resume_context_section, routed_context
    )
    main_context_bundle = build_runtime_main_context_bundle(
        agent,
        request,
        memories=memories,
        runtime_injections=base_runtime_injections,
        routed_context=routed_context,
        resume_context_injected=bool(resume_context_result.injected),
        task_local=task_local,
        tool_runtime_snapshot=tool_runtime_snapshot,
    )
    runtime_injections = _runtime_injections_with_bundle(
        base_runtime_injections,
        len(request.inject or []),
        main_context_bundle,
    )
    notice = _rule_notice_tail(agent, request, recall_scope, suppressed=recall_suppressed)
    if notice:
        runtime_injections = [*runtime_injections, notice]
    return PreparedRuntimeContext(
        memories=memories,
        runtime_injections=runtime_injections,
        routed_context=routed_context,
        resume_context_result=resume_context_result,
        resume_context_section=resume_context_section,
        main_context_bundle_path=main_context_bundle.json_path if main_context_bundle else "",
        main_context_bundle_markdown_path=main_context_bundle.markdown_path
        if main_context_bundle
        else "",
        tool_runtime_snapshot=tool_runtime_snapshot,
        tool_protocol_snapshot=tool_protocol_snapshot,
    )


# LLM: owner根及线程只认宿主结构化属性；关闭、隔离及无绑定均零消费，范围复用正式召回同一typed keys。
# 函数用途: 取得一次本线程未见的增量规则尾部，不修改系统记忆前缀。
def _rule_notice_tail(agent, request, recall_scope, *, suppressed: bool = False):
    if suppressed or not getattr(agent.config, "memory_rule_notices_enabled", True):
        return ""
    root = getattr(getattr(agent, "home_paths", None), "owner_home_dir", None)
    thread_id = str((request.task_attributes or {}).get("conversation_thread_id") or "")
    if not root or not thread_id:
        return ""
    from ...memory_store.rule_notices import RuleNoticeStore

    try:
        text = RuleNoticeStore(root).take(thread_id,
            max_chars=getattr(agent.config, "memory_rule_notices_max_chars", 1200), allows=recall_scope.allows)
    except (OSError, UnicodeError, ValueError, TypeError):
        logging.getLogger(__name__).warning("RULE_NOTICE_READ_FAILED")
        return ""
    return "### 已正式生效的增量规则\n" + text if text else ""


# LLM: 本 run 的工具快照只在这里冻结：工具说明按唯一权威 effective_owner_scope_root 算出的有效 owner 墙渲染，与执行门
#   读取的是同一个值（Full Access 父代理的 task_local 子代理也有墙）；子代理 compact 缓存面经 _tool_snapshots_for_run 走到这里。
# 函数用途: 按本 run 允许的工具和实际路径范围冻结一次工具快照，供模型请求、工具搜索、清单和 compact 共用。
def _frozen_tool_snapshot(agent: object, request: RuntimeContextRequest) -> object:
    return agent.tools.runtime_snapshot(
        allowed_tools=request.allowed_tools,
        run_id=request.run_id,
        owner_scope_root=effective_owner_scope_root(
            agent, context_scope=request.context_scope, write_boundary=request.write_boundary),
    )


def _tool_snapshots_for_run(
    agent: object,
    request: RuntimeContextRequest,
) -> tuple[object, object]:
    """Freeze protocol and tools once, before any catalog/context projection."""

    from ...tooling.models import ToolRuntimeSnapshot
    from ..native_tool_protocol import select_tool_protocol

    protocol_snapshot = select_tool_protocol(agent, run_id=request.run_id, request_id=request.request_id)
    if agent.config.enable_tools:
        runtime_snapshot = _frozen_tool_snapshot(agent, request)
    else:
        runtime_snapshot = ToolRuntimeSnapshot(
            run_id=request.run_id,
            runtimes=(),
            available_tool_names=frozenset(),
            unavailable_tools=(),
            allowed_tools=(
                frozenset(request.allowed_tools) if request.allowed_tools is not None else None
            ),
            owner_type=str(getattr(agent.tools, "owner_type", "main_agent") or "main_agent"),
        )
    return runtime_snapshot, protocol_snapshot


# LLM: 把本轮已定的运行事实投影成上下文包请求；记忆只传编号/版本/来源与发现码，不传正文；task_local 不建包。
# 函数用途: 组装并保存主代理上下文包，供提示段引用和事后核对。
def frozen_workspace_ref(run_params: object) -> WorkspaceRef | None:
    frozen = getattr(run_params, "workspace_ref", None)
    return frozen if isinstance(frozen, WorkspaceRef) else None


def workspace_boundary(run_params: object) -> dict | None:
    boundary = getattr(run_params, "write_boundary", None)
    frozen = frozen_workspace_ref(run_params)
    if frozen is None:
        return boundary
    return {**(boundary or {}), "workspace_ref": frozen.to_record()}


def build_runtime_main_context_bundle(
    agent,
    request: RuntimeContextRequest,
    *,
    memories: list,
    runtime_injections: list,
    routed_context,
    resume_context_injected: bool,
    task_local: bool,
    tool_runtime_snapshot: object = None,
):
    if task_local:
        return None
    frozen = frozen_workspace_ref(request)
    workspace_root = frozen.root if frozen is not None else getattr(agent, "effective_workspace_root", agent.root)
    workspace_roots = frozen.roots if frozen is not None else getattr(
        agent,
        "effective_workspace_roots",
        getattr(agent, "workspace_roots", [workspace_root]),
    )
    auto_save = bool(getattr(agent.config, "auto_save_memory", True))
    do_save = auto_save if request.save is None else bool(request.save)
    runtime_snapshot, tool_runtime_errors = _tool_runtime_for_context_bundle(
        agent,
        request,
        tool_runtime_snapshot,
    )
    from ..run_task_workspace_writer import TOOL_OUTPUT_ARCHIVE_ROOT_ATTR, current_run_task_work_dir
    from .owner_roots import runtime_owner_root

    owner = runtime_owner_root(agent).expanduser().resolve(strict=False)
    sources = [CarriedIndexSource(owner, "owner_index")]
    task_work = current_run_task_work_dir(agent, request)
    attrs = request.task_attributes or {}
    pinned = attrs.get(TOOL_OUTPUT_ARCHIVE_ROOT_ATTR)
    for candidate in (task_work, Path(pinned) if isinstance(pinned, str | Path) and str(pinned) else None):
        if candidate is not None:
            root = candidate.expanduser().resolve(strict=False)
            if root.is_relative_to(owner):
                sources.append(CarriedIndexSource(root, "task_index"))
    return build_main_context_bundle(
        MainContextBundleRequest(
            root=workspace_root,
            home_paths=getattr(agent, "home_paths", None),
            user_prompt=request.user_prompt,
            request_id=request.request_id,
            run_id=request.run_id,
            task_id=request.task_id,
            source=request.source,
            context_scope=request.context_scope,
            save=do_save,
            memory_count=len(memories),
            runtime_injection_count=len(runtime_injections),
            routed_required_read_paths=tuple(
                getattr(routed_context, "required_read_paths", ()) or ()
            ),
            routed_candidate_paths=tuple(getattr(routed_context, "candidate_paths", ()) or ()),
            recalled_refs=_recalled_refs(memories, getattr(routed_context, "supplement_entry_ids", ()) or ()),
            recall_findings=tuple(str(item) for item in getattr(routed_context, "findings", ()) or ()
                                  if str(item).startswith("memory_")),
            resume_context_injected=resume_context_injected,
            task_attributes=request.task_attributes,
            workspace_roots=tuple(str(item) for item in workspace_roots or ()),
            write_boundary=request.write_boundary,
            tool_runtime_snapshot=runtime_snapshot,
            tool_runtime_errors=tuple(tool_runtime_errors),
            tool_index_sources=tuple(sources),
        )
    )


# LLM: 只投影正式记录的编号、版本、种类与来源（原完整召回 baseline 或召回前补充 supplement），不含正文；只写上下文包文件。
# 函数用途: 为上下文包生成本轮实际注入记忆的结构化来源清单，供真实验收核对补充召回是否带来新事实。
def _recalled_refs(memories: list, supplement_ids) -> tuple[dict[str, object], ...]:
    supplemented = set(supplement_ids)
    return tuple({"entry_id": str(getattr(row, "entry_id", "") or ""), "version": getattr(row, "version", None),
                  "kind": str(getattr(row, "kind", "") or ""),
                  "via": "supplement" if getattr(row, "entry_id", "") in supplemented else "baseline"}
                 for row in memories)


def _tool_runtime_for_context_bundle(
    agent: object,
    request: RuntimeContextRequest,
    snapshot: object,
) -> tuple[object, list[dict[str, object]]]:
    from ...tooling.models import ToolRuntimeSnapshot

    if isinstance(snapshot, ToolRuntimeSnapshot):
        return snapshot, []
    try:
        return _frozen_tool_snapshot(agent, request), []
    except Exception as exc:
        empty = ToolRuntimeSnapshot(
            run_id=request.run_id,
            runtimes=(),
            available_tool_names=frozenset(),
            unavailable_tools=(),
            allowed_tools=(
                frozenset(request.allowed_tools) if request.allowed_tools is not None else None
            ),
            owner_type=str(getattr(agent.tools, "owner_type", "main_agent") or "main_agent"),
        )
        return empty, [
            runtime_error_report(exc, context="main_context_bundle.tool_runtime_snapshot")
        ]


# LLM: Routing reads only the owner formal index when formal recall is allowed;
# missing/invalid authority disables this projection with a typed finding.
# memory_rule_routing_mode 是唯一开关：off 即关闭（原 memory_rule_routing_enabled 已并入）。
# 函数用途: 为当前请求构造 lesson 路由收据；隔离或记忆总闸关闭时不读取正式索引。
def _routed_memory_context_for_request(
    agent, request: RuntimeContextRequest, *, skip_formal_recall: bool,
    recall_scope: MemoryRecallScope | None = None,
):
    route_mode = str(getattr(agent.config, "memory_rule_routing_mode", "soft") or "soft")
    route_enabled = not skip_formal_recall and route_mode != "off"
    route_auto_read_limit = int(getattr(agent.config, "memory_rule_auto_read_limit", 3))
    if not route_enabled:
        return RoutedMemoryContext(enabled=False, index_path="")
    try:
        route_root, route_index = runtime_route_root_and_index(agent)
    except (OSError, RuntimeError, ValueError) as exc:
        return RoutedMemoryContext(
            enabled=False,
            index_path="",
            findings=[f"MEMORY_ROUTING_AUTHORITY_UNAVAILABLE:{type(exc).__name__}"],
        )
    return build_routed_memory_context(
        route_root,
        request.user_prompt,
        recall_scope=recall_scope,
        options=RouteContextOptions(
            enabled=route_enabled,
            index_path=route_index,
            mode=route_mode if route_mode != "off" else "soft",
            auto_read_limit=route_auto_read_limit,
            limit=max(route_auto_read_limit, 5),
        ),
    )


# LLM: 原授权与预算先固定记忆集合；隔离/总闸关闭不读正式库；召回前后两点共用一次原阶段期限。
#   补充余量与最后选择复用安全信封计量；预算遗漏数跨排序/补充保留，真正追加编号只供观察，不扩大召回范围。
# LLM: 基础与补充均不提前记访问；去重和最终信封预算完成后，统一重核JSONL候选并仅确认实际注入项。
#   政策读取或解析失败仅跳过本轮正式召回，不回落默认预算；底层解析与维护入口仍原样报错。
#   预算经调用上下文传给原单参回调，兼容观察器但不重试召回或前移访问确认。
# 函数用途: 合并正式来源并完成最后预算准入，再为仍有效的长期记忆登记一次访问。
def _formal_memories_for_request(
    agent,
    request: RuntimeContextRequest,
    routed_context,
    *,
    recall_scope: MemoryRecallScope,
    long_term_memories: list,
    skip_formal_recall: bool,
) -> list:
    if skip_formal_recall:
        routed_context.injected_sections = []
        return []
    read_paths = [
        str(receipt.get("path") or "")
        for receipt in list(getattr(routed_context, "receipts", ()) or ())
        if isinstance(receipt, dict) and receipt.get("status") == "read"
    ]
    try:
        hot = hot_memory_records(
            agent.memory_hot,
            agent.memory_lessons,
            scope=recall_scope,
        )
        lessons = routed_lesson_records(
            agent.memory_lessons,
            read_paths=read_paths,
            scope=recall_scope,
            stale_days=float(getattr(agent.config, "home_lesson_stale_caveat_days", 7.0) or 0.0),
        )
    except (OSError, UnicodeError, ValueError, KeyError) as exc:
        # Corrupt formal files fail closed for this turn. Doctor/migration exposes the
        # durable repair path; normal user work must not receive partial legacy prose.
        finding = f"formal memory recall unavailable: {type(exc).__name__}"
        if finding not in routed_context.findings:
            routed_context.findings.append(finding)
        hot, lessons = [], []
    routed_context.injected_sections = []
    fixed_source_ids = {record.entry_id for record in [*hot, *lessons]}
    try:
        budget = _memory_context_budget(agent)
    except (OSError, UnicodeError, ValueError) as exc:
        # 坏政策本轮不召回正式记忆（不回落默认预算），但不能让整轮对话失败。
        finding = f"formal memory recall unavailable: {type(exc).__name__}"
        if finding not in routed_context.findings:
            routed_context.findings.append(finding)
        return []
    memories = _apply_formal_memory_budget(_dedupe_formal_memories([*hot, *lessons, *long_term_memories]), budget=budget)
    omitted_count = memories.omitted_count
    from ...conversation.decision_service import begin_decision_stage
    from ...memory_store.decision_recall import (
        _operation_id,
        rerank_recalled_memories,
        supplement_recalled_memories,
        supplemental_query_candidates,
    )

    queries = supplemental_query_candidates(getattr(request, "user_prompt", ""))
    top_k = max(1, int(getattr(agent.config, "memory_top_k", 1) or 1))
    slots = max(0, top_k - len(long_term_memories))
    remaining = _formal_recall_room(memories, budget)
    post_eligible = sum(str(getattr(row, "kind", "") or "") not in {"hot", "lesson"} for row in memories) >= 2
    pre_eligible = bool(queries and slots and remaining > 0)
    operation = _operation_id(request)
    stage = (begin_decision_stage(agent, request, operation_id=operation)
             if operation and (post_eligible or pre_eligible) else None)

    memories, finding = rerank_recalled_memories(
        agent, request, memories, recall_scope=recall_scope,
        refresh=lambda: _refresh_recall_candidates(agent, memories, read_paths, recall_scope,
                                                    fixed_source_ids=fixed_source_ids, budget=budget),
        stage=stage,
    )
    if finding:
        routed_context.findings.append(finding)
    if pre_eligible and stage is not None:
        remaining = _formal_recall_room(memories, budget)
        before = {getattr(row, "entry_id", "") for row in memories}
        memories, finding = supplement_recalled_memories(
            agent, request, memories, recall_scope=recall_scope, stage=stage, queries=queries,
            slots=slots, search_top_k=top_k, remaining_chars=remaining,
            refresh=lambda: _refresh_recall_candidates(agent, memories, read_paths, recall_scope,
                                                        fixed_source_ids=fixed_source_ids, budget=budget),
            defer_access=True,
        )
        if finding:
            routed_context.findings.append(finding)
        if isinstance(getattr(routed_context, "supplement_entry_ids", None), list):
            routed_context.supplement_entry_ids = [str(getattr(row, "entry_id", "")) for row in memories
                                                   if getattr(row, "entry_id", "") not in before]
    memories = _apply_formal_memory_budget(BudgetedMemoryRecords(
        _dedupe_formal_memories(memories), omitted_count=max(omitted_count, getattr(memories, "omitted_count", 0))),
        budget=budget)
    return _confirm_final_memory_access(agent, memories, recall_scope, fixed_source_ids, routed_context)


# LLM: 调用方已完成全部预算与去重；固定源ID必须随成功refresh更新，不能凭初始来源或kind豁免回落JSONL。
#   失效或渲染隔离项只丢弃不补位；JSONL重核active安全门，不再裁剪确认集合，补充来源只观察最终入选ID。
# 函数用途: 只为最终真正可渲染的合法长期记录登记访问，保留固定源、既有pending和预算遗漏数。
def _final_hit_lesson_ids(selected: BudgetedMemoryRecords, fixed_ids: set[str]) -> list[str]:
    lesson_ids: list[str] = []
    seen: set[str] = set()
    for record in selected:
        entry_id = str(getattr(record, "entry_id", "") or "").strip()
        if not entry_id or entry_id not in fixed_ids:
            continue
        kind = str(getattr(record, "kind", "") or "").strip()
        lesson_id = ""
        if kind == "lesson":
            lesson_id = entry_id
        elif kind == "hot":
            source = str(getattr(record, "source", "") or "").strip()
            if source.startswith("lesson:"):
                lesson_id = source.removeprefix("lesson:").strip()
            if not lesson_id:
                attrs = getattr(record, "attributes", None)
                if isinstance(attrs, dict):
                    auth_ref = str(attrs.get("authority_ref") or "").strip()
                    if "#" in auth_ref:
                        lesson_id = auth_ref.split("#", 1)[1].strip()
        if lesson_id and lesson_id not in seen:
            seen.add(lesson_id)
            lesson_ids.append(lesson_id)
    return lesson_ids


def _confirm_final_memory_access(agent, memories, recall_scope, fixed_ids, routed_context):
    candidates = [record for record in memories
                  if record.entry_id not in fixed_ids and is_memory_context_admissible(record)]
    confirmed = _optional_memory_read(
        lambda: agent.memory.confirm_scoped_access(
            candidates, lambda record: long_term_record_matches_scope(record, recall_scope),
        ),
        routed_context,
    ) if candidates else []
    current = {record.entry_id: record for record in confirmed}
    selected = BudgetedMemoryRecords(
        (record if record.entry_id in fixed_ids else current[record.entry_id] for record in memories
         if (record.entry_id in fixed_ids and is_memory_context_admissible(record))
         or record.entry_id in current),
        omitted_count=memories.omitted_count,
    )
    if isinstance(getattr(routed_context, "supplement_entry_ids", None), list):
        admitted = {record.entry_id for record in selected}
        routed_context.supplement_entry_ids = [entry_id for entry_id in routed_context.supplement_entry_ids
                                               if entry_id in admitted]
    hit_lesson_ids = _final_hit_lesson_ids(selected, fixed_ids)
    if hit_lesson_ids and getattr(agent, "memory_lessons", None) is not None:
        _optional_memory_read(
            lambda: agent.memory_lessons.note_hits(hit_lesson_ids),
            routed_context,
        )
    return selected


# LLM: 只读scope/ID刷新沿调用方本轮ContextBudget；成功时只发布实际固定来源ID，不能把未入选固定ID豁免补充JSONL。
#   与初选和最终选择共用原单参预算接缝，异常不重试、不提前写访问。
# 函数用途: 刷新合法候选及其实际来源，避免HOT撤销后同ID回落JSONL却漏过最终确认。
def _refresh_recall_candidates(agent: object, records: list, read_paths: list[str], scope: MemoryRecallScope,
                               *, fixed_source_ids: set[str] | None = None, budget: ContextBudget | None = None) -> list:
    fixed = [
        *hot_memory_records(agent.memory_hot, agent.memory_lessons, scope=scope),
        *routed_lesson_records(agent.memory_lessons, read_paths=read_paths, scope=scope,
                               stale_days=float(getattr(agent.config, "home_lesson_stale_caveat_days", 7.0) or 0.0)),
    ]
    fixed_ids = {record.entry_id for record in fixed}
    target_ids: list[str] = []
    seen_target_ids: set[str] = set()
    for record in records:
        entry_id = str(getattr(record, "entry_id", "") or "").strip()
        if not entry_id or entry_id in fixed_ids or entry_id in seen_target_ids:
            continue
        seen_target_ids.add(entry_id)
        target_ids.append(entry_id)
    refreshed_long_term = agent.memory.read_ids(target_ids) if target_ids else []
    available = [
        *fixed,
        *(record for record in refreshed_long_term if long_term_record_matches_scope(record, scope)),
    ]
    current = {record.entry_id: record for record in _dedupe_formal_memories(available)}
    selected = [current[record.entry_id] for record in records if record.entry_id in current]
    result = _apply_formal_memory_budget(BudgetedMemoryRecords(
        _dedupe_formal_memories(selected), omitted_count=getattr(records, "omitted_count", 0)),
        budget=_memory_context_budget(agent) if budget is None else budget)
    if fixed_source_ids is not None:
        admitted = {record.entry_id for record in result}
        fixed_source_ids.clear()
        fixed_source_ids.update(record.entry_id for record in fixed if record.entry_id in admitted)
    return result


# 兼容旧导入名；默认值来自规范策略，显式非默认旧上限仅能收紧本轮真实预算。
_DEFAULT_CONTEXT_BUDGET = ContextBudget.from_policy(MemoryPolicyV2())
_FORMAL_MEMORY_BUDGET_CHARS = _DEFAULT_CONTEXT_BUDGET.recall_max_chars
_HOT_MEMORY_CONTENT_BUDGET_CHARS = _DEFAULT_CONTEXT_BUDGET.hot_injection_max_chars
_WORKING_AGREEMENT_SUB_BUDGET_CHARS = _DEFAULT_CONTEXT_BUDGET.working_agreement_chars
_FORMAL_MEMORY_BUDGET_CONTEXT: ContextVar[ContextBudget | None] = ContextVar("formal_memory_budget", default=None)


# LLM: 真实预算只在本次同步调用上下文传递；旧回调仅收records，异常原样抛出且不重试，退出必恢复外层预算。
# 函数用途: 保持单参预算回调接缝，让包装器调用原预算器时仍消费本轮政策。
def _apply_formal_memory_budget(records: list, *, budget: ContextBudget) -> list:
    token = _FORMAL_MEMORY_BUDGET_CONTEXT.set(budget)
    try:
        return _budgeted_formal_memories(records)
    finally:
        _FORMAL_MEMORY_BUDGET_CONTEXT.reset(token)


# LLM: 默认旧别名不覆盖本轮政策；非默认旧上限只收紧、不扩大真实额度，不增加参数或持久化字段。
# 函数用途: 在保留政策约束的同时兼容旧字数上限。
def _formal_memory_limit(budget: ContextBudget, name: str, legacy: int) -> int:
    configured = getattr(budget, name)
    return configured if legacy == getattr(_DEFAULT_CONTEXT_BUDGET, name) else min(configured, legacy)


# LLM: 只沿正式库既有memory_policy读取owner政策；无政策接口时用规范默认，非法政策原样报错，不静默恢复召回。
# 函数用途: 为本轮初选、刷新和最终选择解析同一份上下文预算。
def _memory_context_budget(agent: object) -> ContextBudget:
    policy_reader = getattr(getattr(agent, "memory", None), "memory_policy", None)
    policy = policy_reader() if callable(policy_reader) else policy_reader
    return ContextBudget.from_policy(MemoryPolicyV2() if policy is None else policy)


# LLM: 只计非HOT池的安全信封与原遗漏提示；同预算器共用有效上限，HOT不挤占普通事实补充额度，不写访问记录。
# 函数用途: 为初选后和刷新后的补充召回计算同一口径的可用字数。
def _formal_recall_room(records: list, budget: ContextBudget) -> int:
    regular = BudgetedMemoryRecords(
        (record for record in records if str(getattr(record, "kind", "") or "") != "hot"),
        omitted_count=getattr(records, "omitted_count", 0),
    )
    recall_cap = _formal_memory_limit(budget, "recall_max_chars", _FORMAL_MEMORY_BUDGET_CHARS)
    return max(0, recall_cap - len(memory_context_text(regular)))


# LLM: 先用共享渲染门隔离不可注入项；HOT正文/非HOT信封/约定60%子预算来自同一ContextBudget，原遗漏数随list传递。
#   显式预算优先于调用上下文；默认旧别名不覆盖政策，非默认旧值仅可收紧，不改最终访问确认顺序。
# 函数用途: 只为真正可渲染的正式记录分配预算；安全隔离不冒充预算遗漏，也不裁正文。
def _budgeted_formal_memories(records: list, *, budget: ContextBudget | None = None) -> list:
    if budget is None:
        budget = _FORMAL_MEMORY_BUDGET_CONTEXT.get()
    if budget is None:
        budget = _DEFAULT_CONTEXT_BUDGET
    recall_cap = _formal_memory_limit(budget, "recall_max_chars", _FORMAL_MEMORY_BUDGET_CHARS)
    hot_cap = _formal_memory_limit(budget, "hot_injection_max_chars", _HOT_MEMORY_CONTENT_BUDGET_CHARS)
    agreement_cap = _formal_memory_limit(budget, "working_agreement_chars", _WORKING_AGREEMENT_SUB_BUDGET_CHARS)
    records = BudgetedMemoryRecords((record for record in records if is_memory_context_admissible(record)),
                                   omitted_count=getattr(records, 'omitted_count', 0))
    hot = [record for record in records if str(getattr(record, "kind", "") or "") == "hot"]
    lessons = [record for record in records if str(getattr(record, "kind", "") or "") == "lesson"]
    agreements = [
        record
        for record in records
        if str(getattr(record, "kind", "") or "") == "working_agreement"
    ]
    rest = [
        record
        for record in records
        if str(getattr(record, "kind", "") or "") not in {"hot", "lesson", "working_agreement"}
    ]
    kept: list = []
    hot_chars = 0
    for record in hot:
        size = len(str(getattr(record, "content", "") or ""))
        if hot_chars + size <= hot_cap:
            kept.append(record)
            hot_chars += size
    regular: list = []
    prior_omitted = getattr(records, "omitted_count", 0)
    skipped = 0
    for group in (lessons, agreements, rest):
        group_cap = (
            agreement_cap
            if group is agreements
            else recall_cap
        )
        group_kept = []
        for record in group:
            candidate = [*regular, record]
            total_len = len(
                memory_context_text(BudgetedMemoryRecords(candidate, omitted_count=prior_omitted + skipped))
                if prior_omitted or skipped
                else memory_context_text(candidate)
            )
            if total_len > recall_cap or len(memory_context_text([*group_kept, record])) > group_cap:
                skipped += 1
                continue
            regular.append(record)
            group_kept.append(record)
    # 省略提示只计入非HOT总预算，不再向工作约定子预算重复扣减以免误逐出已适配的约定。
    while regular:
        omitted = prior_omitted + len(records) - len(kept) - len(regular)
        selected_agreements = [record for record in regular if record in agreements]
        if len(memory_context_text(BudgetedMemoryRecords(regular, omitted_count=omitted))) > recall_cap:
            regular.pop()
        elif selected_agreements and len(memory_context_text(selected_agreements)) > agreement_cap:
            regular.remove(selected_agreements[-1])
        else:
            break
    return BudgetedMemoryRecords([*kept, *regular],
        omitted_count=prior_omitted + len(records) - len(kept) - len(regular))


# LLM: 三个正式来源按稳定 entry_id 精确去重，不做文本相似合并或时间覆盖。
# 函数用途: 保留 HOT、lesson、long-term 的权威优先顺序并去掉重复 ID。
def _dedupe_formal_memories(records: list) -> list:
    result: list = []
    seen: set[str] = set()
    for record in records:
        entry_id = str(getattr(record, "entry_id", "") or "")
        marker = entry_id or f"{getattr(record, 'kind', '')}:{getattr(record, 'content', '')}"
        if marker in seen:
            continue
        seen.add(marker)
        result.append(record)
    return result


def _resume_context_for_request(agent, request: RuntimeContextRequest, *, task_local: bool):
    result = build_auto_resume_context(
        agent,
        request.user_prompt,
        enabled=False if task_local else request.resume_context,
    )
    section = f"### Auto Recovery Context\n{result.context_block}" if result.injected else ""
    return result, section


def _base_runtime_injections(
    request: RuntimeContextRequest, resume_context_section: str, routed_context
):
    return [
        *(request.inject or []),
        *([resume_context_section] if resume_context_section else []),
        *routed_context.injected_sections,
    ]


def _runtime_injections_with_bundle(
    base_runtime_injections: list,
    insert_at: int,
    main_context_bundle,
):
    if not main_context_bundle:
        return base_runtime_injections
    injections = list(base_runtime_injections)
    injections.insert(insert_at, main_context_bundle.prompt_section)
    return injections


# LLM: 原推荐接缝只采用合法展示；工具快照与循环参数逐 run 固定，默认调用原循环，可信宿主可设置 _loop_driver。首请求选模采用的完整参数
# 由循环结果显式交回；异常先保存当前 IR 再原样抛错（候选只换协议快照、共享同一 IR），需核对原生历史与中断回归。
# 能力推荐真的发起过决策时回传结构化观测；同一 selected 集合传给包动态建议，不绕过原展示选择或另发请求。
# 回合触发类型原样交给推荐区与工具循环（当前回合开头、原生历史保存）。
# 媒体推荐仅读canonical媒体元数据及显式OCR文本，不读附件正文；输出不增加执行权限。
# 函数用途: 驱动工具循环，正常返回完整结果；溢出时释放未提交插话并冻结IR，异常也经宿主回调保存已发生的会话事实。
def _execute_runtime_loop(agent, params: RuntimeLoopParams):
    from ..tool_model_generation import drive_model_steps

    return drive_model_steps(_execute_runtime_loop_steps(agent, params, park=False))


def _execute_runtime_loop_steps(agent, params: RuntimeLoopParams, *, park: bool):
    write_runtime_fact_start_if_enabled(agent, params)
    audit_source_provision = _provision_audit_sources_before_model(agent, params)
    from ...tooling.models import ToolRuntimeSnapshot
    from ...tooling.runtime_contracts import ToolProtocolSnapshot

    tool_runtime_snapshot = params.tool_runtime_snapshot
    tool_protocol_snapshot = params.tool_protocol_snapshot
    if not isinstance(tool_runtime_snapshot, ToolRuntimeSnapshot):
        raise RuntimeError("tool runtime snapshot is missing from this run")
    if not isinstance(tool_protocol_snapshot, ToolProtocolSnapshot):
        raise RuntimeError("tool protocol snapshot is missing from this run")
    effective_contract_snapshot = _required_action_contract_snapshot(
        agent,
        params,
        tool_runtime_snapshot,
    )
    from ...capability.decision_recommendation import recommend_capabilities

    presentation = recommend_capabilities(agent, params, tool_runtime_snapshot, effective_contract_snapshot)
    if callable(params.capability_presentation_callback):
        params.capability_presentation_callback(presentation.selection)
    if presentation.observation is not None and callable(params.capability_presentation_observer):
        params.capability_presentation_observer(dict(presentation.observation))
    tool_runtime_snapshot = presentation.tool_snapshot
    tool_catalog_section, tool_recommendations_section = _resolve_tool_sections(
        ToolSectionsRequest(
            agent=agent,
            user_prompt=params.user_prompt,
            allowed_tools=params.allowed_tools,
            runtime_snapshot=tool_runtime_snapshot,
            protocol_snapshot=tool_protocol_snapshot,
            context_scope=params.context_scope,
            selected_skill_ids=presentation.selected_skill_ids,
            turn_trigger=params.turn_trigger,
            attachments=tuple((params.task_attributes or {}).get("input_media") or ()),
            ocr_texts=tuple((params.task_attributes or {}).get("ocr_texts") or ()),
        )
    )
    loop_params = _tool_loop_execute_params(
        agent,
        RuntimeToolLoopSeed(
            params=params,
            memories=params.memories,
            tool_catalog_section=tool_catalog_section,
            tool_recommendations_section=tool_recommendations_section,
            tool_runtime_snapshot=tool_runtime_snapshot,
            tool_protocol_snapshot=tool_protocol_snapshot,
            effective_contract_snapshot=effective_contract_snapshot,
            selected_skill_ids=presentation.selected_skill_ids,
            required_skill_ids=presentation.required_skill_ids,
        ),
    )
    loop_params = _with_stable_prompt_sections(agent, loop_params)
    _queue_audit_source_provision_reply(loop_params, audit_source_provision)
    # 每个 run 独占本次参数与循环局部计数，同一 owner 的并发聊天或后台轮也不能共享。
    try:
        driver: ToolLoopDriver | None = getattr(agent, "_loop_driver", None)
        if driver is None and park:
            from .._tool_loop_service import execute_tool_loop_steps

            loop_result = yield from execute_tool_loop_steps(agent, loop_params, park=True)
        else:
            loop_result = (execute_tool_loop if driver is None else driver)(agent, loop_params)
        final_prompt, final_response = loop_result.final_prompt, loop_result.final_response
        tool_rounds = loop_result.tool_rounds
        loop_params = loop_result.params
        _record_foreground_wait(agent, loop_params, final_response)
        from ...conversation.compact_carry import capture_native_compact_carry

        native_carry = capture_native_compact_carry(agent, loop_params, final_response)
    except (Exception, KeyboardInterrupt) as exc:
        _persist_partial_native_turn(params.partial_turn_callback, loop_params, exc, agent=agent)
        raise
    return RuntimeLoopResult(
        final_prompt=final_prompt,
        final_response=final_response,
        tool_rounds=tool_rounds,
        compression_snapshot_id="",
        compression_snapshot_path="",
        compression_applied=False,
        executed_tools=loop_params.executed_tools,
        archive_tool_calls=loop_params.archive_tool_calls,
        active_turn_user_inputs=list(loop_params.active_turn_user_inputs),
        native_compact_carry=native_carry,
        tool_runtime_evidence=_tool_runtime_evidence(
            loop_params.tool_runtime_snapshot,
            loop_params.tool_protocol_snapshot,
            loop_params.effective_contract_snapshot,
            loop_params.live_archive_state,
            final_response,
        ),
        canonical_native_messages=_completed_turn_native_messages(
            loop_params,
            final_response,
            agent=agent,
        ),
    )


# LLM: 异常快照只含当前 run 的原生 IR；精确会话归属、幂等与写盘修复由原宿主出口负责。
# 函数用途: 在抛回原异常前保存已完成的工具往返；没有原生历史就不生成空的助手回复。
def _clear_unpersisted_first_turn_usage(agent: object, params: ToolLoopExecuteParams) -> None:
    if agent is None:
        return
    try:
        from dataclasses import replace as _dc_replace

        from ...conversation.context_usage import _context_usage_thread_id

        store = getattr(agent, "conversation_store", None)
        thread_id = _context_usage_thread_id(params)
        if store is None or not thread_id:
            return
        msg_path = store.storage.message_path(thread_id)
        if msg_path.exists():
            return
        store.threads.update_atomic(
            thread_id,
            lambda row: (
                _dc_replace(row, model_context_usage={})
                if (
                    not msg_path.exists()
                    and row.compact_generation == 0
                    and row.compacted_through_byte_offset == 0
                    and not row.compacted_through_message_id
                    and row.model_context_usage
                )
                else row
            ),
        )
    except Exception:
        pass


def _persist_partial_native_turn(
    callback: object, params: ToolLoopExecuteParams, exc: BaseException, *, agent: object = None
) -> None:
    from ..models import AgentRunResult

    if not callable(callback):
        _clear_unpersisted_first_turn_usage(agent, params)
        return
    native = _completed_turn_native_messages(params, None, agent=agent)
    if not native:
        _clear_unpersisted_first_turn_usage(agent, params)
        return
    cancelled = isinstance(exc, (InterruptedError, KeyboardInterrupt))
    has_media = any(
        isinstance(m, dict)
        and isinstance(m.get("content"), list)
        and any(isinstance(b, dict) and b.get("type") != "text" for b in m["content"])
        for m in native
    )
    if (
        not cancelled
        and not has_media
        and not params.executed_tools
        and not params.archive_tool_calls
        and not any(isinstance(m, dict) and m.get("role") == "assistant" for m in native)
    ):
        _clear_unpersisted_first_turn_usage(agent, params)
        return
    result = AgentRunResult(
        prompt="", response="", backend="tool_loop", used_memories=0,
        canonical_native_messages=native,
        archive_tool_calls=list(params.archive_tool_calls),
        executed_tools=list(params.executed_tools),
        runtime_status="cancelled" if cancelled else "failed",
        runtime_reason="user_stop" if cancelled else type(exc).__name__,
        runtime_source="conversation_control" if cancelled else "runtime_error",
        turn_end_reason="aborted" if cancelled else "error",
    )
    try:
        callback(result)
    except Exception:
        # 保存失败不能改写为成功，也不能掩盖原始失败；宿主的原有 repair 仍负责可恢复写盘。
        logging.getLogger(__name__).error("异常回合的原生历史保存失败；请核对会话账本", exc_info=True)


# LLM: 降档 trace 是本次运行新增的可选事实：只有真的产生过决策才投影，否则整个键不出现
#   （开关关闭/从未触发时对外诊断保持旧结构，旧字段行为与基线一致）。
#   背靠背只思考截断提前收口（response_decision 写的 consecutive_thinking_only_truncation_stop）同样按需投影，
#   让 MODEL_RESPONSE_TRUNCATED 终态能说明是"连续失控被截停"而不是"续跑预算用完"。
# 函数用途: 把降档决策 trace 与连续失控收口事实按需转成诊断字段，都没有时返回空 dict。
def _thinking_downgrade_diagnostics(live_state: dict[str, object]) -> dict[str, object]:
    trace = live_state.get("truncation_thinking_downgrade_trace")
    rows = [dict(item) for item in list(trace or []) if isinstance(item, dict)]
    stop = live_state.get("consecutive_thinking_only_truncation_stop")
    return {**({"truncation_thinking_downgrades": rows} if rows else {}),
            **({"consecutive_thinking_only_truncation_stop": dict(stop)} if isinstance(stop, dict) else {})}


def _record_foreground_wait(agent, params, response) -> None:
    if getattr(response, "runtime_status", "") in {"failed", "cancelled"}:
        return
    if getattr(response, "runtime_reason", "") == "SUBAGENTS_ACTIVE":
        root = params.run_id if params.context_scope == "task_local" else params.task_id
    elif params.context_scope == "conversation" and params.task_id and getattr(agent, "subagents", None):
        from ...conversation.task_promotion import (
            SubagentLineageUnreadable,
            conversation_task_open_subagents_or_raise,
        )

        try:
            root = params.task_id if conversation_task_open_subagents_or_raise(agent, params.task_id) else ""
        except (SubagentLineageUnreadable, OSError):
            return
    else:
        return
    if root:
        params.live_archive_state["foreground_work"] = {
            "foreground_ended": True, "work_pending": True, "wakeable_root": root,
        }


def _tool_runtime_evidence(
    runtime_snapshot: object,
    protocol_snapshot: object,
    contract_snapshot: object,
    live_state: dict[str, object],
    final_response: object,
) -> dict[str, object]:
    capability = getattr(protocol_snapshot, "capability", None)
    actions = tuple(getattr(contract_snapshot, "required_actions", ()) or ())
    assessment = getattr(contract_snapshot, "required_action_assessment", None)
    assessment = assessment if isinstance(assessment, dict) else {}
    action_rows = [item.to_dict() for item in actions if callable(getattr(item, "to_dict", None))]
    final_status = str(getattr(final_response, "runtime_status", "") or "ok")
    open_count = sum(row.get("status") == "open" for row in action_rows)
    delivery = live_state.get("declared_file_delivery")
    foreground = live_state.get("foreground_work")
    return {
        "runtime_snapshot": {
            "run_id": str(getattr(runtime_snapshot, "run_id", "") or ""),
            "snapshot_hash": str(getattr(runtime_snapshot, "snapshot_hash", "") or ""),
            "available_tool_count": len(
                tuple(getattr(runtime_snapshot, "available_tool_names", ()) or ())
            ),
        },
        "protocol": {
            "source_protocol": str(getattr(protocol_snapshot, "source_protocol", "") or ""),
            "provider": str(getattr(capability, "provider", "") or ""),
            "endpoint": str(getattr(capability, "endpoint", "") or ""),
            "model": str(getattr(capability, "model", "") or ""),
            "stream": bool(getattr(capability, "stream", False)),
            "native_supported": bool(getattr(capability, "native_supported", False)),
            "capability_evidence": str(getattr(capability, "evidence", "") or ""),
        },
        "required_action_assessment": {
            "source": str(assessment.get("source") or ""),
            "error": str(assessment.get("error") or ""),
            "requires_action": assessment.get("requires_action"),
        },
        "required_actions": action_rows,
        "tool_choices": [
            dict(item)
            for item in list(live_state.get("tool_choice_trace") or [])
            if isinstance(item, dict)
        ],
        "protocol_violations": [
            dict(item)
            for item in list(live_state.get("protocol_violation_trace") or [])
            if isinstance(item, dict)
        ],
        # LLM: 对外诊断只在本次运行真的产生过降档决策时出现新字段；开关关闭或从未触发时保持旧结构。
        **_thinking_downgrade_diagnostics(live_state),
        **({"declared_file_delivery": delivery} if isinstance(delivery, dict) else {}),
        **({"foreground_work": foreground} if isinstance(foreground, dict) else {}),
        "completion_gate": {
            "status": final_status,
            "reason": str(getattr(final_response, "runtime_reason", "") or ""),
            "source": str(getattr(final_response, "runtime_source", "") or ""),
            "open_required_action_count": open_count,
            "completed": (open_count == 0 and final_status == "ok" and not foreground
                          and (not isinstance(delivery, dict) or delivery.get("acceptance_state") == "not_declared"
                               or delivery.get("target_delivered") is True)),
        },
    }


def _provision_audit_sources_before_model(
    agent: object,
    params: RuntimeLoopParams,
) -> dict[str, object]:
    """Reconcile the typed source-worker baseline before the root model runs."""
    from ...ingestion.source_worker import provision_published_audit_source_workers

    provision = provision_published_audit_source_workers(agent)
    if not provision:
        return {}
    params.runtime_injections = [
        *list(params.runtime_injections or []),
        "# Audit Source Provisioning\n"
        "The host has already reconciled the mandatory one-source/one-worker baseline "
        "through the canonical create_subagents lifecycle. Coordinate or inspect these "
        "workers; do not open sources in the root turn and do not duplicate source leaves.\n"
        + json.dumps(provision, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
    ]
    return provision


def _queue_audit_source_provision_reply(
    params: ToolLoopExecuteParams,
    provision: dict[str, object],
) -> None:
    """Release a fully provisioned detached Audit before any root tool round."""
    if not provision:
        return
    attrs = params.task_attributes if isinstance(params.task_attributes, dict) else {}
    if str(attrs.get(CONVERSATION_BACKGROUND_EVENT_REASON_ATTR) or "").strip():
        # This continuation exists to report one typed event. Provisioning can
        # still reconcile workers above, but its generic activation receipt
        # must not replace the event turn.
        return
    from ..tool_loop.natural_user_reply import queue_natural_user_reply

    if str(provision.get("error_code") or "") == "AUDIT_NO_PUBLISHED_SOURCES":
        queue_natural_user_reply(
            params,
            kind="named_work_activation_incomplete",
            facts={
                "reply_is_interim": False,
                "task_continues_without_more_user_input": False,
                "current_user_request": params.root_user_prompt or params.user_prompt,
                "named_work": {
                    "work_kind": "audit",
                    "work_name": str(attrs.get("conversation_work_name") or ""),
                    "status": "activation_incomplete",
                    "activation": dict(provision),
                },
            },
        )
        return
    required = max(0, int(provision.get("required") or 0))
    ready = max(0, int(provision.get("ready") or 0))
    if provision.get("ok") is not True or required <= 0 or ready != required:
        return
    queue_natural_user_reply(
        params,
        kind="named_work_active",
        facts={
            "reply_is_interim": True,
            "task_continues_without_more_user_input": True,
            "current_user_request": params.root_user_prompt or params.user_prompt,
            "named_work": {
                "work_kind": "audit",
                "work_name": str(attrs.get("conversation_work_name") or ""),
                "status": "active",
                "source_provision": dict(provision),
            },
        },
    )




def _loop_attempt_id(agent, params: object) -> str:
    """子代理 runner 的 attempt 身份：从当前 runner 上下文取（prepare_runner_attempt
    轮换出的 DB attempt，与并行工具路径 round_execution 同源）优先——RunParams
    构造时已把 attempt_id 兜底为 attempt-{ns} 投影（run_params.py），params 值
    恒非空，放前面会短路掉 runner 上下文；主代理/唤醒轮上下文为空，回落
    params 原值（与既有行为一致）。"""
    from ...runtime_context import current_subagent_attempt_id

    return current_subagent_attempt_id(agent) or str(params.attempt_id or "").strip()


# LLM: Compact 重建沿原包保留媒体与输入 ID，不把插话图片合并到最初用户任务；引用校验仍由原 owner/出站边界负责。
# LLM: Current-turn IR starts at the exact user task, or — for a typed lifecycle-wake TurnTrigger — at
# a host-event RuntimeFactsTurn (source HOST_EVENT_FACTS_SOURCE) instead of a second "# User Task".
# Completed conversation messages are carried separately as provider_history_messages so finalization
# persists only the new turn. Typed media refs remain with their user turn. Carried handoff/input then
# append in real chronology.
# 函数用途: 按时间生成当前任务（或生命周期唤醒的宿主事件）与插话IR；内部ID沿原包保留，供释放核对而不外发。
def _native_initial_tool_ir_history(
    params: RuntimeLoopParams,
    *,
    carried_handoff: str,
    carried_user_inputs: list[str],
) -> list[object]:
    from ...backends.tool_ir import CompactionSummary, UserTurn

    history: list[object] = []
    opener = _native_turn_opener(params)
    if opener is not None:
        history.append(opener)
    if carried_handoff:
        history.append(CompactionSummary(carried_handoff))
    packets = merge_active_turn_user_inputs(params.carried_active_turn_user_inputs)
    if packets and len(packets) != len(carried_user_inputs):
        raise ValueError("插话携带包与原生输入数量不一致")
    history.extend(UserTurn(text, input_ids=tuple(packets[index]["input_ids"]) if packets else (),
                            media=tuple(packets[index].get("input_media", ())) if packets else ())
                   for index, text in enumerate(carried_user_inputs) if str(text or ""))
    return history


# LLM: 开头项只按结构化触发类型选：生命周期唤醒与会话间派活携已授权媒体，仍是宿主事件（各带自己的来源标记），
#   普通回合才是用户轮（携带 typed media）。会话间派活的任务正文绝不落在用户原话位置。
#   纯计算，不写状态、不发请求。
# 函数用途: 生成当前回合的原生 IR 开头项；没有可放的内容时返回 None。
def _native_turn_opener(params: RuntimeLoopParams) -> object | None:
    from ...backends.tool_ir import RuntimeFactsTurn, UserTurn
    from .turn_trigger import current_turn_text

    current = str(params.user_prompt or "")
    trigger = getattr(params, "turn_trigger", None)
    source = _host_event_source(trigger)
    if source:
        return RuntimeFactsTurn(current_turn_text(current, trigger), source=source,
            media=tuple((params.task_attributes or {}).get("input_media") or ()))
    if current:
        media = tuple((params.task_attributes or {}).get("input_media") or ())
        return UserTurn(_native_user_task_text(current), media=media)
    return None


# LLM: 只认两种 typed TurnTrigger；其它情况返回空串，表示这个回合的开头是用户轮。
# 函数用途: 判断当前回合开头项该用哪个宿主事件来源标记。
def _host_event_source(trigger: object) -> str:
    from .turn_trigger import (
        HOST_EVENT_FACTS_SOURCE,
        SESSION_TASK_FACTS_SOURCE,
        lifecycle_wake_trigger,
        session_task_trigger,
    )

    if lifecycle_wake_trigger(trigger) is not None:
        return HOST_EVENT_FACTS_SOURCE
    if session_task_trigger(trigger) is not None:
        return SESSION_TASK_FACTS_SOURCE
    return ""


# LLM: 当前回合的开头项是真实用户轮（UserTurn）或生命周期唤醒的宿主事件（source=HOST_EVENT_FACTS_SOURCE 的
#   RuntimeFactsTurn）；只按类型与宿主来源判断。独立交接跟开头，applied 摘要由出站投影前置。
# 函数用途: 返回开头项占用的位置数（0 或 1），保持独立交接插入合同。
def _current_turn_opener_count(history: list[object]) -> int:
    from ...backends.tool_ir import RuntimeFactsTurn, UserTurn
    from .turn_trigger import HOST_EVENT_FACTS_SOURCE, SESSION_TASK_FACTS_SOURCE

    first = history[0] if history else None
    host_event = isinstance(first, RuntimeFactsTurn) and first.source in {
        HOST_EVENT_FACTS_SOURCE,
        SESSION_TASK_FACTS_SOURCE,
    }
    return 1 if isinstance(first, UserTurn) or host_event else 0


# LLM: The transient view must be typed; an arbitrary caller object cannot silently enable
# source hiding or replace a provider-visible summary.
# 函数用途: 校验本片显式Compact载体，缺失时沿原线程路径，不猜测视图。
def _applied_compact_context(value: object):
    from ...conversation.compact_summary_view import AppliedCompactContext

    if value is None:
        return None
    if not isinstance(value, AppliedCompactContext):
        raise TypeError("Compact 应用上下文类型无效")
    return value


# LLM: 视图带服务端压缩记录时取它的密文（compact_remote.provider_compaction_content），摘要项据此发压缩项而不是占位文本。
# 函数用途: 从本次适用视图取服务端压缩项密文，没有返回空串。
def _view_provider_compaction(view: object) -> str:
    from ...conversation.compact_remote import provider_compaction_content

    return provider_compaction_content(getattr(view, "provider_compaction", None))


# LLM: 显式视图优先，缺视图才读种子摘要；typed applied 摘要是出站布局权威，不重复进入 provider 历史。
# 函数用途: 开轮安装同代标准摘要，不移动 opener/媒体/独立交接；出站投影时摘要前置。
def _native_ir_with_applied_summary(
    history: list[object],
    *,
    compact_context: object,
    history_seed: object,
) -> list[object]:
    from ..tool_ir_history import applied_compact_summary_item

    context = _applied_compact_context(compact_context)
    text = context.view.summary if context is not None else str(getattr(history_seed, "compact_summary", "") or "")
    generation = context.view.generation if context is not None else int(getattr(history_seed, "compact_generation", 0) or 0)
    if not text.strip():
        return history
    summary = applied_compact_summary_item(
        text, generation, _view_provider_compaction(context.view) if context is not None else "",
    )
    history.insert(_current_turn_opener_count(history), summary)
    return history


# LLM: Explicit applied Compact context selects the initial prefix summary. After a native Compact,
# the new current-turn IR summary owns that view, so callers may omit only this synthetic prefix.
# A read-only seed source is replayed here once (the native preparation boundary); the result is a
# concrete list exactly like the concrete seed path, so capture/projector contracts stay unchanged.
# The legacy text fallback serves only concrete seeds without canonical messages; a source seed is
# read once, because its native and text views come from the same rows.
# 函数用途: 生成原生历史，按本次视图选择或省略前置摘要，同时保留原消息与媒体块；只读来源在此解析。
def _native_provider_history_messages(
    params: RuntimeLoopParams | ToolLoopExecuteParams,
    *,
    include_compact_summary: bool = True,
) -> list[dict[str, object]]:
    from ...backends.message_adapter import AnthropicMessageAdapter
    from ...backends.tool_ir import AssistantTurn, CompactionSummary, UserTurn

    seed = params.conversation_history_seed
    if seed is None:
        return []
    prefix_items: list[object] = []
    context = _applied_compact_context(getattr(params, "compact_context", None))
    summary = str(context.view.summary if context is not None else getattr(seed, "compact_summary", "") or "").strip()
    generation = max(0, int(context.view.generation if context is not None else getattr(seed, "compact_generation", 0) or 0))
    if summary and include_compact_summary:
        prefix_items.append(
            CompactionSummary(
                f"# Earlier Conversation Summary (generation {generation})\n{summary}",
                provider_compaction=_view_provider_compaction(context.view) if context is not None else "",
            )
        )
    adapter = AnthropicMessageAdapter()
    prefix = adapter.to_provider_messages(prefix_items) if prefix_items else []
    from ...conversation.history_seed import seed_provider_history_messages, seed_text_messages

    # 只读来源只在这里按原 native 规则一次性重放；具体种子沿原深拷贝隔离。
    canonical = seed_provider_history_messages(seed)
    # 只读来源的 native 与 text 同源：native 为空时 text 也为空，不再为旧文本回退二次读行。
    if canonical or getattr(seed, "source", None) is not None:
        return [*prefix, *canonical]
    legacy: list[object] = []
    for item in seed_text_messages(seed):
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            continue
        role = str(item[0] or "").strip().lower()
        content = str(item[1] or "")
        if role == "user" and content:
            legacy.append(UserTurn(_native_user_task_text(content)))
        elif role == "assistant" and content:
            legacy.append(AssistantTurn(text=content))
    return [*prefix, *adapter.to_provider_messages(legacy)]


# LLM: 原媒体初始化器仍拥有用户IR；以结构类型定位交接并标记source，已覆盖工具隐藏前必须注入同view摘要。
#   当前回合开头项可以是用户轮或生命周期唤醒的宿主事件，交接紧跟其后（_current_turn_opener_count）。
# 函数用途: 为原归档交接标记可替换位置，并把窄历史种子的适用摘要放进原生IR或文本上下文。
def _reconstructed_native_initial_ir(
    agent: object,
    seed: RuntimeToolLoopSeed,
    tool_context: list[str],
    visible_records: list[dict[str, object]],
    carried_user_inputs: list[str],
) -> list[object]:
    if getattr(seed.tool_protocol_snapshot, "source_protocol", "") != "native":
        context = _applied_compact_context(seed.params.compact_context)
        if context is not None and seed.params.conversation_history_seed is None and context.view.summary.strip():
            tool_context.insert(
                0,
                f"# Earlier Conversation Summary (generation {context.view.generation})\n{context.view.summary}",
            )
        return []
    from ...conversation.tool_context_window import native_carried_tool_handoff
    from ...memory_archive.compact_semantic_summary import semantic_summary_config

    handoff = native_carried_tool_handoff(
        tool_context,
        visible_records,
        max_chars=semantic_summary_config(agent).max_input_chars,
    )
    history = _native_initial_tool_ir_history(
        seed.params,
        carried_handoff=handoff,
        carried_user_inputs=carried_user_inputs,
    )
    if handoff:
        from ...backends.tool_ir import CompactionSummary

        index = _current_turn_opener_count(history)
        if not isinstance(history[index], CompactionSummary):
            raise TypeError("恢复工具交接位置与原IR构造不一致")
        history[index] = replace(history[index], source="carried_tool_handoff")
    return _native_ir_with_applied_summary(
        _with_input_media_manifest(agent, history),
        compact_context=seed.params.compact_context,
        history_seed=seed.params.conversation_history_seed,
    )


# LLM: capability 开关 subagent_input_media_enabled只认True；用户轮或原宿主事件带已授权media时生成相同只读清单，
#   在当前回合初始 IR 末尾追加一条宿主事实（RuntimeFactsTurn，source=INPUT_MEDIA_MANIFEST_SOURCE），列出每个附件的
#   media_ref=sha256。放在开头项、交接与插话之后，不改变 _current_turn_opener_count 的位置约定；主会话与子代理同一入口；
#   关闭或没有附件时原样返回。纯计算，不读文件、不发请求。
# 函数用途: 让父代理能按 media_ref 把本轮附件交给子代理（create_subagents.input_media_refs）。
def _with_input_media_manifest(agent: object, history: list[object]) -> list[object]:
    from ...capability.runtime_config_reload import capability_config_for_agent

    if getattr(capability_config_for_agent(agent), "subagent_input_media_enabled", False) is not True:
        return history
    from ...backends.tool_ir import RuntimeFactsTurn, UserTurn
    from ...conversation.input_media import INPUT_MEDIA_MANIFEST_SOURCE, input_media_manifest_text

    media = next((item.media for item in history if isinstance(item, (UserTurn, RuntimeFactsTurn)) and item.media), ())
    text = input_media_manifest_text(media)
    return [*history, RuntimeFactsTurn(text, source=INPUT_MEDIA_MANIFEST_SOURCE)] if text else history


# LLM: Persist only this run's provider-neutral IR plus the terminal assistant response. The
# prior-thread prefix is excluded; ConversationStore and Compact own its lifetime. A lifecycle-wake
# slice also leaves out its slice-only host snapshots (_replayable_turn_history). applied 摘要（文字/密文）只属于检查点视图，
# 不能重复作为当前轮 canonical 落盘；其它旧压缩项仍清掉密文，换后端不发不兼容块。
# 函数用途: 整理一轮结束后可供下一轮精确回放的原生消息，包括工具调用、结果和最终回复。
def _completed_turn_native_messages(
    params: ToolLoopExecuteParams,
    final_response: object,
    *,
    agent: object = None,
) -> list[dict[str, object]]:
    from dataclasses import replace as dc_replace

    from ...backends.message_adapter import (
        AnthropicMessageAdapter,
        is_applied_compact_summary,
        strip_orphaned_tool_blocks,
    )
    from ...backends.tool_ir import AssistantTurn, CompactionSummary
    from ..native_tool_protocol import native_tool_use_active

    if not native_tool_use_active(params):
        return []
    from ...backends.tool_ir import UserTurn

    unsubmitted = _unsubmitted_guidance_history_ids(agent, params)
    history = [
        dc_replace(item, provider_compaction="") if isinstance(item, CompactionSummary) and item.provider_compaction else item
        for item in _replayable_turn_history(
            list(getattr(params, "tool_ir_history", None) or []), getattr(params, "turn_trigger", None),
        )
        if not (isinstance(item, UserTurn) and unsubmitted.intersection(item.input_ids))
        if not is_applied_compact_summary(item)
    ]
    blocks = [
        deepcopy(item)
        for item in list(getattr(final_response, "assistant_content_blocks", None) or [])
        if isinstance(item, dict)
    ]
    has_tool_use = any(str(item.get("type") or "") == "tool_use" for item in blocks)
    final_text = str(getattr(final_response, "text", "") or "")
    if not has_tool_use and (final_text or blocks):
        history.append(AssistantTurn(text=final_text, content_blocks=blocks))
    return strip_orphaned_tool_blocks(AnthropicMessageAdapter().to_provider_messages(history))


def _unsubmitted_guidance_history_ids(agent: object, params: object) -> set[str]:
    """只投影本轮准确提交过的耐久输入；私有预留正文不能借异常快照进入其它回合。"""
    from .task_identity import durable_task_id

    state = getattr(params, "live_archive_state", None)
    entries = state.get("_guidance_ack_entries", {}) if isinstance(state, dict) else {}
    if not isinstance(entries, dict):
        return set()
    store = getattr(agent, "conversation_store", None)
    turn_id = str(getattr(params, "request_id", "") or "").strip() or durable_task_id(params)
    attempt_id = str(getattr(params, "attempt_id", "") or getattr(params, "run_id", "") or turn_id).strip()
    blocked = set()
    for guidance_id, entry in entries.items():
        metadata = getattr(entry, "metadata", None)
        key = str(metadata.get("dedupe_key") or "").strip() if isinstance(metadata, dict) else ""
        if not key:
            continue  # 原无耐久回执的直接guidance沿既有路径，不伪造提交证明。
        try:
            receipt = store.guidance.receipt(key) if store is not None else None
            canonical = receipt.entry if receipt is not None else None
            facts = getattr(canonical, "metadata", None)
            submitted = (receipt is not None and canonical.guidance_id == guidance_id
                and (canonical.target_type, canonical.target_id) == (entry.target_type, entry.target_id)
                and isinstance(facts, dict) and str(facts.get("expected_turn_id") or "").strip() == turn_id
                and receipt.attempt_id == attempt_id and receipt.status in {"submitted", "consumed"}
                and bool(receipt.submission_id))
        except Exception as exc:  # 只省去不可证明的正文，不覆盖原工具事实或异常首因。
            logger.warning("规范历史省去未证明提交的guidance：error_type=%s", type(exc).__name__)
            submitted = False
        if not submitted:
            blocked.add(str(guidance_id))
    return blocked


# LLM: 生命周期唤醒片的后台上下文注入只服务本片，按 IR 类型与宿主来源家族
#   排除；宿主事件、工具往返和其它快照照常保存，普通回合原样返回。不改原 IR，纯计算。
# 函数用途: 选出本回合要写进会话历史、供后续回合重放的原生 IR，避免数万字的注入在之后每一轮重复出现。
def _replayable_turn_history(history: list[object], trigger: object) -> list[object]:
    from ...backends.tool_ir import RuntimeFactsTurn
    from ...prompting_parts.runtime_injection import is_runtime_injection_source
    from .turn_trigger import lifecycle_wake_trigger, session_task_trigger

    if lifecycle_wake_trigger(trigger) is None and session_task_trigger(trigger) is None:
        return history
    return [
        item for item in history
        if not (isinstance(item, RuntimeFactsTurn) and is_runtime_injection_source(item.source))
    ]


# LLM: Historical and current ordinary user turns use one deterministic provider representation;
# do not mix recalled memory, workspace clocks, or tool recommendations into this cache identity.
# 函数用途: 给普通用户消息加固定任务标题，使下一轮重建出的历史与上一轮缓存前缀完全一致。
def _native_user_task_text(value: object) -> str:
    return f"# User Task\n{str(value or '')}"


# LLM: 只在存在IM媒体来源或媒体声明时恢复；typed快照/原TaskLink/子档是权威，attrs只承载投影，旧无图执行不新增资格门。
# 函数用途: 在构造原生请求前重核当前owner/root/attempt并恢复图片，不改原输入或子档。
def _authorized_im_media_params(agent, params):
    current = getattr(agent, "_current_run_params", None)
    actor = getattr(current, "host_channel_actor", None)
    if actor is None:
        return params
    context = getattr(current, "host_message_context", None)
    link = None
    if getattr(current, "source", "") != "gateway":
        store = getattr(agent, "conversation_store", None)
        if store is not None:
            link = store.tasks.load(str(getattr(current, "task_id", "") or ""))
    session_input = None
    if link is None and getattr(current, "source", "") != "gateway" and getattr(agent, "conversation_store", None) is not None:
        session = agent.conversation_store.session_tasks.load(str(getattr(current, "task_id", "") or ""))
        if session is not None:
            from ...conversation.host_message_context import CONTEXT_KEY

            session_input = session.metadata.get(CONTEXT_KEY)
    if context is None and not getattr(link, "host_message_context", None) and session_input is None and not (params.task_attributes or {}).get("input_media"):
        return params
    from ...conversation.host_message_context import media_for_run

    media = media_for_run(agent, actor)
    return replace(params, task_attributes={**(params.task_attributes or {}), "input_media": list(media)})


# LLM: 视觉声明与native协议分开核验；仅明确非空不支持才拒绝，unknown不猜模型名，不发模型探测或自动换模型。
# 函数用途: 对当前已恢复附件作确定输入检查，失败沿原InputMediaError退出，不进入模型重试。
def _validate_native_input_media(agent, params, protocol):
    if (params.task_attributes or {}).get("input_media") and getattr(protocol, "source_protocol", "") != "native":
        from ...conversation.input_media import InputMediaError

        raise InputMediaError("附件需要支持原生多模态消息的模型连接，当前连接未启用原生协议。")
    media = (params.task_attributes or {}).get("input_media") or ()
    declared = getattr(getattr(agent, "config", None), "model_input_modalities", ()) or ()
    required = {ref["media_type"].split("/", 1)[0] for ref in media}
    if media and declared and not required.issubset(set(declared)):
        from ...conversation.input_media import InputMediaError

        raise InputMediaError("当前模型档案明确不支持本次附件模态；请显式选择支持该模态的模型。")


# LLM: RF-W5（20-TUI P1-6）：在本 run 工具目录与方法名单冻结的同一处，按首轮同一请求形状只算一次稳定提示段并挂到参数上；
#   之后各轮及同 run 内由同一准备输入派生的 Compact 摘要面/容量候选都沿用同一对象，固定前缀字节一致。
#   自定义 PromptBuilder 或准备失败时保持 None（逐轮旧路径），只记日志，不阻断 run。
# 函数用途: 给本 run 参数挂上冻结的稳定提示段。
def _with_stable_prompt_sections(agent, loop_params: ToolLoopExecuteParams) -> ToolLoopExecuteParams:
    from ...prompting_parts.builder import PromptBuilder
    from ...prompting_parts.thread_persona import thread_persona_scope
    from ..tool_request_projection import tool_loop_prompt_request

    builder = getattr(agent, "prompts", None)
    if not isinstance(builder, PromptBuilder) or type(builder).build is not PromptBuilder.build:
        return loop_params
    try:
        request = tool_loop_prompt_request(loop_params, runtime_injections=(), workspace_context=None,
                                           execution_facts="")
        request.thread_persona = thread_persona_scope(agent, loop_params)
        sections = builder.prepare_stable_sections(request)
    except Exception:
        logging.getLogger(__name__).warning("PROMPT_STABLE_SECTIONS_UNAVAILABLE fallback=per_round", exc_info=True)
        return loop_params
    return replace(loop_params, stable_prompt_sections=sections)


# LLM: opaque pending source沿同一invocation透传，不授权、不持久化；前台事实/渠道actor只复制宿主原值，不新增授权； Resume reconstruction has two projections: the complete owner archive restores budgets,
# dedupe and effect state, while the explicit applied view hides only its own source refs.
# Never use the bounded model projection as runtime authority. Exact rejection memory
# remains the same host-owned list across automatic continuations, independent of model history.
# Skill presentation travels with this seed only; it cannot mutate the original grant or loaded-tool facts.
# 媒体先恢复原授权；明确不支持和非native连接确定失败，未知模态不按模型名推断，也不触发模型重试。
#   带 CARRIED_RUNTIME_ONLY_FIELD 的携带记录（回合已写进会话历史）只进运行时状态重建，不进本片 archive_tool_calls。
#   初始展示名统一交给 _initial_loop_loaded_tool_names，不改原权限快照或 allowed_tools。
# 函数用途: 从新权限快照及完整归档恢复执行状态与初始工具表；应用摘要由typed IR唯一承载，同进程carry保留原IR。
def _tool_loop_execute_params(agent, seed: RuntimeToolLoopSeed) -> ToolLoopExecuteParams:
    params = _authorized_im_media_params(agent, seed.params)
    delegated = is_delegated_read_only(params.delegated_read_only)
    seed = replace(seed, params=params)
    from ...conversation.compact_carry import restore_native_compact_carry

    _validate_native_input_media(agent, params, seed.tool_protocol_snapshot)
    native_carry = restore_native_compact_carry(agent, params)
    carried_records: list[dict[str, object]] = list(params.carried_archive_tool_calls or [])
    # 已写进会话历史的回合记录（例如前台轮）只重建运行时状态，不进本片工具账、模型可见交接或压缩来源。
    archive_tool_calls = [record for record in carried_records if not record.get(CARRIED_RUNTIME_ONLY_FIELD)]
    from ...conversation.active_turn_compact import model_visible_active_turn_tool_calls

    model_visible_archive_tool_calls = model_visible_active_turn_tool_calls(
        agent,
        params.task_attributes,
        archive_tool_calls,
        compact_context=params.compact_context,
    )
    # H1：compact 自动续跑会重建一个全新的 ToolLoopExecuteParams。除了已重建的 pending_deferred，
    # 还必须从 carried 的 archive 记录里重建这四项运行时状态，否则续跑相当于「失忆重来」：
    #   - one_shot_tool_calls：一次性编排工具（create_subagents）的去重集合
    #     丢失 → tool_call_runtime 的去重 gate 失效 → 同 payload 续跑会**重复创建子代理**（真副作用）。
    #   - tool_rounds：归零 → max_tool_rounds 预算每次续跑重置 → 长任务可借续跑无限放大工具预算。
    #   - executed_tools：归零 → 重试守卫/完成软提醒看不到历史，会重复劝退或重复读。
    #   - tool_context：归零 → 历史轨迹丢失（_has_previous_tool_context 等守卫失明）。
    # 这是已有 pending_deferred 重建（_live_archive_state_from_carried_archive_tool_calls）的同源补全。
    reconstructed = _reconstructed_runtime_state(
        carried_records,
        model_visible_records=[] if native_carry is not None else model_visible_archive_tool_calls,
        agent=None if native_carry is not None else agent,
        request_context=params,
    )
    tool_context: list[str] = list(native_carry.tool_context) if native_carry is not None else reconstructed.tool_context
    active_turn_user_inputs = merge_active_turn_user_inputs(params.carried_active_turn_user_inputs)
    active_turn_user_input_texts_carried = active_turn_user_input_texts(active_turn_user_inputs)
    tool_ir_history = list(native_carry.history) if native_carry is not None else _reconstructed_native_initial_ir(
        agent, seed, tool_context, model_visible_archive_tool_calls,
        active_turn_user_input_texts_carried,
    )
    if native_carry is None:
        tool_context.extend(f"[ACTIVE_TURN_USER_INPUT]\n{text}" for text in active_turn_user_input_texts_carried)
    tool_rounds = reconstructed.tool_rounds
    one_shot_tool_calls: set[str] = reconstructed.one_shot_tool_calls
    executed_tools: list[str] = reconstructed.executed_tools
    live_archive_state = _live_archive_state_from_carried_archive_tool_calls(archive_tool_calls)
    if native_carry is not None:
        live_archive_state["_forwarded_runtime_guidance"] = set(native_carry.forwarded_guidance)
    from ...capability.method_carry import prompt_method_ids

    # 构造值对象时复制逐 run 冻结名单，实际渲染和 Compact 纯投影使用同一身份与顺序。
    return ToolLoopExecuteParams(
        user_prompt=params.user_prompt,
        root_user_prompt=params.root_user_prompt or params.user_prompt,
        memories=seed.memories,
        runtime_injections=params.runtime_injections,
        prompt_files=params.prompt_files,
        tool_catalog_section=seed.tool_catalog_section,
        tool_recommendations_section=seed.tool_recommendations_section,
        tool_context=tool_context,
        effective_on_chunk=params.on_chunk,
        allowed_tools=params.allowed_tools,
        write_boundary=params.write_boundary,
        task_attributes=params.task_attributes,
        delivery_contract=params.delivery_contract,
        system_prompt_override=params.system_prompt_override,
        request_id=params.request_id,
        run_id=params.run_id,
        task_id=params.task_id,
        run_scope=None,
        source=params.source,
        runtime_guard_policy=getattr(agent, "runtime_guard_policy", None),
        one_shot_tool_calls=one_shot_tool_calls,
        executed_tools=executed_tools,
        archive_tool_calls=archive_tool_calls,
        attempt_id=_loop_attempt_id(agent, params),
        tool_runtime_snapshot=seed.tool_runtime_snapshot,
        tool_protocol_snapshot=seed.tool_protocol_snapshot,
        effective_contract_snapshot=seed.effective_contract_snapshot,
        selected_skill_ids=seed.selected_skill_ids,
        required_skill_ids=seed.required_skill_ids,
        in_use_method_ids=prompt_method_ids(agent),
        tool_rounds=tool_rounds,
        save=params.save,
        live_archive_state=live_archive_state,
        tool_ir_history=tool_ir_history,
        conversation_turn_id=params.conversation_turn_id,
        turn_trigger=params.turn_trigger,
        provider_history_messages=_native_provider_history_messages(params, include_compact_summary=False),
        active_turn_user_inputs=active_turn_user_inputs,
        active_turn_transition_callback=params.active_turn_transition_callback,
        consume_pending_turn_input=not delegated,
        pending_turn_input_source=None if delegated else params.pending_turn_input_source,
        delegated_read_only=delegated,
        host_foreground_interactive=params.host_foreground_interactive is True,
        host_channel_actor=params.host_channel_actor,
        runtime_rejected_actions=params.runtime_rejected_actions,
        conversation_history_seed=params.conversation_history_seed,
        compact_context=params.compact_context,
        context_scope=params.context_scope,
        loaded_tool_names=_initial_loop_loaded_tool_names(agent, params, seed, reconstructed),
        workspace_context_snapshot=_workspace_context_snapshot(agent, params),
        clock_context_snapshot=_clock_context_snapshot(agent, params),
        max_protocol_repairs=MAX_PROTOCOL_REPAIRS,
    )


# LLM: 原恢复/合同/线程加载事实不清空；资产入口由本线程CAS持久挂载，其余预载只取本轮快照及allowed交集，绝不改执行许可。
# 函数用途: 合并粘性资产工具及原后台、创作预载，让后续回合沿同一线程顺序恢复。
def _initial_loop_loaded_tool_names(
    agent, params: RuntimeLoopParams, seed: RuntimeToolLoopSeed, reconstructed: _ReconstructedRuntimeState,
) -> set[str]:
    required_tool_names = {
        name
        for action in tuple(getattr(seed.effective_contract_snapshot, "required_actions", ()) or ())
        if str(getattr(action, "status", "") or "") == "open"
        for name in tuple(getattr(action, "allowed_tools", ()) or ())
    }
    loaded = {*reconstructed.loaded_tool_names, *required_tool_names, *thread_loaded_tools(agent, params)}
    snapshot = getattr(seed, "tool_runtime_snapshot", None)
    available = set(getattr(snapshot, "available_tool_names", ()) or ())
    if params.allowed_tools is not None:
        available.intersection_update(params.allowed_tools)
    attrs = getattr(params, "task_attributes", None) or {}
    explicit = _task_preload_tool_names(attrs, available)
    additions = set(explicit)
    if params.source == "background_main_agent":
        additions.update(_background_preload_tool_names(params, attrs))
    if _authoring_tools_requested(agent, params, seed, snapshot, attrs):
        additions.update({"skill_search", "scripts", "workflows"})
    loaded.update(additions & available)
    from ...conversation.tool_discovery import (
        mount_thread_asset_tools,
        persist_turn_preloaded_tools,
    )

    if params.source != "background_main_agent" and additions & available:  # 后台保持精确白名单；前台沿线程保持粘性。
        persist_turn_preloaded_tools(agent, params, additions & available)
    loaded.update(mount_thread_asset_tools(agent, params, runtime_snapshot=snapshot))
    return loaded


# LLM: 只读任务值中准确的已注册名称，policy的允许/禁用集合与唤醒信封不是直接加载请求；不解析报告正文做权限判断。
# 函数用途: 从结构化任务参数提取需要首轮展示的工具，忽略权限上限本身和后台唤醒信封。
def _task_preload_tool_names(value: object, available: set[str]) -> set[str]:
    if isinstance(value, str):
        return {value} & available
    if isinstance(value, dict):
        values = [item for key, item in value.items() if key not in {
            "allowed_tools", "disabled_tools", "policy_snapshot", "tool_policy",
            "background_wake_signal", "wake_signal",
        }]
    elif isinstance(value, (list, tuple)):
        values = value
    else:
        return set()
    return set().union(*(_task_preload_tool_names(item, available) for item in values))


# LLM: 原因只取宿主属性、typed TurnTrigger或wake字段；统一调用后台展示策略，显式allowed_tools只减不增，不解析event_facts。
# 函数用途: 把本轮结构化唤醒转换成唯一后台预载策略的请求，不维护另一份回退工具表。
def _background_preload_tool_names(params: object, attrs: dict) -> set[str]:
    from ...conversation import background_tool_policy
    from .turn_trigger import TurnTrigger

    trigger = getattr(params, "turn_trigger", None)
    wake = attrs.get("background_wake_signal", attrs.get("wake_signal"))
    if not isinstance(wake, dict) and isinstance(trigger, TurnTrigger):
        # 可选策略只收到宿主已投影的事实，不从自由文本还原原始信封或额外权限。
        wake = {"reason": trigger.reason, "wake_signal_id": trigger.wake_signal_id,
                "source_agent_id": trigger.source_agent_id, "origin_request_ids": trigger.origin_request_ids}
    wake = wake if isinstance(wake, dict) else {}
    reason = str(attrs.get(CONVERSATION_BACKGROUND_EVENT_REASON_ATTR) or (
        trigger.reason if isinstance(trigger, TurnTrigger) else ""
    ) or wake.get("reason") or ("thread_goal_continue" if attrs.get("thread_goal_id") else ""))
    allowed = getattr(params, "allowed_tools", None)
    # 执行上界已由原wake构造方从持久线程核准；这里只保留该精确action的展示，
    # 不从attrs的controller标签扩权，后续仍与同一allowed_tools相交。
    controller_create = "business_execution:background_agents.create" in (allowed or ())
    request = background_tool_policy.BackgroundToolPolicyRequest(
        business_controller=controller_create,
        reason=reason, wake_signal=wake, active_goal=bool(attrs.get("thread_goal_id")),
        goal_subagent_phase=str(attrs.get("goal_subagent_phase") or ""),
        allowed_tools=tuple(allowed) if allowed is not None else None,
        config=getattr(params, "config", None), owner_policy=getattr(params, "owner_policy", None),
        policy_snapshot=attrs.get("policy_snapshot"),
    )
    return set(background_tool_policy.background_initially_presented_tools(request))


# LLM: 这里只做软展示选择；正文关键词永不授予权限，名称必须来自冻结快照，沿用方法ID只取原method carrier。
# 函数用途: 让Skill、脚本、工作流任务第一轮就有原生作者工具，普通问候不额外加载。
def _authoring_tools_requested(agent, params, seed, snapshot, attrs) -> bool:
    from ...capability.method_carry import prompt_method_ids

    if getattr(seed, "selected_skill_ids", ()) or prompt_method_ids(agent):
        return True
    if any(attrs.get(key) for key in ("selected_skill_ids", "in_use_method_ids", "skill_id", "workflow_id", "script_id")):
        return True
    if str(attrs.get("work_kind") or "").lower() in {"skill", "workflow", "script"}:
        return True
    prompt = str(getattr(params, "user_prompt", "") or "")
    if re.search(r"(?<![a-z0-9_])(?:skills?|workflows?|scripts?)(?![a-z0-9_])|工作流|脚本", prompt, re.I):
        return True
    deferred = set(getattr(snapshot, "presentation_deferred_names", ()) or ())
    deferred.update(runtime.model_spec.name for runtime in getattr(snapshot, "runtimes", ())
                    if runtime.model_spec.hints.default_deferred)
    return any(re.search(r"(?<![a-zA-Z0-9_])" + re.escape(name) + r"(?![a-zA-Z0-9_])", prompt) for name in deferred)


def _required_action_contract_snapshot(
    agent: object,
    params: RuntimeLoopParams,
    tool_runtime_snapshot: object,
):
    from ...contracts.effective_contract_snapshot import build_effective_contract_snapshot

    # LLM: 会话运行时 式工具循环不在 turn 前后生成或追踪“必做动作”；
    # 安全仍由工具 schema/权限/未知副作用闸保护，这个空快照只保持现有调用接口。
    # 函数用途: 为工具运行时创建不携带机器完成义务的请求快照。
    del agent, tool_runtime_snapshot
    return build_effective_contract_snapshot(
        run_id=params.run_id,
        layers=(),
        required_actions=(),
        required_action_assessment={"source": "disabled", "requires_action": None},
    )


def _snapshot_prompt_context(
    agent,
    params: RuntimeLoopParams,
    method_name: str,
    *,
    default: str | None,
) -> str | None:
    snapshot = getattr(getattr(agent, "prompts", None), method_name, None)
    if not callable(snapshot):
        return default
    from ...common.audit_activation import (
        structured_audit_source_worker_attributes,
    )

    if structured_audit_source_worker_attributes(params.task_attributes):
        return str(snapshot(facts_only=True) or "")
    return str(snapshot() or "")


def _workspace_context_snapshot(agent, params: RuntimeLoopParams) -> str:
    return str(_snapshot_prompt_context(agent, params, "snapshot_workspace_context", default="") or "")


def _clock_context_snapshot(agent, params: RuntimeLoopParams) -> str | None:
    return _snapshot_prompt_context(agent, params, "snapshot_clock_context", default=None)


# LLM: This container deliberately keeps effect-control fields separate from model-facing context.
# 类用途: 保存跨工作片重建出的工具预算、去重事实、已执行工具和可见摘要。
@dataclass(frozen=True)
class _ReconstructedRuntimeState:
    tool_context: list[str]
    tool_rounds: int
    one_shot_tool_calls: set[str]
    executed_tools: list[str]
    loaded_tool_names: set[str]


# LLM: 完整记录恢复执行状态；可见子集只影响 tool_context。request_context 仅提供辅助摘要的准确身份和 thread 档位来源。
# 函数用途: 从完整工具账恢复运行状态，同时按原请求上下文生成模型可见历史。
def _reconstructed_runtime_state(
    records: list[dict[str, object]],
    *,
    model_visible_records: list[dict[str, object]] | None = None,
    agent: object = None,
    request_context: object = None,
) -> _ReconstructedRuntimeState:
    """从 carried 的 archive 记录重建 compact 续跑要保留的四项运行时状态（H1）。

    - executed_tools：成功且工具名真实（非解析错误/unknown）的记录，按顺序回填工具名——口径
      与 ``_record_tool_call`` 里 ``record.params.executed_tools.append`` 完全一致。
    - one_shot_tool_calls：成功的一次性编排工具记录，用 ``_one_shot_tool_call_key`` 从记录的
      ``model_parameters``（provider 原始 payload）回填——与 live 去重 gate
      （``tool_call_runtime``）同一把钥匙，
      所以 live 会拦的同 payload，续跑也会拦，去重不破。
    - tool_rounds：archive 记录不存轮号，用记录数作保守代理（轮数 ≤ 调用数），保证续跑不把
      ``max_tool_rounds`` 预算清零（宁可略高估、绝不低估，预算只会更紧不会被放大）。
    - tool_context：按 ``_record_tool_call`` 的 ``[tool-record]/[tool-output-record]`` 文本格式
      逐条重建，继续喂给重试守卫/digest 守卫（``_has_previous_tool_context``）等。native 不能从
      跨进程索引伪造原始 AssistantTurn/ToolCall/ToolResult 配对，但会把同一批已脱敏记录投影为唯一
      ``CompactionSummary`` handoff，随 IR 在后续 provider 请求持续可见；精确副作用仍由 archive、
      operation ledger 和 artifact refs 掌权。这既避免双轨重放，也不再让 lifecycle wake 丢掉本轮
      已执行历史。文本体量与 handoff 共同复用既有 Compact 配置和窗口化边界。

    语义摘要增强（短板6）：``tool_context`` 默认仍是逐条机械重建（上面这条契约不变），但当
    ``agent`` 带可用 backend 且配置开启时，会对**中段**记录调一次摘要模型，用一条
    ``[compact-semantic-summary]`` 折叠掉中段、保护首尾——把机械截断换成语义叙述，长任务续跑
    少丢上下文。这是**纯增强**：只动重建投影（不碰事实源/可恢复性），native 再把该投影作为
    一条 CompactionSummary 放回同一 IR。摘要关闭、记录太少、无 backend、调用失败/超时任意一种
    都回退到逐条机械列表（行为与改动前一致）。
    """
    valid_records = [record for record in records if isinstance(record, dict)]
    visible_records = (
        valid_records
        if model_visible_records is None
        else [record for record in model_visible_records if isinstance(record, dict)]
    )
    mechanical_entries = [_reconstructed_tool_context_entry(record) for record in visible_records]
    return _ReconstructedRuntimeState(
        tool_context=_tool_context_with_optional_semantic_summary(
            visible_records,
            mechanical_entries,
            agent,
            request_context=request_context,
        ),
        tool_rounds=len(valid_records),
        one_shot_tool_calls={
            key for record in valid_records for key in _carried_one_shot_keys(record)
        },
        executed_tools=[
            name for record in valid_records if (name := _carried_executed_tool_name(record))
        ],
        loaded_tool_names=pending_carried_loaded_tool_names(valid_records),
    )


# LLM: Recovery Compact needs the exact same bounded model projection as the next ToolLoop seed,
# while runtime dedupe/tool-round state remains private to _reconstructed_runtime_state.
# 函数用途: 为跨工作片 Compact 生成与下一轮一致的工具文本投影，不改变完整工具账或运行预算。
def reconstructed_model_tool_context(
    records: list[dict[str, object]],
    *,
    agent: object = None,
    request_id: str = "",
    run_id: str = "",
    task_id: str = "",
) -> list[str]:
    return _reconstructed_runtime_state(
        records,
        model_visible_records=records,
        agent=agent,
        request_context=SimpleNamespace(
            request_id=request_id, run_id=run_id, task_id=task_id, task_attributes={}
        ),
    ).tool_context


# LLM: 辅助摘要身份与thread档位只从当前结构化请求上下文读取；摘要失败仍逐字节回退，不改归档或运行预算。
# 函数用途: 可用时压缩携带历史中段；否则保留原机械条目并沿用同线程推理档位。
def _tool_context_with_optional_semantic_summary(
    records: list[dict[str, object]],
    mechanical_entries: list[str],
    agent: object,
    request_context: object = None,
) -> list[str]:
    """中段语义摘要的薄接线：可用则折叠中段，否则原样返回机械逐条列表（失败必回退）。

    刻意把决策/调用/兜底全压进 ``memory_archive.compact_semantic_summary``——这里只负责"试一下、
    不行就用机械的"，保证 ``_reconstructed_runtime_state`` 的 H1 契约（tool_rounds/one_shot/
    executed_tools）与机械重建路径在摘要失效时**逐字节不变**。
    """
    if agent is None or not mechanical_entries:
        return mechanical_entries
    from ...memory_archive.compact_semantic_summary import (
        SemanticSummaryRequest,
        semantic_summary_config,
        summarize_carried_tool_context,
    )
    from ...settings.reasoning_effort import run_thread_id

    config = semantic_summary_config(agent)
    if not config.enabled:
        return mechanical_entries
    outcome = summarize_carried_tool_context(
        SemanticSummaryRequest(
            records=records,
            mechanical_entries=mechanical_entries,
            config=config,
            backend=getattr(agent, "backend", None),
            agent=agent,
            request_id=str(getattr(request_context, "request_id", "") or ""),
            run_id=str(getattr(request_context, "run_id", "") or ""),
            task_id=str(getattr(request_context, "task_id", "") or ""),
            thread_id=run_thread_id(request_context),
        )
    )
    if outcome is None:
        return mechanical_entries
    summarized_entries, _stats = outcome
    return summarized_entries


def _carried_executed_tool_name(record: dict[str, object]) -> str:
    """成功且工具名真实的记录返回工具名，否则空串——口径同 ``_record_tool_call``。"""
    if not bool(record.get("ok")):
        return ""
    tool_name = str(record.get("tool") or "").strip()
    return tool_name


# LLM: Rebuild one-shot dedupe keys from provider-authored arguments only; trusted/default host
# completion fields are execution facts and cannot change the model-intent identity.
# 函数用途: 从续跑归档恢复一次性编排工具的原始意图去重键。
def _carried_one_shot_keys(record: dict[str, object]) -> set[str]:
    """成功的一次性编排工具记录返回全部去重 key，否则空集合。"""
    if not bool(record.get("ok")):
        return set()
    params = model_visible_tool_parameters(record)
    if not params:
        return set()
    payload = dict(params)
    # model_parameters 是 provider 原始 payload；旧索引仅按结构化 input_sources 回退。
    # 缺失时用记录顶层 tool 兜底，让去重键与 live 模型调用保持同一口径。
    payload.setdefault("tool", str(record.get("tool") or ""))
    return _one_shot_tool_call_keys(payload)


# LLM: Compact continuation may rebuild only typed archive fields. Reuse the live prompt payload
# reducer after redaction so large write bodies stay behind hashes/previews instead of being copied
# verbatim into every background slice; shared verification/process projection must read the typed
# envelope and pass final redaction. Effect state still comes only from typed archive fields.
# 函数用途: 将原归档恢复为模型可读文本，保留核验、清理、失败和未知事实，不从输出猜测状态。
def _reconstructed_tool_context_entry(record: dict[str, object]) -> str:
    payload = model_visible_tool_parameters(record)
    payload = payload or {"tool": str(record.get("tool") or "")}
    from ...common.log_redaction import redact_sensitive_value

    projected_payload = redact_sensitive_value(payload)
    payload = projected_payload if isinstance(projected_payload, dict) else {}
    status = "ok" if record.get("ok") else "error"
    tool_name = str(record.get("tool") or payload.get("tool") or "unknown")
    payload.setdefault("tool", tool_name)
    payload_lines = render_tool_payload_for_live_prompt(payload)
    model_summary = str(record.get("model_summary") or "").strip()
    result_lines = [model_summary] if model_summary else [f"[tool={tool_name}; status={status}]"]
    preview = str(record.get("output_preview") or "").strip()
    if preview and not model_summary:
        projected_preview = project_tool_output_body(
            tool=tool_name,
            output=preview,
            trust=str(record.get("tool_output_trust") or "runtime"),
            redaction=str(record.get("tool_output_redaction") or "default"),
        )
        result_lines.append(f"- output_preview: {projected_preview}")
    for key in (
        "scoped_call_id",
        "artifact_ref",
        "output_path",
        "output_hash",
        "error_code",
        "failure_stage",
        "operation_id",
        "tool_operation_status",
        "tool_operation_action",
        "tool_operation_idempotency_scope",
        "tool_operation_reconciliation_source_ref",
        "effect_outcome",
        "effect_source_ref",
    ):
        value = str(record.get(key) or "").strip()
        if value:
            result_lines.append(f"- {key}: {value}")
    details = record.get("tool_result_envelope")
    if isinstance(details, dict) and (facts := render_tool_runtime_facts(details)):
        result_lines.append(redact_tool_output_text(
            facts, redaction=str(record.get("tool_output_redaction") or "default"),
        ))
    result_lines.append(f"- handler_executed: {record.get('handler_executed') is True}")
    result_lines.append(f"- duration_ms: {_nonnegative_tool_duration(record.get('duration_ms'))}")
    if "tool_operation_replayed" in record:
        result_lines.append(
            f"- tool_operation_replayed: {record.get('tool_operation_replayed') is True}"
        )
    return "\n".join(
        [
            f"[tool-record carried tool={tool_name}]",
            payload_lines or f"- tool: {tool_name}",
            "[tool-output-record carried]",
            *result_lines,
        ]
    )


def _nonnegative_tool_duration(value: object) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _live_archive_state_from_carried_archive_tool_calls(
    records: list[dict[str, object]],
) -> dict[str, object]:
    pending = _pending_deferred_tool_calls(records)
    if not pending:
        return {}
    return {"pending_deferred_tool_calls": pending}


def _pending_deferred_tool_calls(records: list[dict[str, object]]) -> list[dict[str, object]]:
    pending: dict[str, dict[str, object]] = {}
    for record in records:
        if not isinstance(record, dict):
            continue
        params = _record_parameters(record)
        if not params:
            continue
        key = _tool_call_key(params)
        if not key:
            continue
        if _is_context_compact_deferred(record):
            pending[key] = params
            continue
        if bool(record.get("ok")) and key in pending:
            pending.pop(key, None)
    return list(pending.values())


def _record_parameters(record: dict[str, object]) -> dict[str, object]:
    params = record.get("parameters")
    if not isinstance(params, dict):
        return {}
    tool = str(params.get("tool") or record.get("tool") or "").strip()
    if not tool:
        return {}
    return {**params, "tool": tool}


def _is_context_compact_deferred(record: dict[str, object]) -> bool:
    return str(record.get("error_code") or "").strip() == "CONTEXT_COMPACT_DEFERRED"


def _tool_call_key(payload: dict[str, object]) -> str:
    try:
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except TypeError:
        return ""
