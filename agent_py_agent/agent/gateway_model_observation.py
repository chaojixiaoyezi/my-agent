# LLM: Gateway 只在准确车道后请求一次建议；off 保持排队前原冻结，apply 仅在完整首请求和发送 CAS 验证后采用。
# 模块用途: 绑定默认关闭的模型建议与原请求安全点；延迟Compact沿同一作用域运行，不重新决策或授予恢复权限。
from __future__ import annotations

import hashlib
import logging
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import partial
from types import SimpleNamespace

from .backends.decision_protocol import decision_json
from .backends.errors import ProviderTimeoutError, ProviderTransientError
from .backends.provider_backoff import (
    current_provider_retry_scope,
    provider_gateway_retry_active,
    provider_retry_plan,
)
from .command_catalog import system_slash_command_name
from .common.cancellation import ToolCancelled
from .contracts.idempotency import operation_id
from .conversation import decision_service
from .conversation.background_supply_backoff import (
    alternate_supply_routes,
    foreground_outage,
    is_supply_outage,
)
from .conversation.channels import LOCAL_PRIVATE_CHANNELS
from .conversation.decision_reach_counts import (
    CALLED,
    counted_material,
    note_decision_reach,
    stage_miss_reason,
)
from .conversation.decision_selection_cadence import (
    SELECTION_CADENCE_STRUCTURE_CHANGE,
    STRUCTURE_UNCHANGED,
    SelectionStructureMemo,
    selection_cadence_from_read,
    selection_structure,
    selection_structure_unchanged,
)
from .gateway_parts.request_binding import (
    MODEL_OBSERVATION_KEY,
    GatewayActiveTurnTransition,
    GatewayModelObservationWriter,
    gateway_request_is_active_turn_recovery,
)
from .settings.decision_settings_projection import decision_point_mode_from_read
from .settings.defaults import context_window_or_default
from .settings.model_profiles import (
    ModelProfileError,
    SelectedModelRead,
    execute_model_profile_operation,
    model_catalog_generation,
    selected_model_config,
)
from .settings.model_scope import (
    activate_model_dependencies,
    current_model_selection,
    model_dependencies_scope,
    model_selection_snapshot,
    prepare_model_dependencies,
)
from .settings.thread_model_selection import _require_owner

_RETAIN_CHOICES = {
    "retain_original": "沿用当前冻结模型。", "need_data": "缺少作出建议的资料。",
    "not_needed": "不需要额外选择模型。", "no_match": "目录没有适合项。", "abstain": "无法可靠判断。",
}
# 观察与采用两种模式的问题说明共用这句：用途标签只作语义匹配参考。
_USAGE_TAGS_NOTE = "部分候选带用户填写的用途标签 usage_tags，可用来判断候选与本任务的语义匹配，但不是能力或容量证明。"
# 采用模式的问题说明：容量、工具与版本由宿主客观核对，未通过就保持原模型，所以请按任务的语义需要挑最合适的候选。
_APPLY_INSTRUCTIONS = (
    "根据当前任务对已授权目录提出一项模型建议。宿主会在完整首请求准备后独立核对容量、工具和版本，"
    "只有客观验证通过才自动采用，未通过就保持原模型；因此请按任务的语义需要挑选最合适的候选，"
    "不必因为容量或工具尚未验证而回避更合适的候选。input_modalities 是按结构化附件事实预先过滤的显式能力声明；"
    "候选的模型名和声明窗口只是声明，不是能力证明。"
    + _USAGE_TAGS_NOTE + "当前模型同样合适时选 retain_original，资料不足选 need_data。"
)


# 每个候选都相同的两项声明只在请求里写一次（state.candidate_facts），不逐个候选重复
_CANDIDATE_FACTS = {"capacity_status": "unknown_until_full_request_projection", "tool_support": "unknown_until_original_probe"}


# LLM: 只引用原目录的当前可访问生成模型，字段白名单不含端点、凭据或价格；不探针、不迁移、不保存选择。
#   用户填写了用途标签才带上 usage_tags，作为语义参考；input_modalities 是宿主按附件事实使用的能力声明。
#   容量与工具支持"尚未核对"对所有候选相同，统一放在 state.candidate_facts，不逐个候选重复。
# 函数用途: 准备本次观察的公开模型候选，窗口是配置声明，不代表完整输入能容纳。
def _candidates(agent: object, deadline: float) -> dict:
    public = execute_model_profile_operation(agent, "list", {})
    result = {}
    for row in public["profiles"]:
        if time.monotonic() >= deadline:
            raise TimeoutError("模型观察准备已到期")
        if row["id"] == "default" or not row.get("available") or "agentic" not in row.get("available_for", ()):
            continue
        result[row["id"]] = {
            "model_name": row["model_name"], "model_backend": row["model_backend"],
            "declared_context_window_tokens": row["model_context_window_tokens"],
            "input_modalities": list(row.get("input_modalities") or ()),
            **({"usage_tags": list(row["usage_tags"])} if row.get("usage_tags") else {}),
        }
    return result


# LLM: Gateway 当前附件来自入口已校验的 input_media；缺字段等于本轮无附件，坏结构保持 unknown，旧历史仍在采用时复核。
# 函数用途: 用共享判定过滤当前请求明确不支持 image/video 的候选，不读取 prompt 或附件文件。
def _request_modality_filter(context: object, candidates: dict) -> object:
    from .agent_core.tool_request_projection import (
        ToolLoopRequestInput,
        filter_model_candidates_by_input_modality,
    )
    from .backends.tool_ir import UserTurn

    media = context.request.get("input_media", ())
    refs = () if media is None else tuple(media) if isinstance(media, (list, tuple)) else (media,)
    prepared = ToolLoopRequestInput(tool_ir_history=(UserTurn("", media=refs),), provider_history_messages=())
    declared = {profile_id: row.get("input_modalities") or () for profile_id, row in candidates.items()}
    return filter_model_candidates_by_input_modality(prepared, declared)


# LLM: apply 模式先冻结候选目录代次（采用只能落在冻结的代次上），observe 只读当前目录；不探针、不保存选择。
# 函数用途: 准备本次模型观察的候选与可采用代次，供 _decide 使用。
def _prepared_candidates(agent: object, mode: str, deadline: float) -> tuple[dict, dict]:
    candidates = _candidates(agent, deadline)
    if mode != "apply":
        return candidates, {}
    from .gateway_model_adoption import freeze_selection_candidates

    return freeze_selection_candidates(agent, candidates, deadline)


# LLM: J11 模态过滤只按结构化附件事实与档案 input_modalities 判定；事实未知或全无适用候选时记到达原因，
#   返回“保留原模型”的结果由调用方直接返回。候选与可采用代次按同一允许集合裁剪，采用只能落在 Jev 见过的候选上。
# 函数用途: 按本轮输入模态过滤候选，返回（候选, 代次, 模态提示, 提前结束时的保留结果或 None）。
def _filter_by_modality(context: object, candidates: dict, generations: dict) -> tuple[dict, dict, dict, dict | None]:
    modality_filter = _request_modality_filter(context, candidates)
    hint = modality_filter.as_dict()
    if modality_filter.status == "unknown" or not modality_filter.applicable_profile_ids:
        note_decision_reach(context.agent, "model_selection", modality_filter.reason_code)
        return candidates, generations, hint, {"status": "retained", "reason": modality_filter.reason_code,
                                               "adopted": False, "input_modality_filter": hint}
    allowed = set(modality_filter.applicable_profile_ids)
    return ({key: row for key, row in candidates.items() if key in allowed},
            {key: row for key, row in generations.items() if key in allowed}, hint, None)


# LLM: 只截头部、不改写；截断与否写进 input_completeness，不能把截断后的材料冒充完整输入。limit<=0 表示不截断。
# 函数用途: 按字符上限截取一段材料，并返回它的完整性标注。
def _bounded_text(value: str, limit: int) -> tuple[str, dict]:
    if limit <= 0 or len(value) <= limit:
        return value, {"status": "complete", "chars": len(value)}
    return value[:limit], {"status": "truncated", "chars": len(value), "kept_chars": limit}


# 选模型点位两份材料的字符上限（值与原参数一致；参数减量降为读取点旁的内部常量，不再是用户参数）。
# 只截开头，截断与否仍如实写进 input_completeness。
MODEL_SELECTION_PROMPT_MAX_CHARS = 4000
# 选模型摘要的最大字符数；摘要太长会挤占发送载荷。
MODEL_SELECTION_SUMMARY_MAX_CHARS = 1500


# LLM: 原提示和原摘要仅供语义判断；完整历史、system/native schemas、图像及真实输出预留尚未准备，必须明确未知。
#   只删材料：摘要只带语义部分（去掉原文锚点段），摘要与当前消息按主配置字符上限截头，截断如实标注；候选公共声明只写一次。
# 函数用途: 描述这一新主请求和当前冻结模型，不把不完整输入伪装成可自动切换的容量证明。
def _observation_input(context: object, thread: object, captured: SelectedModelRead, candidates: dict) -> tuple[dict, dict]:
    from .conversation.compact_landmarks import semantic_summary_text

    config = context.agent.config
    prompt, prompt_fact = _bounded_text(str(context.request.get("prompt") or context.request.get("goal") or "").strip(),
                                        MODEL_SELECTION_PROMPT_MAX_CHARS)
    summary, summary_fact = _bounded_text(semantic_summary_text(thread.summary),
                                          MODEL_SELECTION_SUMMARY_MAX_CHARS)
    state = {
        "prompt": prompt,
        "conversation_summary": summary,
        "candidate_facts": dict(_CANDIDATE_FACTS),
        "current_model": {"profile_id": captured.profile_id, "model_name": config.model_name,
                          "model_backend": config.model_backend, "context_window_tokens": context_window_or_default(config)},
        "observed_thread_selection": {"profile_id": thread.model_profile_id, "revision": thread.model_selection_revision},
        "input_completeness": {"prompt": prompt_fact, "conversation_summary": {**summary_fact, "landmarks": "omitted"},
                               "full_history": "unknown", "system_and_native_schemas": "unknown",
                               "multimodal_inputs": "unknown", "output_and_reasoning_reserve": "unknown"},
    }
    questions = {"model": {"type": "choice", "instructions": (
        "根据当前任务对已授权目录提出一项模型建议。本次只观察，宿主保持原模型。"
        "input_modalities 已按本轮结构化附件过滤；不能把模型名或窗口当成能力、完整容量或授权证明；"
        "资料不足可选择 need_data。"
        + _USAGE_TAGS_NOTE
    ), "criteria": {**candidates, **_RETAIN_CHOICES}}}
    return state, questions


# LLM: 材料只由 _observation_input、候选摘要和无正文的模态过滤提示组成；超限时 decision_json 抛 DecisionInputError，
#   由调用方的 counted_material 记 bad_material 后原样上抛，走原普通失败回退。
# 函数用途: 生成一次观察的 state、题目与候选版本值。
def _material(context: object, thread: object, captured: SelectedModelRead, selection: tuple[dict, dict]) -> tuple[dict, dict, str]:
    candidates, modality_filter = selection
    state, questions = _observation_input(context, thread, captured, candidates)
    state["input_modality_filter"] = modality_filter
    state["input_completeness"]["multimodal_inputs"] = "structured_current_input_only"
    decision_json({"state": state, "questions": questions})
    revision = hashlib.sha256(decision_json({"candidates": candidates, "input_modality_filter": modality_filter})).hexdigest()
    return state, questions, revision


# LLM: 只接收原 service 已验回执的单题结构，错误不会改称无需选择；输出不是后续自动采用凭据。
# 函数用途: 将本次建议变成安全的编号与状态，原始正文、概率和配置不写入队列记录。
def _observation_result(outcome: decision_service.DecisionOutcome, candidates: dict) -> dict:
    if outcome.status != "success" or outcome.response is None:
        return {"status": outcome.status, "reason": outcome.reason}
    answer = next((item for item in outcome.response.answers if item.question_id == "model"), None)
    if (answer is None or answer.error_code or answer.kind != "choice"
            or not isinstance(answer.value, str) or answer.value not in {*candidates, *_RETAIN_CHOICES}):
        return {"status": "error", "reason": "invalid_answer"}
    return {"status": "observed", "choice": answer.value, "adoption_eligibility": "not_evaluated"}


# LLM: 只由原Gateway创建；观察marker和延迟Compact分别守原权威，Compact不借模型建议资格，也不得触发第二次决策。
# 类用途: 连接一次模型观察、可选采用和已绑定请求的压缩恢复，采用仍经原最终发送门。
@dataclass
class GatewayModelObservation:
    context: object
    captured: SelectedModelRead | None
    claim: object
    called: bool = False
    params: object | None = field(default=None, repr=False)
    writer: object | None = field(default=None, repr=False)
    adoption: object | None = field(default=None, repr=False)
    compact_recovery: object | None = field(default=None, repr=False)
    supply: object | None = field(default=None, repr=False)

    # LLM: 宿主钩子只在原 Gateway 请求内存作用域存在；依赖退出晚于 Compact/收尾，任何异常均由原 caller 清理。
    # 函数用途: 包住本次执行并向原 core 暴露安全点，关闭时不读取任何额外状态。
    @contextmanager
    def scope(self):
        from .model_request_selection import model_request_selection_scope

        with model_request_selection_scope(self):
            try:
                yield
            finally:
                if self.adoption is not None:
                    self.adoption.stack.close()

    # LLM: 待恢复Compact优先冻结当前请求，否则按原可选采用入口；无候选时None沿原renderer，不干预child。
    # 函数用途: 在原提示准备时点保存恢复输入或首次选模输入，避免为候选重复读取材料。
    def render(self, agent: object, params: object, request: object) -> str | None:
        if self.compact_recovery is not None:
            rendered = self.compact_recovery.render(agent, params, request)
            if rendered is not None:
                return rendered
        return self.adoption.render(agent, params, request) if self.adoption is not None else None

    # LLM: 初次及恢复压缩独占当前完整请求准备时点；辅助回复和其它scope不得消费本请求来源。
    # 函数用途: 在冻结提示前暂缓旧自动压缩路径。
    def owns_compact(self, agent: object, params: object) -> bool:
        return self.compact_recovery is not None and self.compact_recovery.owns_compact(agent, params)

    # LLM: 只转交恢复宿主的同请求重试记录；没有恢复宿主时为 None，不读额外状态。
    # 函数用途: 让瞬断重试复用本请求已提交的恢复请求。
    def committed_selection(self, agent: object, params: object) -> tuple[object, str] | None:
        return self.compact_recovery.committed_selection(agent, params) if self.compact_recovery is not None else None

    # LLM: 先提交上下文再绑定候选；只更新本次CAS得到的compact代次，选模revision和profile守门不变。
    # 函数用途: 让选模使用压缩后的冻结提示，并让原模型回退基线保留已提交摘要。
    def prepare_request(self, agent: object, params: object, prompt: str) -> tuple[object, str]:
        recovery = self.compact_recovery
        if recovery is None or recovery.consumed:
            return params, prompt
        params, prompt = recovery.prepare_request(agent, params, prompt)
        if self.adoption is not None and recovery.resolved_input is not None:
            self.adoption.prompt_input = recovery.resolved_input.prompt_input
            if recovery.committed:
                self.adoption.thread = replace(
                    self.adoption.thread, compact_generation=recovery.committed_thread.compact_generation,
                )
        return params, prompt

    # LLM: 未提交采用与延迟Compact不得混用；恢复先沿原CAS提交且不重决策，普通首请求仍按原采用入口。
    # 函数用途: 在生成前交回已确认的恢复参数，或完成本次可选模型采用。
    def select(self, agent: object, params: object, prompt: str) -> tuple[object, str]:
        if self.compact_recovery is not None and not self.compact_recovery.consumed:
            if self.adoption is not None and self.adoption.candidate is not None and not self.adoption.submitted:
                from .conversation.compact_guard import ConversationCompactError

                raise ConversationCompactError("未提交的模型选择不能恢复压缩", code="COMPACT_MODEL_SELECTION_PENDING")
            return self.compact_recovery.select(agent, params, prompt)
        return self.adoption.select(agent, params, prompt) if self.adoption is not None else (params, prompt)

    # LLM: 精确最终发送由原 worker 回调；没有本请求采用对象时零 I/O 返回。
    # 函数用途: 对候选实际请求执行最后的版本事务。
    def before_send(self, backend: object, prompt: str, state: object) -> None:
        if self.adoption is not None:
            self.adoption.before_send(backend, prompt, state)

    # LLM: 仅 typed 发送前拒绝能够调用，HTTP 错误和取消不进入此分支。
    # 函数用途: 在原 caller 清理候选绑定，随后只执行一次原模型。
    def reject(self, agent: object, params: object) -> None:
        if self.adoption is None:
            raise RuntimeError("没有待撤销的候选。")
        self.adoption.reject(agent, params)

    # LLM: 仅宿主 fresh thread 触发；off 只读内存，没有设置/候选/marker/账本 I/O。取消原样传播，普通增强错误不阻断原主链。
    #   通过 _eligible 即算一次到达（decision_reach_counts）：off 只在内存记 point_off（flush=False，保持零 I/O），
    #   之前的机制性退出（已调用、恢复、控制命令等）不算到达。
    # 函数用途: 在历史修复和 Compact 之前执行一次可选观察，排队期间的线程开关改动立即生效。
    def __call__(self, thread: object) -> None:
        if self.called:
            return
        self.called = True
        try:
            if not self._eligible(thread):
                return
            mode = decision_point_mode_from_read(self.context.agent.config, self.captured.decision_settings,
                                                thread, point="model_selection")
            if mode == "off":
                note_decision_reach(self.context.agent, "model_selection", "point_off", flush=False)
                return
            self._observe(thread, mode)
        except (InterruptedError, ToolCancelled):
            raise
        except Exception:
            logging.getLogger(__name__).warning("主会话模型观察不可用，继续原模型", exc_info=False)

    # LLM: 车道、请求与 attempt 都由原 Gateway 生成；旧 recovery、runtime authority、控制命令不产生新观察。
    # 函数用途: 用结构化事实筛选普通新请求，不解析普通中文或从模型名称猜运行类型。
    def _eligible(self, thread: object) -> bool:
        request = self.context.request
        claim = self.claim if isinstance(self.claim, dict) else {}
        return bool(
            self.captured is not None and request.get("kind") == "ask"
            and request.get("execution_attempt_id") and not request.get("runtime_authority")
            and not request.get("system_task") and not request.get("resume_context")
            and not gateway_request_is_active_turn_recovery(request, self.context.request_id)
            and MODEL_OBSERVATION_KEY not in request
            and not system_slash_command_name(str(request.get("prompt") or request.get("goal") or "").strip())
            and claim.get("status") == "running" and claim.get("claim_id")
            and claim.get("thread_id") == thread.thread_id
            and claim.get("task_id") == f"gateway:{self.context.request_id}"
        )

    # LLM: marker 先于候选和网络；同一 stage 绝对期限包含准备，apply 仅保存内存候选，正式采用晚于完整请求检查。
    # 函数用途: 用原账本和可选调用资源请求一项建议；普通失败保存安全状态，停止仍终止原主请求。
    def _observe(self, thread: object, mode: str) -> None:
        context = self.context
        op = operation_id("gateway_model_observation", {"request_id": context.request_id, "thread_id": thread.thread_id})
        writer = GatewayModelObservationWriter(context, thread.thread_id, self.claim["claim_id"], op)
        if not writer.reserve():
            return
        self.writer = writer
        self.params = SimpleNamespace(request_id=context.request_id, run_id="", task_id="", source="gateway",
                                      task_attributes={"conversation_thread_id": thread.thread_id})
        facts = {"requested_mode": mode, "frozen_profile_id": self.captured.profile_id,
                 "observed_thread_profile_id": thread.model_profile_id,
                 "observed_selection_revision": thread.model_selection_revision,
                 "observed_selection_source": thread.model_selection_source}
        result = {"status": "error", "reason": "enhancement_failed"}
        try:
            result = self._decide(thread, op, mode, facts)
        except (InterruptedError, ToolCancelled):
            result = {"status": "cancelled", "reason": "user_cancelled"}
            raise
        finally:
            try:
                writer.finish({**facts, **result})
            except (InterruptedError, ToolCancelled):
                raise
            except Exception:
                logging.getLogger(__name__).warning("模型观察回执未落盘，保留原一次性标记", exc_info=False)

    # LLM: 原 service 复核设置/身份/连接；observe 仅记录，apply 也只创建临时候选，不能跳过首请求/发送检查。
    #   observe 转后台（observe_nonblocking_enabled）时 decide 当场返回 deferred，标记先记 deferred；后台完成后由
    #   _complete_deferred 把建议编号补记进同一标记（facts 与候选随回调带过去，不重读材料）。
    #   apply 的问题说明告诉决策模型容量与工具由宿主核对、应按语义挑最合适候选，并同样解释用途标签；采用仍走原验证门。
    #   到达结果计入 decision_reach_counts：阶段原因、no_candidates、模态无适用候选、材料不合格和 turn_closed，
    #   真正调用前记 called；预留标记失败（同一请求重复）不在这里，不算到达。
    # 函数用途: 建立一次原阶段并准备只读候选，超时或无候选时保留原模型。
    def _decide(self, thread: object, op: str, mode: str, facts: dict) -> dict:
        agent = self.context.agent
        stage = decision_service.begin_decision_stage(agent, self.params, operation_id=op)
        reason = stage_miss_reason(stage, "model_selection")
        if reason:
            note_decision_reach(agent, "model_selection", reason)
            return {"status": "skipped", "reason": stage.error_code or "disabled"}
        candidates, generations = _prepared_candidates(agent, mode, stage.deadline)
        if not candidates:
            note_decision_reach(agent, "model_selection", "no_candidates")
            return {"status": "skipped", "reason": "no_candidates"}
        candidates, generations, modality_hint, retained = _filter_by_modality(self.context, candidates, generations)
        if retained is not None:
            return retained
        state, questions, revision = counted_material(
            agent, "model_selection", lambda: _material(self.context, thread, self.captured,
                                                         (candidates, modality_hint)))
        skipped, memo = _cadence_gate(self, thread, revision)
        if skipped is not None:
            return skipped
        if mode == "apply":
            questions["model"]["instructions"] = _APPLY_INSTRUCTIONS
        self._submit(agent)
        note_decision_reach(agent, "model_selection", CALLED)
        callback = partial(self._complete_deferred, {**facts, "candidates_revision": revision}, candidates)
        outcome = decision_service.decide(agent, self.params, stage, point="model_selection", state=state,
                                         questions=questions, candidates_revision=revision, caller_deadline=stage.deadline,
                                         on_background_result=memo.wrap(callback) if memo is not None else callback)
        if memo is not None:
            memo.record_if_success(outcome)
        result = _observation_result(outcome, candidates)
        choice = result.get("choice")
        if outcome.may_apply and choice in generations and choice != self.captured.profile_id:
            from .gateway_model_adoption import GatewayModelAdoption

            self.adoption = GatewayModelAdoption(self, thread, stage, outcome, generations[choice])
        return {**result, "candidates_revision": revision, "input_modality_filter": modality_hint}

    # LLM: 只在 observe 转后台后由决策执行器的 worker 线程调用：按与同步路径相同的 _observation_result 生成编号与状态，
    #   经 complete_deferred 补记进原请求；回合已结束（active-turn 事务拒绝）就放弃回写，结果仍在决策结果日志里。
    #   不采用、不改线程模型；异常只记日志。
    # 函数用途: 把后台完成的模型观察补记到本请求记录，替换先写下的 deferred 状态。
    def _complete_deferred(self, facts: dict, candidates: dict, outcome: object) -> None:
        try:
            self.writer.complete_deferred({**facts, **_observation_result(outcome, candidates)})
        except (InterruptedError, ToolCancelled):
            return
        except Exception:
            logging.getLogger(__name__).warning("后台模型观察未能补记到请求记录；结果仍在决策结果日志", exc_info=False)

    # LLM: 发送前在原活跃轮次上登记 submit；轮次已关闭时原样抛 InterruptedError（停止语义不变），并先记一次 turn_closed。
    # 函数用途: 确认本轮还在进行后才发出决策请求，记下“判断前轮次已结束”的到达结果。
    def _submit(self, agent: object) -> None:
        try:
            GatewayActiveTurnTransition(self.context.request_path, self.context.request_id,
                                        self.context.request["execution_attempt_id"])("submit", lambda: None)
        except InterruptedError:
            note_decision_reach(agent, "model_selection", "turn_closed")
            raise

    # LLM: 原 runner 发布 runtime authority 后由其 finalizer 收口；准备阶段失败尚无运行身份时只沿同一 finalizer 保存本次真实用量。
    # 函数用途: 防止观察后历史/Compact 准备失败丢失 token 统计；不创建第二账本或给 off 请求增加读写。
    def settle_preparation_failure(self) -> None:
        if self.params is None or self.context.request.get("runtime_authority"):
            return
        from .agent_core._finalization_service import FinalizationService

        try:
            FinalizationService(self.context.agent).settle_model_usage(self.params)
        except Exception:
            logging.getLogger(__name__).error("模型观察用量收口失败，保留原请求错误", exc_info=False)


# LLM: 询问节奏只读设置分层（配置默认 → owner → 本会话）；every_turn（默认）直接放行且不读写指纹文件。
#   structure_change 时结构与上次成功询问相同就记到达原因 structure_unchanged 并返回跳过结果（不提交、不发请求）；
#   否则返回问成功后记指纹的 memo。指纹 = 压缩代数 + 候选目录版本 + 本请求冻结的当前模型。
# 函数用途: 按选模型询问节奏决定这一轮问不问，返回（跳过结果或 None, 记指纹的 memo 或 None）。
def _cadence_gate(observation: GatewayModelObservation, thread: object, revision: str
                  ) -> tuple[dict | None, SelectionStructureMemo | None]:
    agent = observation.context.agent
    cadence = selection_cadence_from_read(agent.config, observation.captured.decision_settings, thread)
    if cadence != SELECTION_CADENCE_STRUCTURE_CHANGE:
        return None, None
    structure = selection_structure(thread, revision, observation.captured.profile_id)
    if selection_structure_unchanged(agent.home_paths, thread.thread_id, structure):
        note_decision_reach(agent, "model_selection", STRUCTURE_UNCHANGED)
        return {"status": "skipped", "reason": STRUCTURE_UNCHANGED, "candidates_revision": revision}, None
    return None, SelectionStructureMemo(agent.home_paths, thread.thread_id, structure)


# 前台首次采样断供：借用本人的另一条可用线路，不重开运行、不替用户保存选择。
class ForegroundSupplyUnavailable(RuntimeError):
    """只有原轮尚未产生业务输出或工具效果时，才可转成独立宿主答复。"""

    def host_result(self):
        from .agent_core.models import AgentRunResult

        return AgentRunResult("", str(self), "host", 0, runtime_source="foreground_supply")


def _supply_public_name(config, fallback):
    from .common.log_redaction import redact_sensitive_text

    value = str(config.model_name or "").strip()
    # 型号允许任意透传；用户展示不接受网址、凭据、UUID、路径或 Markdown 控制字符。
    if (not re.fullmatch(r"[\w .+()（）-]{1,100}", value)
            or re.search(r"[a-fA-F0-9]{8}-[a-fA-F0-9-]{27}|[a-fA-F0-9]{32}|(?:\d+\.){3}\d+|\.[a-zA-Z]{2,}\b", value)
            or (config.api_key and config.api_key in value) or redact_sensitive_text(value) != value):
        return fallback
    return value


def foreground_supply(observer, conversation):
    context = observer.context
    request, agent = context.request, context.agent
    channel = getattr(conversation.scope, "channel", "")
    selection = current_model_selection(agent)
    if (not selection or selection.selection_source != "thread" or selection.thread_id != conversation.thread_id
            or selection.resolved_profile_id == "default" or request.get("kind") != "ask"
            or channel not in LOCAL_PRIVATE_CHANNELS and channel != "feishu"
            or request.get("system_task") or request.get("host_im_task_ack") or request.get("source") == "plugin"
            or (request.get("metadata") or {}).get("plugin_execution_policy")
            or gateway_request_is_active_turn_recovery(request, context.request_id)
            or request.get("provider_transient_resume") or request.get("restart_resume")
            or request.get("runtime_authority") or request.get("resume_context")
            or observer.adoption is not None):
        return None
    return ForegroundSupply(context, selection, channel)


class ForegroundSupply:
    def __init__(self, context, selection, channel):
        self.context = context
        self.selection = selection
        self.channel = channel
        self.since = 0.0
        self.original = self.alternate = ""
        self.prefix = ""
        self.sampled = False
        self.history_ready = False
        self._provisional = None

    def eligible(self, agent, params):
        return (not self.sampled and agent is self.context.agent and params.request_id == self.context.request_id
                and params.source == "gateway" and params.context_scope == "conversation"
                and not getattr(params, "delegated_read_only", False)
                and (params.task_attributes or {}).get("conversation_thread_id") == self.selection.thread_id)

    def unavailable(self):
        from .scheduler.monitor_attention import clock_text

        stop = ("在飞书私聊的进度卡片中选中对应分支，点「停止当前分支」，再点「确认停止」。"
                if self.channel == "feishu" else "等本轮结束后，在这个会话的主界面按 Esc 停止活动的后台任务。")
        other = f"备用模型（{self.alternate}）也连不上。" if self.alternate else ""
        if not other and self._provisional:
            other = "还没找到能处理这段会话全部内容的备用模型。"
        raise ForegroundSupplyUnavailable(
            f"从 {clock_text(self.since)} 起，模型服务（{self.original}）一直连不上。{other}"
            f"这条消息还没处理。等待模型恢复的后台任务会自动重试。要停止任务，{stop}"
        ) from None

    def before_probe(self, agent):
        if not self.since and (window := foreground_outage(agent, self.selection.thread_id)):
            if window.kind == "quota":
                if window.probing:
                    raise ForegroundSupplyUnavailable("正在确认模型服务额度是否已恢复，这条消息还没处理，请稍后重试。")
                raise ForegroundSupplyUnavailable(
                    "当前模型的服务额度已用完，这条消息还没处理。额度恢复后，等待中的后台任务会自动继续。"
                )
            self.since = window.since
            self._activate(agent)
            return
        backoff = getattr(agent, "_background_supply_backoff", None)
        if backoff is not None and not self.since:
            self.since = backoff.active_outage_since(self.selection.thread_id, agent, time.time())
            if self.since:
                self._activate(agent)

    def on_failure(self, agent, exc, params=None):
        if not is_supply_outage(exc):
            raise exc
        if self.since:
            self.unavailable()
        plan = provider_retry_plan(exc)
        if params is not None and provider_gateway_retry_active():
            if not plan or not current_provider_retry_scope().retire_unanswered_call(plan):
                raise exc
        self.since = (plan and plan.first_failed_at) or time.time()
        self._activate(agent, params)

    def _activate(self, agent, params=None):
        from .agent_core.model.selection_history import prepare_model_selection_history
        from .agent_core.native_tool_protocol import select_tool_protocol
        from .agent_core.tool_request_projection import candidate_input_modality_decision

        selection = self.selection
        if not self._provisional:
            self.original = _supply_public_name(agent.config, "本会话原模型")
        self.alternate = self.prefix = ""
        probing = ""
        try:
            generation = model_catalog_generation(agent.home_paths)
            # 冷探针先于历史装配。仅允许本轮刚绑定的临时候选在原目录代次内让位。
            expected = selection
            if self._provisional:
                expected, original_generation = self._provisional
                if generation != original_generation or current_model_selection(agent) is not expected:
                    self.unavailable()
            view = execute_model_profile_operation(agent, "list", {}, thread_id=selection.thread_id,
                                                   read_only=True, blocking=False)
            routes = {row["id"]: row for row in alternate_supply_routes(view, selection.profile_id)}
            allowed = _request_modality_filter(self.context, routes).applicable_profile_ids
            for key in routes:
                if key not in allowed or key == expected.profile_id:
                    continue
                config = selected_model_config(agent, profile_id=key)
                deps = prepare_model_dependencies(agent, config)
                if not deps:
                    continue
                thread = agent.conversation_store.threads.require(selection.thread_id)
                _require_owner(agent, thread)
                if (current_model_selection(agent) != expected or thread.model_selection_revision != selection.revision
                        or thread.model_profile_id != selection.profile_id
                        or generation != model_catalog_generation(agent.home_paths)):
                    break
                candidate = replace(model_selection_snapshot(thread, config), profile_id=key,
                                    selection_source="foreground_fallback")
                deps = replace(deps, selection=candidate)
                if params is not None:
                    with model_dependencies_scope(agent, deps):
                        history = prepare_model_selection_history(agent, params, thread)
                        if candidate_input_modality_decision(history, config.model_input_modalities).status != "applicable":
                            continue
                        probing = _supply_public_name(config, "备用模型")
                        protocol = select_tool_protocol(agent, run_id=params.run_id, request_id=params.request_id,
                                                        runtime_snapshot=params.tool_runtime_snapshot)
                        probing = ""
                if (generation != model_catalog_generation(agent.home_paths)
                        or agent.conversation_store.threads.require(thread.thread_id).model_selection_revision != selection.revision):
                    break
                activate_model_dependencies(agent, deps, thread_id=thread.thread_id)
                if params is not None:
                    self._commit_history(params, replace(history, tool_protocol_snapshot=protocol))
                    self.history_ready = True
                    self._provisional = None
                else:
                    self._provisional = candidate, generation
                self.alternate = _supply_public_name(config, "备用模型")
                self.prefix = f"这个会话原来用的模型（{self.original}）现在连不上，这次先用 {self.alternate} 回答你。"
                return
        except (ProviderTransientError, ProviderTimeoutError) as exc:
            if not is_supply_outage(exc):
                raise
            self.alternate = probing
        except InterruptedError:
            raise
        except (OSError, ModelProfileError):
            pass
        self.unavailable()

    def first_sample(self, agent, params):
        if self.since and not self.history_ready:
            from .agent_core.model.selection_history import prepare_model_selection_history
            from .agent_core.tool_request_projection import candidate_input_modality_decision

            thread = agent.conversation_store.threads.require(self.selection.thread_id)
            history = prepare_model_selection_history(agent, params, thread)
            if candidate_input_modality_decision(history, agent.config.model_input_modalities).status != "applicable":
                return self._activate(agent, params)
            self._commit_history(params, history)
            self.history_ready = True
            self._provisional = None

    @staticmethod
    def _commit_history(params, history):
        from .agent_core.model.context_pressure import invalidate_provider_context_observation
        from .agent_core.model.selection_history import commit_model_selection_history
        from .settings.reasoning_effort import clear_next_call_reasoning_level

        commit_model_selection_history(params, history)
        clear_next_call_reasoning_level(params)
        invalidate_provider_context_observation(params)
