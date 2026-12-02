# LLM: 跨片工具压缩仍只写原 checkpoint/CAS；完整请求 projector 由宿主纯替换冻结材料，
# 容量未知或越界不得提交，也不能重建运行准备。完整归档始终是运行事实源。
# 模块用途: 共用工具来源分区与完整模型投影，将跨片工具压成正式摘要，验证完整请求后提交并返回获选材料。

from __future__ import annotations

import inspect
import uuid
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from ..common.cancellation import ToolCancelled
from ..memory_archive import estimate_tokens
from .authority import (
    AGENT_THREAD_ID_ATTR,
    CONVERSATION_TRANSCRIPT_AUTHORITATIVE_ATTR,
)
from .compact_calibration import CompactRequestCalibration, calibrated_compact_request_tokens
from .compact_checkpoint import committed_live_tool_compact_source_refs
from .compact_guard import (
    CompactCapacityFacts,
    CompactInterruptCheck,
    ConversationCompactError,
    compact_exception_code,
    compact_failure_progress_fields,
    raise_if_compact_interrupted,
)
from .compact_progress import (
    COMPACT_AUTHORITY_CONVERSATION,
    COMPACT_SOURCE_ACTIVE_TURN,
    CONVERSATION_COMPACT_PROGRESS_SCHEMA,
)
from .compact_projection import ConversationCompactProjection
from .compact_summary_view import AppliedCompactContext
from .compact_tool_identity import compact_tool_ref_key, compact_tool_refs
from .live_tool_compact import (
    LiveToolCompactCommitRequest,
    commit_live_tool_compact,
)
from .models import ConversationThread
from .tool_discovery import turn_held_tool_names

if TYPE_CHECKING:
    from .compact_provider_surface import ConversationCompactProviderSurface


# LLM: 结果区分持久提交和完整归档；request_projection 必须是已量且获选的原对象，不能重新准备。
# source_resolution 是结构化来源裁决：not_evaluated 未尝试，uncertain 表示存在四元身份不完整的记录
# （全部未知时不提交），complete 表示保留区也无未知记录；调用方不得把 uncertain 报成可重试的临时故障。
# 类用途: 返回原 CAS 的线程、替代边界、真实容量和来源不确定计数，并保留随后发送应采用的同一候选材料。
@dataclass(frozen=True)
class ActiveTurnArchiveCompactResult:
    thread: ConversationThread
    compacted: bool = False
    source_call_ids: tuple[str, ...] = ()
    retained_call_ids: tuple[str, ...] = ()
    projected_tokens_before: int = 0
    projected_tokens_after: int = 0
    request_projection: ConversationCompactProjection | None = None
    uncertain_call_count: int = 0
    source_resolution: str = "not_evaluated"


# LLM: 同一临时来源包含归档与原生IR精确分区；完整正文和四元ref同进同退，未知或重复旧记录留在retained。
# 类用途: 冻结一次工具压缩的被替代区和保留区，供活动归档与混合来源共用同一选择结果。
@dataclass(frozen=True)
class CarriedToolCompactSource:
    source_records: tuple[dict[str, object], ...]
    retained_records: tuple[dict[str, object], ...]
    source_tool_refs: tuple[dict[str, str], ...]
    retained_tool_refs: tuple[dict[str, str], ...]
    source_ir_history: tuple[object, ...] = ()
    retained_ir_history: tuple[object, ...] | None = None

    # LLM: 原archive及嵌套model_parameters以后可能改写；分区对象必须和入参完全隔离，且不新增持久权威。
    #   原生来源的完整性复核用自身 source_records 写下的输出位置，与 partition_recovery_tool_source 同一判据。
    # 函数用途: 核对摘要素材与可覆盖refs完全一致并复制嵌套容器，防止未读工具获得覆盖权。
    def __post_init__(self) -> None:
        for name in ("source_records", "retained_records", "source_tool_refs", "retained_tool_refs", "source_ir_history"):
            object.__setattr__(self, name, tuple(deepcopy(getattr(self, name))))
        if self.retained_ir_history is not None:
            object.__setattr__(self, "retained_ir_history", tuple(deepcopy(self.retained_ir_history)))
        ir_source_refs, ir_retained_refs = (), ()
        if self.source_ir_history or self.retained_ir_history is not None:
            from ..agent_core.compact_tool_partition import (
                archive_ref_values_by_key,
                recovery_ir_tool_refs,
            )

            if self.retained_ir_history is None:
                raise ConversationCompactError("原生工具来源缺少保留区", code="COMPACT_TOOL_COVERAGE_UNKNOWN")
            # 带引用回执须由同一来源里的原归档记录写下同一输出位置，与分区时同一判据。
            ir_source_refs = recovery_ir_tool_refs(self.source_ir_history, require_complete=True,
                                                   archive_refs=archive_ref_values_by_key(self.source_records))
            ir_retained_refs = recovery_ir_tool_refs(self.retained_ir_history)
        source_keys = [compact_tool_ref_key(item) for item in self.source_records]
        known_retained = [item for item in self.retained_records if compact_tool_ref_key(item) is not None]
        source_refs = compact_tool_refs([*self.source_records, *ir_source_refs])
        retained_refs = compact_tool_refs([*known_retained, *ir_retained_refs])
        if (
            not source_refs
            or any(not isinstance(item, dict) for item in (*self.source_records, *self.retained_records))
            or any(key is None for key in source_keys)
            or len(set(source_keys)) != len(source_keys)
            or not {compact_tool_ref_key(ref) for ref in source_refs}.isdisjoint(
                compact_tool_ref_key(ref) for ref in retained_refs)
            or self.source_tool_refs != source_refs
            or self.retained_tool_refs != retained_refs
        ):
            raise ConversationCompactError("工具压缩来源与覆盖引用不一致", code="COMPACT_TOOL_COVERAGE_UNKNOWN")



# LLM: 按原四元身份划区，未知原序保留；内部近期预算0明确不保留已知尾部，供强制完整恢复使用。
# 函数用途: 纯计算最近工具保留区和摘要来源，供各种Compact宿主同源投影与提交。
def partition_carried_tool_records(
    records: list[dict[str, object]] | tuple[dict[str, object], ...],
    *,
    recent_tail_tokens: int,
) -> CarriedToolCompactSource | None:
    if not isinstance(records, (list, tuple)) or any(not isinstance(item, dict) for item in records):
        raise TypeError("工具压缩来源必须是归档记录序列")
    if type(recent_tail_tokens) is not int or recent_tail_tokens < 0:
        raise ValueError("工具压缩近期预算无效")
    known = [item for item in records if compact_tool_ref_key(item) is not None]
    if not known:
        return None
    recent = _recent_records_within_budget(known, recent_tail_tokens) if recent_tail_tokens else []
    retained_keys = {compact_tool_ref_key(item) for item in recent}
    source_keys = {compact_tool_ref_key(item) for item in known if compact_tool_ref_key(item) not in retained_keys}
    if not source_keys:
        # 真实overflow时即使只有一条完整调用，也应摘要该调用并让原未知记录继续可见。
        source_keys = {compact_tool_ref_key(known[0])}
    source_records = tuple(item for item in records if compact_tool_ref_key(item) in source_keys)
    retained_records = tuple(item for item in records if compact_tool_ref_key(item) not in source_keys)
    return CarriedToolCompactSource(
        source_records=source_records,
        retained_records=retained_records,
        source_tool_refs=compact_tool_refs(list(source_records)),
        retained_tool_refs=compact_tool_refs([
            item for item in retained_records if compact_tool_ref_key(item) is not None
        ]),
    )


# LLM: 回合中归档摘要的缓存分叉材料：恢复宿主在卸掉主请求历史之前，从同一份冻结输入取出主请求的提示、之前的原生历史、
#   当前回合原生 IR、工具 schema 与 system 指令，只在本次摘要发送时用一次。这些字段与主请求同源，不得重建或改写；
#   它不授予覆盖权，被替代范围仍只由 plan 的 source 决定。10-05 生产：缺它时这条摘要与主请求从工具段分叉，命中 0%。
# 类用途: 携带主请求的缓存前缀，让回合中归档摘要按“主请求前缀 + 末尾摘要要求”发送。
@dataclass(frozen=True)
class ActiveTurnCacheFork:
    provider_prompt: str
    provider_history_messages: tuple[dict[str, object], ...]
    tool_ir_history: tuple[object, ...]
    tools: tuple[dict[str, object], ...]
    system_instruction: str


# LLM: projector 只按摘要、保留记录、预计提交代次替换原材料；provider_surface 沿原准备复用，
# 不授予重新准备、状态变更或扩范围权限。未接 projector 的宿主保留原局部计量行为。
# 类用途: 冻结本次身份、摘要视图和完整请求投影入口，供跨片压缩在同次准备内计量与提交。
@dataclass(frozen=True)
class ActiveTurnArchiveCompactRequest:
    task_attributes: object
    request_id: str
    attempt_id: str
    task_prompt: str = ""
    progress_callback: Callable[[dict[str, object]], object] | None = None
    interrupt_check: CompactInterruptCheck | None = None
    compact_context: AppliedCompactContext | None = None
    request_projector: Callable[
        [str, tuple[dict[str, object], ...], int], ConversationCompactProjection
    ] | None = None
    projected_tokens_before: int | None = None
    provider_surface: ConversationCompactProviderSurface | None = None
    tool_source: CarriedToolCompactSource | None = None
    # 宿主的“只计量、不提交”入口：按预计代次投影空摘要、无保留的完整请求，只用于失败诊断的固定开销；缺失即测不出。
    fixed_request_projector: Callable[[int], ConversationCompactProjection] | None = None
    # LLM: 宿主边界冻结的校准事实：套在 request_projector/fixed_request_projector 交回的完整请求计量与 projected_tokens_before
    #   上（与预检同一观测）；None 即原始口径。trigger_source 是结构化触发来源，只进进度事件。
    calibration: CompactRequestCalibration | None = None
    trigger_source: str = ""
    # 主请求缓存前缀（见 ActiveTurnCacheFork）；None 时摘要退回只带上一代摘要与来源 IR 的独立请求。
    cache_fork: ActiveTurnCacheFork | None = None


# LLM: This candidate freezes one exact checkpoint boundary before the summary model call. The
# full archive is intentionally absent because only the model-visible replacement belongs here.
# 类用途: 保存一次待提交压缩的线程、策略、替代区、保留区和进度计量。
@dataclass(frozen=True)
class _ActiveTurnArchiveCompactPlan:
    thread: ConversationThread
    binding: object
    policy: object
    visible_records: tuple[dict[str, object], ...]
    source_records: tuple[dict[str, object], ...]
    source_call_ids: tuple[str, ...]
    source_tool_refs: tuple[dict[str, str], ...]
    retained_records: tuple[dict[str, object], ...]
    retained_call_ids: tuple[str, ...]
    retained_tool_refs: tuple[dict[str, str], ...]
    projected_tokens_before: int
    progress: dict[str, object]
    source_ir_history: tuple[object, ...] = ()
    # LLM: 只用于失败诊断的保留 IR：它没进摘要、也不在 source 里，缺失即空，不授权覆盖、不写 checkpoint。
    retained_ir_history: tuple[object, ...] = ()


# LLM: Runtime authority keeps all records. Explicit context hides only its own view refs;
# callers without context retain the original thread-wide checkpoint lookup.
# 函数用途: 先核对摘要与当前线程，即使无工具也不能串线程；再保留未覆盖和旧未知记录。
def model_visible_active_turn_tool_calls(
    agent: object,
    task_attributes: object,
    records: list[dict[str, object]],
    *,
    compact_context: AppliedCompactContext | None = None,
) -> list[dict[str, object]]:
    values = [dict(item) for item in records if isinstance(item, dict)]
    if compact_context is not None:
        if not isinstance(compact_context, AppliedCompactContext):
            raise TypeError("Compact 应用上下文类型无效")
        _assert_context_thread(task_attributes, compact_context)
        if compact_context.view.source_tool_refs and not compact_context.view.summary.strip():
            raise OSError("Compact 来源已覆盖但适用摘要缺失")
    if not values or not _transcript_authoritative(task_attributes):
        return values
    if compact_context is not None:
        refs = compact_context.view.source_tool_refs
    else:
        thread = _load_authoritative_thread(agent, task_attributes)
        refs = committed_live_tool_compact_source_refs(agent, thread)
    hidden = {compact_tool_ref_key(ref) for ref in refs}
    hidden.discard(None)
    if not hidden:
        return values
    return [item for item in values if compact_tool_ref_key(item) not in hidden]


# LLM: 跨片恢复复用 native Compact 的原 checkpoint/CAS；显式 projector 负责实际完整请求，
# 本入口只提供精确替换边界，未知身份不能参与覆盖，也不能重新运行 Agent.run 或补历史种子。
# 函数用途: 把已溢出的跨工作片工具历史压成正式摘要，完整候选通过计量后才推进唯一 Compact。
def compact_carried_active_turn_archive(
    agent: object,
    store: object,
    thread: ConversationThread,
    records: list[dict[str, object]],
    request: ActiveTurnArchiveCompactRequest,
) -> ActiveTurnArchiveCompactResult:
    if not _transcript_authoritative(request.task_attributes):
        return ActiveTurnArchiveCompactResult(thread=thread)
    visible = model_visible_active_turn_tool_calls(
        agent,
        request.task_attributes,
        records,
        compact_context=request.compact_context,
    )
    if request.tool_source is None and not any(compact_tool_ref_key(item) is not None for item in visible):
        # 全部可见记录都缺完整四元身份时不能借当前身份提交；显式返回不确定事实，供调用方给出准确原因。
        return ActiveTurnArchiveCompactResult(
            thread=thread,
            uncertain_call_count=len(visible),
            source_resolution="uncertain" if visible else "not_evaluated",
        )

    from ..agent_core.runtime.context_compactor import runtime_compact_policy
    from .live_tool_compact import resolve_live_tool_compact_binding

    policy = runtime_compact_policy(
        agent,
        save=False,
        task_attributes=request.task_attributes,
    )
    binding = resolve_live_tool_compact_binding(
        agent,
        task_attributes=request.task_attributes,
        policy=policy,
        compact_context=request.compact_context,
    )
    if binding is None:
        return ActiveTurnArchiveCompactResult(thread=thread)
    if binding.thread.thread_id != thread.thread_id or binding.store is not store:
        raise OSError("active-turn compact binding does not match the caller thread")
    source = request.tool_source
    if source is not None:
        from .compact import ConversationCompactOptions, _validate_compact_tool_source

        _validate_compact_tool_source(
            ConversationCompactOptions(tool_source=source, request_projector=request.request_projector),
            request.compact_context,
        )
    else:
        source = partition_carried_tool_records(
            visible, recent_tail_tokens=0 if request.request_projector is not None else policy.recent_tail_tokens,
        )
    if source is None:
        return ActiveTurnArchiveCompactResult(thread=thread)
    plan = _apply_request_calibration(_build_active_turn_compact_plan(
        binding, policy, visible, source, projected_tokens_before=request.projected_tokens_before,
    ), request)
    return _execute_active_turn_compact(agent, plan, request)


# LLM: 压缩前计量与候选同一口径：宿主传入的 projected_tokens_before 是原始投影，这里按冻结校准折算后写进计划与进度；
#   触发来源只进进度事件。无校准时原样保留，不猜系数；计划是不可变对象，返回新计划。
# 函数用途: 把宿主冻结的校准与触发来源套到已建好的活动回合压缩计划上。
def _apply_request_calibration(
    plan: _ActiveTurnArchiveCompactPlan, request: ActiveTurnArchiveCompactRequest,
) -> _ActiveTurnArchiveCompactPlan:
    before_tokens = calibrated_compact_request_tokens(
        plan.projected_tokens_before, getattr(request, "calibration", None),
    )
    progress = {**plan.progress, "before_tokens": before_tokens}
    trigger_source = getattr(request, "trigger_source", "")
    if trigger_source:
        progress["trigger_source"] = str(trigger_source)
    return replace(plan, projected_tokens_before=before_tokens, progress=progress)


# LLM: 来源边界在摘要调用前冻结，未知身份保留原顺序且不授覆盖权；宿主前计量坏值不能退回局部估算。
# 函数用途: 按统一近期预算冻结准确来源与全部未覆盖行，记录宿主已准备请求的真实前计量。
def _build_active_turn_compact_plan(
    binding: object,
    policy: object,
    visible: list[dict[str, object]],
    source: CarriedToolCompactSource,
    *,
    projected_tokens_before: int | None = None,
) -> _ActiveTurnArchiveCompactPlan:
    source_refs = source.source_tool_refs
    retained_refs = source.retained_tool_refs
    source_ids = tuple(ref["call_id"] for ref in source_refs)
    retained_ids = tuple(ref["call_id"] for ref in retained_refs)
    thread = binding.thread
    generation = max(0, int(thread.compact_generation or 0)) + 1
    before_tokens = projected_tokens_before
    if before_tokens is None:
        before_tokens = estimate_tokens({"active_turn_tool_calls": visible})
    elif type(before_tokens) is not int or before_tokens < 0:
        raise ConversationCompactError("完整恢复请求前计量不可用", code="COMPACT_REQUEST_PROJECTION_UNKNOWN")
    return _ActiveTurnArchiveCompactPlan(
        thread=thread,
        binding=binding,
        policy=policy,
        visible_records=tuple(deepcopy(visible)),
        source_records=source.source_records,
        source_ir_history=source.source_ir_history,
        retained_ir_history=source.retained_ir_history or (),
        source_call_ids=source_ids,
        source_tool_refs=source_refs,
        retained_records=source.retained_records,
        retained_call_ids=retained_ids,
        retained_tool_refs=retained_refs,
        projected_tokens_before=before_tokens,
        progress={
            "_thread_id": thread.thread_id,
            "generation": generation,
            "operation_id": f"active-turn-archive:{uuid.uuid4().hex}",
            "source_kind": COMPACT_SOURCE_ACTIVE_TURN,
            "commit_authority": COMPACT_AUTHORITY_CONVERSATION,
            "before_tokens": before_tokens,
            "trigger_tokens": max(0, int(policy.trigger_tokens or 0)),
            "context_window_tokens": max(0, int(policy.context_window_tokens or 0)),
            "source_messages": len(source_ids) * 2,
        },
    )


# LLM: 摘要后、checkpoint 前只投影一次完整请求；失败沿原熔断，停止中性撤销，CAS 成功后原样返回投影。
#   首阶段回调属于同一取消边界；计量前只切换私有时钟，不改变公开事件序列。
# 函数用途: 可中断地生成、计量并提交跨片摘要，防止局部小估算让实际仍过大的请求取得覆盖权。
def _execute_active_turn_compact(
    agent: object,
    plan: _ActiveTurnArchiveCompactPlan,
    request: ActiveTurnArchiveCompactRequest,
) -> ActiveTurnArchiveCompactResult:
    from .compact import _compact_request_input_ceiling
    from .compact_tool_admission import (
        CompactToolPlan,
        CompactToolStateConflictError,
        read_compact_capacity_exhaustion,
    )
    from .live_tool_compact import record_live_tool_compact_failure
    from .tool_discovery import (
        freeze_compact_tool_state,
        normalized_loaded_tools,
        runtime_tool_surface_fingerprint,
        turn_held_tool_names,
    )

    callback = request.progress_callback
    progress = plan.progress
    raise_if_compact_interrupted(request.interrupt_check)

    stored_exhaustion = read_compact_capacity_exhaustion(plan.binding.thread)
    if stored_exhaustion is not None:
        live_sig = _active_turn_capacity_signature(
            agent, plan, request, disposition=str(stored_exhaustion.get("disposition") or ""),
        )
        if live_sig == stored_exhaustion.get("signature"):
            ceiling = _compact_request_input_ceiling(agent, plan.policy)
            if stored_exhaustion.get("disposition") == "over_ceiling" and plan.projected_tokens_before >= ceiling:
                raise ConversationCompactError(
                    "完整恢复请求仍超出输入阈值或已知输出预留",
                    code="COMPACT_CANDIDATE_TOO_LARGE",
                )
            if plan.projected_tokens_before < ceiling and stored_exhaustion.get("disposition") == "target_unreachable":
                return ActiveTurnArchiveCompactResult(
                    thread=plan.binding.thread,
                    compacted=False,
                    source_call_ids=plan.source_call_ids,
                    retained_call_ids=plan.retained_call_ids,
                    projected_tokens_before=plan.projected_tokens_before,
                    projected_tokens_after=plan.projected_tokens_before,
                )

    try:
        _emit_progress(callback, progress, phase="started", stage="preparing", percent=5)
        _emit_progress(callback, progress, phase="progress", stage="summarizing", percent=20)
        replacement, provider_compaction = _active_turn_replacement_summary(agent, plan, request)
        raise_if_compact_interrupted(request.interrupt_check)
        progress["_timing"].enter_stage("measuring")
        replacement, projected = _project_with_live_carry(agent, plan, request, replacement, provider_compaction)
        current_plan = plan
        max_tool_replans = 4
        for attempt in range(max_tool_replans + 1):
            projection = projected.projection if projected is not None else None
            # 接受门与提交记的是折算后的值；projection 本身保留原始纯投影，供宿主提交后改写本轮观测基线。
            after_tokens = (
                projected.after_tokens
                if projected is not None
                else estimate_tokens({
                    "compact_summary": replacement,
                    "retained_active_turn_tool_calls": current_plan.retained_records,
                })
            )
            if projected is not None:
                kept_tools = projected.kept_loaded_tool_names
                tool_state = projected.tool_state
                tool_plan = projected.tool_plan if isinstance(projected.tool_plan, CompactToolPlan) else None
            else:
                kept_tools = normalized_loaded_tools(getattr(current_plan.binding.thread, "loaded_tool_names", ()))
                tool_state = freeze_compact_tool_state(
                    current_plan.binding.thread,
                    runtime_surface_fingerprint=runtime_tool_surface_fingerprint(agent, thread=current_plan.binding.thread),
                    held_tool_names=turn_held_tool_names(current_plan.visible_records),
                )
                tool_plan = None
            ceiling = _compact_request_input_ceiling(agent, current_plan.policy)
            exhaustion_record: dict[str, object] | None = None
            if tool_plan is not None and tool_plan.disposition == "target_unreachable":
                predicted_thread = replace(
                    current_plan.binding.thread,
                    compact_generation=current_plan.binding.thread.compact_generation + 1,
                    loaded_tool_names=tool_plan.loaded_tool_names,
                )
                predicted_plan = replace(
                    current_plan,
                    thread=predicted_thread,
                    binding=replace(current_plan.binding, thread=predicted_thread),
                )
                exhaustion_record = _active_turn_exhaustion_record(
                    agent,
                    predicted_plan,
                    request,
                    disposition="target_unreachable",
                    tokens=tool_plan.tokens,
                    ceiling=ceiling,
                )
            clear_exhaustion = (
                exhaustion_record is None
                and read_compact_capacity_exhaustion(current_plan.binding.thread) is not None
            )
            if attempt == 0:
                _emit_progress(
                    callback,
                    progress,
                    phase="progress",
                    stage="measuring",
                    percent=65,
                    after_tokens=after_tokens,
                )
                _emit_progress(
                    callback,
                    progress,
                    phase="progress",
                    stage="checkpointing",
                    percent=82,
                    after_tokens=after_tokens,
                )
            try:
                updated = _commit_active_turn_compact(
                    agent, current_plan, request, replacement, after_tokens,
                    provider_compaction=provider_compaction,
                    kept_loaded_tool_names=kept_tools,
                    expected_tool_state=tool_state,
                    capacity_exhaustion=exhaustion_record,
                    clear_capacity_exhaustion=clear_exhaustion,
                )
                plan = current_plan
                break
            except CompactToolStateConflictError as conflict_exc:
                if conflict_exc.reason == "compact_generation_changed" or attempt >= max_tool_replans:
                    raise
                fresh_thread = current_plan.binding.store.threads.load(current_plan.thread.thread_id)
                if fresh_thread.compact_generation != current_plan.thread.compact_generation:
                    raise
                current_plan = replace(
                    current_plan,
                    thread=fresh_thread,
                    binding=replace(current_plan.binding, thread=fresh_thread),
                )
                plan = current_plan
                if projected is not None:
                    projected = _project_active_turn_request(
                        agent, current_plan, request, replacement, provider_compaction=provider_compaction,
                        replan=True,
                    )
    except (InterruptedError, ToolCancelled):
        _emit_progress(
            callback,
            progress,
            phase="superseded",
            stage="candidate_discarded",
            percent=0,
        )
        raise
    except Exception as exc:
        # A transport may surface its own exception after the stop callback closes it. Recheck
        # typed interruption before classifying that close as a Compact/provider failure.
        try:
            raise_if_compact_interrupted(request.interrupt_check)
        except (InterruptedError, ToolCancelled):
            _emit_progress(
                callback,
                progress,
                phase="superseded",
                stage="candidate_discarded",
                percent=0,
            )
            raise
        code = compact_exception_code(exc)
        failure_exhaustion = None
        if code in {"COMPACT_CANDIDATE_TOO_LARGE", "COMPACT_NO_PROGRESS"}:
            ceiling = _compact_request_input_ceiling(agent, plan.policy)
            failure_exhaustion = _active_turn_exhaustion_record(
                agent,
                plan,
                request,
                disposition="over_ceiling" if code == "COMPACT_CANDIDATE_TOO_LARGE" else "target_unreachable",
                tokens=plan.projected_tokens_before,
                ceiling=ceiling,
            )
        if failure_exhaustion is not None:
            record_live_tool_compact_failure(plan.binding, exc, capacity_exhaustion=failure_exhaustion)
        else:
            record_live_tool_compact_failure(plan.binding, exc)
        _emit_progress(
            callback,
            progress,
            phase="failed",
            stage="failed",
            percent=0,
            failure=exc,
        )
        raise
    # 成功时也给出摘要约占多少与保留条数（只观测；与失败时的容量计量同名同口径，不另算整份请求）。
    _emit_progress(
        callback,
        {**progress, "generation": max(1, int(updated.compact_generation or 1)),
         "summary_tokens": estimate_tokens(replacement), "retained_items": len(plan.retained_records)},
        phase="completed",
        stage="completed",
        percent=100,
        after_tokens=after_tokens,
    )
    unknown = sum(compact_tool_ref_key(item) is None for item in plan.retained_records)
    return ActiveTurnArchiveCompactResult(
        thread=updated,
        compacted=True,
        source_call_ids=plan.source_call_ids,
        retained_call_ids=plan.retained_call_ids,
        projected_tokens_before=plan.projected_tokens_before,
        projected_tokens_after=after_tokens,
        request_projection=projection,
        uncertain_call_count=unknown,
        source_resolution="uncertain" if unknown else "complete",
    )


# LLM: 宿主返回原完整候选，类型与计量未知必须失败；接受门复用 transcript 的阈值和已知输出预留，比较的是按宿主
#   冻结校准折算后的计量（无校准即原始投影），改判据要同步 compact._RejectedCandidates 的同一接受门。
#   被拒时的保留 IR 取投影交回的实际发送 IR（没交回才按 sent_retained_ir 同一口径从计划保留区推出），固定开销走宿主只计量入口。
# 函数用途: 在写任何检查点前校验完整请求，保留恰好获选的材料对象给同次发送。
@dataclass(frozen=True)
class _ProjectedActiveCandidate:
    projection: ConversationCompactProjection
    after_tokens: int
    # 准入保留或选定下来的工具表；CAS 据此原样提交。
    kept_loaded_tool_names: tuple[str, ...] | None = None
    tool_plan: object | None = None
    tool_state: object | None = None


def _supports_kwarg(fn: object, name: str) -> bool:
    if not callable(fn):
        return False
    try:
        parameters = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in parameters or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values())


def _capacity_facts_for_rejected_candidate(
    request: ActiveTurnArchiveCompactRequest,
    plan: _ActiveTurnArchiveCompactPlan,
    replacement: str,
    projection: ConversationCompactProjection,
    candidate_tokens: int,
    ceiling: int,
    *,
    effective_loaded_tool_names: tuple[str, ...] | None = None,
) -> CompactCapacityFacts:
    """为被容量或进展门拒绝的 active-turn 压缩候选构造统一计量。"""
    from .compact_tool_summary import retained_ir_facts, sent_retained_ir

    sent = projection.retained_ir_history
    ir_items, ir_tokens = retained_ir_facts(sent if sent is not None else sent_retained_ir(plan.retained_ir_history))
    return CompactCapacityFacts(
        candidate_tokens=candidate_tokens,
        input_ceiling_tokens=ceiling,
        summary_tokens=estimate_tokens(replacement),
        fixed_tokens=_active_turn_fixed_tokens(
            request, plan, effective_loaded_tool_names=effective_loaded_tool_names,
        ),
        retained_items=len(plan.retained_records),
        retained_ir_items=ir_items,
        retained_ir_tokens=ir_tokens,
        candidates_tried=1,
    )


def _validated_active_projection(projection: object) -> ConversationCompactProjection:
    if (not isinstance(projection, ConversationCompactProjection)
            or type(projection.projected_tokens) is not int
            or projection.projected_tokens < 0 or projection.material is None):
        raise ConversationCompactError("完整恢复请求投影不可用", code="COMPACT_REQUEST_PROJECTION_UNKNOWN")
    return projection


def _project_active_turn_request(
    agent: object,
    plan: _ActiveTurnArchiveCompactPlan,
    request: ActiveTurnArchiveCompactRequest,
    replacement: str,
    provider_compaction: dict[str, object] | None = None,
    *,
    replan: bool = False,
) -> _ProjectedActiveCandidate | None:
    if request.request_projector is None:
        return None
    from ..tooling.tool_search_state import ordered_carried_loaded_tool_names
    from .compact import _compact_request_input_ceiling
    from .tool_discovery import (
        admit_compact_tool_table,
        eligible_cold_compact_tool_names,
        explicit_pinned_tool_names,
        freeze_compact_tool_state,
        ir_tool_names,
        normalized_loaded_tools,
        runtime_tool_surface_fingerprint,
    )

    baseline_tools = normalized_loaded_tools(getattr(plan.binding.thread, "loaded_tool_names", ()))
    # 服务端压缩记录随候选一起交给宿主投影器（只在有记录时传关键字，旧投影器/替身签名不变）。
    extra = {"provider_compaction": provider_compaction} if provider_compaction else {}
    initial_extra = (
        {**extra, "active_loaded_tool_names": baseline_tools}
        if replan and _supports_kwarg(request.request_projector, "active_loaded_tool_names")
        else extra
    )
    next_generation = max(0, int(plan.thread.compact_generation or 0)) + 1
    projection = request.request_projector(replacement, plan.retained_records, next_generation, **initial_extra)
    raise_if_compact_interrupted(request.interrupt_check)
    projection = _validated_active_projection(projection)
    calibration = getattr(request, "calibration", None)
    # 唯一最终请求准入（与 transcript/live/native 同一 plan_compact_tool_headroom）：健康时原样保表保序，
    #   仅越线时从最冷、有效可延迟且未受保护的工具起逐一移除并重测完整请求，并冻结 CAS 工具状态。
    pins = explicit_pinned_tool_names(plan.binding.thread)
    held_all = turn_held_tool_names(plan.visible_records)
    retained_held = turn_held_tool_names(plan.retained_records)
    carried_retained = ordered_carried_loaded_tool_names(plan.retained_records)
    retained_ir_used = ir_tool_names(plan.retained_ir_history)
    protected_set = frozenset(normalized_loaded_tools([
        *pins, *held_all, *retained_held, *carried_retained, *retained_ir_used,
    ]))
    cold_tools = eligible_cold_compact_tool_names(
        agent,
        plan.binding.thread,
        loaded_tool_names=baseline_tools,
        recent_used_tool_names=turn_held_tool_names(plan.source_records),
        protected_tool_names=protected_set,
    )
    surface_fp = runtime_tool_surface_fingerprint(agent, thread=plan.binding.thread)
    tool_state = freeze_compact_tool_state(
        plan.binding.thread,
        runtime_surface_fingerprint=surface_fp,
        held_tool_names=held_all,
    )
    ceiling = _compact_request_input_ceiling(agent, plan.policy)

    def measure(names: tuple[str, ...]) -> tuple[int, object] | None:
        if not _supports_kwarg(request.request_projector, "active_loaded_tool_names"):
            return None
        selected = request.request_projector(
            replacement, plan.retained_records, next_generation, **extra, active_loaded_tool_names=names,
        )
        raise_if_compact_interrupted(request.interrupt_check)
        selected = _validated_active_projection(selected)
        if not selected.effective_loaded_tool_names_applied:
            return None
        return calibrated_compact_request_tokens(selected.projected_tokens, calibration), selected

    admission = admit_compact_tool_table(
        baseline_tools,
        baseline_tools,
        baseline_tokens=calibrated_compact_request_tokens(projection.projected_tokens, calibration),
        baseline_projection=projection,
        target_tokens=plan.policy.recovery_target_tokens,
        measure=measure,
        input_ceiling_tokens=ceiling,
        cold_tool_names=cold_tools,
        protected_tool_names=protected_set,
        interrupt_check=request.interrupt_check,
    )
    projection = admission.projection
    candidate_tokens = admission.tokens
    after_tokens = candidate_tokens
    tool_plan = admission.plan
    chosen_tools = tool_plan.loaded_tool_names if tool_plan is not None else admission.loaded_tool_names
    effective_tools = chosen_tools if chosen_tools != baseline_tools else None
    if candidate_tokens >= ceiling:
        raise ConversationCompactError(
            "完整恢复请求仍超出输入阈值或已知输出预留", code="COMPACT_CANDIDATE_TOO_LARGE",
            capacity=_capacity_facts_for_rejected_candidate(
                request, plan, replacement, projection, candidate_tokens, ceiling,
                effective_loaded_tool_names=effective_tools,
            ),
        )
    if request.projected_tokens_before is not None and candidate_tokens >= plan.projected_tokens_before:
        raise ConversationCompactError(
            f"压缩后请求体未缩小（before={plan.projected_tokens_before}, candidate={candidate_tokens}），"
            "已中止提交且未修改原会话历史与检查点；请保留原文继续或扩展保留边界后重试。",
            code="COMPACT_NO_PROGRESS",
            capacity=_capacity_facts_for_rejected_candidate(
                request, plan, replacement, projection, candidate_tokens, ceiling,
                effective_loaded_tool_names=effective_tools,
            ),
        )
    return _ProjectedActiveCandidate(
        projection=projection,
        after_tokens=after_tokens,
        kept_loaded_tool_names=chosen_tools,
        tool_plan=tool_plan,
        tool_state=tool_state,
    )


# LLM: 只在可计量路径（有 request_projector）且本次是本地语义交接（无服务端压缩项、非机械回退）时，先投影带上一代原话备份
#   与被替代工具往返失败事实的版本（compact_landmarks.carry_live_landmarks，体积不超过上一代摘要）；它被容量或进展门拒绝时
#   改投原交接，判定与不带时完全相同、原错误照常上抛。只多一次宿主纯投影，不多一次模型调用。
# 函数用途: 计量并选定要提交的回合中归档摘要，返回最终采用的摘要文本与它的完整请求投影。
def _project_with_live_carry(
    agent: object,
    plan: _ActiveTurnArchiveCompactPlan,
    request: ActiveTurnArchiveCompactRequest,
    replacement: str,
    provider_compaction: dict[str, object] | None,
) -> tuple[str, _ProjectedActiveCandidate | None]:
    from ..memory_archive.compact_semantic_summary import (
        is_live_semantic_handoff,
        live_operation_facts_entry,
    )
    from .compact_landmarks import carry_live_landmarks

    carried = replacement
    if request.request_projector is not None and not provider_compaction and is_live_semantic_handoff(replacement):
        carried, _landmark_tokens = carry_live_landmarks(
            agent, replacement, _active_turn_previous_summary(plan, request),
            thread_id=plan.thread.thread_id, facts=live_operation_facts_entry(plan.source_records),
        )
    if carried != replacement:
        try:
            return carried, _project_active_turn_request(agent, plan, request, carried, provider_compaction)
        except ConversationCompactError as exc:
            if exc.code not in {"COMPACT_CANDIDATE_TOO_LARGE", "COMPACT_NO_PROGRESS"}:
                raise
    return replacement, _project_active_turn_request(agent, plan, request, replacement, provider_compaction)


# LLM: 固定开销是宿主“只计量、不提交”入口（fixed_request_projector）在“空摘要、无保留”形态下的实测值；只在候选
#   真被拒时算一次。没有入口或投影异常时返回 None（字段缺失），不写 0、不盖住原失败；用户中断必须继续上抛。
# 函数用途: 按预计代次实测一次与保留内容无关的固定请求开销，测不出就如实缺失。
def _active_turn_fixed_tokens(
    request: ActiveTurnArchiveCompactRequest,
    plan: _ActiveTurnArchiveCompactPlan,
    *,
    effective_loaded_tool_names: tuple[str, ...] | None = None,
) -> int | None:
    if request.fixed_request_projector is None:
        return None
    try:
        next_generation = max(0, int(plan.thread.compact_generation or 0)) + 1
        if (effective_loaded_tool_names is not None
                and _supports_kwarg(request.fixed_request_projector, "active_loaded_tool_names")):
            projection = request.fixed_request_projector(
                next_generation, active_loaded_tool_names=effective_loaded_tool_names,
            )
        else:
            projection = request.fixed_request_projector(next_generation)
    except (InterruptedError, ToolCancelled):
        raise
    except Exception:
        return None
    if (not isinstance(projection, ConversationCompactProjection)
            or type(projection.projected_tokens) is not int or projection.projected_tokens < 0):
        return None
    return calibrated_compact_request_tokens(projection.projected_tokens, getattr(request, "calibration", None))


# LLM: 有缓存分叉且来源全在主请求 IR 里时，摘要请求 = 主请求前缀（同 system/工具/之前历史/当前回合 IR 截到最后一个
#   被替代调用的结果）+ 末尾摘要要求，tool_choice 交有界发送按主请求的 auto 走（模型若真返回工具调用，沿原机制无工具重试一次，
#   调用永不执行）。否则退回独立摘要：只带上一代摘要与来源 IR、空工具目录、tool_choice=none。被替代范围两种方式相同。
# 函数用途: 生成回合中归档的替换摘要，优先复用主请求缓存前缀，保留冻结的 system 面与停止信号。
def _active_turn_replacement_summary(
    agent: object,
    plan: _ActiveTurnArchiveCompactPlan,
    request: ActiveTurnArchiveCompactRequest,
) -> tuple[str, dict[str, object] | None]:
    from ..memory_archive.compact_semantic_summary import (
        LiveToolHistorySummaryRequest,
        semantic_summary_config,
        summarize_live_tool_history,
    )
    from ..settings.reasoning_effort import run_thread_id

    config = semantic_summary_config(agent)
    if not config.enabled:
        raise ValueError("active-turn carried compact semantic summary is disabled")
    provider_outcome: list[dict[str, object]] = []
    scope_id = str(getattr(plan.thread, "workspace_task_id", "") or "")
    previous_summary = _active_turn_previous_summary(plan, request)
    replacement = summarize_live_tool_history(
        LiveToolHistorySummaryRequest(
            preserve_complete_fallback=request.request_projector is not None,
            backend=getattr(agent, "backend", None),
            agent=agent,
            request_id=str(request.request_id or ""),
            run_id=scope_id,
            task_id=scope_id,
            thread_id=run_thread_id(request),
            task_prompt=str(request.task_prompt or "继续当前任务。"),
            previous_summary=previous_summary,
            max_output_chars=config.max_input_chars,
            interrupt_check=request.interrupt_check,
            provider_outcome=provider_outcome,
            calibration=getattr(request, "calibration", None),
            **_summary_source_material(plan, request, previous_summary),
        )
    )
    if not replacement:
        raise ValueError("active-turn carried compact summary is empty")
    return replacement, (provider_outcome[-1] if provider_outcome else None)


# LLM: 与来源隐藏、检查点基础同一个视图：有适用视图取视图摘要，否则取计划线程的摘要。
# 函数用途: 取回合中归档要续接的上一代摘要文本。
def _active_turn_previous_summary(
    plan: _ActiveTurnArchiveCompactPlan,
    request: ActiveTurnArchiveCompactRequest,
) -> str:
    context = request.compact_context
    return str(context.view.summary if context is not None else plan.thread.summary or "")


# LLM: 返回 LiveToolHistorySummaryRequest 的来源字段（history/fallback_history/provider_prompt/provider_history_messages/
#   tools/tool_choice/system_instruction）；分叉路径的 provider_history_messages 带着上一代摘要，摘要要求不再重复内联它；
#   分叉路径的 history 是主请求前缀（只为命中缓存），机械兜底只写 fallback_history 里的被替代来源。
# 函数用途: 按是否能复用主请求前缀，给回合中归档摘要挑选请求材料。
def _summary_source_material(
    plan: _ActiveTurnArchiveCompactPlan,
    request: ActiveTurnArchiveCompactRequest,
    previous_summary: str,
) -> dict[str, object]:
    from .compact_tool_summary import compact_tool_summary_history

    source_history = compact_tool_summary_history(plan.source_records, plan.source_ir_history)
    fork = request.cache_fork
    history = _cache_fork_history(fork, plan) if fork is not None else None
    if history is not None:
        history = _with_previous_applied_summary(history, plan, request)
        return {"history": history, "fallback_history": source_history, "provider_prompt": fork.provider_prompt,
                "provider_history_messages": fork.provider_history_messages, "tools": fork.tools,
                "tool_choice": None, "system_instruction": fork.system_instruction}
    from ..tooling.runtime_contracts import ToolChoice
    from .compact_provider_surface import (
        conversation_compact_provider_prompt,
        conversation_compact_provider_source,
    )
    from .compact_remote import provider_compaction_content

    context, surface = request.compact_context, request.provider_surface
    provider_history = tuple(conversation_compact_provider_source(
        previous_summary, context.view.generation if context is not None else plan.thread.compact_generation,
        (), volatile_sections=surface.volatile_sections,
        previous_provider_compaction=provider_compaction_content(getattr(context.view, "provider_compaction", None)) if context is not None else "",
    )) if surface is not None else ()
    return {"history": source_history,
            "provider_prompt": conversation_compact_provider_prompt(surface, "") if surface is not None else "",
            "provider_history_messages": provider_history, "tools": (),
            "tool_choice": ToolChoice.none("active_turn_summary_no_prefix"),
            "system_instruction": surface.system_instruction if surface is not None else ""}


def _expected_fork_tool_names(plan: _ActiveTurnArchiveCompactPlan) -> dict[tuple[str, ...], str] | None:
    """提取被替代调用的权威 tool_name 映射，来源内部同名冲突时返回 None。"""
    expected: dict[tuple[str, ...], str] = {}
    for record in plan.source_records:
        key = compact_tool_ref_key(record)
        name = str(record.get("tool_name") or record.get("tool") or "").strip()
        if key is None or not name:
            continue
        if key in expected and expected[key] != name:
            return None
        expected[key] = name
    for item in plan.source_ir_history:
        calls = getattr(item, "tool_calls", None)
        if not calls:
            continue
        for call in calls:
            key = compact_tool_ref_key(call)
            name = str(getattr(call, "tool_name", "") or "").strip()
            if key is None or not name:
                continue
            if key in expected and expected[key] != name:
                return None
            expected[key] = name
    return expected


def _matched_fork_end_index(
    history: tuple[object, ...],
    wanted: set[tuple[str, ...]],
    expected_names: dict[tuple[str, ...], str],
) -> int | None:
    """校验主请求 IR 中完整 4 元组调用/结果配对无冲突后，返回前缀截止索引。"""
    from ..agent_core.tool_ir_history import native_tool_result_sources
    from ..backends.tool_ir import AssistantTurn
    from ..tooling.runtime_contracts import ToolCall, ToolResult

    try:
        if not native_tool_result_sources(list(history)):
            return None
    except ConversationCompactError:
        return None

    seen_call_keys: set[tuple[str, ...]] = set()
    seen_result_keys: set[tuple[str, ...]] = set()
    active_calls: dict[str, tuple[tuple[str, ...] | None, str]] | None = None
    found: list[tuple[str, ...]] = []
    end = 0
    for index, item in enumerate(history):
        if isinstance(item, AssistantTurn):
            active_calls = None
            if not item.tool_calls:
                continue
            group: dict[str, tuple[tuple[str, ...] | None, str]] = {}
            for call in item.tool_calls:
                if not isinstance(call, ToolCall) or call.call_id in group:
                    return None
                key = compact_tool_ref_key(call)
                if key is not None:
                    if key in seen_call_keys:
                        return None
                    seen_call_keys.add(key)
                group[call.call_id] = (key, str(call.tool_name or "").strip())
            active_calls = group
            continue
        if isinstance(item, ToolResult):
            if active_calls is None or item.call_id not in active_calls:
                return None
            key, call_tool_name = active_calls[item.call_id]
            result_tool_name = str(item.tool_name or "").strip()
            if not result_tool_name or result_tool_name != call_tool_name:
                return None
            if key is not None:
                if key in seen_result_keys:
                    return None
                seen_result_keys.add(key)
                if key in wanted:
                    expected_name = expected_names.get(key)
                    if expected_name and result_tool_name != expected_name:
                        return None
                    found.append(key)
                    end = index + 1
            continue
        active_calls = None
    if len(found) != len(wanted) or set(found) != wanted:
        return None
    return end


# LLM: 只在“每个被替代调用的完整 4 元组与工具名都恰好出现一次并完整配对在主请求原生 IR 里”时分叉：前缀截到最后一个
#   被替代调用的结果为止，中间夹着的保留区或文字原样留在前缀里（摘要多看几条无害，覆盖范围不变）。跨片只在归档里的来源或
#   同 call_id 跨轮/跨run/冲突情况一律返回 None，调用方退回独立摘要，绝不丢来源或误配对。applied摘要在出站时前置，须保留。
# 函数用途: 计算缓存分叉要带的主请求 IR 前缀；不满足结构化 4 元组条件时返回 None。
def _cache_fork_history(fork: ActiveTurnCacheFork, plan: _ActiveTurnArchiveCompactPlan) -> tuple[object, ...] | None:
    from ..backends.message_adapter import is_applied_compact_summary

    if not plan.source_tool_refs:
        return None
    wanted_keys: list[tuple[str, ...]] = []
    for ref in plan.source_tool_refs:
        key = compact_tool_ref_key(ref)
        if key is None:
            return None
        wanted_keys.append(key)
    wanted = set(wanted_keys)
    if len(wanted) != len(wanted_keys):
        return None
    expected_names = _expected_fork_tool_names(plan)
    if expected_names is None:
        return None
    end = _matched_fork_end_index(fork.tool_ir_history, wanted, expected_names)
    if end is None:
        return None
    return tuple(item for index, item in enumerate(fork.tool_ir_history)
                 if index < end or is_applied_compact_summary(item))


# LLM: 恢复宿主可能把上一代摘要交给历史种子而不留在当前IR；空provider历史的缓存分叉必须继承同一适用视图。
# 已有applied项或provider历史时不重复合成；新增项只供摘要阅读，来源refs与机械兜底仍由原plan决定。
# 函数用途: 补齐没有IR载体的上一代正式摘要，使用与主请求相同的generation标题和密文。
def _with_previous_applied_summary(history, plan, request):
    from ..agent_core.tool_ir_history import applied_compact_summary_item
    from ..backends.message_adapter import is_applied_compact_summary
    from .compact_remote import provider_compaction_content

    fork, context = request.cache_fork, request.compact_context
    view = context.view if context is not None else plan.thread
    summary = str(view.summary or "")
    if not summary or fork.provider_history_messages or any(is_applied_compact_summary(item) for item in history):
        return history
    generation = view.generation if context is not None else plan.thread.compact_generation
    item = applied_compact_summary_item(summary, generation, provider_compaction_content(getattr(view, "provider_compaction", None)))
    return (item, *history)


# LLM: This helper forwards the frozen scope and summary base alongside the same interrupt check;
# progress at 92% remains between checkpoint append and CAS.
# 函数用途: 用冻结范围与摘要基础提交 active-turn Compact，并在恢复点后更新进度。
def _active_turn_capacity_signature(
    agent: object,
    plan: _ActiveTurnArchiveCompactPlan,
    request: ActiveTurnArchiveCompactRequest,
    *,
    disposition: str = "",
) -> str:
    import hashlib
    import json

    from ..tooling.tool_search_state import ordered_carried_loaded_tool_names
    from .compact import _compact_request_input_ceiling
    from .compact_tool_admission import compute_compact_capacity_signature
    from .tool_discovery import (
        eligible_cold_compact_tool_names,
        explicit_pinned_tool_names,
        ir_tool_names,
        normalized_loaded_tools,
        runtime_tool_surface_fingerprint,
    )

    ceiling = _compact_request_input_ceiling(agent, plan.policy)
    thread = plan.binding.thread
    pins = explicit_pinned_tool_names(thread)
    protected = frozenset(normalized_loaded_tools([
        *pins,
        *turn_held_tool_names(plan.visible_records),
        *turn_held_tool_names(plan.retained_records),
        *ordered_carried_loaded_tool_names(plan.retained_records),
        *ir_tool_names(plan.retained_ir_history),
    ]))
    loaded = normalized_loaded_tools(getattr(thread, "loaded_tool_names", ()))
    cold = eligible_cold_compact_tool_names(
        agent, thread, loaded_tool_names=loaded, protected_tool_names=protected,
    )
    surface_fp = runtime_tool_surface_fingerprint(agent, thread=thread)
    metadata = getattr(thread, "metadata", None) or {}
    revisions = metadata.get("discovered_tool_revisions") if isinstance(metadata, Mapping) else None
    source_digest = hashlib.sha256(json.dumps({
        "compact_generation": int(getattr(thread, "compact_generation", 0) or 0),
        "source_call_ids": plan.source_call_ids,
        "retained_call_ids": plan.retained_call_ids,
        "task_prompt": str(getattr(request, "task_prompt", "") or ""),
    }, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("utf-8")).hexdigest()
    calibration = getattr(request, "calibration", None)
    cal_digest = ""
    if calibration is not None:
        cal_digest = f"{getattr(calibration, 'raw_estimated_tokens', '')}:{getattr(calibration, 'provider_input_tokens', '')}:{getattr(calibration, 'context_surface_fingerprint', '')}"
    model_id = str(getattr(getattr(agent, "backend", None), "model", None) or getattr(getattr(agent, "config", None), "model", None) or "")
    return compute_compact_capacity_signature(
        track="active_turn",
        model_id=model_id,
        context_window=plan.policy.context_window_tokens,
        recovery_target_tokens=plan.policy.recovery_target_tokens,
        input_ceiling_tokens=ceiling,
        runtime_surface_fingerprint=surface_fp,
        loaded_tool_names=loaded,
        pinned_tool_names=pins,
        protected_tool_names=protected,
        cold_tool_names=cold,
        history_revisions=revisions if isinstance(revisions, Mapping) else None,
        source_digest=source_digest,
        calibration_digest=cal_digest,
        disposition=disposition,
    )


def _active_turn_exhaustion_record(
    agent: object,
    plan: _ActiveTurnArchiveCompactPlan,
    request: ActiveTurnArchiveCompactRequest,
    *,
    disposition: str,
    tokens: int,
    ceiling: int,
) -> dict[str, object]:
    from .compact_tool_admission import build_compact_capacity_exhaustion_record

    sig = _active_turn_capacity_signature(agent, plan, request, disposition=disposition)
    return build_compact_capacity_exhaustion_record(
        signature=sig,
        disposition=disposition,
        compact_generation=int(getattr(plan.binding.thread, "compact_generation", 0) or 0),
        tokens=tokens,
        target_tokens=plan.policy.recovery_target_tokens,
        input_ceiling_tokens=ceiling,
    )


def _commit_active_turn_compact(
    agent: object,
    plan: _ActiveTurnArchiveCompactPlan,
    request: ActiveTurnArchiveCompactRequest,
    replacement: str,
    after_tokens: int,
    *,
    provider_compaction: dict[str, object] | None = None,
    kept_loaded_tool_names: tuple[str, ...] | None = None,
    expected_tool_state: object | None = None,
    capacity_exhaustion: dict[str, object] | None = None,
    clear_capacity_exhaustion: bool = False,
) -> ConversationThread:
    return commit_live_tool_compact(
        agent,
        plan.binding,
        LiveToolCompactCommitRequest(
            summary=replacement,
            provider_compaction=provider_compaction,
            turn_tool_names=turn_held_tool_names(plan.visible_records),
            source_tool_call_ids=plan.source_call_ids,
            source_tool_refs=plan.source_tool_refs,
            retained_tool_refs=plan.retained_tool_refs,
            retained_tool_call_ids=plan.retained_call_ids,
            projected_tokens_before=plan.projected_tokens_before,
            projected_tokens_after=after_tokens,
            policy=plan.policy,
            request_id=str(request.request_id or ""),
            attempt_id=str(request.attempt_id or request.request_id or ""),
            summary_base_checkpoint_id=(
                request.compact_context.view.checkpoint_id
                if request.compact_context is not None else None
            ),
            forced=True,
            interrupt_check=request.interrupt_check,
            kept_loaded_tool_names=kept_loaded_tool_names,
            expected_tool_state=expected_tool_state,
            capacity_exhaustion=capacity_exhaustion,
            clear_capacity_exhaustion=clear_capacity_exhaustion,
            after_checkpoint=lambda: _emit_progress(
                request.progress_callback,
                plan.progress,
                phase="progress",
                stage="committing",
                percent=92,
                after_tokens=after_tokens,
            ),
        ),
    )


# LLM: The newest whole records are retained up to the shared recent-tail token budget. At least
# one older record remains eligible for replacement when possible; no record body is clipped.
# 函数用途: 从尾部选择仍直接给模型看的近期完整调用，超预算的旧调用交给摘要。
def _recent_records_within_budget(
    known_records: list[dict[str, object]],
    token_budget: int,
) -> list[dict[str, object]]:
    if len(known_records) <= 1:
        return []
    budget = max(1, int(token_budget or 0))
    selected: list[dict[str, object]] = []
    used = 0
    for item in reversed(known_records[1:]):
        cost = max(1, estimate_tokens(item))
        if selected and used + cost > budget:
            break
        if not selected and cost > budget:
            break
        selected.append(item)
        used += cost
    selected.reverse()
    return selected


# LLM: The exact agent thread takes precedence over its parent conversation thread. This mirrors
# live-tool binding and prevents a delegated Compact from advancing the parent's generation.
# 函数用途: 按结构化属性加载本代理自己的唯一会话线程，缺失或损坏时停止恢复。
def _load_authoritative_thread(agent: object, task_attributes: object) -> ConversationThread:
    attrs = task_attributes if isinstance(task_attributes, Mapping) else {}
    thread_id = str(
        attrs.get(AGENT_THREAD_ID_ATTR) or attrs.get("conversation_thread_id") or ""
    ).strip()
    store = getattr(agent, "conversation_store", None)
    if not thread_id or store is None:
        raise OSError("authoritative active turn has no conversation thread store")
    thread, load_error = store.threads.load_report(thread_id)
    if load_error is not None or thread is None:
        raise OSError("authoritative active turn conversation thread is unavailable")
    return thread


# LLM: typed应用视图由宿主冻结；显式当前线程必须匹配，child优先自身线程。无任务后台可缺任务属性，不补属性以免误升任务。
# 函数用途: 核对已有线程声明与适用摘要一致；缺声明时沿原视图，独立transcript权限门仍负责覆盖和提交。
def _assert_context_thread(task_attributes: object, context: AppliedCompactContext) -> None:
    attrs = task_attributes if isinstance(task_attributes, Mapping) else {}
    thread_id = str(attrs.get(AGENT_THREAD_ID_ATTR) or attrs.get("conversation_thread_id") or "").strip()
    if thread_id and thread_id != context.thread_id:
        raise OSError("Compact 应用视图与当前线程不匹配")


# LLM: 进度只是展示投影，普通回调错误不影响提交；显式typed取消必须透传，不能被UI容错吞掉。
# 函数用途: 发出同一压缩操作的阶段与百分比，保留真正停止信号，忽略界面断连错误。
def _emit_progress(
    callback: Callable[[dict[str, object]], object] | None,
    base: dict[str, object],
    *,
    phase: str,
    stage: str,
    percent: int,
    after_tokens: int = 0,
    failure: BaseException | None = None,
) -> None:
    payload = {
        "schema": CONVERSATION_COMPACT_PROGRESS_SCHEMA,
        **{key: value for key, value in base.items() if not key.startswith("_")},
        "phase": str(phase),
        "stage": str(stage),
        "percent": min(100, max(0, int(percent or 0))),
        "after_tokens": max(0, int(after_tokens or 0)),
        "error_code": "",
    }
    if failure is not None:
        payload.update(compact_failure_progress_fields(failure))
    import logging

    from .compact_progress import CompactProgressTiming

    timing = base.get("_timing")
    if not isinstance(timing, CompactProgressTiming):
        timing = CompactProgressTiming()
        base["_timing"] = timing
    timing.apply(payload, logger=logging.getLogger(__name__), thread_id=base.get("_thread_id", ""))
    if callback is None:
        return
    try:
        callback(payload)
    except (InterruptedError, ToolCancelled):
        raise
    except Exception:
        return


# LLM: This helper accepts only the typed transcript-authority flag; user text cannot enable writes.
# 函数用途: 判断本轮是否允许把恢复压缩提交到唯一会话账本。
def _transcript_authoritative(attributes: object) -> bool:
    return bool(
        isinstance(attributes, Mapping)
        and attributes.get(CONVERSATION_TRANSCRIPT_AUTHORITATIVE_ATTR) is True
    )


__all__ = [
    "ActiveTurnArchiveCompactRequest",
    "ActiveTurnArchiveCompactResult",
    "CarriedToolCompactSource",
    "compact_carried_active_turn_archive",
    "model_visible_active_turn_tool_calls",
    "partition_carried_tool_records",
]
