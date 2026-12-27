# LLM: 原审批纯退休未结只同对象传播和核收；普通同码不升级，物理未知优先，不以清理完成签发终态或释放资源。
# LLM: 主代理真实 task/run/attempt 必须在模型前完成绑定并交给宿主持久保存；
# 正常结束、异常和 Compact 续接沿用同一权威，不从会话展示编号反推执行身份。
# 快照准入失败同样必须恢复线程临时字段，不能将失败任务的参数留给同线程下一次调用。
# LLM: 显式remember仅组装原三服务引用并调用唯一领域算法，费用/异常/锁与原资源生命周期保持。
# 模块用途: 执行主代理的模型工具循环、上下文续接与精确执行轮收尾，显式保存委托原记忆服务，不替子代理另建身份。
from __future__ import annotations

"""implements the SimpleAgent prompt/model/tool loop plus memory methods.

这个文件是主代理最基础的一轮对话链路：召回记忆、构建 prompt、调用模型、解析工具调用、把工具结果再喂回模型。
它不处理子代理调度细节，那些已经拆到别的 mixin。
"""

import json
import logging
import os
import sys
import time
from contextlib import contextmanager, nullcontext
from contextvars import Context
from dataclasses import dataclass, field, fields, replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace

from ..action_protocol import RunScope
from ..concurrency.interrupt import is_interrupted
from ..conversation.authority import conversation_transcript_is_authoritative
from ..conversation.background_shutdown import (
    BackgroundCommitRefused,
    commit_background_slice,
)
from ..conversation.task_run_closeout import settle_run_and_task_together, settle_terminal_task_run
from ..model_request_selection import first_model_checkpoint
from ..owner_activity_index import orphan_changes
from ..runtime_context import (
    RunScopeBinding,
    RuntimeStepScope,
    bind_run_scope,
    current_run_scope,
    current_subagent_run_id,
    current_task_attributes,
    run_scope_for_owner,
)
from ..runtime_db.current_obligations import foreground_event_candidates, pending_foreground_event
from ..runtime_db.repository import AGENT_RUN_TERMINAL_STATUSES
from ..runtime_db.run_takeover import TAKEOVER_RUNTIME_SOURCE
from ..runtime_db.schema import one_read_snapshot
from ..settings.live_switches import refresh_live_switches
from ..settings.runtime_guard_config import RuntimeGuardPolicy
from ._finalization_service import FinalizationService
from ._runtime_params import FinalizeContext
from .cli_run_conversation import (
    bind_cli_run_conversation,
    persist_cli_run_assistant,
)
from .compact_auto_continuation import (
    compact_auto_continuation_decision,
    mark_compact_auto_continued,
)
from .run_task_workspace_writer import (
    attach_run_task_workspace_context,
    finish_run_task_workspace_if_needed,
)
from .runtime.live_archive import update_runtime_fact_terminal_if_enabled
from .runtime.loop_models import (
    PreparedRuntimeContext,
    RunParams,
    RuntimeContextRequest,
    RuntimeLoopResult,
)
from .runtime.loop_support import (
    _execute_runtime_loop,
    _execute_runtime_loop_steps,
    _prepare_runtime_context,
    _runtime_loop_params,
)
from .runtime.run_params import (
    run_params_from_values,
    run_params_with_request_id,
)


# LLM: 主回合提示/续跑辅助入口；保留原身份、上下文恢复及工具执行事实，联测自动续跑。
# 类用途: 保存本回合提示、任务与方法快照，供退出时完整恢复。
@dataclass(frozen=True)
class _PromptScopeSnapshot:
    had_prompt: bool
    previous_prompt: str
    had_params: bool
    previous_params: object
    had_skills: bool
    previous_skills: object


# LLM: Gateway 会话压缩只能释放本次供应商调用前的活动输入；agent_core 外部调用方必须使用这个窄运行时边界，不导入私有叶子模块。
# 函数用途: 在 Compact 续跑前释放本轮尚未提交给模型的活动回合补充消息。
def release_active_turn_inputs_for_compact(
    agent: object,
    params: object,
) -> tuple[str, ...]:
    from .runtime.guidance import release_reserved_turn_input_after_attempt

    return release_reserved_turn_input_after_attempt(agent, params)


# LLM: 安装参数/能力后按本轮规范thread冻结压缩比例；同try/finally恢复临时状态，live/finalization不重读变动设置。
# 函数用途: 进入逐 run prompt/能力快照范围，并冻结会话方法名单；退出恢复原线程状态。
@contextmanager
def current_prompt_scope(agent, user_prompt: str, params: RunParams | None = None, *, conversation=True):
    from ..capability.method_carry import freeze_conversation_methods

    """Expose one thread-local run/tool scope without requiring a model turn."""
    had_current_prompt = hasattr(agent, "_current_user_prompt")
    previous_current_prompt = getattr(agent, "_current_user_prompt", "")
    had_current_run_params = hasattr(agent, "_current_run_params")
    previous_current_run_params = getattr(agent, "_current_run_params", None)
    had_current_skills = hasattr(agent, "_current_skill_snapshot")
    previous_current_skills = getattr(agent, "_current_skill_snapshot", None)
    snapshot = _PromptScopeSnapshot(
        had_current_prompt,
        previous_current_prompt,
        had_current_run_params,
        previous_current_run_params,
        had_current_skills,
        previous_current_skills,
    )
    attributes = getattr(params, "task_attributes", None)
    thread_id = attributes.get("conversation_thread_id") if isinstance(attributes, dict) else None
    binding = (
        bind_run_scope(agent, _prompt_run_binding(agent, params, thread_id))
        if isinstance(params, RunParams)
        else nullcontext()
    )
    with binding:
        try:
            agent._current_user_prompt = user_prompt
            if params is not None:
                agent._current_run_params = params
            if not conversation:
                # 固定脚本只有宿主身份和本轮参数；修复/通知另进原模型回合。不可沿用线程上层的技能。
                agent._current_skill_snapshot = None
                yield
                return
            agent._current_skill_snapshot = _turn_skill_snapshot(agent)
            freeze_conversation_methods(agent)
            from ..conversation.compact_threshold_policy import compact_policy_scope

            store = getattr(agent, "conversation_store", None)
            thread = store.threads.load(thread_id) if store is not None and thread_id else None
            with compact_policy_scope(agent, thread) if thread is not None else nullcontext():
                yield
        finally:
            _restore_current_prompt(agent, snapshot)


def _prompt_run_binding(agent, params: RunParams, thread_id: object) -> RunScopeBinding:
    """以已登记的当前参数绑定身份，子代理沿同一 runner 保留谱系。"""
    runner = current_run_scope(agent)
    subagent = bool(runner and params.run_id and current_subagent_run_id(agent) == params.run_id)
    origin = runner if subagent else RunScope(agent_kind="root_agent")
    scope = replace(
        origin,
        request_id=params.request_id,
        attempt_id=params.attempt_id,
        session_id=thread_id if isinstance(thread_id, str) else "",
        task_id=params.task_id,
        run_id=params.run_id,
        root_run_id=origin.root_run_id or params.continuation_root_run_id or params.run_id,
    )
    return RunScopeBinding(
        run_scope_for_owner(agent, scope),
        is_subagent=subagent,
        task_attributes=current_task_attributes(agent) if subagent else None,
    )


# LLM: 主回合提示/续跑辅助入口；保留原身份、上下文恢复及工具执行事实，联测自动续跑。
# 函数用途: 恢复进入回合前的当前提示及其关联运行状态。
def _restore_current_prompt(agent, snapshot: _PromptScopeSnapshot) -> None:
    if snapshot.had_prompt:
        agent._current_user_prompt = snapshot.previous_prompt
    elif hasattr(agent, "_current_user_prompt"):
        delattr(agent, "_current_user_prompt")
    if snapshot.had_params:
        agent._current_run_params = snapshot.previous_params
    elif hasattr(agent, "_current_run_params"):
        delattr(agent, "_current_run_params")
    if snapshot.had_skills:
        agent._current_skill_snapshot = snapshot.previous_skills
    elif hasattr(agent, "_current_skill_snapshot"):
        delattr(agent, "_current_skill_snapshot")


# LLM: 主回合提示/续跑辅助入口；保留原身份、上下文恢复及工具执行事实，联测自动续跑。
# 函数用途: 取得本回合可用技能的冻结快照，不另建授权来源。
def _turn_skill_snapshot(agent):
    provider = getattr(agent, "skill_snapshot_for_run_scope", None)
    if not callable(provider):
        return None
    workspace = (
        getattr(agent, "_current_run_task_workspace", "")
        or getattr(agent, "effective_workspace_root", "")
        or getattr(agent, "root", ".")
    )
    return provider(workspace)


# LLM: 主运行链沿原惰性服务寿命直接构造冻结收口上下文；响应身份显式贯穿，不缓存请求局部状态或从正文恢复信任。
# 类用途: 为SimpleAgent连接运行入口、工具循环及最终收口，参数变更须联测CLI/Gateway和sealed来源。
class SimpleAgentRuntimeMixin:
    _finalization_service: FinalizationService | None = None

    # LLM: 仅在工具轮边界更新方法目录；复用宿主scope入口保留child/hash/包版本限制，不直接扫不受限roots。
    # 函数用途: 让本轮新写Skill在下一轮可发现，同时沿用SkillsService的目录签名缓存。
    def refresh_current_skill_snapshot_if_needed(self):
        workspace = (getattr(self, "_current_run_task_workspace", "")
                     or getattr(self, "effective_workspace_root", "") or getattr(self, "root", "."))
        snapshot = self.skill_snapshot_for_run_scope(Path(workspace))
        self._current_skill_snapshot = snapshot
        return snapshot

    # LLM: 沿原agent实例惰性构造和缓存原服务，不保存本次请求参数，也不共享到其他owner门面。
    # 函数用途: 直接取得原收口服务，去掉只有一个字段的服务聚合包装。
    def _get_finalization_service(self) -> FinalizationService:
        if self._finalization_service is None:
            self._finalization_service = FinalizationService(self)
        return self._finalization_service


    # LLM: run直接沿唯一入口规范化后冻结模型/身份并登记端点占用；完整工作片结束后释放，不改后台占用边界。
    # 函数用途: 绑定本轮模型/权限，再进入共享运行、压缩、工具和保存主链；前台之间不串行。
    def run(
        self,
        user_prompt: str,
        *,
        params: RunParams = None,
        inject: list[str] | None = None,
        prompt_files: list[str] | None = None,
        save: bool | None = None,
        allowed_tools: list[str] | None = None,
        write_boundary: dict[str, object] | None = None,
        request_id: str | None = None,
        run_id: str | None = None,
        task_id: str | None = None,
        task_attributes: dict | None = None,
        delivery_contract: dict | None = None,
        system_prompt_override: str | None = None,
        source: str | None = None,
        resume_context: bool | None = None,
        recovery_task_refs: list[str] | None = None,
        recovery_content_paths: list[str] | None = None,
        recovery_next_actions: list[str] | None = None,
        on_chunk: object = None,
        context_scope: str | None = None,
    ):
        params = run_params_from_values(
            params,
            inject=inject,
            prompt_files=prompt_files,
            save=save,
            allowed_tools=allowed_tools,
            write_boundary=write_boundary,
            request_id=request_id,
            run_id=run_id,
            task_id=task_id,
            task_attributes=task_attributes,
            delivery_contract=delivery_contract,
            system_prompt_override=system_prompt_override,
            source=source,
            resume_context=resume_context,
            recovery_task_refs=recovery_task_refs,
            recovery_content_paths=recovery_content_paths,
            recovery_next_actions=recovery_next_actions,
            on_chunk=on_chunk,
            context_scope=context_scope,
        )
        from .tool_model_generation import drive_model_steps

        return drive_model_steps(_run_scoped_steps(self, user_prompt, params, park=False))

    def run_steps(self, user_prompt: str, *, params: RunParams | None = None):
        """为宿主创建逐步运行入口。等待完成后串行 send/throw，放弃时 close。"""
        resolved = run_params_from_values(params)
        scope = RuntimeStepScope(self)
        return _RuntimeSteps(
            _run_scoped_steps(self, user_prompt, resolved, park=True),
            scope.capture_context(),
            scope,
        )

    # LLM: 直接消费原run/准备/循环结果，身份不从response猜补；active inputs/证据/native仅沿原时点浅复制。
    # 函数用途: 一次构造冻结收口上下文，保留save默认解析、原引用和回调，不再逐字段包装再展开。
    def _build_finalize_context(
        self,
        user_prompt: str,
        prepared: PreparedRuntimeContext,
        loop_result: RuntimeLoopResult,
        params: RunParams,
    ) -> FinalizeContext:
        return FinalizeContext(
            user_prompt=user_prompt,
            final_prompt=loop_result.final_prompt,
            final_response=loop_result.final_response,
            memories=prepared.memories,
            executed_tools=loop_result.executed_tools,
            archive_tool_calls=loop_result.archive_tool_calls,
            routed_context=prepared.routed_context,
            resume_context_result=prepared.resume_context_result,
            runtime_injections=prepared.runtime_injections,
            compression_snapshot_id=loop_result.compression_snapshot_id,
            compression_snapshot_path=loop_result.compression_snapshot_path,
            compression_applied=loop_result.compression_applied,
            request_id=params.request_id,
            attempt_id=params.attempt_id,
            run_id=params.run_id,
            task_id=params.task_id,
            source=params.source,
            do_save=self.config.auto_save_memory if params.save is None else params.save,
            task_attributes=params.task_attributes,
            recovery_task_refs=params.recovery_task_refs,
            recovery_content_paths=params.recovery_content_paths,
            recovery_next_actions=params.recovery_next_actions,
            tool_rounds=loop_result.tool_rounds,
            compact_auto_continue_depth=params.compact_auto_continue_depth,
            compact_auto_no_tool_continue_depth=params.compact_auto_no_tool_continue_depth,
            main_context_bundle_path=prepared.main_context_bundle_path,
            main_context_bundle_markdown_path=prepared.main_context_bundle_markdown_path,
            delivery_contract=params.delivery_contract,
            context_scope=str(getattr(params, "context_scope", "default") or "default"),
            active_turn_user_inputs=list(loop_result.active_turn_user_inputs or []),
            tool_runtime_evidence=dict(loop_result.tool_runtime_evidence or {}),
            canonical_native_messages=list(loop_result.canonical_native_messages or []),
            on_chunk=params.on_chunk,
        )

    # LLM: 显式保存只传原三个服务引用到唯一remember算法；候选审核/正式写/原embedding费用和异常保持，修改须同验owner_services与client调用方。
    # 函数用途: 将本地用户明确保存交给原Candidate与Promotion服务，返回同一正式记忆记录。
    def remember(self, content: str, *, kind: str = "fact"):
        from ..memory_store.owner_services import ExplicitRememberServices, remember_explicit

        return remember_explicit(ExplicitRememberServices(
            candidates=self.memory_candidates, promotion=self.memory_promotion, long_term=self.memory,
        ), content, kind=kind)

    # LLM: 主回合提示/续跑辅助入口；保留原身份、上下文恢复及工具执行事实，联测自动续跑。
    # 函数用途: 按给定查询和数量检索记忆，数量缺省沿当前配置。
    def recall(self, query: str, top_k: int | None = None):
        return self.memory.search(query, top_k or self.config.memory_top_k)


# LLM: 当前RunParams没有恢复提示字段；局部子类让replace保留提示，模型仍由原inject入口读取，不新增权限或持久身份。
# 类用途: 携带本次前台自动恢复的核实提示，保留所有原运行参数与宿主回调。
@dataclass
class _ForegroundRecoveryRunParams(RunParams):
    compact_continuation_injection: str = ""
    foreground_recovery_attempt_ids: tuple[str, ...] = ()
    foreground_recovery_handoff_ref: dict | None = field(default=None, kw_only=True)


# LLM: 核实提示只投影工具名、状态、开始时间及operation_id，不带参数和结果；inject才是本版本模型真实消费者。
# 函数用途: 保留原注入并追加中文核实要求，让后续replace和Compact续接都携带提示。
def _foreground_recovery_params(params: RunParams, operations: list[dict]) -> RunParams:
    lines = ["【系统恢复提示】上一轮执行中途中断，以下工具操作在中断前已发起但结果未确认："]
    lines.extend(
        "- " + json.dumps({key: item.get(key) for key in (
            "operation_type", "status", "handler_started_at", "operation_id",
        )}, ensure_ascii=False) for item in operations
    )
    if not operations:
        lines.append("未记录到可确认的工具操作；上一轮执行结果仍需核实。")
    lines.append("系统已根据用户的新消息自动解除未知阻塞，且不会自动重做这些操作；"
                 "请先通过只读检查核实其是否已生效，再继续处理用户请求。")
    previous = str(getattr(params, "compact_continuation_injection", "") or "")
    combined = "\n\n".join(part for part in (previous, "\n".join(lines)) if part)
    injections = [combined if previous and item == previous else item for item in (params.inject or [])]
    if not previous or previous not in (params.inject or []):
        injections.append(combined)
    if not isinstance(params, _ForegroundRecoveryRunParams):
        params = _ForegroundRecoveryRunParams(**{field.name: getattr(params, field.name) for field in fields(RunParams)})
    return replace(params, compact_continuation_injection=combined, inject=injections)


# LLM: 原attempt_recovered事件是耐久交接源，确认事件只表示模型成功收到提示，不表示旧操作已核实生效。
#   主链只取绑定的同一agent_run；子链只取本线程原CAS事件，不重处置历史或已关TaskRun。
# 函数用途: 找出恢复已落账但提示尚未成功交给模型的执行轮，跨失败和进程重建保留核实要求。
def _pending_foreground_recovery_attempts(repo, row, params: RunParams) -> tuple[str, ...]:
    current = dict(row) if row is not None else {}
    agent_run_id = str(current.get("agent_run_id") or "")
    attrs = params.task_attributes if isinstance(params.task_attributes, dict) else {}
    thread_id = str(attrs.get("conversation_thread_id") or "").strip()
    if not agent_run_id and not thread_id:
        return ()
    with repo._runtime_connection() as conn, one_read_snapshot(conn):
        candidates = foreground_event_candidates(conn, agent_run_id, thread_id)
        if candidates == []:
            return ()
        if candidates is None:
            source = ("pending_foreground_recoveries p CROSS JOIN runtime_events e "
                      "INDEXED BY idx_runtime_events_attempt ON e.attempt_id=p.attempt_id ")
            bindings = ()
        else:
            source = "json_each(?) ids CROSS JOIN runtime_events e ON e.seq=ids.value "
            bindings = (json.dumps(candidates),)
        # 原事件仍须未交接，子轮仍须同时核对载荷和任务树。
        rows = conn.execute(
            f"SELECT e.attempt_id FROM {source}"
            f"WHERE {pending_foreground_event()} AND ((e.agent_run_id=? AND ?!='') OR ("
            "CASE WHEN json_valid(e.payload_json) THEN "
            "json_extract(e.payload_json, '$.recovery_target')='child_agent_run' "
            "AND json_extract(e.payload_json, '$.thread_id')=? AND ?!='' END "
            "AND EXISTS (SELECT 1 FROM agent_runs ar CROSS JOIN task_runs tr ON tr.task_run_id=ar.task_run_id "
            "CROSS JOIN tasks t ON t.task_id=tr.task_id WHERE ar.agent_run_id=e.agent_run_id AND t.thread_id=?))) "
            "ORDER BY +e.rowid",
            (*bindings, agent_run_id, agent_run_id, thread_id, thread_id, thread_id),
        ).fetchall()
    return tuple(str(item["attempt_id"]) for item in rows)


# LLM: 恢复前只读原RuntimeDB任务与ThreadStore/TaskLink的冻结principal；attrs只能缩小线程范围，不能创建actor或覆盖原人。
# 函数用途: 仅准准确本地私有交互或原外部发起人接手旧attempt，身份缺失和坏记录均拒绝。
def _foreground_recovery_principal_matches(agent, repo, params: RunParams, attempt_id: str) -> bool:
    from ..conversation.channels import LOCAL_PRIVATE_CHANNELS
    from ..conversation.host_actor import HostActorError, HostChannelActor, background_host_actor

    try:
        home = agent.home_paths
        attempt = repo.get_attempt(attempt_id)
        run = repo.get_agent_run(attempt["agent_run_id"])
        task_id = repo.task_id_for_run_id(run["run_id"])
        task = repo.get_task(task_id)
        thread_id = str(task["thread_id"] or "")
        attrs = params.task_attributes if isinstance(params.task_attributes, dict) else {}
        if task["owner_id"] != home.owner_id or attrs.get("conversation_thread_id", thread_id) != thread_id:
            return False
        thread, error = agent.conversation_store.threads.load_report(thread_id)
        if error or thread is None or thread.owner_id != home.owner_id:
            return False
        actor = params.host_channel_actor
        if actor is None:
            return (home.owner_provider == "local" and home.owner_kind == "main"
                    and bool(thread.channel_bindings)
                    and all(binding.channel in LOCAL_PRIVATE_CHANNELS for binding in thread.channel_bindings))
        if (not isinstance(actor, HostChannelActor) or actor.owner_id != home.owner_id
                or not params.request_id or actor.entry_request_id != params.request_id):
            return False
        principal = background_host_actor(agent, thread_id, task_id)
        return (principal is not None and principal.owner_id == actor.owner_id
                and principal.source_thread_id == actor.source_thread_id and principal.binding() == actor.binding())
    except (HostActorError, OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


# LLM: 本版本恢复出口返回recovered而非acknowledge回执；若扩展回执仍有remaining_unknown则失败关闭，不把部分确认当成功。
# 函数用途: 验证恢复结果并告警剩余未知条目，返回None让调用方沿原阻塞异常处理。
def _checked_foreground_recovery_result(result: dict) -> dict | None:
    remaining = result.get("remaining_unknown")
    if remaining:
        logging.getLogger(__name__).warning("前台恢复未完成：remaining_unknown仍非空，保留阻塞。")
        return None
    return result if result.get("recovered") else None


# LLM: 只按原principal筛选线程级交接；当前主根身份冲突仍阻塞，别人的子链提示不注入、不确认也不阻断新任务。
# 函数用途: 从原恢复事件选出当前发起人可接手的待核实执行轮。
def _foreground_recovery_pending_for_principal(agent, repo, row, params: RunParams) -> tuple[str, ...]:
    from ..runtime_db.operations import RuntimeRecoveryRequiredError

    current_run_id = str((dict(row) if row is not None else {}).get("agent_run_id") or "")
    pending = []
    for attempt_id in _pending_foreground_recovery_attempts(repo, row, params):
        if _foreground_recovery_principal_matches(agent, repo, params, attempt_id):
            pending.append(attempt_id)
        elif current_run_id and str(repo.get_attempt(attempt_id)["agent_run_id"]) == current_run_id:
            raise RuntimeRecoveryRequiredError("恢复核实提示仅限原发起人接手，请通过 /recover 显式核实")
    return tuple(pending)


# LLM: 仅gateway首片且非Compact才按原CAS弃置未知阻塞，先取未结操作再恢复；不改操作结论、不重放、不替后台放行。
#   子链只取显式当前线程未关TaskRun的unknown投影；任何恢复拒绝仍失败关闭，不宣称已解阻。
#   已提交未交接的责任从原事件重建；同片Compact只携精确handoff_ref，不根据提示文字准入。
#   关闭配置、宿主回执和唤醒事件不处置未知；每个目标单独复核原principal，不能借同群同线程扩权。
# 函数用途: 让用户新消息接手核实中断操作，沿原权威入口恢复当前主链及本线程未知子链。
def _auto_recover_unknown_for_foreground_user_turn(agent, repo, row, params: RunParams) -> RunParams:
    from ..runtime_db.child_recovery import (
        recover_child_attempt_unknown,
        unknown_child_attempts_for_thread,
    )
    from ..runtime_db.operations import RuntimeRecoveryRequiredError

    attrs = params.task_attributes if isinstance(params.task_attributes, dict) else {}
    thread_id = str(attrs.get("conversation_thread_id") or "").strip()

    # 原事件引用才是接手事实；inject与说明文案仅供模型阅读。
    def carried_handoff(pending):
        return repo.foreground_recovery_handoff_valid(
            getattr(params, "foreground_recovery_handoff_ref", None),
            thread_id=thread_id, attempt_ids=pending,
        )

    # 原请求的自动接班不是用户的新消息，不可替人放弃本线程主、子链的未知操作。
    if (str(getattr(params, "source", "") or "") != "gateway"
            or getattr(params, "restart_recovery", False)
            or int(getattr(params, "continuation_seq", 0) or 0) != 0
            or int(getattr(params, "compact_auto_continue_depth", 0) or 0) != 0
            or not bool(getattr(getattr(agent, "config", None), "foreground_unknown_auto_recover", True))
            or "host_im_task_ack" in attrs or params.turn_trigger is not None):
        pending = _pending_foreground_recovery_attempts(repo, row, params)
        if pending and not carried_handoff(pending):
            raise RuntimeRecoveryRequiredError("恢复核实提示尚未交接，请由用户新消息接手")
        return params
    current = dict(row) if row is not None else {}
    attempt_id = str(current.get("current_attempt_id") or "")
    attempt = repo.get_attempt(attempt_id) if attempt_id else None
    main_unknown = current.get("status") == "unknown" or (attempt is not None and attempt["status"] == "unknown")
    children = unknown_child_attempts_for_thread(repo, thread_id) if thread_id else []
    targets = ([(attempt_id, None)] if main_unknown and attempt_id else [])
    targets.extend((target.attempt_id, target) for target in children)
    operations = []
    recovered = []
    for previous_attempt_id, child in targets:
        if not _foreground_recovery_principal_matches(agent, repo, params, previous_attempt_id):
            if child is not None:
                continue
            raise RuntimeRecoveryRequiredError("当前请求不是原任务的交互发起人，请通过 /recover 显式核实")
        unsettled = repo.unsettled_attempt_operations(previous_attempt_id)
        if child is None:
            result = repo.recover_attempt_unknown(
                previous_attempt_id, operator="foreground-user-turn", effect_disposition="abandoned",
                reason="用户发起新回合自动解除未知阻塞并交由模型核实",
            )
        else:
            result = recover_child_attempt_unknown(repo, child, "abandoned", "foreground-user-turn")
        if _checked_foreground_recovery_result(result) is None:
            raise RuntimeRecoveryRequiredError("未知执行恢复条件已变化，未创建新执行轮")
        operations.extend(unsettled)
        recovered.append(previous_attempt_id)
    # 在子链扫描和恢复之后读取审计，接住同principal在扫描期间已经提交的恢复。
    pending = _foreground_recovery_pending_for_principal(agent, repo, row, params)
    if not recovered and (not pending or carried_handoff(pending)):
        return params
    for previous_attempt_id in pending:
        if previous_attempt_id not in recovered:
            operations.extend(repo.unsettled_attempt_operations(previous_attempt_id))
    attempts = tuple(dict.fromkeys([*pending, *recovered]))
    handoff_ref = repo.foreground_recovery_handoff_ref(thread_id, attempts)
    if handoff_ref is None:
        raise RuntimeRecoveryRequiredError("恢复交接来源已变化，未创建新执行轮")
    return replace(_foreground_recovery_params(params, operations),
                   foreground_recovery_attempt_ids=attempts,
                   foreground_recovery_handoff_ref=handoff_ref)


# LLM: 只在原执行和保存成功返回ok后追加交接确认；不改旧tool_operations结论，写确认失败保留pending并不盖住业务结果。
# 函数用途: 标记核实提示已交给模型，避免正常后续回合重复提醒；失败则下次继续提醒。
def _acknowledge_foreground_recovery_notice(agent, params: RunParams, result) -> None:
    attempts = getattr(params, "foreground_recovery_attempt_ids", ())
    if not attempts or str(getattr(result, "runtime_status", "")) != "ok":
        return
    repo = getattr(getattr(agent, "subagents", None), "runtime_db", None)
    try:
        repo.acknowledge_foreground_recovery_handoff(
            getattr(params, "foreground_recovery_handoff_ref", None),
            delivered_by_attempt_id=params.attempt_id,
        )
    except Exception:  # noqa: BLE001 交接确认失败仅保留下一轮核实，不能推翻模型实际返回结果
        logging.getLogger(__name__).warning("核实提示交接确认未保存，下次前台回合将再次核实。")


# LLM: 主代理每轮必须挂到 params.task_id 对应的权威根 run；run_id 命中旧任务时
# 必须丢弃该行并按 task 回退，绝不能仅凭线程级旧身份跨任务创建 attempt。
#   Gateway 在模型/工具之前收到真实 DB 身份；request_id 保留消息身份，run/attempt 一起回填，
#   Compact 再入仍按消息编号发布宿主凭据。同步检查跨身份续跑与工具权威门测试。
#   仅显式前台首片在原挂载闸前按CAS解除unknown并注入核实提示；后台与Compact拒绝语义不变。
# 函数用途: 让前台新消息接手未知核实，再登记成对执行身份；凭据保存失败不进入模型。
def _bind_main_agent_authority(agent, params: RunParams, *, _task_guard_held: bool = False) -> RunParams:
    """MANAGED 下主代理 run 登记权威链（seq 255 单一闭合：root/main AgentRun）。

    主代理与子代理共用 agent.run：子代理 run 的权威链由 create_run
    （record_run_creation）+ prepare_runner_attempt（create_attempt 轮换）
    登记，runner 上下文非空 → 此处跳过（结构化信号，不重复轮换）。
    主代理 run 无登记 → record_run_creation 建 root Task/TaskRun/AgentRun/
    首 attempt；compact/账本续跑轮（同 run_id 已登记）→ create_attempt
    轮换 current pointer（G4 语义：旧 attempt 非终态操作转 UNKNOWN）。

    返回 replace 后的 params（run_id/attempt_id 同属 DB 权威执行链，
    request_id 保留调用方消息身份，工具循环与子代理使用同源权威）；
    LOCAL_UNMANAGED（无 repo）/无 run 上下文/子代理上下文 → 原样返回，
    投影 id 行为不变。
    """
    if current_subagent_run_id(agent):
        return params  # 子代理 runner：登记链已由 create_run + prepare_runner_attempt 建立
    subagents = getattr(agent, "subagents", None)
    repo = getattr(subagents, "runtime_db", None)
    run_id = str(params.run_id or "").strip()
    if repo is None or not run_id:
        return params  # LOCAL_UNMANAGED / 无 run 上下文 → 投影（显式选择）
    attrs = params.task_attributes if isinstance(params.task_attributes, dict) else {}
    home_paths = getattr(agent, "home_paths", None)
    owner_id = str(getattr(home_paths, "owner_id", "") or "local/main").strip()
    # root Task 身份对齐门比对键：conversation_task_id 取调用方 task_id
    # （run scope 的 task_id 兜底 = run_id），保证 require_authority 的
    # tasks.task_id 比对与调用者声明一致，无需再回存 runtime_authority attrs。
    task_id = str(params.task_id or run_id).strip()
    business_metadata = _verified_business_task_metadata(agent, params, owner_id)
    if business_metadata and not params.task_id:
        # 一个持久thread会先后接多件工作；线程级bg-main编号不能把它们混进第一件TaskRun。
        # 准确业务任务仍用stask编号，SQLite运行任务使用独立命名空间，不假定两种task_id相等。
        task_id = "business-" + business_metadata["session_task_ref"]
        run_id = "bg-business-" + business_metadata["session_task_ref"]
        params = replace(params, task_id=task_id, run_id=run_id)
    row = repo.agent_run_for_run_id(run_id)
    if row is not None and repo.task_id_for_run_id(run_id) != task_id:
        # 旧版本曾把同一 thread 的所有后台轮都登记成 bg-main-{thread_id}。
        # 新任务再次命中该 legacy run 时只能视为未命中；否则下面 create_attempt
        # 会把新任务的工具调用挂到旧任务，授权门随后必然拒绝整轮工具。
        row = None
    if row is None:
        # R1-03 补漏：主代理续跑身份（bg-main-thread-{thread}）可能与请求身份
        # （req_{id}）不同，按 run_id 查不到对方登记。回退按 task 查主链
        # role='main' root run——同一 task 已登记 → create_attempt 续挂
        # （挂载闸轮换 generation + 执行权锁，终态放行由任务级闸裁决），
        # 禁止分裂第二棵 run 树（真机实证：unfinished 任务续跑分裂出
        # taskrun/agentrun 双份，create_attempt 挂载闸被绕过）。
        row = repo.main_agent_run_for_task(task_id)
    if row is None:
        params = _auto_recover_unknown_for_foreground_user_turn(agent, repo, row, params)
        thread_id = str(attrs.get("conversation_thread_id") or "").strip()
        source_metadata = _pending_operation_source_metadata(agent, params, owner_id, thread_id)
        metadata = {**business_metadata, **source_metadata}
        record = repo.record_run_creation(
            owner_id=owner_id,
            goal=str(getattr(params, "root_user_prompt", "") or "")[:200],
            conversation_task_id=task_id,
            thread_id=thread_id,
            run_id=run_id,
            role="main",
            invocation_source=params.source,
            **({"task_run_metadata": metadata} if metadata else {}),
        )
        attempt_id = str(record.get("attempt_id") or "").strip()
        agent_run_id = str(record.get("agent_run_id") or "")
        authority_run_id = run_id
    else:
        if business_metadata:
            stored = repo.business_context_for_execution(owner_id=owner_id, run_id=str(row["run_id"]),
                                                          attempt_id=str(row["current_attempt_id"]))
            if stored != params.business_context:
                raise ValueError("business execution snapshot conflicts with canonical TaskRun")
        params = _auto_recover_unknown_for_foreground_user_turn(agent, repo, row, params)
        if params.source == "background_main_agent":
            from ..conversation.background_recovery import failed_root_can_resume

            authorization = {"authorized_failed_attempt_id": ""}
            if row["status"] == "failed" and _same_background_claim_attempt(agent, params, row, task_id):
                authorization = {"compact_predecessor_attempt_id": str(row["current_attempt_id"])}
            elif row["status"] == "failed" and (
                business_metadata or _pending_operation_source_metadata(
                    agent, params, owner_id, str(attrs.get("conversation_thread_id") or ""),
                ) or failed_root_can_resume(agent, thread_id=str(attrs.get("conversation_thread_id") or ""),
                                            task_id=task_id, run_id=str(row["run_id"]),
                                            attempt_id=str(row["current_attempt_id"]), agent_run_id=row["agent_run_id"])
            ):
                authorization["authorized_failed_attempt_id"] = str(row["current_attempt_id"])
            attempt = repo.create_attempt(str(row["agent_run_id"]), invocation_source=params.source, **authorization)
        else:
            # 只在同一请求自动接班时继承已执行操作的防重边界；用户新发的一轮没有这个标记。
            resume = {}
            if params.source == "gateway" and getattr(params, "restart_predecessor", None):
                resume["restart_predecessor"] = params.restart_predecessor
            attempt = repo.create_attempt(str(row["agent_run_id"]), invocation_source=params.source, **resume)
        attempt_id = str(attempt["attempt_id"] or "").strip()
        agent_run_id = str(row["agent_run_id"] or "")
        authority_run_id = str(row["run_id"] or "")
    if not attempt_id:
        return params
    # 定时srun继承的是来源范围，不是原SessionTask的执行体；其独立TaskRun不能回绑覆盖原任务。
    scheduled_business = (params.source in {'scheduler_tool', 'background_main_agent'}
                          and str(params.task_id).startswith('srun_'))
    if business_metadata and not scheduled_business:
        try:
            row = repo.agent_run_for_run_id(authority_run_id)
            agent.conversation_store.session_tasks.bind_execution(
                business_metadata["session_task_ref"], task_run_id=str(row["task_run_id"]),
                target_thread_id=str(attrs.get("conversation_thread_id") or ""))
        except Exception:
            # 跨存储只保留原TaskRun与准确待修locator；关闭本轮，重放仍可补原绑定，不另建任务。
            repo.settle_agent_attempt(agent_run_id=agent_run_id, attempt_id=attempt_id,
                payload={"runtime_status": "not_started", "runtime_reason": "business_locator_commit_pending"})
            raise
    publish = getattr(params.conversation_task_binding_callback, "bind_runtime_authority", None)
    if callable(publish):
        try:
            if publish({
                "task_id": task_id, "run_id": authority_run_id,
                "invocation_run_id": str(params.request_id or run_id),
                "agent_run_id": agent_run_id, "attempt_id": attempt_id,
            }) is not True:
                raise RuntimeError("主代理执行身份无法可靠保存，尚未进入模型或工具")
        except Exception as exc:
            # 这时模型尚未进入；沿用精确 attempt 收口，不能把未开始的轮次留成永远 running。
            _settle_main_agent_run_status(
                agent, run_id=authority_run_id, attempt_id=attempt_id,
                facts=RunCloseoutFacts(
                    runtime_status="cancelled" if isinstance(exc, InterruptedError) else "failed",
                    runtime_reason="runtime_authority_publish_failed",
                ),
            )
            settle_terminal_task_run(repo, getattr(agent, "conversation_store", None),
                                     run_id=authority_run_id, task_id=task_id, _task_guard_held=_task_guard_held)
            raise
    bound = replace(params, run_id=authority_run_id, attempt_id=attempt_id)
    return bound


def _same_background_claim_attempt(agent, params, row, task_id):
    """仅核对仍在本栈持有的原后台租约；是否确为可续作的溢出由数据库结算裁决。"""
    from ..conversation.claim_execution_binding import current_claim_execution

    binding = current_claim_execution()
    if binding is None or binding.claims is not getattr(getattr(agent, "conversation_store", None), "claims", None):
        return False
    attrs = params.task_attributes if isinstance(params.task_attributes, dict) else {}
    if not binding.claim_id or binding.thread_id != attrs.get("conversation_thread_id"):
        return False
    claim, error = binding.claims.load_report(binding.thread_id, claim_scope_id=binding.claim_scope_id)
    expires = claim.get("expires_at")
    if (error or claim.get("claim_id") != binding.claim_id or claim.get("thread_id") != binding.thread_id
            or claim.get("task_id") not in ("", task_id) or claim.get("status") != "running"
            or claim.get("claim_scope_id", binding.thread_id) != (binding.claim_scope_id or binding.thread_id)
            or claim.get("cancel_requested", False) is not False or type(expires) not in (int, float)
            or not binding.clock() < expires < float("inf")):
        return False
    authority = claim.get("runtime_authority")
    expected = {"schema_version": "conversation_claim_execution.v1", "claim_id": binding.claim_id,
                "invocation_run_id": params.request_id, "task_id": task_id, "run_id": row["run_id"],
                "agent_run_id": row["agent_run_id"], "attempt_id": row["current_attempt_id"]}
    return isinstance(authority, dict) and all(value and authority.get(key) == value for key, value in expected.items())


def _pending_operation_source_metadata(agent, params, owner_id, thread_id) -> dict:
    """仅从当前已领取的定时运行登记来源，随原 TaskRun 同事务落库。"""
    attrs = params.task_attributes or {}
    scheduler_run = attrs.get("scheduler_run_id")
    if (params.source not in {"scheduler_tool", "background_main_agent"}
            or not isinstance(scheduler_run, str) or not scheduler_run or scheduler_run != params.task_id):
        return {}
    repository = getattr(agent, "scheduler_repository", None)
    if repository is None:
        return {}
    try:
        run = repository.get_active_run(scheduler_run)
    except (OSError, ValueError) as exc:
        # 来源投影暂不可读时仍可登记主执行身份，旧关联保持未证实。
        logging.getLogger(__name__).warning("待核对操作的定时来源暂不可读：%s", type(exc).__name__)
        return {}
    if (run is None or run.get("run_id") != scheduler_run or run.get("thread_id") != thread_id
            or run.get("owner", {}).get("id") != owner_id or not run.get("claim_id")
            or run.get("status") not in {"claimed", "running"}):
        return {}
    source = run.get("origin_thread_id")
    metadata = {
        "scheduler_run_id": scheduler_run,
        "isolated_execution": run.get("execution", {}).get("mode") == "isolated",
    }
    if isinstance(source, str) and source:
        metadata["source_session_id"] = source
    return metadata


def _verified_business_task_metadata(agent, params: RunParams, owner_id: str) -> dict:
    from ..conversation.business_contracts import BusinessExecutionContext

    context = params.business_context
    if context is None:
        return {}
    from ..scheduler.execution_policy import verified_scheduled_business_metadata

    scheduled = verified_scheduled_business_metadata(agent, params, owner_id)
    if scheduled is not None:
        return scheduled
    store = getattr(agent, "conversation_store", None)
    task = store.session_tasks.load(context.task_id) if store is not None else None
    thread_id = (params.task_attributes or {}).get("conversation_thread_id")
    if (task is None or task.target_thread_id != thread_id or context.owner_id != owner_id
            or task.status in {"cancelled", "failed"}
            or BusinessExecutionContext.from_dict(task.metadata.get("business_context")) != context):
        raise ValueError("unverified canonical business task context")
    for tid in (task.sender_thread_id, task.target_thread_id):
        if store.threads.require(tid).owner_id != owner_id:
            raise ValueError("business task owner mismatch")
    return {"business_context": context.to_dict(), "session_task_ref": task.task_id,
            "source_session_id": task.sender_thread_id}


def _restore_business_execution_context(agent, params: RunParams) -> RunParams:
    repo = getattr(getattr(agent, "subagents", None), "runtime_db", None)
    loader = getattr(repo, "business_context_for_execution", None)
    if not callable(loader) or not params.run_id or not params.attempt_id:
        if params.business_context is not None:
            raise ValueError("business execution has no reliable runtime binding")
        return params
    context = loader(owner_id=str(agent.home_paths.owner_id), run_id=params.run_id, attempt_id=params.attempt_id)
    if params.business_context is not None and params.business_context != context:
        raise ValueError("business execution snapshot conflicts with canonical TaskRun")
    return replace(params, business_context=context)


# 审计账本终态别名：运行时语义 → agent_runs 终态串（只认结构化字段）。
_RUN_STATUS_ALIASES = {"ok": "done", "user_stop": "cancelled", "conversation_control": "cancelled"}


# LLM: 收口判定与 payload 证据共用的结构化事实包；把一组同源参数收成小数据类，避免逐参透传。
# 类用途: 承载一次执行轮结束时的运行事实（状态/原因/来源/工具轮数），只读结构化字段。
@dataclass(frozen=True)
class RunCloseoutFacts:
    runtime_status: str
    runtime_reason: str = ""
    runtime_source: str = ""
    tool_rounds: int = 0
    # 数据损坏收口的脱敏结构化明细（记录族/不变量/记录键/抛出位置），只由 runtime_errors.data_corruption_detail 产生。
    runtime_detail: tuple[tuple[str, str], ...] = ()


# 等待用户族（3a 裁定，rco）：这类 runtime_status 是任务级可恢复语义，保留 run 非终态
# 等用户动作驱动续跑；只认结构化状态串，不解析文案。
_WAITING_USER_RUNTIME_STATUSES = frozenset({"needs_user_input", "approval_required"})


# LLM: 非终态收口的唯一分族点（3a 裁定：统一收口、不为单条路径打补丁）。等用户族保留；
#   其余非终态用共享技术续跑 gate（should_continue_task）分族——可续跑族保留非终态等续跑，
#   不可续跑族（blocked/协议违规/UNKNOWN 等）收口 failed，杜绝 attempt 已结束而 run 停在 created。
#   分族主键是 runtime_reason（TOOL_CALL_UNCLOSED / 截断 / 超窗三项再按 runtime_source/runtime_status
#   精确核对）；runtime_status 字面不单独决定分族——status=blocked 但 reason=TOOL_ROUND_LIMIT_REACHED
#   的轮次按 reason 保留非终态是正确的（初审 rco-f3）。
#   判据不可用时（导入或调用异常）不静默悬挂：记结构化 error 日志并按不可续跑收口 failed——
#   收口可逆（create_attempt 对终态放行、会重开），悬挂没有任何机制能救（初审 rco-f4）。
#   输入已结算只在原Wake回执pending时发出精确TASK_INPUT_RESUME_PENDING，不加入Goal技术续跑族。
# 函数用途: 把非终态 runtime_status 映射成 run 收口终态；返回空串表示保留原用户或原事件等待。
def _nonterminal_run_closeout_status(runtime_status: str, runtime_reason: str, runtime_source: str) -> str:
    if runtime_status in _WAITING_USER_RUNTIME_STATUSES:
        return ""
    if (runtime_status == 'unfinished' and runtime_reason == 'TASK_INPUT_RESUME_PENDING'
            and runtime_source == 'input_dependency'):
        return ""
    try:
        from ..turn_end import should_continue_task

        should, _ = should_continue_task(
            SimpleNamespace(
                runtime_status=runtime_status,
                runtime_reason=runtime_reason,
                runtime_source=runtime_source,
            )
        )
    except Exception:  # noqa: BLE001 分族判据故障必须可见且不悬挂（初审 rco-f4）
        logging.getLogger(__name__).error(
            "run 收口分族判据不可用，按不可续跑收口 failed：runtime_status=%s runtime_reason=%s runtime_source=%s",
            runtime_status, runtime_reason, runtime_source, exc_info=True,
        )
        return "failed"
    return "" if should else "failed"


# LLM: 收口按权威 attempt 定位 AgentRun，技术续跑共用 turn_end；临时 run_id 不得导致漏记或误关别人的轮次。
# 函数用途: 结束精确执行代次并释放执行权；旧 attempt 的 CAS 不能覆盖新 attempt。
def _settle_main_agent_run_status(
    agent,
    *,
    run_id: str,
    attempt_id: str,
    facts: RunCloseoutFacts,
) -> None:
    """把主代理 run 的真实终态落进权威审计账本（fail-silent）。

    修复②（run 级审计终态）：/ask 路径此前 agent_runs.status 恒 'created'、
    attempt 恒 'running'、无 run 级完成事件。这里在 run 真实结束时按
    结构化字段收口：runtime_status=='ok' → 'done'；cancelled 族
    （user_stop/conversation_control）→ 'cancelled'；failed 等直接落账。

    R1-03（收口闸，2026-10-04 rco 修订）：unfinished/blocked/needs_user_input/
    approval_required 等是任务级可恢复 runtime_status，不是 agent_runs.status
    合法终态；它们只关闭本次 AgentAttempt、释放工具权限。修订点（3a 裁定）：
    非终态统一分族（_nonterminal_run_closeout_status）——不可续跑族（blocked/
    协议违规/UNKNOWN 等，共享 gate should_continue_task 判定 False）的尝试
    结束时 run 收口 failed（把 CLI one-shot 兜底口径推广到所有路径，杜绝
    attempt 已结束而 run 永远停在 created）；可续跑族保留 run 非终态等续跑
    ——技术续跑族由 resume/Goal 驱动，等用户族（needs_user_input/
    approval_required）由用户动作驱动。原始 runtime_status/runtime_reason
    保留在 payload 证据，绝不写 DONE 撒谎。
    LOCAL_UNMANAGED（无 repo）/查无 run → noop。
    审计是附加保证，任何失败绝不反噬执行路径。
    """
    runtime_status = facts.runtime_status
    terminal = _RUN_STATUS_ALIASES.get(runtime_status, runtime_status or "")
    if not terminal or terminal in ("", "created", "running"):
        return
    if terminal not in AGENT_RUN_TERMINAL_STATUSES:
        # 统一分族（3a 裁定，rco）：不可续跑族收口 failed（CLI one-shot 兜底口径
        # 推广到所有路径）；可续跑族只关闭 attempt，run 留给续跑。
        terminal = _nonterminal_run_closeout_status(
            runtime_status, facts.runtime_reason, facts.runtime_source
        )
    if not run_id or not attempt_id:
        return
    repo = getattr(getattr(agent, "subagents", None), "runtime_db", None)
    if repo is None:
        return  # LOCAL_UNMANAGED：显式选择本地投影库，无权威账本
    try:
        attempt = repo.get_attempt(attempt_id)
        if attempt is None:
            return
        agent_run_id = str(attempt["agent_run_id"])
        payload = {
            "status": terminal or "attempt_done",
            "runtime_status": runtime_status,
            "runtime_reason": facts.runtime_reason,
            "runtime_source": facts.runtime_source,
            "tool_rounds": int(facts.tool_rounds or 0),
        }
        if facts.runtime_detail:
            payload["runtime_detail"] = dict(facts.runtime_detail)
        if terminal:
            repo.settle_agent_run(
                agent_run_id=agent_run_id,
                status=terminal,
                attempt_id=attempt_id,
                payload=payload,
            )
        else:
            repo.settle_agent_attempt(
                agent_run_id=agent_run_id,
                attempt_id=attempt_id,
                payload=payload,
            )
    except Exception:  # noqa: BLE001 审计收口失败不回吐执行
        pass


# LLM: 子代理压缩与活动目标边界仍属于准确的外层执行器，只有该生命周期能最终结算它们。
# 函数用途: 子代理压缩或 Goal 下一轮不能提前注销执行凭证；错误、停止和已完成目标仍正常收口。
def _task_local_continuation_keeps_attempt_open(agent, params: RunParams, result: object) -> bool:
    attrs = getattr(params, "task_attributes", None)
    if str(getattr(params, "context_scope", "") or "") != "task_local" or not conversation_transcript_is_authoritative(attrs):
        return False
    if str(getattr(result, "runtime_status", "") or "") == "context_overflow":
        return True
    from types import SimpleNamespace

    from ..conversation.goal_delegation import active_delegated_goal_after_turn

    task = SimpleNamespace(id=params.run_id, agent_thread_id=str((attrs or {}).get("agent_thread_id") or ""))
    return bool(task.agent_thread_id and active_delegated_goal_after_turn(agent, task, result) is not None)


# LLM: 原主片收口后仅用原archive input ID查canonical退休事实，精确同attempt才补取消账；不据旧archive取消新片，task_local/Compact/Goal原边界保持。
# 函数用途: 真正结束时收口权威run/attempt；等待片结束后按原归档ID补精确退休收口，子代理压缩/Goal不提前收口。
def _settle_main_agent_run(agent, params: RunParams, result) -> None:
    """正常返回路径收口：runtime_status=='ok' → 'done'，否则透传终态。

    非终态统一分族收口（不可续跑族落 failed、可续跑族保留），杜绝 attempt
    悬挂——见 _settle_main_agent_run_status 注释。

    task_local（子代理）例外（rcob2，2026-10-04）：子代理回合的 run_id 就是子代理
    自己的 canonical run，它的权威终态只由 commit_runner_result / runtime_closeout
    在结果落盘后按 runner 结论收口。这里再按"主代理回合收口"分族写一遍，会把
    BLOCKED 这种可恢复等待的 runner 结果提前落成 run=failed（rco 把 one-shot 兜底
    推广到所有路径后暴露），随后 runner_result_admission 以"与运行账终态冲突"拒收
    合法结果，run_subagent 便返回 RUNNING，父级拿不到 BLOCKED 收口——两条 halt
    用例钉住的就是这条合同。故 task_local 回合在此直接返回，不碰运行账。
    """
    if str(getattr(params, "context_scope", "") or "") == "task_local":
        return
    if _task_local_continuation_keeps_attempt_open(agent, params, result):
        return
    runtime_status = str(getattr(result, "runtime_status", "") or "").strip()
    settle_run = partial(
        _settle_main_agent_run_status,
        agent,
        run_id=str(params.run_id or "").strip(),
        attempt_id=str(params.attempt_id or "").strip(),
        facts=RunCloseoutFacts(
            runtime_status=runtime_status,
            runtime_reason=str(getattr(result, "runtime_reason", "") or "").strip(),
            runtime_source=str(getattr(result, "runtime_source", "") or "").strip(),
            tool_rounds=int(getattr(result, "tool_rounds", 0) or 0),
        ),
    )
    if str(getattr(result, 'runtime_source', '') or '') == 'input_dependency':
        settle_run()  # 等输入的片还要先拿配额锁再核对原输入，不能和收口合成一笔
        from ..conversation.input_dependencies import input_dependency_access
        from ..conversation.task_run_closeout import settle_retired_input_run

        inputs = input_dependency_access(agent)
        for record in getattr(result, 'archive_tool_calls', None) or []:
            envelope = record.get('tool_result_envelope', {}) if isinstance(record, dict) else {}
            dependency = envelope.get('input_dependency', {}) if isinstance(envelope, dict) else {}
            if isinstance(dependency, dict) and isinstance(dependency.get('input_id'), str):
                settle_retired_input_run(inputs, inputs.runtime_db, dependency['input_id'],
                    run_id=params.run_id, attempt_id=params.attempt_id)
    elif _settle_terminal_conversation_task_run(agent, params, partial(settle_run_and_task_together, settle_run)):
        return
    else:
        settle_run()
    _settle_terminal_conversation_task_run(agent, params)


# LLM: TaskRun 覆盖一个会话任务的全部前后台片及后代；根与子代理终态均调用这里，让竞争任一方都能完成同一CAS。
# 根终态、任务链接终态或确实不存在、代理树终态或静止等裁决只属于 conversation/task_run_closeout.settle_terminal_task_run；
# Gateway 的 /recover 子代理分支也调用它，gateway_parts 不可导入 agent_core，两个调用方必须保持共用该函数。
# 函数用途: 在任一代理执行收口后核对持久会话任务状态，并幂等关闭整棵任务执行总账；没有会话任务的请求在代理树结束后同样关闭。
def _settle_terminal_conversation_task_run(agent: object, params: object, settle=settle_terminal_task_run) -> bool | None:
    return settle(
        getattr(getattr(agent, "subagents", None), "runtime_db", None),
        getattr(agent, "conversation_store", None),
        run_id=str(getattr(params, "run_id", "") or ""),
        task_id=str(getattr(params, "task_id", "") or ""),
    )


# LLM: 执行异常的运行账收口，只决定 cancelled/failed 与结构化原因；原因来源见 _exception_closeout_reason。
#   调用方在 except 里随后重新抛出原异常，所以这里必须 fail-silent，不能盖住原异常。改动同步 test_run_audit_terminal.py。
# 函数用途: 执行中途抛错或被中断时，把本轮写成 cancelled（中断）或 failed（其它异常），并顺带核对整棵任务能否关账。
# LLM: 只按 typed 异常结算准确 attempt；后台容量等待保留耐久 run 和任务，不能记 failed/DONE 或扩容绕过配额。
# 函数用途: 异常时释放本片执行权，区分取消、容量待准入与真正失败，副作用写原运行账。
def _settle_main_agent_run_exception(agent, params: RunParams, exc: BaseException) -> None:
    from ..conversation.background_execution import BackgroundCapacityDeferred
    from ..runtime_errors import data_corruption_detail

    status = "cancelled" if isinstance(exc, InterruptedError) else "failed"
    reason, source = _exception_closeout_reason(agent, params, exc)
    if isinstance(exc, BackgroundCapacityDeferred):
        status, reason, source = "unfinished", "CAPACITY_WAIT", "resource_capacity"
    _settle_main_agent_run_status(
        agent,
        run_id=str(params.run_id or "").strip(),
        attempt_id=str(params.attempt_id or "").strip(),
        facts=RunCloseoutFacts(
            runtime_status=status, runtime_reason=reason, runtime_source=source,
            runtime_detail=tuple(data_corruption_detail(exc).items()),
        ),
    )
    _settle_terminal_conversation_task_run(agent, params)


# LLM: 子代理被 canonical 接替（TAKEN_OVER）后由 runner 心跳自停，中断收口要与静止来源的接替补账
#   （runtime_db/run_takeover）同一口径 taken_over / subagent_takeover；是否被接替只认 subagents.taken_over_successor
#   这一个判据（与 record_takeover 收口、网关 /recover 共用）。主代理、记录读不到、非中断异常都保留异常类名。
#   只读，不改 runtime_status、不改状态机；读失败回落类名，不能盖住原异常。改动同步 test_subagent_takeover_runtime_closeout.py。
# 函数用途: 给异常收口挑运行账结束事件的原因和来源，被接替而自停的子代理不再记成 InterruptedError、来源为空。
def _exception_closeout_reason(agent, params: RunParams, exc: BaseException) -> tuple[str, str]:
    successor_of = getattr(getattr(agent, "subagents", None), "taken_over_successor", None)
    if not isinstance(exc, InterruptedError) or not callable(successor_of):
        return type(exc).__name__, ""
    try:
        taken_over = bool(successor_of(str(params.run_id or "").strip()))
    except Exception:  # noqa: BLE001 审计标签读失败只回落异常类名，绝不盖住原异常
        taken_over = False
    return ("taken_over", TAKEOVER_RUNTIME_SOURCE) if taken_over else (type(exc).__name__, "")


# LLM: 先绑定 canonical run/新 attempt 再写归档，request 仍是消息身份；返回参数贯穿 Compact 与收尾。
# 与终态扫描共用换代锁，入锁复查本片中断和任务终态；恢复不能复活已收到中断的旧片。
# 归档失败只结算本次新 attempt；修改时核对复用 run、停止竞争和归档准备失败测试。
# 函数用途: 在同一锁内确定执行身份并准备运行目录，防止续做归档与收尾使用不同 run；失败不遗留新执行权。
def _bind_main_agent_turn_params(
    agent,
    user_prompt: str,
    params: RunParams,
) -> RunParams:
    store = getattr(agent, "conversation_store", None)
    guard = getattr(getattr(store, 'tasks', None), 'transition_guard', None)
    task_id = str(params.task_id or params.run_id or "")
    with guard(task_id) if task_id and callable(guard) else nullcontext():
        if is_interrupted():
            raise InterruptedError("当前执行片已被中断，未创建新执行轮")
        loader = getattr(getattr(store, "tasks", None), "load", None)
        link = loader(task_id) if task_id and callable(loader) else None
        if link is not None and getattr(link, "status", "") in {"interrupted", "cancelled"}:
            from ..conversation.goal_runtime import new_request_for_interrupted_goal

            if not callable(guard) or not new_request_for_interrupted_goal(agent, store, params, link):
                raise InterruptedError("当前任务已停止，未创建新执行轮")
        # 新开的运行要留下的未结标记，由写执行绑定的那一笔一起带走。
        with orphan_changes.in_hand():
            bound = (_bind_main_agent_authority(agent, params, _task_guard_held=True)
                     if task_id and callable(guard) else _bind_main_agent_authority(agent, params))
        try:
            bound = _restore_business_execution_context(agent, bound)
            return attach_run_task_workspace_context(agent, bound, user_prompt)
        except Exception as exc:
            if bound.attempt_id and bound.attempt_id != params.attempt_id:
                _settle_main_agent_run_status(
                    agent, run_id=bound.run_id, attempt_id=bound.attempt_id,
                    facts=RunCloseoutFacts(
                        runtime_status="cancelled" if isinstance(exc, InterruptedError) else "failed",
                        runtime_reason="workspace_preparation_failed",
                    ),
                )
                settle_terminal_task_run(getattr(getattr(agent, "subagents", None), "runtime_db", None), store,
                                         run_id=bound.run_id, task_id=bound.task_id,
                                         _task_guard_held=bool(task_id and callable(guard)))
            raise


# LLM: 顶层运行和所有自动 Compact 续接共用这一返回缝隙；只有最终不再续接时才能投影 standalone 终态。
# 宿主实验授权钩子只在首个执行片绑定 run/attempt 之后、首次模型调用之前触发一次；Compact 续接不再授权。
# 核实提示只在成功模型回合保存后确认交接；提前失败保留原恢复审计，不能丢掉下一轮核实要求。
# 函数用途: 执行完整请求及Compact续接，真正结束并保存后收尾工作区与核实提示交接。
_UNSET_THROW_ARG = object()


class _RuntimeSteps:
    """每次恢复仅在当前调用线程激活本轮身份，离开后归还原线程作用域。"""

    def __init__(self, steps, context, scope):
        self._steps = steps
        self._context = context
        self._scope = scope

    def __iter__(self):
        return self

    def __next__(self):
        return self.send(None)

    def send(self, value):
        return self._resume(self._steps.send, (value,))

    def throw(self, typ, val=_UNSET_THROW_ARG, tb=_UNSET_THROW_ARG):
        if val is _UNSET_THROW_ARG:
            args = (typ,)
        elif tb is _UNSET_THROW_ARG:
            args = (typ, val)
        else:
            args = (typ, val, tb)
        return self._resume(self._steps.throw, args)

    def close(self):
        return self._resume(self._steps.close, ())

    # LLM: S3-10：本轮 Context 在首片复制，里面的 SQLite 连接作用域属于首片线程，停泊时已随首片关闭；沿用它，后续各片的
    #   每次库访问都只能新开短连接。每次恢复改用恢复线程此刻的连接作用域（续作片自己开的那个）：片内复用，停泊前仍随片关闭。
    #   Q-24：生成器方法的参数以一个元组传入（不用可变位置参数）。
    # 函数用途: 在本轮 Context 里执行一步，期间沿用调用线程当前的连接作用域。
    def _resume(self, callback, args):
        from ..io.sqlite_scope import current_connection_scope

        return self._context.run(self._invoke, callback, current_connection_scope(), args)

    def _invoke(self, callback, connection_scope, args):
        from ..io.sqlite_scope import adopt_connection_scope

        with adopt_connection_scope(connection_scope):
            if self._scope is None:
                return callback(*args)
            try:
                with self._scope.activate():
                    return callback(*args)
            finally:
                if self._steps.gi_frame is None:
                    self._scope.close()
                    self._scope = None
                    self._context = Context()


def _run_scoped_steps(agent, user_prompt: str, params: RunParams, *, park: bool):
    from ..backends.provider_headers import provider_runtime_scope
    from ..backends.request_scope import foreground_model_scope
    from ..conversation.model_execution_scope import selected_model_scope
    from ..user_space import kept_files

    attrs = params.task_attributes or {}
    kept_files.declare_writable_process()  # 跑回合的进程就是会写的进程；不随回合撤回，并行的子代理才看到同一个答案。
    with provider_runtime_scope(agent, params), selected_model_scope(
        agent, inherited=params.context_scope == "task_local",
        thread_id=str(attrs.get("conversation_thread_id") or ""),
    ):
        with foreground_model_scope(agent.backend):
            return (yield from _run_with_params(agent, user_prompt, params, park=park))


def _run_with_params(agent, user_prompt: str, params: RunParams, *, park: bool):
    current_params = run_params_with_request_id(params)
    if not current_params.root_user_prompt:
        current_params = replace(current_params, root_user_prompt=user_prompt)
    # Public ``my-agent run`` is single-shot, but its exact user input must already exist in
    # ConversationStore before remember or Curator can claim message evidence.
    current_params = bind_cli_run_conversation(agent, current_params, user_prompt)
    current_params = _bind_main_agent_turn_params(agent, user_prompt, current_params)
    from ..tooling.host_output_redaction import hold_turn_output

    with hold_turn_output(agent, current_params):
        return (yield from _run_bound_turn(agent, user_prompt, current_params, park=park))


def _run_bound_turn(agent, user_prompt: str, current_params: RunParams, *, park: bool):
    result = yield from _run_once_with_params(agent, user_prompt, current_params, park=park)
    while True:
        decision = compact_auto_continuation_decision(
            result,
            depth=current_params.compact_auto_continue_depth,
        )
        if decision.should_continue:
            released_input_ids = release_active_turn_inputs_for_compact(
                agent,
                current_params,
            )
            next_params = _compact_auto_continue_params(
                current_params,
                decision.injection,
                result,
                released_active_turn_input_ids=released_input_ids,
            )
            next_params = _bind_main_agent_turn_params(
                agent,
                decision.user_prompt,
                next_params,
            )
            continued = yield from _run_once_with_params(agent, decision.user_prompt, next_params, park=park)
            result = mark_compact_auto_continued(
                continued, result, depth=next_params.compact_auto_continue_depth
            )
            current_params = next_params
            continue
        # 会话运行时 turn boundary: task_progress is advisory model state, not a
        # host-owned continuation trigger. A plain model final closes this turn;
        # only Compact continuation or a typed lifecycle event opens another slice.
        _commit_bound_turn_closeout(agent, current_params, result)
        return result


def _commit_bound_turn_closeout(agent, params, result):
    def close():
        finish_run_task_workspace_if_needed(agent, params, result)
        _settle_main_agent_run(agent, params, result)
        persist_cli_run_assistant(agent, params, result)
        _acknowledge_foreground_recovery_notice(agent, params, result)

    if params.source == "background_main_agent" and params.context_scope != "task_local":
        return commit_background_slice(
            close, owner=params.request_id, watermark=params.attempt_id,
            settle=getattr(result, "runtime_status", "") != "context_overflow",
        )
    return close()


# LLM: 阶段诊断日志只在 MY_AGENT_STAGE_DEBUG=1 时输出，用于定位 run 内部耗时构成；
# 默认零开销，不参与任何业务判定。
# 函数用途: 输出一次 agent.run 的细粒度阶段时间戳（按 request/run id 关联）。
def _log_run_stage(
    stage: str,
    params: object,
    *,
    started_mono: float | None = None,
) -> None:
    # 诊断行走 stderr（gateway 的 nohup 2>&1 已并入日志文件）；logging 在 gateway
    # 进程无 handler 时 INFO 会被 lastResort 吞掉，不能用 logger。
    if os.environ.get("MY_AGENT_STAGE_DEBUG") != "1":
        return
    elapsed = ""
    if started_mono is not None:
        elapsed = f" elapsed_ms={round((time.monotonic() - started_mono) * 1000, 1)}"
    print(
        "gateway run stage request_id=%s run_id=%s stage=%s%s"
        % (
            getattr(params, "request_id", "") or "",
            getattr(params, "run_id", "") or "",
            stage,
            elapsed,
        ),
        file=sys.stderr,
        flush=True,
    )


# LLM: 原执行片为已验证候选保留依赖到 finalization；所有异常仍结算真实 attempt/用量，清理不得热改 Agent 或猜补消耗。
# LLM: 原审批退休native义务保同异常到原请求Future，用量照实结算而不写ordinary终态；普通错误/容量与现资源未知规则不扩。
# LLM: 开关刷新后只同步同一 typed 守卫对象到执行副本；旧配置替身缺字段时保持原副本，不跳过刷新或改变局部收窄规则。
# 函数用途: 同步本轮执行守卫并执行原循环与收尾，准确未结不冒充failed或完成，原Params按词法范围恢复。
def _run_once_with_params(agent, user_prompt: str, params: RunParams, *, park: bool):
    _run_stage_started = time.monotonic()
    _log_run_stage("run_started", params)
    # ``_run_with_params`` has already replaced any Gateway/CLI transport attempt
    # with the exact RuntimeDB attempt.  Keep this function execution-only so the
    # caller retains the same params object for final settlement.
    root_user_prompt = params.root_user_prompt or user_prompt
    from ..settings.model_scope import model_dependency_lifetime
    from .subagent.model_selection import canonical_subagent_model_scope

    try:
        refresh_live_switches(agent.config)
        policy = getattr(agent.config, "runtime_guard_policy", None)
        if isinstance(policy, RuntimeGuardPolicy) and policy is not getattr(agent, "runtime_guard_policy", None):
            # 执行侧（工具循环 params、注册表、孤儿重试）读的是这两个副本，必须与刚刷新的配置同一对象。
            agent.runtime_guard_policy = policy
            if getattr(agent, "tools", None) is not None and hasattr(agent.tools, "runtime_guard_policy"):
                agent.tools.runtime_guard_policy = policy
        with canonical_subagent_model_scope(agent, params.run_id, task_local=params.context_scope == "task_local"), model_dependency_lifetime(agent), current_prompt_scope(agent, user_prompt, params):
            first_model_checkpoint(agent, params.request_id, "run_setup")
            if agent.config.enable_tools:
                agent.tools.prepare_for_run()
            first_model_checkpoint(agent, params.request_id, "tools_prepare")
            prepared = _prepare_runtime_context(
                agent,
                RuntimeContextRequest(
                    user_prompt,
                    params.inject,
                    params.resume_context,
                    params.context_scope,
                    allowed_tools=params.allowed_tools,
                    write_boundary=params.write_boundary,
                    request_id=params.request_id,
                    run_id=params.run_id,
                    task_id=params.task_id,
                    source=params.source,
                    save=params.save,
                    task_attributes=params.task_attributes,
                    workspace_ref=params.workspace_ref,
                ),
            )
            first_model_checkpoint(agent, params.request_id, "context")
            _log_run_stage("context_ready", params, started_mono=_run_stage_started)
            loop_params = _runtime_loop_params(user_prompt, prepared, params)
            if park:
                loop_result = yield from _execute_runtime_loop_steps(agent, loop_params, park=True)
            else:
                loop_result = _execute_runtime_loop(agent, loop_params)
            _log_run_stage("loop_done", params, started_mono=_run_stage_started)
            ctx = agent._build_finalize_context(root_user_prompt, prepared, loop_result, params)
            finalize = partial(_finalize_runtime_turn, agent, params, ctx)
            if params.source == "background_main_agent" and params.context_scope != "task_local":
                result = commit_background_slice(
                    finalize, owner=params.request_id, watermark=params.attempt_id,
                    settle=getattr(ctx.final_response, "runtime_status", "") != "context_overflow",
                )
            else:
                result = finalize()
            result.native_compact_carry = loop_result.native_compact_carry
            _log_run_stage("finalize_done", params, started_mono=_run_stage_started)
            return result
    except BaseException as exc:
        try:
            FinalizationService(agent).settle_model_usage(params)
        except Exception:
            logging.getLogger(__name__).error("模型用量收口失败，保留原任务错误；请核对用量账", exc_info=False)
        from ..conversation.agent_tool_approval import approval_retirement_obligation

        if approval_retirement_obligation(exc) is not None:
            _settle_approval_retirement_run(agent, params, exc)
            raise
        # 已绑定 attempt 的所有异常入口共用原收口。换代拒绝时只保留原执行凭证。
        if params.source == "background_main_agent" and params.context_scope != "task_local":
            _commit_background_turn_exception(agent, params, exc)
        else:
            _record_runtime_turn_error(agent, params, exc)
        raise


def _commit_background_turn_exception(agent, params, exc):
    """普通中断沿原尝试收口。已获准停放时，提交门保留原尝试和执行锁。"""
    commit = partial(commit_background_slice, owner=params.request_id, watermark=params.attempt_id)
    record = partial(_record_runtime_turn_error, agent, params)
    if not isinstance(exc, BackgroundCommitRefused):
        try:
            commit(partial(record, exc), allow_stopping=isinstance(exc, InterruptedError))
            return
        except BackgroundCommitRefused as refused:
            if isinstance(exc, InterruptedError):
                raise refused from None
            exc = refused
    commit(partial(record, InterruptedError("Gateway 已停止后台收口准入")), allow_stopping=True)
    raise exc from None


def _finalize_runtime_turn(agent, params, ctx):
    result = agent._get_finalization_service().finalize(ctx)
    if params.business_context is not None and str(getattr(result, "runtime_status", "")) == "ok":
        from ..conversation.session_tasks import stage_background_learning_candidate

        stage_background_learning_candidate(agent, params=params, candidate=ctx)
    return result


def _record_runtime_turn_error(agent, params, exc):
    from ..conversation.background_execution import BackgroundCapacityDeferred

    if not isinstance(exc, BackgroundCapacityDeferred):
        update_runtime_fact_terminal_if_enabled(agent, params, exc)
    _settle_main_agent_run_exception(agent, params, exc)


# LLM: 真实ask已证明本调用未入handler，才沿原实际Params异常生命周期结算；既有活动操作/物理未知不收口，清理债务仍原对象上抛。
# 函数用途: 分开运行失败或取消与permission清理债务，并读回原CAS结果，失败不伪称已释放锁。
def _settle_approval_retirement_run(agent, params, error):
    from ..conversation.agent_tool_approval import (
        approval_retirement_obligation,
        approval_retirement_run_matches,
        record_approval_retirement_run,
    )

    if not approval_retirement_run_matches(error, agent, params):
        return False
    repo = agent.subagents.runtime_db
    if repo.unsettled_attempt_operations(params.attempt_id):
        return False
    fact = approval_retirement_obligation(error)
    # 主Agent取消沿原cancelled；child原failure出口固定FAILED，先保持其RuntimeDB同口径，不能冲突后用拒收回执冒充canonical已结。
    # 对外仍保同一个清理错误，不重开批准能力。
    closeout = (InterruptedError("原审批调用已取消")
                if fact.decision.decision == "cancelled" and fact.scope.agent_kind == "main" else error)
    update_runtime_fact_terminal_if_enabled(agent, params, closeout)
    _settle_main_agent_run_exception(agent, params, closeout)
    return record_approval_retirement_run(error, agent, params)


# LLM: 主回合提示/续跑辅助入口；保留原身份、上下文恢复及工具执行事实，联测自动续跑。
# 函数用途: 构造压缩后自动续跑的参数，保留原任务身份和已完成步骤。
def _compact_auto_continue_params(
    params: RunParams,
    injection: str,
    source_result,
    *,
    released_active_turn_input_ids: tuple[str, ...] = (),
) -> RunParams:
    from ..conversation.active_turn_input import (
        exclude_active_turn_user_input_ids,
        merge_active_turn_user_inputs,
    )

    incoming_archive_calls = _merged_archive_tool_calls(
        getattr(source_result, "archive_tool_calls", None),
        _pending_deferred_tool_calls_from_result(source_result),
    )
    made_tool_progress = _result_added_tool_progress(
        params,
        source_result,
        incoming_archive_calls,
    )
    no_tool_depth = 0 if made_tool_progress else params.compact_auto_no_tool_continue_depth + 1
    return replace(
        params,
        inject=[*_non_compact_auto_injections(params.inject), injection],
        compact_auto_continue_depth=params.compact_auto_continue_depth + 1,
        compact_auto_no_tool_continue_depth=no_tool_depth,
        carried_archive_tool_calls=_merged_archive_tool_calls(
            params.carried_archive_tool_calls,
            incoming_archive_calls,
        ),
        carried_active_turn_user_inputs=exclude_active_turn_user_input_ids(
            merge_active_turn_user_inputs(
                params.carried_active_turn_user_inputs,
                getattr(source_result, "active_turn_user_inputs", None),
            ),
            released_active_turn_input_ids,
        ),
    )


# LLM: 原工具账保留未知旧记录，但只有新出现的完整调用身份能证明本轮新增执行；累计计数不作为证明。
# 函数用途: 判断Compact续跑是否确有新工具事实，不把重复携带旧材料算进展。
def _result_added_tool_progress(
    params: RunParams,
    result: object,
    incoming_archive_calls: list[dict[str, object]],
) -> bool:
    """Count only tool records added by this continuation.

    ``tool_rounds`` and ``executed_tools`` are cumulative after a compact
    continuation.  Reusing those counters made an idle continuation look busy
    forever.  The durable archive is the structured source of truth: compare
    it with the records already carried into this run and ignore the synthetic
    record that merely says a tool was deferred for compact.
    """

    if hasattr(result, "archive_tool_calls"):
        from ..conversation.compact_tool_identity import compact_tool_ref_key

        carried_keys = {compact_tool_ref_key(record) for record in list(params.carried_archive_tool_calls or [])}
        return any(
            compact_tool_ref_key(record) is not None
            and compact_tool_ref_key(record) not in carried_keys
            and _archive_record_is_tool_progress(record)
            for record in incoming_archive_calls
        )
    # Compatibility for focused callers that predate the typed archive field.
    return not _result_has_no_tool_progress(result)


# LLM: 主回合提示/续跑辅助入口；保留原身份、上下文恢复及工具执行事实，联测自动续跑。
# 函数用途: 判断归档记录是否确有工具推进，不从模型正文猜执行结果。
def _archive_record_is_tool_progress(record: dict[str, object]) -> bool:
    tool_name = str(record.get("tool") or "").strip()
    error_code = str(record.get("error_code") or "").strip().upper()
    if error_code == "CONTEXT_COMPACT_DEFERRED":
        return False
    return bool(tool_name)


# LLM: 主回合提示/续跑辅助入口；保留原身份、上下文恢复及工具执行事实，联测自动续跑。
# 函数用途: 判断本轮结果是否缺少工具进展，供自动续跑策略使用。
def _result_has_no_tool_progress(result) -> bool:
    return int(getattr(result, "tool_rounds", 0) or 0) <= 0 and not list(
        getattr(result, "executed_tools", None) or []
    )


# LLM: 主回合提示/续跑辅助入口；保留原身份、上下文恢复及工具执行事实，联测自动续跑。
# 函数用途: 筛出非压缩型的自动上下文注入，保留原注入顺序。
def _non_compact_auto_injections(injections: list[str] | None) -> list[str]:
    return [
        item
        for item in list(injections or [])
        if not str(item).lstrip().startswith("# Compact Auto Continuation")
    ]


# LLM: 精确工具身份包含run/attempt/模型turn/call；未知旧记录不按裸call_id去重，防止续跑先于覆盖解析丢来源。
# 函数用途: 合并完整活动工具账；保留不同执行回合的同名调用及身份未知的原记录。
def _merged_archive_tool_calls(
    existing: list[dict[str, object]] | None,
    incoming: list[dict[str, object]] | None,
) -> list[dict[str, object]]:
    from ..conversation.compact_tool_identity import compact_tool_ref_key

    merged: list[dict[str, object]] = []
    seen: set[tuple[object, ...]] = set()
    for record in [*list(existing or []), *list(incoming or [])]:
        if not isinstance(record, dict):
            continue
        identity = compact_tool_ref_key(record)
        if identity is None:
            merged.append(record)
            continue
        key = (
            identity,
            str(record.get("tool") or ""),
            str(record.get("source_input") or _record_parameter_path(record)),
            _record_parameters_key(record),
            str(record.get("output_hash") or record.get("sha256") or ""),
            str(record.get("scoped_call_id") or record.get("call_id") or record.get("id") or ""),
        )
        if key in seen:
            continue
        seen.add(key)
        merged.append(record)
    return merged


# LLM: 主回合提示/续跑辅助入口；保留原身份、上下文恢复及工具执行事实，联测自动续跑。
# 函数用途: 从工具记录参数里读取规范路径，供去重索引使用。
def _record_parameter_path(record: dict[str, object]) -> str:
    params = record.get("parameters")
    if not isinstance(params, dict):
        return ""
    for key in ("path", "file_path", "target_path", "output_path", "artifact_ref", "source_ref"):
        value = str(params.get(key) or "").strip()
        if value:
            return value
    return ""


# LLM: 主回合提示/续跑辅助入口；保留原身份、上下文恢复及工具执行事实，联测自动续跑。
# 函数用途: 把工具参数编码成稳定去重键，不修改原参数。
def _record_parameters_key(record: dict[str, object]) -> str:
    params = record.get("parameters")
    if not isinstance(params, dict):
        return ""
    try:
        return json.dumps(params, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except TypeError:
        return ""


# LLM: 主回合提示/续跑辅助入口；保留原身份、上下文恢复及工具执行事实，联测自动续跑。
# 函数用途: 从本轮结果提取待延后执行的工具调用，不重复执行已完成调用。
def _pending_deferred_tool_calls_from_result(source_result) -> list[dict[str, object]]:
    packet = getattr(source_result, "memory_compact_auto_continue_packet", None)
    if not isinstance(packet, dict):
        return []
    rows = packet.get("pending_deferred_tool_calls")
    if not isinstance(rows, list):
        work_state = packet.get("work_state_snapshot")
        rows = work_state.get("pending_deferred_tool_calls") if isinstance(work_state, dict) else []
    result: list[dict[str, object]] = []
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict):
            result.append(dict(row))
    return result
