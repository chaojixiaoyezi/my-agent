# LLM: 共用宿主完整准备与原Compact/CAS；额度耗尽不恢复业务模型重试，公共层仍不得重跑准备或建立持久状态。
# 模块用途: 三宿主共用准备和唯一软错分类；无工具历史时严格按输入上限恢复种子，有工具时重计折叠，计量/CAS/取消仍走原链。
from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field, replace
from hashlib import sha256

from ..backends.request_budget import RequestBudgetExceeded
from ..common.cancellation import ToolCancelled
from ..common.continuation import finish_immediate_steps
from ..conversation.auxiliary_model_call import (
    auxiliary_outer_wall_limits,
    is_parked_call_abandoned,
    park_auxiliary_call_steps,
)
from ..conversation.compact import (
    ConversationCompactOptions,
    prepare_conversation_context,
    prepare_conversation_context_steps,
)
from ..conversation.compact_calibration import (
    CompactRequestCalibration,
    calibrated_compact_request_tokens,
)
from ..conversation.compact_guard import (
    CompactAttemptExhausted,
    CompactCapacityFacts,
    CompactRecoveryFacts,
    ConversationCompactError,
    compact_circuit_is_open,
    compact_exception_code,
    compact_failure_is_degradable,
    raise_if_compact_interrupted,
)
from ..conversation.compact_media_policy import configured_media_policy, media_token_reserve
from ..conversation.compact_progress import COMPACT_AUTHORITY_TURN_LOCAL, COMPACT_TRIGGER_PREFLIGHT
from ..conversation.compact_projection import (
    ConversationCompactProjection,
    ConversationCompactSource,
    ConversationCompactView,
)
from ..conversation.compact_provider_surface import ConversationCompactProviderSurface
from ..conversation.compact_tool_summary import sent_retained_ir
from ..conversation.tool_discovery import (
    CommittedCompactProof,
    committed_compact_proof,
    require_compact_binding,
    retire_compact_retry,
)
from ..prompting_parts.builder import PromptBuilder, PromptRenderInput, render_prepared_prompt
from ..prompting_parts.cache_layout import prompt_cache_layout
from ..prompting_parts.runtime_injection import replace_runtime_injection_text
from .model.call_runtime import max_output_tokens, model_request_token_budget
from .model.context_pressure import (
    compact_continuation_fits,
    frozen_compact_request_calibration,
    invalidate_provider_context_observation,
    model_request_input_ceiling,
    projected_model_context_components,
    rebase_provider_context_observation,
    request_projection_surface_fingerprint,
)
from .runtime.conversation_state import conversation_runtime_state_section
from .tool_ir_history import _native_provider_history_messages
from .tool_request_capture import capture_tool_loop_request
from .tool_request_projection import (
    ToolLoopRequestInput,
    ToolLoopRequestProjection,
    bind_native_request_wire,
    compact_request_source_supported,
    native_compact_scope_key,
    project_tool_loop_request,
)


# LLM: 每个候选绑定自己的宿主上下文、参数与投影，成功CAS前只在内存，不能使用最后一个未选中候选。
# 类用途: 将候选完整请求与宿主新历史共同交回恢复轮。
@dataclass(frozen=True)
class CompactRecoveryMaterial:
    host_state: object
    params: object = field(repr=False)
    request_input: ToolLoopRequestInput = field(repr=False)
    projection: ToolLoopRequestProjection = field(repr=False)


# LLM: 仅内部宿主构造匹配和投影回调；实例绑定一次恢复，取消/失败不允许重新发送旧请求，提交沿原唯一Compact。
# 类用途: 保存真实恢复准备，在生成前执行摘要并返回已通过完整容量检查的同次请求。
@dataclass
class PreparedCompactRecovery:
    agent: object = field(repr=False)
    source: ConversationCompactSource
    host_state: object
    matches_request: Callable[[object], bool] = field(repr=False)
    project_candidate: Callable[[object, ToolLoopRequestInput, ConversationCompactView], CompactRecoveryMaterial] = field(repr=False)
    project_active_candidate: Callable[..., CompactRecoveryMaterial] | None = field(default=None, repr=False)
    exclude_request_id: str = ""
    progress_callback: Callable[[dict[str, object]], object] | None = field(default=None, repr=False)
    interrupt_check: Callable[[], bool] | None = field(default=None, repr=False)
    on_commit: Callable[[int], object] | None = field(default=None, repr=False)
    rebuild_refused: Callable[..., CompactRecoveryMaterial] | None = field(default=None, repr=False, kw_only=True)
    force: bool = True
    # 结构化触发来源区分本地预检和供应商已拒绝的原请求。
    trigger_source: str = ""
    # LLM: select 在冻结完整请求后按 fingerprint/代次冻结的校准事实；自动判定、压缩前、候选门与提交后基线改写都只用它。
    calibration: CompactRequestCalibration | None = field(default=None, repr=False)
    resolved_input: ToolLoopRequestInput | None = field(default=None, repr=False)
    consumed: bool = False
    prompt_input: PromptRenderInput | None = field(default=None, repr=False)
    render_params: object | None = field(default=None, repr=False)
    _rendered: tuple[PromptRenderInput, str] | None = field(default=None, init=False, repr=False, compare=False)
    committed: bool = False
    # 只表示同次请求经既有临时工具桩确实收敛，不推进任何canonical压缩代次。
    degraded: bool = False
    degraded_capacity: CompactCapacityFacts | None = field(default=None, repr=False)
    degraded_recovery_facts: CompactRecoveryFacts | None = field(default=None, repr=False)
    committed_thread: object | None = field(default=None, repr=False)
    # LLM: 已提交候选的（参数, prompt）；只供仍拿着渲染时原参数对象的后续尝试（瞬断重试）复用，换参数对象或回合结束即失效。
    # 字段用途: 让重试发送与首次尝试相同的已提交恢复请求，而不是压缩前的旧请求。
    committed_request: tuple[object, str] | None = field(default=None, repr=False)
    committed_proof: CommittedCompactProof | None = field(default=None, repr=False)
    # LLM: select 卸掉主请求历史前为回合中归档摘要取出的缓存前缀（ActiveTurnCacheFork）；只给本次摘要用，用完即清。
    active_cache_fork: object | None = field(default=None, repr=False)

    # LLM: 恢复宿主在原生成安全点独占本次Compact；普通工具轮和其它请求仍走原自动压缩。
    # 函数用途: 防止完整输入捕获前的自动压缩先推进同一来源代次。
    def owns_compact(self, agent: object, params: object) -> bool:
        return agent is self.agent and not self.consumed and self.matches_request(params)

    # LLM: 自定义 builder 不支持冻结时显式拒绝完整投影；不先调用 build 再重采集，也不降级成粗估。
    # 函数用途: 在原 renderer 时点保留一次真实提示材料，仍使用原纯格式化器生成字节。
    def render(self, agent: object, params: object, request: object) -> str | None:
        if not (agent is self.agent and self.matches_request(params)):
            return None
        if self.consumed:
            if self.resolved_input is None:
                raise ConversationCompactError("恢复压缩未提交，不能发送旧请求", code="COMPACT_RECOVERY_NOT_COMMITTED")
            return None
        builder = agent.prompts
        if not isinstance(builder, PromptBuilder) or type(builder).build is not PromptBuilder.build:
            raise ConversationCompactError("完整恢复提示未知", code="COMPACT_REQUEST_PROJECTION_UNKNOWN")
        self.prompt_input = builder.prepare_render_input(request)
        self.render_params = params
        from .subagent.model_selection import record_first_request_prompt

        record_first_request_prompt(agent, params, request, self.prompt_input)
        text = render_prepared_prompt(self.prompt_input)
        self._rendered = self.prompt_input, text
        return text

    # LLM: 上下文阶段早于候选模型和回退基线；只刷新已有child首请求资格，不重新收集提示材料。
    # 函数用途: 将同次压缩后的冻结输入交给后续自动选模。
    def prepare_request(self, agent: object, params: object, prompt: str) -> tuple[object, str]:
        return finish_immediate_steps(self.prepare_request_steps(agent, params, prompt, park=False))

    def prepare_request_steps(self, agent: object, params: object, prompt: str, *, park: bool = True):
        if self.consumed or not (agent is self.agent and self.matches_request(params)):
            return params, prompt
        if not park or type(self).select is not PreparedCompactRecovery.select or "select" in self.__dict__:
            prepared_params, prepared_prompt = self.select(agent, params, prompt)
        else:
            prepared_params, prepared_prompt = yield from self.select_steps(agent, params, prompt, park=True)
        if self.resolved_input is not None and agent is self.agent and self.matches_request(params):
            from .subagent.model_selection import refresh_first_request_prompt

            refresh_first_request_prompt(agent, prepared_params, self.resolved_input)
        return prepared_params, prepared_prompt

    # LLM: 进入时领取防重入；强制恢复及结构错误仍拒发业务；可选摘要失败且原请求装得下时仅从种子重建历史，不缓存旧列表。
    # 强制恢复遇 unknown 非文本内容（或媒体策略 off 且含媒体）报 COMPACT_REQUEST_NON_TEXT（preflight 此时只在窗口上限触发）；自动遇同类内容走 noop。
    # 已知媒体在策略不为 off 时进入压缩链，由 compact 按策略投影为归档引用或随图摘要。
    # 自动 noop 先原样返回原请求；决定摘要后先量一次完整旧请求（“压缩前”大小）；没有已结束历史时再为回合中归档摘要冻结一份
    # 主请求缓存前缀（_active_turn_cache_fork，摘要发送即清）；然后解绑原参数与冻结输入的完整原生历史，
    # 强制/取消/超限收尾不得再读它，可选降级只检查字段的精确类型后重放种子。冻结校准供自动判定、
    # 压缩前与候选都按它折算；提交后用已接受候选改写本轮观测基线，让同轮下一次真实预检与接受基准一致。
    # 函数用途: 解绑后摘要并选择候选；可选失败在物理窗口内恢复种子请求，强制失败仍终止。
    def select(self, agent: object, params: object, prompt: str) -> tuple[object, str]:
        return finish_immediate_steps(self.select_steps(agent, params, prompt, park=False))

    def select_steps(self, agent: object, params: object, prompt: str, *, park: bool = True):
        if self.consumed or not (agent is self.agent and self.matches_request(params)):
            return params, prompt
        self.consumed = True
        rendered, self._rendered = self._rendered, None
        if self.render_params is not params or self.prompt_input is None or not _matches_rendered(self.prompt_input, rendered, prompt):
            raise ConversationCompactError("完整恢复输入已变化", code="COMPACT_REQUEST_PROJECTION_UNKNOWN")
        del rendered
        source = self.source
        if source is None or (not source.messages and self.project_active_candidate is None):
            raise ConversationCompactError("恢复来源不完整", code="COMPACT_SOURCE_CHANGED")
        try:
            frozen = capture_tool_loop_request(agent, params, self.prompt_input)
        except (TypeError, ValueError, AttributeError) as exc:
            raise ConversationCompactError("完整恢复输入未知", code="COMPACT_REQUEST_PROJECTION_UNKNOWN") from exc
        if not frozen.prompt_input.native_tool_use or frozen.tool_protocol_snapshot.source_protocol != "native":
            raise ConversationCompactError("恢复工具协议未知", code="COMPACT_REQUEST_PROJECTION_UNKNOWN")
        if self.force and not compact_request_source_supported(frozen, media_policy=configured_media_policy(agent)):
            # 结构化原因单列：无法摘要的非文本内容使压缩不可用，宿主和 TUI 据此说明为何不能继续，不与内部投影失配混码。
            raise ConversationCompactError("会话包含无法摘要的非文本内容，当前无法压缩上下文；原始记录已保留", code="COMPACT_REQUEST_NON_TEXT")
        tool_source = _recovery_tool_source(agent, source, params, frozen)
        self.calibration = _frozen_recovery_calibration(agent, params, frozen)
        if self.force and not source.messages and tool_source is None:
            if _recovery_tool_records_present(agent, source, params, frozen):
                # 有工具记录但身份无法证明（旧索引缺 attempt/turn、歧义或孤立）：原记录保持可见，报结构化原因而不是"没有来源"。
                raise ConversationCompactError("当前轮工具来源身份无法证明，原记录保持可见", code="COMPACT_TOOL_COVERAGE_UNKNOWN")
            raise ConversationCompactError("没有可压缩的源历史", code="COMPACT_SOURCE_EMPTY")
        if not self.force and self._automatic_noop(frozen, tool_source):
            from ._tool_loop_service import _native_compact_interrupted

            raise_if_compact_interrupted(lambda: _native_compact_interrupted(params)
                                         or bool(self.interrupt_check and self.interrupt_check()))
            self.resolved_input = frozen
            return params, prompt
        # 已决定摘要：旧请求不会再发送，候选按新种子重建历史。解绑原参数和冻结输入持有的完整原生历史，
        # 摘要期间不再驻留旧请求；仅同步解绑同请求登记的能力刷新别名，任意replace视图与其它请求不受影响。
        # 解绑前先按自动判定同一口径量一次完整旧请求，作为 checkpoint 与进度里的“压缩前”大小：解绑后的冻结输入
        # 已不含历史，再量只剩系统提示和工具（2026-09-26 真机记成 35,915，实际约 31.3 万）。
        before_tokens = _full_request_tokens(agent, frozen, params=params)
        if not self.force and (proof := _matching_recovery_floor(self, params, frozen)) is not None:
            error = ConversationCompactError(
                "COMPACT_CANDIDATE_TOO_LARGE：当前固定工具展示已占满输入上限。"
                "本次未发送。减少已固定工具或调整到有足够输入窗口的模型后再继续。",
                code="COMPACT_CANDIDATE_TOO_LARGE", fixed_floor_proof=proof,
            )
            raise _recovery_failure(self, params, before_tokens, error)
        history_digest = _continuation_history_digest(self, frozen, before_tokens)
        summary_surface, tool_source = _transcript_summary_surface(self, frozen, tool_source)
        self.active_cache_fork = None if source.messages else _active_turn_cache_fork(prompt, frozen)
        frozen = replace(frozen, provider_history_messages=())
        from .runtime.capability_refresh import release_compact_provider_history

        release_compact_provider_history(params)
        backend = agent.backend
        config = agent.config
        from ..memory_archive.compact_semantic_summary import semantic_summary_config

        handoff_max_chars = semantic_summary_config(agent).max_input_chars
        from ._tool_loop_service import _native_compact_interrupted

        # LLM: 复用原运行中Compact的线程与token停止语义；异常由原guard按取消处理，不新增停止权威。
        # 函数用途: 在摘要、checkpoint、CAS和返回生成前检查同一恢复轮的停止信号。
        def interrupted() -> bool:
            return (
                _native_compact_interrupted(params)
                or bool(self.interrupt_check and self.interrupt_check())
                or is_parked_call_abandoned()
            )

        # LLM: 候选闭包只读取本次冻结值；不召回记忆、探针、刷新 Goal 或执行原恢复准备。
        #   measure_only 视图是失败诊断的“只计量、不提交”入口：同一宿主投影后单独计量，不进候选替换与接受门；
        #   普通候选附上实际发送材料里的保留 IR，只供失败诊断。
        # 函数用途: 将每个摘要候选映射为原请求材料，并沿唯一纯计量入口得到接受数字。
        def project(view: ConversationCompactView) -> ConversationCompactProjection:
            material = self.project_candidate(params, frozen, view)
            if view.measure_only:
                if view.active_loaded_tool_names is not None:
                    material = _apply_tool_table_to_material(
                        agent, material,
                        baseline=getattr(source.thread, "loaded_tool_names", ()) or (),
                        committed=view.active_loaded_tool_names,
                    )
                measured = _measure_only_projection(agent, material, view, handoff_max_chars)
                return replace(measured, effective_loaded_tool_names_applied=True) if view.active_loaded_tool_names is not None else measured
            material = _project_mixed_recovery_material(material, view, handoff_max_chars)
            if source.compact_context is not None:
                expected = project_recovery_compact_context(source.compact_context, view)
                if getattr(material.params, "compact_context", None) != expected:
                    raise ConversationCompactError("恢复候选摘要视图不一致", code="COMPACT_REQUEST_PROJECTION_CHANGED")
            if material.projection.status != "ready":
                raise ConversationCompactError("完整恢复投影未知", code="COMPACT_REQUEST_PROJECTION_UNKNOWN")
            if view.active_loaded_tool_names is not None:
                material = _apply_tool_table_to_material(
                    agent, material,
                    baseline=getattr(source.thread, "loaded_tool_names", ()) or (),
                    committed=view.active_loaded_tool_names,
                )
            # 原请求视图的材料来自已解绑历史的冻结输入，计量改用解绑前的完整大小；候选照常按自身投影计量。
            projected = _candidate_projection(agent, material, None if view.is_candidate else before_tokens)
            return replace(projected, effective_loaded_tool_names_applied=True) if view.active_loaded_tool_names is not None else projected

        try:
            if source.messages:
                compact_options = ConversationCompactOptions(
                    current_prompt=params.user_prompt, exclude_request_id=self.exclude_request_id, force=True,
                    attempt_id=str(getattr(params, "attempt_id", "") or ""),
                    # self.force 才是窗口上限/供应商施压；阈值自动压缩仍整段压完（force=True）但允许随图摘要。
                    pressure_forced=self.force,
                    source=source, request_projector=project, provider_surface=summary_surface,
                    tool_source=tool_source,
                    progress_callback=self.progress_callback,
                    interrupt_check=interrupted,
                    calibration=self.calibration, trigger_source=self.trigger_source,
                )
                if park and prepare_conversation_context is _ORIGINAL_PREPARE_CONVERSATION_CONTEXT:
                    result = yield from prepare_conversation_context_steps(
                        agent, agent.conversation_store, source.thread, options=compact_options, park=True,
                    )
                else:
                    result = prepare_conversation_context(
                        agent, agent.conversation_store, source.thread, options=compact_options,
                    )
            else:
                if park:
                    result = yield from self._compact_active_source_steps(
                        params, frozen, interrupted, tool_source, before_tokens, park=True,
                    )
                else:
                    result = self._compact_active_source(params, frozen, interrupted, tool_source, before_tokens)
        except (InterruptedError, ToolCancelled):
            raise
        except Exception as exc:
            raise_if_compact_interrupted(interrupted)
            if isinstance(exc, CompactAttemptExhausted):
                if _restore_complete_preflight(self, params, frozen, history_digest, exc, interrupted):
                    return params, prompt
            elif _restore_optional_preflight(self, params, frozen, before_tokens, exc):
                return params, prompt
            # 强制恢复、结构错误或仍超窗不得进入普通业务模型重试。
            raise _recovery_failure(self, params, before_tokens, exc) from exc
        raise_if_compact_interrupted(interrupted)
        material = result.request_projection.material if result.request_projection is not None else None
        if (not result.compacted or not isinstance(material, CompactRecoveryMaterial)
                or material.host_state.compact_generation != result.thread.compact_generation
                or agent.backend is not backend or agent.config is not config):
            raise ConversationCompactError("压缩后的请求材料不一致", code="COMPACT_REQUEST_PROJECTION_CHANGED")
        material = _committed_recovery_material(agent, source, result, material)
        from ..conversation.tool_discovery import bind_committed_compact_surface

        if result.admitted_surface is None:
            material = _adopt_committed_tool_pruning(material, source, result, agent=agent)
        if result.admitted_surface is not None:
            bind_committed_compact_surface(
                material.params, result.admitted_surface, thread=result.thread, projection=material.projection,
                recovery_facts=_recovery_budget_facts(self, params, before_tokens, committed=True),
                rebuild_refused=self.rebuild_refused_checkpoint if self.rebuild_refused is not None else None,
            )
        raw_tokens = result.request_projection.projected_tokens
        surface_fingerprint = None
        if material.projection is not None and material.projection.status == "ready":
            if result.admitted_surface is None:
                raw_tokens, _ = projected_model_context_components(material.projection, media_token_reserve=media_token_reserve())
            surface_fingerprint = request_projection_surface_fingerprint(agent, material.projection)
        _rebase_recovery_observation(
            material, self.calibration, raw_tokens, context_surface_fingerprint=surface_fingerprint,
        )
        self.resolved_input = material.request_input
        self.host_state = material.host_state
        self.committed = True
        self.committed_thread = result.thread
        self.remember_request(material.params, material.projection.prompt)
        if self.on_commit is not None:
            self.on_commit(result.thread.compact_generation)
        return self.committed_request

    def remember_request(self, params, prompt):
        self.committed_request = (params, prompt)
        self.committed_proof = committed_compact_proof(params)

    def rebuild_refused_checkpoint(self, agent, failure):
        from ..conversation.tool_discovery import bind_committed_compact_surface

        prior = failure.previous
        if (self.rebuild_refused is None or agent is not self.agent or prior.proof is not self.committed_proof
                or self.committed_request is None or prior.params is not self.committed_request[0]):
            raise failure
        material = self.rebuild_refused(prior.params, self.resolved_input, failure.thread)
        # 读取新历史可交出执行权；即使期间执行身份变化，也不能据此重新取得发送资格。
        if not prior.proof.authorized(prior.params):
            raise ConversationCompactError("重建期间原请求授权或执行身份已变化，未重发。", code="COMPACT_SOURCE_CHANGED")
        bind_committed_compact_surface(material.params, prior.proof.surface, thread=failure.thread,
                                       projection=material.projection, rebuild_refused=self.rebuild_refused_checkpoint,
                                       refused_reasoning=prior.proof.permit.refused_reasoning)
        self.resolved_input, self.host_state = material.request_input, material.host_state
        self.committed_thread = failure.thread
        self.remember_request(material.params, material.projection.prompt)
        return self.committed_request

    def committed_selection(self, agent: object, params: object) -> tuple[object, str] | None:
        """瞬断交还原件和证明，已明确结束的采样只向宿主交接一次已采用参数。"""
        if self.committed_request is None or agent is not self.agent:
            return None
        saved, _ = self.committed_request
        token = getattr(saved, "cancellation_token", None)
        cancelled = token is not None and token.cancelled
        completed = self.committed_proof is not None and self.committed_proof.permit.completed
        if (params is not self.render_params and not cancelled and not completed and self.committed_proof is not None
                and self.committed_proof.permit.current_call_id()):
            # 并发查询不能替仍有物理尝试的原宿主结束重试。
            return None
        if params is not self.render_params or cancelled or completed:
            # 原调用的空响应或插话修复需要接走已采用参数，随后按新输入重建。
            selected = self.committed_request if completed and params is self.render_params else None
            self.committed_request = None
            self.committed_proof = None
            retire_compact_retry(saved)
            if cancelled:
                token.raise_if_cancelled()
            return selected
        try:
            require_compact_binding(saved, self.committed_proof)
        except ConversationCompactError:
            # 错误收尾会再查一次已提交选择；交还原错误及前次外发事实。
            self.committed_request = None
            self.committed_proof = None
            raise
        return self.committed_request

    # LLM: 自动阈值判定的类入口只做转发（测试按此名旁听/替换）；判定本身在模块函数 _automatic_recovery_noop，读同一冻结校准。
    # 函数用途: 首次准备时判断完整请求是否已经放得下，放得下就原样发送原请求。
    def _automatic_noop(self, frozen: ToolLoopRequestInput, tool_source) -> bool:
        return _automatic_recovery_noop(self, frozen, tool_source)

    # LLM: 同次归档和原生IR来源复用原active-turn摘要与CAS；projector只替换已证明完整的冻结来源。
    #   before_tokens 是 select 在解绑旧历史前量得的完整旧请求大小，这里不能再用已解绑的冻结输入重量。
    # 函数用途: 没有已结束历史时，以完整请求计量压缩工具往返和归档交接，未知/过大不提交。
    def _compact_active_source(self, params, frozen, interrupted, tool_source, before_tokens):
        return finish_immediate_steps(
            self._compact_active_source_steps(params, frozen, interrupted, tool_source, before_tokens, park=False)
        )

    def _compact_active_source_steps(self, params, frozen, interrupted, tool_source, before_tokens, *, park: bool = True):
        from ..conversation.active_turn_compact import (
            ActiveTurnArchiveCompactRequest,
            compact_carried_active_turn_archive,
        )
        from ..memory_archive.compact_semantic_summary import semantic_summary_config

        handoff_max_chars = semantic_summary_config(self.agent).max_input_chars

        # LLM: 本回调只在原摘要后、写checkpoint前执行；预计代次来自真实binding，不使用原旧thread猜新代次。
        # 函数用途: 把活动摘要和保留区交给宿主纯投影，交回真实完整计量及同次材料。
        def project(summary, retained, generation, *, provider_compaction=None, active_loaded_tool_names=None):
            extra = {"provider_compaction": provider_compaction} if provider_compaction else {}
            material = self.project_active_candidate(params, frozen, summary, retained, generation, **extra)
            view = ConversationCompactView(
                self.source.thread.thread_id, generation, summary, (), {}, {},
                self.source.policy.trigger_tokens, True, retained_tool_records=retained,
                retained_ir_history=tool_source.retained_ir_history if tool_source is not None else None,
                provider_compaction=dict(provider_compaction or {}),
            )
            material = _project_mixed_recovery_material(material, view, handoff_max_chars)
            expected = active_candidate_compact_context(
                self.source.compact_context, summary=summary, generation=generation,
                provider_compaction=provider_compaction,
            )
            if material.projection.status != "ready" or material.params.compact_context != expected:
                raise ConversationCompactError("活动恢复候选未知", code="COMPACT_REQUEST_PROJECTION_UNKNOWN")
            if active_loaded_tool_names is not None:
                material = _apply_tool_table_to_material(
                    self.agent, material,
                    baseline=getattr(self.source.thread, "loaded_tool_names", ()) or (),
                    committed=active_loaded_tool_names,
                )
            projected = _candidate_projection(self.agent, material)
            return replace(projected, effective_loaded_tool_names_applied=True) if active_loaded_tool_names is not None else projected

        cache_fork, self.active_cache_fork = self.active_cache_fork, None
        compact_request = ActiveTurnArchiveCompactRequest(
            task_attributes=params.task_attributes, request_id=params.request_id, attempt_id=params.attempt_id,
            task_prompt=params.user_prompt, progress_callback=self.progress_callback, interrupt_check=interrupted,
            compact_context=self.source.compact_context, request_projector=project,
            projected_tokens_before=before_tokens, provider_surface=_summary_surface(frozen), tool_source=tool_source,
            fixed_request_projector=_active_fixed_projector(self, params, frozen),
            calibration=self.calibration, trigger_source=self.trigger_source, cache_fork=cache_fork,
        )
        if not park:
            return compact_carried_active_turn_archive(
                self.agent, self.agent.conversation_store, self.source.thread, list(params.archive_tool_calls),
                compact_request,
            )
        timeout, has_deadline = auxiliary_outer_wall_limits(self.agent)
        call_id = f"compact-active:{params.request_id or self.source.thread.thread_id}:{params.attempt_id or '0'}"
        return (yield from park_auxiliary_call_steps(
            call_id,
            lambda: compact_carried_active_turn_archive(
                self.agent, self.agent.conversation_store, self.source.thread, list(params.archive_tool_calls),
                compact_request,
            ),
            agent=self.agent,
            timeout=timeout,
            has_deadline=has_deadline,
        ))


_ORIGINAL_PREPARE_CONVERSATION_CONTEXT = prepare_conversation_context


def _matches_rendered(prepared, rendered, prompt):
    # Only the original frozen plain-turn input can vouch for the bytes. A replacement
    # (e.g. compacted history) or custom trigger still uses the canonical formatter.
    if (rendered is not None and rendered[0] is prepared and type(prepared) is PromptRenderInput
            and prepared.turn_trigger is None):
        return rendered[1] == prompt
    return render_prepared_prompt(prepared) == prompt


def remember_adopted_compact_request(agent, source, target, prompt=None):
    """选模 CAS 成功后，原恢复宿主的瞬断重试也必须复用已采用的请求。"""
    from ..model_request_selection import _HOST

    host = _HOST.get()
    recovery = getattr(host, "compact_recovery", host)
    if isinstance(recovery, PreparedCompactRecovery) and recovery.agent is agent:
        saved = recovery.committed_request
        if saved is not None and saved[0] is source:
            recovery.remember_request(target, saved[1] if prompt is None else prompt)


# LLM: 冻结投影须完整；熔断open且原输入严格低于物理窗口时跳过可选摘要，不把触发线当硬容量；强制恢复仍在select拒绝。
#   已知图块按常量 compact_media_policy.INPUT_MEDIA_TOKEN_RESERVE_TOKENS 折进计量，与预检同口径，多图上下文不会因估算偏低而被判“容量充足”。
#   纯投影的原始计量再按 select 冻结的校准（recovery.calibration）折算后才与上限比较（与预检同一观测）；投影本身不读宿主状态。
# 函数用途: 容量充足或自动摘要冷却但仍装得下时保留原请求，未知模态和无来源仍沿原noop合同。
def _automatic_recovery_noop(recovery, frozen: ToolLoopRequestInput, tool_source) -> bool:
    from ..conversation.compact import _compact_request_input_ceiling

    projection = bind_native_request_wire(
        recovery.agent, getattr(recovery, "render_params", None), project_tool_loop_request(frozen),
    )
    if projection.status != "ready":
        raise ConversationCompactError("完整请求投影未知", code="COMPACT_REQUEST_PROJECTION_UNKNOWN")
    if not compact_request_source_supported(frozen, media_policy=configured_media_policy(recovery.agent)):
        return True
    tokens, _ = projected_model_context_components(projection, media_token_reserve=media_token_reserve())
    calibrated = calibrated_compact_request_tokens(tokens, getattr(recovery, "calibration", None))
    if calibrated < _compact_request_input_ceiling(recovery.agent, recovery.source.policy):
        return True
    if (recovery.source is not None and recovery.source.thread is not None
            and compact_circuit_is_open(recovery.source.thread, recovery.source.policy, now=time.time())
            and calibrated < model_request_input_ceiling(recovery.agent, recovery.source.policy.context_window_tokens)):
        return True
    return not recovery.source.messages and tool_source is None


def _history_digest(messages: tuple) -> bytes:
    # 复验原生消息和结构化工具内容，只保留摘要指纹，不延长旧历史的驻留。
    digest = sha256()
    for chunk in json.JSONEncoder(separators=(",", ":")).iterencode(messages):
        digest.update(chunk.encode("ascii"))
    return digest.digest()


def _continuation_history_digest(recovery, frozen, raw_tokens: int) -> bytes | None:
    # 真供应商超窗、工具结果溢出和已有临时桩均不能用本地估算覆盖。
    if recovery.trigger_source != COMPACT_TRIGGER_PREFLIGHT and (recovery.force or recovery.trigger_source):
        return None
    ceiling = model_request_input_ceiling(recovery.agent, recovery.source.policy.context_window_tokens)
    calibrated = calibrated_compact_request_tokens(raw_tokens, getattr(recovery, "calibration", None))
    if frozen.compact_degradation_stubs or not compact_continuation_fits(calibrated, ceiling):
        return None
    try:
        return _history_digest(frozen.provider_history_messages)
    except (TypeError, ValueError):
        return None


def _restore_complete_preflight(recovery, params, frozen, history_digest, exc, interrupted) -> bool:
    """仅在重新投影的完整原请求通过同一准入时继续；旧检查点和工具效果仍由原账负责。"""
    if history_digest is None:
        return False
    restored = _native_provider_history_messages(params, include_compact_summary=False)
    history = tuple(restored)
    try:
        if _history_digest(history) != history_digest:
            return False
    except (TypeError, ValueError):
        return False
    if (tuple(params.tool_ir_history) != frozen.tool_ir_history
            or tuple(params.tool_context) != frozen.tool_context
            or params.compact_degradation_stubs):
        return False
    original = replace(frozen, provider_history_messages=history)
    raw_tokens = _full_request_tokens(recovery.agent, original)
    current = calibrated_compact_request_tokens(raw_tokens, getattr(recovery, "calibration", None))
    window = recovery.source.policy.context_window_tokens
    if not complete_request_fits(recovery.agent, params, current, window):
        return False
    original_thread = recovery.source.thread
    current_thread = recovery.agent.conversation_store.threads.load(original_thread.thread_id)
    if (current_thread is None or current_thread.owner_id != original_thread.owner_id
            or current_thread.compact_generation != original_thread.compact_generation
            or current_thread.compact_checkpoint_id != original_thread.compact_checkpoint_id
            or current_thread.compacted_through_message_id != original_thread.compacted_through_message_id
            or current_thread.compacted_through_byte_offset != original_thread.compacted_through_byte_offset):
        return False
    raise_if_compact_interrupted(interrupted)
    object.__setattr__(params, "provider_history_messages", restored)
    record_lossless_compact_continuation(params, current, exc)
    recovery.degraded = True
    recovery.degraded_recovery_facts = _recovery_failure(recovery, params, raw_tokens, exc).recovery_facts
    recovery.resolved_input = original
    return True


def complete_request_fits(agent, params, current: int, window: int) -> bool:
    conservative_ceiling = model_request_input_ceiling(agent, window)
    if not compact_continuation_fits(current, conservative_ceiling):
        return False
    if max_output_tokens(agent) <= 0:
        return True
    try:
        budget = model_request_token_budget(agent, input_tokens=current, params=params)
    except RequestBudgetExceeded:
        return False
    return compact_continuation_fits(current, model_request_input_ceiling(agent, window, token_budget=budget))


def record_lossless_compact_continuation(params, current: int, exc: CompactAttemptExhausted) -> None:
    object.__setattr__(params, "compact_degradation_latched", True)
    object.__setattr__(params, "compact_degradation_reason", exc.code)
    object.__setattr__(params, "compact_degraded_baseline_tokens", current)
    params.live_archive_state["compact_lossless_continuation"] = True
    logging.getLogger(__name__).warning("摘要未提交，重算后继续原完整请求", extra={
        "compact_attempt_budget": exc.attempt_facts,
        "compact_original_request_tokens": current,
        "compact_authority": COMPACT_AUTHORITY_TURN_LOCAL,
    })


# LLM: 只供select提交前失败；统一分类后恢复原种子，逼近容量/强制失败只接受更小的回合局部视图。
#   软错资格只认共享分类器（含显式标记的JSON解析失败）；可计量native裁剪沿冻结校准重锚定本轮预检。
#   仅有UserTurn等非工具IR时也无法折叠；没有ToolResult只允许非强制且严格低于输入上限恢复，上限相等或强制仍拒绝。
#   未满足预算时重新解绑，不能推进CAS或重跑业务工具；权限、配额、取消及来源损坏仍拒绝。
# 函数用途: 恢复安全原请求或临时折叠旧结果，记录本次失败压力及两套等价的结构化告警字段。
def _restore_optional_preflight(recovery, params, frozen, before_tokens: int, exc: Exception) -> bool:
    from ..backends.tool_ir import ToolResult
    from .tool_request_projection import text_request_capacity_known

    capacity_failure = (isinstance(exc, ConversationCompactError)
                        and exc.code == "COMPACT_CANDIDATE_TOO_LARGE"
                        and isinstance(exc.capacity, CompactCapacityFacts)
                        and exc.capacity.input_ceiling_tokens > 0
                        and exc.fixed_floor_proof is None)
    allowed, reason = compact_failure_is_degradable(exc, degrade_eligible=capacity_failure)
    if not allowed:
        return False
    seed = getattr(params, "conversation_history_seed", None)
    source_messages = getattr(recovery.source, "messages", None)
    active_source_known = (seed is None and source_messages is not None and not source_messages
                           and getattr(recovery.source, "compact_context", None) is not None)
    if (type(params.__dict__.get("provider_history_messages")) is not list
            or (seed is None and not active_source_known)):
        return False
    restored = _native_provider_history_messages(params, include_compact_summary=False)
    previous = params.provider_history_messages
    object.__setattr__(params, "provider_history_messages", restored)
    ceiling = model_request_input_ceiling(recovery.agent, recovery.source.policy.context_window_tokens)
    calibration = getattr(recovery, "calibration", None)
    before = calibrated_compact_request_tokens(before_tokens, calibration)
    has_tool_results = any(isinstance(item, ToolResult) for item in params.tool_ir_history)
    if has_tool_results and (capacity_failure or recovery.force or before > int(ceiling * 0.92)
            or (frozen.prompt_input is not None and text_request_capacity_known(params))):
        from ._tool_loop_service import _continue_after_compact_failure
        from .model.context_pressure import model_visible_context_snapshot

        if frozen.prompt_input is None:
            object.__setattr__(params, "provider_history_messages", previous)
            return False
        prompt = render_prepared_prompt(frozen.prompt_input)

        # LLM: 同次冻结校准作用于真实完整请求，桩变化后沿原投影重新计量；无Store或模型调用。
        # 函数用途: 给宿主回退的纯内存折叠提供完整请求估算器。
        def estimate() -> int:
            raw = model_visible_context_snapshot(recovery.agent, params, prompt).raw_estimated_tokens
            return calibrated_compact_request_tokens(raw, calibration)

        try:
            # 容量软错只接受真正缩小且低于原用户门的临时视图；不能借物理余量原样跨过低阈值。
            extra = ({"input_ceiling_tokens": min(recovery.source.policy.trigger_tokens,
                                                   exc.capacity.input_ceiling_tokens)} if capacity_failure else {})
            _continue_after_compact_failure(recovery.agent, params, estimate, reason=reason,
                                           force=recovery.force or capacity_failure,
                                           calibration=calibration, prompt=prompt, **extra)
        except BaseException as failure:
            object.__setattr__(params, "provider_history_messages", previous)
            if isinstance(failure, ConversationCompactError) and failure.code == "COMPACT_BUDGET_EXCEEDED":
                return False
            raise
    elif not capacity_failure and not recovery.force and 0 <= before < ceiling:
        object.__setattr__(params, "compact_degradation_latched", True)
        object.__setattr__(params, "compact_degradation_reason", reason)
        object.__setattr__(params, "compact_degraded_baseline_tokens", before)
        logging.getLogger(__name__).warning("compact preflight degraded; active turn continues", extra={
            "compact_degraded": True, "compact_fallback_level": "local_trim",
            "compact_degraded_level": 1, "reason": reason, "before_tokens": before,
            "compact_authority": COMPACT_AUTHORITY_TURN_LOCAL, "original_reason_code": reason,
            "commit_authority": COMPACT_AUTHORITY_TURN_LOCAL,
        })
    else:
        object.__setattr__(params, "provider_history_messages", previous)
        return False
    recovery.degraded = True
    recovery.degraded_capacity = exc.capacity if capacity_failure else None
    recovery.degraded_recovery_facts = (_recovery_failure(recovery, params, before_tokens, exc).recovery_facts
                                      if capacity_failure else None)
    recovery.resolved_input = replace(frozen, provider_history_messages=tuple(restored),
        compact_degradation_stubs=tuple((getattr(params, "compact_degradation_stubs", None) or {}).items()))
    return True



def _recovery_budget_facts(recovery, params, before_tokens, *, committed=False):
    """冻结本次恢复的原始预算，供提交前失败和已提交后的重传回执共用。"""
    from ..backends.tool_ir import ToolResult

    policy = recovery.source.policy
    window = policy.context_window_tokens
    physical = model_request_input_ceiling(recovery.agent, window)
    requested_output = getattr(recovery.agent.backend, "max_tokens", None)
    return CompactRecoveryFacts(
        current_tokens=calibrated_compact_request_tokens(before_tokens, getattr(recovery, "calibration", None)),
        trigger_tokens=policy.trigger_tokens, recovery_target_tokens=policy.recovery_target_tokens,
        context_window_tokens=window, physical_input_ceiling_tokens=physical,
        known_output_reserve_tokens=window - physical,
        requested_output_tokens=requested_output if type(requested_output) is int and requested_output >= 0 else None,
        prior_tool_results=sum(isinstance(item, ToolResult) for item in params.tool_ir_history),
        pressure_forced=bool(recovery.force), compact_committed=committed,
    )


def _recovery_failure(recovery, params, before_tokens: int, exc: Exception) -> ConversationCompactError:
    """结构化预算沿原异常报告传播；只描述本次未发送，不抹掉已经发生的工具执行。"""
    code = compact_exception_code(exc)
    capacity = exc.capacity if isinstance(exc, ConversationCompactError) else None
    facts = _recovery_budget_facts(recovery, params, before_tokens)
    window, physical = facts.context_window_tokens, facts.physical_input_ceiling_tokens
    if code == "COMPACT_CANDIDATE_TOO_LARGE":
        candidate = str(capacity.candidate_tokens) if isinstance(capacity, CompactCapacityFacts) else "未知"
        if not isinstance(capacity, CompactCapacityFacts):
            action = "下一步：先核实完整候选计量，禁止原样重试。"
        elif capacity.candidate_tokens >= physical:
            action = ("下一步：候选也超物理输入门，拆小后续工作片或选择确实更大窗口的模型；"
                      "不要虚增 model_context_window_tokens，也不能仅提高触发线。")
        else:
            action = ("下一步：管理员调整 memory_compact_auto_trigger_max_tokens 与 memory_compact_trigger_percent，"
                      f"使生效门>{candidate}且不超过物理输入上限；禁止原样重试。")
        message = (f"{code}：候选{candidate}未低于输入门；本次未提交/未发送，旧工具不重放。"
                   f"{action}tokens 当前{facts.current_tokens}/触发{facts.trigger_tokens}/恢复{facts.recovery_target_tokens}，"
                   f"窗口{window}/已知输出预留{facts.known_output_reserve_tokens}/输入上限{physical}；"
                   "物理余量不覆盖用户阈值。")
    elif isinstance(exc, CompactAttemptExhausted):
        message = (f"{code}：{exc} 本次业务请求未发送，已消费工具保留且不重放。"
                   f"原请求为 {facts.current_tokens} tokens，输入上限 {physical} tokens。"
                   "请缩小后续工作片、选择更大窗口或检查摘要服务后，从原检查点继续。")
    else:
        message = (f"压缩未提交：{code}（{type(exc).__name__}）；"
                   "本次业务请求未发送，已消费工具保留且不重放；请按具体原因修正后再继续")
    error = ConversationCompactError(
        message, code=code, capacity=capacity, recovery_facts=facts,
        fixed_floor_proof=exc.fixed_floor_proof if isinstance(exc, ConversationCompactError) else None,
    )
    if isinstance(exc, CompactAttemptExhausted):
        error.attempt_facts = exc.attempt_facts
    return error


def _matching_recovery_floor(recovery, params, frozen):
    from ..conversation.compact import _compact_request_input_ceiling
    from ..conversation.compact_guard import matching_floor_proof, stored_fixed_floor_proof
    from ..conversation.compact_headroom import fixed_floor_surface_key

    proof = stored_fixed_floor_proof(recovery.source.thread)
    if proof is None:
        return None
    projection = bind_native_request_wire(recovery.agent, params, project_tool_loop_request(frozen))
    scope_key = native_compact_scope_key(recovery.agent, params, projection)
    surface = fixed_floor_surface_key(recovery.source.thread, scope_key, recovery.calibration)
    ceiling = _compact_request_input_ceiling(recovery.agent, recovery.source.policy)
    return proof if matching_floor_proof(proof, surface_key=surface, ceiling=ceiling) else None


# LLM: 宿主边界唯一的观测冻结点：按冻结请求的完整投影算稳定表面指纹（与预检 request_projection_surface_fingerprint
#   同源），再按 fingerprint/代次取可用观测。只在 select 里调用一次；投影未知时不冻结（None），后续按原始口径。
# 函数用途: 在冻结完整请求后取得本次恢复适用的校准事实。
def _frozen_recovery_calibration(agent, params, frozen) -> CompactRequestCalibration | None:
    projection = bind_native_request_wire(agent, params, project_tool_loop_request(frozen))
    if projection.status != "ready":
        return None
    return frozen_compact_request_calibration(
        agent, params, context_surface_fingerprint=request_projection_surface_fingerprint(agent, projection),
    )


# LLM: 提交后的观测处理：有冻结校准时把已接受候选（原始投影 → 校准值）改写成本轮基线，让同轮下一次真实预检与
#   接受基准一致；采用新工具表后须使用新表面的 fingerprint。没有校准或改写不成立时沿原合同清掉本轮观测。派生基线不持久化。
# 函数用途: 压缩提交后更新本轮供应商观测，避免刚接受的候选被另一口径立刻再压一次。
def _rebase_recovery_observation(
    material, calibration, raw_tokens: int, *, context_surface_fingerprint: str | None = None,
) -> None:
    rebased = rebase_provider_context_observation(
        material.params, calibration=calibration, raw_estimated_tokens=raw_tokens,
        calibrated_tokens=calibrated_compact_request_tokens(raw_tokens, calibration),
        context_surface_fingerprint=context_surface_fingerprint,
    )
    if not rebased:
        invalidate_provider_context_observation(material.params)


# LLM: 两个恢复入口的候选计量共用：默认按完整投影 + 已知媒体预留计量（原请求视图由调用方传入解绑前大小），并附上
#   候选实际发送材料里的原生 IR（sent_retained_ir 口径）；这份 IR 只供失败诊断，不参与接受门或提交。
# 函数用途: 把一个候选材料包装成计量结果，同时交回它实际要发送的保留 IR。
def _candidate_projection(agent, material, tokens: int | None = None) -> ConversationCompactProjection:
    if tokens is None:
        material = replace(material, projection=bind_native_request_wire(agent, material.params, material.projection))
        tokens, _ = projected_model_context_components(material.projection, media_token_reserve=media_token_reserve())
    return ConversationCompactProjection(
        tokens, material, retained_ir_history=sent_retained_ir(material.params.tool_ir_history),
        wire_view=material.projection.wire_view, wire_params=material.params,
        wire_scope_key=native_compact_scope_key(agent, material.params, material.projection),
    )


# LLM: 活动回合入口的“只计量、不提交”入口：同一宿主投影空摘要、无保留工具/IR 的完整请求，只交回计量与不可提交占位；
#   compact_carried_active_turn_archive 只在候选真被输入上限拒绝、要留下容量诊断时调用一次。
# 函数用途: 为活动回合压缩生成固定开销的实测回调；recovery 是恢复宿主本身，params/frozen 是同次冻结输入。
#   交接字符上限与候选投影取自同一 semantic_summary_config，保证两者按同一口径替换工具交接。
def _active_fixed_projector(recovery, params, frozen):
    from ..memory_archive.compact_semantic_summary import semantic_summary_config

    source, max_chars = recovery.source, semantic_summary_config(recovery.agent).max_input_chars

    # LLM: 预计代次由活动压缩链按真实 binding 给出；只读冻结值，不写状态。
    # 函数用途: 按预计代次实测一次“空摘要、无保留”的完整请求。
    def measure(generation: int, *, active_loaded_tool_names=None) -> ConversationCompactProjection:
        material = recovery.project_active_candidate(params, frozen, "", (), generation)
        if active_loaded_tool_names is not None:
            material = _apply_tool_table_to_material(
                recovery.agent, material,
                baseline=getattr(source.thread, "loaded_tool_names", ()) or (),
                committed=active_loaded_tool_names,
            )
        view = ConversationCompactView(
            source.thread.thread_id, generation, "", (), {}, {}, source.policy.trigger_tokens, True,
            retained_tool_records=(), retained_ir_history=(), measure_only=True,
            active_loaded_tool_names=active_loaded_tool_names,
        )
        measured = _measure_only_projection(recovery.agent, material, view, max_chars)
        return replace(measured, effective_loaded_tool_names_applied=True) if active_loaded_tool_names is not None else measured

    return measure


# 只计量投影交回的材料占位：不是 CompactRecoveryMaterial，提交路径按类型核验会直接拒绝，不能冒充候选材料。
_MEASURE_ONLY_MATERIAL = ("compact_measure_only",)


# LLM: 失败诊断专用：在宿主已投影的空摘要材料上，按视图替换工具交接（measure_only 放宽空摘要），再按与候选同一
#   口径（完整投影 + 已知媒体预留）计量；不经过候选替换入口、不参与接受门，交回的只有计量和不可提交的占位。
# 函数用途: 计量“空摘要、无保留”那一版完整请求的 token 数，作为压缩失败时的实测固定开销。
def _measure_only_projection(agent, material, view, max_chars) -> ConversationCompactProjection:
    params, prepared = material.params, material.request_input
    if view.retained_tool_records is not None:
        from .compact_active_projection import replace_recovery_active_tools

        params, prepared = replace_recovery_active_tools(
            params, prepared, compact_context=params.compact_context, retained_records=view.retained_tool_records,
            max_chars=max_chars, retained_ir_history=view.retained_ir_history, measure_only=True,
        )
    from ..memory_archive import estimate_tokens

    projection = bind_native_request_wire(agent, params, project_tool_loop_request(prepared))
    if projection.status != "ready":
        raise ConversationCompactError("固定开销投影未知", code="COMPACT_REQUEST_PROJECTION_UNKNOWN")
    tokens, _ = projected_model_context_components(projection, media_token_reserve=media_token_reserve())
    wire = projection.wire_view
    # 原 estimator 的 JSON 长度和顶层开销单调增加。只证明候选都含有的固定工具子集，
    # 空摘要产生的其它消息、包装与服务端压缩项只作为诊断计量。
    fixed_tool_tokens = estimate_tokens({"tools": list(wire.tools)}) if wire is not None and wire.tools else None
    return ConversationCompactProjection(tokens, _MEASURE_ONLY_MATERIAL, wire_view=wire,
                                         fixed_tool_tokens=fixed_tool_tokens)


# LLM: 与 _automatic_noop 同一口径（完整冻结投影 + 已知媒体预留）量完整旧请求；只在决定摘要后、解绑历史前调用一次，
#   结果只写 checkpoint/进度的“压缩前”大小，不参与是否压缩的判定。投影未知时按原结构化错误拒绝。
# 函数用途: 返回压缩前完整请求的估算 token 数，供强制与自动两条恢复路径共用。
def _full_request_tokens(agent: object, frozen: ToolLoopRequestInput, *, params=None) -> int:
    projection = bind_native_request_wire(agent, params, project_tool_loop_request(frozen))
    if projection.status != "ready":
        raise ConversationCompactError("完整请求投影未知", code="COMPACT_REQUEST_PROJECTION_UNKNOWN")
    tokens, _ = projected_model_context_components(projection, media_token_reserve=media_token_reserve())
    return tokens


# LLM: 只在卸掉历史前调用一次：材料全部取自同一冻结输入及其完整投影（system/工具与真实发送一致），不重跑准备；
#   投影不完整时返回 None，回合中归档摘要退回独立请求。返回对象只交给本次摘要，不进候选、不持久化。
# 函数用途: 为回合中归档摘要冻结主请求的缓存前缀材料（提示、之前历史、当前回合 IR、工具、system 指令）。
def _active_turn_cache_fork(prompt: str, frozen: ToolLoopRequestInput):
    from ..conversation.active_turn_compact import ActiveTurnCacheFork

    projection = project_tool_loop_request(frozen)
    if projection.status != "ready" or projection.tools is None or projection.system_instruction is None:
        return None
    return ActiveTurnCacheFork(
        provider_prompt=prompt, provider_history_messages=tuple(frozen.provider_history_messages or ()),
        tool_ir_history=tuple(frozen.tool_ir_history or ()), tools=tuple(projection.tools),
        system_instruction=projection.system_instruction,
    )


# LLM: 摘要继续沿原 provider surface，但只消费此次已准备的 system/schema/展示；不得重跑 Registry、推荐或 PromptBuilder。
# 函数用途: 从完整恢复输入派生摘要缓存面，保留原推荐分段，不把摘要面误当作业务容量证明。
def _summary_surface(prepared: ToolLoopRequestInput) -> ConversationCompactProviderSurface:
    layout = prompt_cache_layout(render_prepared_prompt(prepared.prompt_input))
    return ConversationCompactProviderSurface(
        layout.stable_prefix, prepared.native_tools, prepared.system_instruction,
        tuple(section for section in layout.volatile_sections if section[0] == "prompt.tool_recommendations"),
        stable_user_prefix=layout.stable_user_prefix,
    )


# LLM: 注入索引由宿主提供；历史种子接管摘要时移除旧applied_compact IR，参数与冻结输入同时更新，不依赖工具分区。
# 合同：候选参数与原参数共享同一个 tool_context 列表（dataclasses.replace 只替换下列字段），提交后写入任一份的
# 插话或修复提示对另一份可见；改为复制前须先迁移 test_compact_recovery_release 里的合同测试。
# 函数用途: 将一个摘要候选投影成同次请求的参数和冻结输入，供各宿主统一计量后发送。
def replace_recovery_history(params, frozen, *, history_seed, injection: str, injection_index: int, compact_context):
    from ..backends.tool_ir import CompactionSummary

    injections, fragments = list(params.runtime_injections), list(frozen.prompt_input.injection_fragments)
    if injection_index < 0 or injection_index >= len(injections) or injection_index >= len(fragments):
        raise ConversationCompactError("恢复注入位置未知", code="COMPACT_REQUEST_PROJECTION_UNKNOWN")
    injections[injection_index] = replace_runtime_injection_text(injections[injection_index], injection)
    fragments[injection_index] = replace_runtime_injection_text(fragments[injection_index], injection)
    history = tuple(item for item in frozen.tool_ir_history if not (
        history_seed is not None and isinstance(item, CompactionSummary) and item.source == "applied_compact"
    ))
    candidate_params = replace(params, conversation_history_seed=history_seed, compact_context=compact_context,
                               runtime_injections=injections, live_archive_state=deepcopy(params.live_archive_state),
                               tool_ir_history=deepcopy(list(history)))
    candidate_params = replace(candidate_params, provider_history_messages=_native_provider_history_messages(candidate_params))
    prepared = replace(frozen, prompt_input=replace(frozen.prompt_input, injection_fragments=tuple(fragments)),
                       provider_history_messages=tuple(candidate_params.provider_history_messages),
                       conversation_state=conversation_runtime_state_section(candidate_params), tool_ir_history=history)
    return candidate_params, prepared


# LLM: 候选仅替换摘要文本和证据，原base/coverage直到CAS后才能推进；不读Store或把未提交候选当权威。
# 函数用途: 给各宿主的纯候选投影统一更新请求内摘要载体。
def project_recovery_compact_context(context, view):
    if context is None:
        return None
    if context.thread_id != view.thread_id:
        raise ConversationCompactError("恢复摘要线程不一致", code="COMPACT_SOURCE_CHANGED")
    if not view.is_candidate:
        return context
    return replace(context, view=replace(context.view, summary=view.summary,
        operation_evidence=deepcopy(view.operation_evidence), generation=view.compact_generation,
        provider_compaction=dict(view.provider_compaction)))


# LLM: 活动回合候选的上下文唯一出处：三个宿主投影器与恢复宿主的 expected 校验都从这里取，摘要、代次和本候选的服务端压缩记录
#   一起换；记录为空就是文字摘要候选（空字典），不能沿用 application.view 里上一代的记录。
# 函数用途: 把本次活动候选（摘要文本、预计代次、服务端压缩记录）套到已应用的压缩上下文上。
def active_candidate_compact_context(application, *, summary, generation, provider_compaction=None):
    return replace(application, view=replace(
        application.view, summary=summary, generation=generation, provider_compaction=dict(provider_compaction or {}),
    ))


# LLM: 在不改变调用方共享 live_archive_state 的前提下，按选定工具表重算材料里的原生工具 schema、tool_choice 与完整投影。
# 函数用途: 供恢复候选预演在锁外按选定有效工具表重测完整请求。
def _apply_tool_table_to_material(agent, material, *, baseline, committed):
    from ..conversation.tool_discovery import adopt_committed_loop_tool_names
    from .native_tool_protocol import model_turn_tool_choice, resolve_native_tools

    params = material.params
    state = getattr(params, "live_archive_state", None)
    copied_state = dict(state) if isinstance(state, dict) else {}
    memo = getattr(params, "_native_tools_memo", None)
    preview_params = (
        replace(params, live_archive_state=copied_state, _native_tools_memo={})
        if isinstance(memo, dict)
        else replace(params, live_archive_state=copied_state)
    )
    names = adopt_committed_loop_tool_names(preview_params, baseline=baseline, committed=committed)
    if names is None:
        return material
    updated_params = replace(preview_params, loaded_tool_names=names)
    if material.request_input is None or agent is None:
        return replace(material, params=updated_params)
    tools = resolve_native_tools(agent, updated_params)
    tool_choice = model_turn_tool_choice(updated_params, tools)
    prepared = replace(material.request_input, native_tools=tuple(tools or ()), tool_choice=tool_choice)
    projection = project_tool_loop_request(prepared)
    if projection.status != "ready":
        raise ConversationCompactError("完整恢复投影未知", code="COMPACT_REQUEST_PROJECTION_UNKNOWN")
    return replace(material, params=updated_params, request_input=prepared, projection=projection)


# LLM: 仅在本次 Compact CAS 成功后调用，与轮内 native 提交同一采用规则（tool_discovery.adopt_committed_loop_tool_names）：
#   线程表没变且运行表不缺可用项时原样返回；否则运行中请求跟随提交表（并入须在本轮快照授权内），
#   本回合归档调用过、本回合新发现或基线外独有的名字保留。候选参数是冻结 dataclass：loaded_tool_names 经 replace 换成
#   新容器（共享原容器不就地改写），loaded_tool_order 与既有写法一样改本回合共享 state；快照、allowed_tools 与授权不变，
#   被删名仍可 tool_search 找回。
# 函数用途: 让运行中的回合在同一 Compact 提交边界采用提交后的工具表，避免请求与线程分叉、同一回合内因工具 schema 反复压缩。
def _adopt_committed_tool_pruning(material, source, result, *, agent=None):
    from ..conversation.tool_discovery import adopt_committed_loop_tool_names

    names = adopt_committed_loop_tool_names(
        material.params, baseline=getattr(source.thread, "loaded_tool_names", ()) or (),
        committed=getattr(result.thread, "loaded_tool_names", ()) or (),
    )
    if names is None:
        return material
    params = replace(material.params, loaded_tool_names=names)
    if agent is None or material.request_input is None:
        return replace(material, params=params)
    from .native_tool_protocol import model_turn_tool_choice, resolve_native_tools

    memo = getattr(params, "_native_tools_memo", None)
    if isinstance(memo, dict):
        params = replace(params, _native_tools_memo={})
    tools = resolve_native_tools(agent, params)
    tool_choice = model_turn_tool_choice(params, tools)
    prepared = replace(material.request_input, native_tools=tuple(tools or ()), tool_choice=tool_choice)
    projection = project_tool_loop_request(prepared)
    if projection.status != "ready":
        raise ConversationCompactError("完整恢复投影未知", code="COMPACT_REQUEST_PROJECTION_UNKNOWN")
    return replace(material, params=params, request_input=prepared, projection=projection)


# LLM: 只读取获胜CAS返回的head，不load更新后的别人的thread；补齐真实checkpoint与coverage，不改变已验payload。
# 函数用途: 提交成功后把候选参数和宿主状态中的临时base换成实际生效视图。
def _committed_recovery_material(agent, source, result, material):
    from ..conversation.compact_remote import provider_compaction_content
    from ..conversation.compact_summary_view import resolve_compact_summary_view

    context = source.compact_context
    if context is None:
        return material
    view = resolve_compact_summary_view(agent, result.thread, context.scope)
    candidate = getattr(material.params, "compact_context", None)
    # 候选上下文必须已经带着本代的服务端压缩记录：已物化的 provider_history_messages 按它发压缩项，提交后不再重算。
    if (candidate is None or candidate.scope != context.scope or candidate.thread_id != context.thread_id
            or candidate.view.summary != view.summary or candidate.view.operation_evidence != view.operation_evidence
            or view.checkpoint_id != result.thread.compact_checkpoint_id
            or provider_compaction_content(candidate.view.provider_compaction)
            != provider_compaction_content(view.provider_compaction)):
        raise ConversationCompactError("提交后摘要与恢复请求不一致", code="COMPACT_REQUEST_PROJECTION_CHANGED")
    applied = replace(context, view=view)
    params = replace(material.params, compact_context=applied)
    host_state = replace(material.host_state, compact_context=applied)
    return replace(material, params=params, host_state=host_state)


# LLM: 只判断本请求可见的归档记录或冻结原生工具往返是否存在，不证明身份、不读文件；用于区分"无来源"与"来源身份不可证明"。
# 函数用途: 强制恢复找不到可压工具来源时，判断是确实没有工具记录，还是记录存在但身份无法证明。
def _recovery_tool_records_present(agent, source, params, frozen) -> bool:
    from ..backends.tool_ir import AssistantTurn, ToolResult
    from ..conversation.active_turn_compact import model_visible_active_turn_tool_calls

    visible = model_visible_active_turn_tool_calls(
        agent, params.task_attributes, list(params.archive_tool_calls), compact_context=source.compact_context,
    )
    return bool(visible) or any(isinstance(item, (AssistantTurn, ToolResult)) for item in frozen.tool_ir_history)


# LLM: 从本请求已应用view可见归档及冻结IR选择来源；分区不读文件、不生成摘要，不与别的scope覆盖混合。
# 函数用途: 给活动或混合恢复提供一次工具分区，未知身份和未配对原生记录保持在保留区。
def _recovery_tool_source(agent, source, params, frozen):
    from ..conversation.active_turn_compact import model_visible_active_turn_tool_calls
    from .compact_tool_partition import partition_recovery_tool_source

    if source.compact_context is None:
        raise ConversationCompactError("联合恢复缺少应用视图", code="COMPACT_SOURCE_CHANGED")
    visible = model_visible_active_turn_tool_calls(
        agent, params.task_attributes, list(params.archive_tool_calls), compact_context=source.compact_context,
    )
    return partition_recovery_tool_source(
        visible, frozen.tool_ir_history, covered_tool_refs=source.compact_context.view.source_tool_refs,
    )



# LLM: 宿主先投影候选历史；显式保留工具集再替换同次冻结交接，计量和发送只使用完成两种替换后的同一材料。
# 函数用途: 统一三宿主的联合来源候选，保留控制/媒体/指导，未知IR不能降级成只压聊天。
def _project_mixed_recovery_material(material, view, max_chars):
    if view.retained_tool_records is None:
        return material
    from .compact_active_projection import replace_recovery_active_tools

    params, prepared = replace_recovery_active_tools(
        material.params, material.request_input, compact_context=material.params.compact_context,
        retained_records=view.retained_tool_records, max_chars=max_chars,
        retained_ir_history=view.retained_ir_history,
    )
    return replace(material, params=params, request_input=prepared, projection=project_tool_loop_request(prepared))


# LLM: 解绑前绑定实际主input；必超容量时不发布整份前缀并原样保留tool_source，原完整请求精确门/CAS/取消不变。
# 函数用途: 为恢复构造可容纳的连续前缀面；拒用优化后旧历史能随原解绑释放，不在摘要栈里继续驻留。
def _transcript_summary_surface(recovery, frozen, tool_source):
    from .compact_transcript_prefix import (
        TranscriptPrefixSelection,
        capture_transcript_prefix,
        declared_transcript_prefix_media_decision,
        transcript_prefix_exceeds_capacity,
    )

    surface = _summary_surface(frozen)
    if not recovery.source.messages:
        return surface, tool_source
    selected = TranscriptPrefixSelection(recovery.render_params, tool_source)
    prefix = capture_transcript_prefix(frozen, recovery.source, selected)
    media_decision = declared_transcript_prefix_media_decision(recovery.agent, prefix)
    if media_decision is not None:
        return replace(surface, media_decision=media_decision), tool_source
    if transcript_prefix_exceeds_capacity(recovery.agent, surface, prefix, getattr(recovery, "calibration", None)):
        return surface, tool_source
    # 连续缓存前缀不能越过保留事实，但不能因此撤掉完整工具来源；
    # 非联合前缀由摘要器在缓存前缀之后附加同次已证明的工具材料。
    return replace(surface, transcript_prefix=prefix), tool_source
