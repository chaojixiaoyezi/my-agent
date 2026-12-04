# LLM: 候选复读及原锁内接纳均拒绝坏历史，线程池只消费原执行轮；类型化拒绝生成未应用记录，联测取消、重试和排队。
# 模块用途: 组织子代理批次，固定执行身份；过期坏账候选不得入队或取得启动权。
from __future__ import annotations

from dataclasses import replace

"""Runner candidate collection and batch execution for dispatch mixins."""

from ....contracts.diagnostics import redact_diagnostic_text
from ....runtime_db.operations import RuntimeConflictError
from ....runtime_errors import compact_error_message
from ....subagents.process_control import BackgroundStartUpdate
from ....subagents.services.dispatch.params import DispatchRecordParams
from ....subagents.services.lifecycle_runner_attempts import RunnerRecoveryHistoryUnknownError
from ....subagents.services.recovery.strategy import recovery_count
from ...runner.dispatch import (
    _runner_retry_reason,
    runner_failure_retry_limit,
)
from ...runner.dispatch_record import RunnerDispatchRecordParams, runner_dispatch_record
from ...runner.gate import (
    ConcurrentRunnerParams,
    RunnerFailureParams,
    SingleRunnerParams,
    get_task_timeout,
    handle_runner_failure,
    resolve_runner_config,
    run_concurrent_runners,
    run_single_runner,
)
from ..run_scope import remembered_orchestration_run_ids
from .collaboration_candidates import (
    collaboration_candidate_limit,
    collaboration_request_runner_candidates_report,
)
from .conversation_lifecycle_gate import conversation_lifecycle_decisions
from .limiter import RunnerJobLimitResult, limit_runner_jobs
from .params import DispatchContext, DispatchParams, RunnerBatchContext
from .refs import dispatch_scope_tasks
from .runner_candidates import (
    _is_explicit_recovery_dispatch,
    _runner_candidates_for_context,
)
from .runner_records import (
    collaboration_candidate_load_error_record,
    conversation_lifecycle_gate_record,
    dry_runner_record,
    multi_runner_instruction_record,
    recovery_history_blocked_runner_record,
)
from .runner_selection import (
    invalid_include_run_ids_record,
    requested_include_ids,
    scoped_current_turn_runner_tasks,
    scoped_runner_tasks,
)

RUNNER_ROLE_BLOCKED = "runner_role_blocked"
RUNNER_ROLE_BLOCK_RECEIPT_UNCONFIRMED = "runner_role_block_receipt_unconfirmed"
RUNNER_SLICE_DEFERRED = "runner_slice_deferred"
RUNNER_RESERVATION_INVALID = "runner_reservation_invalid"
RUNNER_ROLE_BLOCKED_MESSAGE = "角色接纳配额不足，本批未启动。可检查 runner_role_limits 后重新派工。"


# LLM: 缺少代理、派工上下文或参数即拒绝；复制已有记录进入批次，执行后将有效指令回写派工上下文。
# 函数用途: 为单轮派工组织 runner 阶段上下文并返回累积执行记录。
def run_dispatch_runner_stage(
    agent=None,
    *,
    ctx: DispatchContext | None = None,
    params: DispatchParams | None = None,
    records: list | None = None,
) -> list:
    if agent is None or ctx is None or params is None:
        raise TypeError("run_dispatch_runner_stage requires agent, ctx, and params")
    batch_ctx = RunnerBatchContext(
        pending_runner_jobs=[],
        runner_concurrency=0,
        runner_timeout_seconds=0,
        effective_runner_instruction=ctx.runner_instruction,
        max_cards=params.max_cards,
        probe=params.probe,
        records=list(records or []),
        execution_plan=ctx.execution_plan,
    )
    records = execute_runner_jobs(agent, ctx, batch_ctx)
    ctx.runner_instruction = batch_ctx.effective_runner_instruction
    return records


# LLM: 普通失败的重跑次数只读配置 runner_failure_retry_limit（唯一的家）；候选接纳、协作请求合并与并发限流顺序不变，
#   无进展阈值按同一能力配置透传，0关闭；会预留runner启动并执行批次（有副作用）。
# 函数用途: 挑出本次要跑的子代理 run 并按并发上限执行，返回派工记录。
def execute_runner_jobs(agent, ctx: DispatchContext, batch: RunnerBatchContext) -> list:
    selection_records, pending_runner_jobs = _collect_dispatch_runner_jobs(agent, ctx)
    batch.records = [*batch.records, *selection_records]
    if not pending_runner_jobs:
        return batch.records
    batch.pending_runner_jobs = pending_runner_jobs
    return _run_runner_jobs_with_limit(agent, ctx, batch)


def background_role_blocked_run_ids(agent, ctx: DispatchContext) -> set[str]:
    if not _runner_role_limits(getattr(agent, "config", None)):
        return set()
    _, pending_runner_jobs = _collect_dispatch_runner_jobs(agent, ctx)
    return {run_id for run_id, _, _ in _runner_job_limits(agent, pending_runner_jobs).role_blocked_jobs}


def _collect_dispatch_runner_jobs(agent, ctx: DispatchContext) -> tuple[list, list]:
    from .tool_helpers import _dispatch_capability_config

    records = []
    runner_retry_limit = runner_failure_retry_limit(agent.config)
    all_tasks = dispatch_scope_tasks(agent, ctx)
    active_run_ids = remembered_orchestration_run_ids(agent)
    scoped_tasks = scoped_current_turn_runner_tasks(
        scoped_runner_tasks(all_tasks, ctx),
        ctx,
        active_run_ids=active_run_ids,
    )
    selection_record = invalid_include_run_ids_record(agent, ctx, all_tasks, scoped_tasks)
    if selection_record is not None:
        # 只有无效 include 才补当前 scope 名册，保留原排除和后缀诊断，不读其它请求历史。
        visible = dispatch_scope_tasks(agent, replace(ctx, include_run_ids=None))
        selection_record = invalid_include_run_ids_record(agent, ctx, visible, scoped_tasks)
        records.append(selection_record)
        return records, []
    runner_candidates = _runner_candidates_for_context(
        scoped_tasks,
        ctx,
        runner_retry_limit,
        runtime_policy=getattr(agent, "runtime_guard_policy", None),
        no_progress_attempt_limit=_dispatch_capability_config(agent).subagent_no_progress_attempt_limit,
    )
    collaboration_report = collaboration_request_runner_candidates_report(agent, scoped_tasks)
    collaboration_candidates = collaboration_report.candidates
    if collaboration_report.load_errors:
        records.append(collaboration_candidate_load_error_record(agent, ctx, collaboration_report.load_errors))
    candidate_limit = collaboration_candidate_limit(
        agent,
        ctx,
        collaboration_candidates,
        has_explicit_run_ids=bool(requested_include_ids(ctx)),
    )
    runner_candidates = _merge_runner_candidates(
        collaboration_candidates,
        runner_candidates,
        limit=candidate_limit,
    )
    dry_records, pending_runner_jobs = collect_runner_candidates(
        agent, ctx, runner_retry_limit, runner_candidates
    )
    records.extend(dry_records)
    return records, pending_runner_jobs


# LLM: 按主列表优先的顺序合并，以非空 run ID 去重；非正限额表示不截断，不修改输入列表或任务。
# 函数用途: 将协作候选与普通候选合成有序、限额内的派工列表。
def _merge_runner_candidates(primary: list, secondary: list, *, limit: int) -> list:
    merged = []
    seen: set[str] = set()
    for task in [*primary, *secondary]:
        run_id = str(getattr(task, "id", "") or "")
        if not run_id or run_id in seen:
            continue
        seen.add(run_id)
        merged.append(task)
    if limit <= 0:
        return merged
    return merged[:limit]


# LLM: 最新canonical坏历史在入队前硬拒绝；预留口锁内类型化拒绝也转正式记录，不能只重算空retry reason继续；阈值/map合同不变。
# 函数用途: 复核并固定可执行工作，坏账不入队、不预留且留下未应用记录，正常首次启动不要求retry reason。
def collect_runner_candidates(agent, ctx: DispatchContext, runner_retry_limit: int, runner_candidates: list):
    from ....subagents.runner_start import reserve_runner_start
    from .tool_helpers import _dispatch_capability_config

    pending_runner_jobs, dry_records = [], []
    supplied_attempts = ctx.expected_attempt_ids
    admitted_attempts = dict(supplied_attempts or {})
    resume_run_ids = (
        set(requested_include_ids(ctx))
        if _is_explicit_recovery_dispatch(ctx)
        else set()
    )
    decisions = conversation_lifecycle_decisions(
        agent,
        runner_candidates,
        resume_run_ids=resume_run_ids,
    )
    for task in runner_candidates:
        decision = decisions[str(getattr(task, "id", "") or "")]
        if not decision.allowed:
            dry_records.append(conversation_lifecycle_gate_record(agent, ctx, task, decision))
            continue
        before = agent.subagents.load(task.id)
        if recovery_count(before, "recovery_history_unknown_count"):
            dry_records.append(recovery_history_blocked_runner_record(agent, ctx, before))
            continue
        retry_reason = _runner_retry_reason(
            before,
            runner_retry_limit,
            runtime_policy=getattr(agent, "runtime_guard_policy", None),
            no_progress_attempt_limit=_dispatch_capability_config(agent).subagent_no_progress_attempt_limit,
        )
        if ctx.execution_plan.mutate_state:
            if ctx.should_start_runners:
                expected = supplied_attempts[task.id] if supplied_attempts is not None else None
                launch = (getattr(before, "attributes", None) or {}).get("background_start")
                if (ctx.background_launch_id and isinstance(launch, dict)
                        and launch.get("launch_id") == ctx.background_launch_id
                        and launch.get("status") == "reclaimed"):
                    dry_records.append(_runner_selection_record(agent, before, RUNNER_RESERVATION_INVALID))
                    continue
                try:
                    admitted = reserve_runner_start(
                        agent.subagents, task.id, expected_attempt_id=expected,
                        resume_user_stop=task.id in resume_run_ids,
                        launch_id=ctx.background_launch_id,
                    )
                except RunnerRecoveryHistoryUnknownError:
                    dry_records.append(recovery_history_blocked_runner_record(agent, ctx, before))
                    continue
                except RuntimeConflictError:
                    if not ctx.background_launch_id or expected is None:
                        raise
                    dry_records.append(_runner_selection_record(agent, before, RUNNER_RESERVATION_INVALID))
                    continue
                admitted_attempts[task.id] = admitted
            pending_runner_jobs.append((task.id, before, retry_reason))
            continue
        dry_records.append(dry_runner_record(agent, ctx, (task, before, retry_reason)))
    ctx.expected_attempt_ids = admitted_attempts
    return dry_records, pending_runner_jobs


# LLM: 限流不能改变已接纳工作项的执行轮，批次复制同一映射。
# 函数用途: 应用并发限制并交给统一 runner 批次入口。
def _run_runner_jobs_with_limit(agent, ctx: DispatchContext, batch: RunnerBatchContext) -> list:
    batch.expected_attempt_ids = dict(ctx.expected_attempt_ids or {})
    limits = _runner_job_limits(agent, batch.pending_runner_jobs)
    for _, task, _ in limits.role_blocked_jobs:
        batch.records.append(_runner_selection_record(agent, task, RUNNER_ROLE_BLOCKED))
        if ctx.background_launch_id and ctx.should_start_runners:
            _release_role_blocked_launch(agent, ctx, batch, task)
    for _, task, _ in limits.deferred_jobs:
        batch.records.append(_runner_selection_record(agent, task, RUNNER_SLICE_DEFERRED))

    continue_slices = ctx.background_launch_id and ctx.should_start_runners and limits.deferred_jobs
    batch.pending_runner_jobs = (
        [*limits.allowed_jobs, *limits.deferred_jobs] if continue_slices else limits.allowed_jobs
    )
    _guard_multi_runner_instruction(agent, ctx, batch)
    batch.pending_runner_jobs = limits.allowed_jobs
    batch.records = run_runner_batch(agent, batch)
    if continue_slices:
        # 同一后台宿主持有整个批次，续片沿用原预留并在执行前复核，角色配额仍按整批计算。
        width = len(limits.allowed_jobs)
        for offset in range(0, len(limits.deferred_jobs), width):
            jobs = limits.deferred_jobs[offset:offset + width]
            batch.pending_runner_jobs = _refresh_runner_slice(agent, ctx, batch, jobs)
            batch.records = run_runner_batch(agent, batch)
    return batch.records


def role_blocked_launch_error() -> str:
    return f"{RUNNER_ROLE_BLOCKED}: {RUNNER_ROLE_BLOCKED_MESSAGE}"


def _release_role_blocked_launch(agent, ctx: DispatchContext, batch: RunnerBatchContext, task) -> None:
    # 释放本次启动占用，保留未执行轮次。reclaimed 栅栏拒绝独立 CLI 对整批迟到的 finished 回执。
    try:
        agent.subagents.lifecycle.update_background_start(task.id, BackgroundStartUpdate(
            launch_id=ctx.background_launch_id, status="reclaimed", error=role_blocked_launch_error(),
            attempt_id=batch.expected_attempt_ids[task.id],
        ), root_id=ctx.root_id)
    except Exception as exc:
        error = redact_diagnostic_text(f"{type(exc).__name__}: {compact_error_message(exc)}")
        batch.records.append(_runner_selection_record(
            agent, task, RUNNER_ROLE_BLOCK_RECEIPT_UNCONFIRMED,
            message=f"{error}。本批未启动此成员，请刷新任务并核对原启动回执。",
        ))


def _refresh_runner_slice(agent, ctx: DispatchContext, batch: RunnerBatchContext, jobs: list) -> list:
    from .tool_helpers import _dispatch_capability_config

    run_ids = [run_id for run_id, _, _ in jobs]
    slice_ctx = replace(
        ctx, include_run_ids=run_ids,
        expected_attempt_ids={run_id: batch.expected_attempt_ids[run_id] for run_id in run_ids},
    )
    current = []
    for run_id, before, _ in jobs:
        try:
            latest = agent.subagents.load(run_id)
        except FileNotFoundError:
            batch.records.append(_runner_selection_record(agent, before, RUNNER_RESERVATION_INVALID))
            continue
        launch = (latest.attributes or {}).get("background_start") or {}
        if (not isinstance(launch, dict)
                or launch.get("launch_id") != ctx.background_launch_id
                or launch.get("attempt_id") != batch.expected_attempt_ids[run_id]
                or launch.get("status") not in {"launching", "running"}):
            batch.records.append(_runner_selection_record(agent, latest, RUNNER_RESERVATION_INVALID))
            continue
        current.append(latest)
    retry_limit = runner_failure_retry_limit(agent.config)
    candidates = _runner_candidates_for_context(
        current, slice_ctx, retry_limit,
        runtime_policy=getattr(agent, "runtime_guard_policy", None),
        no_progress_attempt_limit=_dispatch_capability_config(agent).subagent_no_progress_attempt_limit,
    )
    selected = {task.id for task in candidates}
    for task in current:
        if task.id not in selected:
            batch.records.append(_runner_selection_record(agent, task, RUNNER_RESERVATION_INVALID))
    records, pending = collect_runner_candidates(agent, slice_ctx, retry_limit, candidates)
    batch.records.extend(records)
    return pending


def _runner_selection_record(agent, task, action: str, *, message: str = ""):
    messages = {
        RUNNER_ROLE_BLOCKED: RUNNER_ROLE_BLOCKED_MESSAGE,
        RUNNER_SLICE_DEFERRED: "本启动切片已满，保留预留执行轮等待下一切片。",
        RUNNER_RESERVATION_INVALID: "原启动预留或派工资格已变化，本次未启动。请刷新原任务状态。",
    }
    return agent.subagents.dispatch.make_dispatch_record(params=DispatchRecordParams(
        step="runner_selection", action=action, run_id=task.id, dry_run=False, applied=False,
        ok=action == RUNNER_SLICE_DEFERRED, message=message or messages[action],
        before_status=task.status, after_status=task.status,
        evidence_paths=[str(task.task_dir)] if task.task_dir else [],
    ))


def _limited_runner_jobs(agent, pending_runner_jobs: list) -> list:
    return _runner_job_limits(agent, pending_runner_jobs).allowed_jobs


def _runner_job_limits(agent, pending_runner_jobs: list) -> RunnerJobLimitResult:
    _, _, runner_start_rate = resolve_runner_config(agent.config, len(pending_runner_jobs))
    return limit_runner_jobs(
        pending_runner_jobs,
        runner_start_rate=runner_start_rate,
        role_limits=_runner_role_limits(agent.config),
    )


# LLM: 仅当多项工作共享非空指令时追加防误用记录并清空批次指令；单任务或空指令不受影响。
# 函数用途: 防止同一条可能针对单个任务的 runner 指令被广播到多个任务。
def _guard_multi_runner_instruction(agent, ctx: DispatchContext, batch: RunnerBatchContext) -> None:
    if len(batch.pending_runner_jobs) <= 1 or not str(batch.effective_runner_instruction or "").strip():
        return
    task_dirs = [str(before.task_dir) for _, before, _ in batch.pending_runner_jobs if before.task_dir]
    batch.records.append(multi_runner_instruction_record(agent, ctx, task_dirs))
    batch.effective_runner_instruction = ""


# LLM: 非字典视为空限制；只接收非负严格整数，bool及强转值跳过，零明确禁止本批接纳，不修改输入。
# 函数用途: 为批次限流器生成角色接纳限额，不把它当作跨批次并发上限。
def _runner_role_limits(config) -> dict[str, int]:
    raw = getattr(config, "runner_role_limits", {})
    if not isinstance(raw, dict):
        return {}
    return {str(role): limit for role, limit in raw.items() if type(limit) is int and limit >= 0}


# LLM: 从代理配置解析超时和并发并写入批次上下文；只有允许启动且并发大于一才走并行，否则逐项委托。
# 函数用途: 为已接纳的工作选择并行或顺序 runner 执行入口。
def run_runner_batch(agent, ctx: RunnerBatchContext) -> list:
    runner_timeout_seconds, runner_concurrency, _ = resolve_runner_config(
        agent.config, len(ctx.pending_runner_jobs)
    )
    ctx.runner_timeout_seconds = runner_timeout_seconds
    if runner_concurrency > 1 and ctx.execution_plan.start_runners:
        ctx.runner_concurrency = runner_concurrency
        return _run_concurrent_batch(agent, ctx)
    return _run_sequential_batch(agent, ctx)


# LLM: 并行工作参数携带完整身份 map；不得因某个工作失败而写另一轮结果。
# 函数用途: 并行执行已接纳工作，并按原任务顺序收集结果。
def _run_concurrent_batch(agent, ctx: RunnerBatchContext) -> list:
    completed = run_concurrent_runners(
        ConcurrentRunnerParams(
            agent=agent,
            pending_jobs=ctx.pending_runner_jobs,
            runner_concurrency=ctx.runner_concurrency,
            runner_timeout_seconds=ctx.runner_timeout_seconds,
            instruction=ctx.effective_runner_instruction,
            start_runners=ctx.execution_plan.start_runners,
            max_cards=ctx.max_cards,
            probe=ctx.probe,
            expected_attempt_ids=ctx.expected_attempt_ids,
        )
    )
    unsettled_error = None
    for run_id, before, retry_reason in ctx.pending_runner_jobs:
        outcome = completed[run_id]
        if isinstance(outcome, Exception):
            if unsettled_error is None:
                unsettled_error = outcome
            continue
        result, after = outcome
        _append_runner_record(agent, ctx, ((run_id, before, retry_reason), after, result))
    if unsettled_error is not None:
        raise unsettled_error
    return ctx.records


# LLM: 顺序排队同样使用接纳时的执行轮；上一项耗时不能让下一项重新领取新 current。
# 函数用途: 逐项执行固定工作批次，记录每项实际结果。
def _run_sequential_batch(agent, ctx: RunnerBatchContext) -> list:
    for run_id, before, retry_reason in ctx.pending_runner_jobs:
        result = run_single_runner(
            SingleRunnerParams(
                agent=agent,
                run_id=run_id,
                task_timeout=get_task_timeout(before, ctx.runner_timeout_seconds, agent.config),
                instruction=ctx.effective_runner_instruction,
                start_runner=ctx.execution_plan.start_runners,
                max_cards=ctx.max_cards,
                probe=ctx.probe,
                retry_reason=retry_reason,
                expected_attempt_id=ctx.expected_attempt_ids[run_id] if ctx.execution_plan.start_runners else None,
            )
        )
        _append_runner_record(
            agent,
            ctx,
            ((run_id, before, retry_reason), agent.subagents.load(run_id), result),
        )
    return ctx.records


# LLM: 用执行前后快照和真实结果追加派工记录；实际启动失败时调用失败处理器，可能更新后续工作的有效指令。
# 函数用途: 为并行和顺序路径统一记录单项执行结果并承接失败后的批次处理。
def _append_runner_record(
    agent,
    ctx: RunnerBatchContext,
    record_input: tuple[tuple[str, object, str], object, object],
) -> None:
    pending_job, after, result = record_input
    run_id, before, retry_reason = pending_job
    ctx.records.append(
        runner_dispatch_record(
            RunnerDispatchRecordParams(
                agent=agent,
                run_id=run_id,
                before=before,
                after=after,
                result=result,
                retry_reason=retry_reason,
                start_runner=ctx.execution_plan.start_runners,
            )
        )
    )
    if not result.ok and ctx.execution_plan.start_runners:
        ctx.effective_runner_instruction = handle_runner_failure(
            RunnerFailureParams(
                agent=agent,
                run_id=run_id,
                before=before,
                result=result,
                effective_instruction=ctx.effective_runner_instruction,
            )
        )
