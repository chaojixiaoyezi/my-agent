# LLM: 正MP沿原请求短事务限制既有写者，不改变main canonical/RuntimeDB/F4和Count0逻辑，检查所有原调用方锁序。
# 模块用途: 维护原子代理写入与收口，原执行撤权后拒绝迟到副作用。

# LLM: 此服务是初次结果提交的依赖装配边界；runner 结果服务先核对 exact attempt，再组装并保存结果；运行账结算和父级通知交给唯一提交模块按原顺序推进。
#   lesson 账本（record_lesson 工具写的 lessons.jsonl）在提取阶段读回并合并进 lessons；账本经验不依赖结构化输出也会记成候选。
# 模块用途: 保存通过准入的子代理本轮结果与文件交接，调用既有可恢复收口链。
from __future__ import annotations

from ...common.request_execution_ports import (
    gateway_short_transaction,
    raise_if_transport_uncertain,
)

"""Runner result recording and debrief persistence service."""

import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

from ...capability.skill_proposals import lesson_candidate_eligible, lesson_carrier
from .. import debug_trace, runner_completion_wake
from ..lesson_ledger import (
    LEDGER_ABSENT,
    LessonLedgerReport,
    merge_lesson_texts,
    read_lesson_ledger,
)
from ..manager_runner_result_payload import (
    BuildAndPersistContext,
    RecordRunnerResultParams,
    _ApplyStatusParams,
    _ExtractedOutput,
    apply_status_and_build_payload,
)
from ..models import SubAgentParsedOutput, SubAgentRunnerResult, SubAgentTask, TaskStatus
from ..result_processors import (
    RunnerResultContext,
    _append_runner_debrief_content,
    _build_runner_result,
    _process_structured_output,
    _write_runner_result_files,
    merge_actual_tools_for_unparsed,
)
from ..result_registered_artifacts import collect_registered_artifacts
from ..runner_rendering import render_runner_result_markdown
from ..runner_result_admission import reject_stale_runner_result
from ..tool_failure_ledger import record_tool_failure_ledger
from ..utils import _apply_missing_paths
from .executor_recovery import record_takeover_hint
from .runner_result_commit import commit_runner_result, prepare_runner_result_commit
from .runtime_closeout import deliver_parent_wake


def _runner_append_debrief(task, parsed):
    """Append runner debrief content."""
    _append_runner_debrief_content(task, parsed)


# LLM: 自学习提案是结果交付后的可选旁支：manager.skill_proposals 仅在 enable_self_learning 开启时由组合根注入；
#   这里只把本批已落盘Candidate交给它生成待确认提案；正式安装必须沿用户确认入口，不能由runner自动确认，
#   确认被闸门拒绝的提案保持待确认；任何异常只变成工作日志片段，绝不影响结果保存、提交或父级通知。
# 函数用途: 为本次lesson候选生成待用户确认的Skill提案，返回工作日志事实，不安装正式内容。
# LLM: 原MP只读真实原进程/claim来源，typed未知原样越过普通catch；保main Count0及原恢复顺序，不以TTL/PID猜退出或补权限。
# 函数用途: 继续原子代理监督或收口，来源未核实时保留责任而不自动重跑。
def _skill_proposal_note(manager, memory_candidates: list, *, completed: bool = True) -> str:
    # V2-4：自主 runner 流程严禁生成 S1 待确认 Skill 提案；程序型 lesson 只经宿主回调路由到学习 FIFO。
    if not completed or not memory_candidates:
        return ""
    procedural = [
        item
        for item in memory_candidates
        if lesson_candidate_eligible(item) and lesson_carrier(item) == "skill"
    ]
    if not procedural:
        return ""
    callback = getattr(manager, "enqueue_lesson_candidates", None)
    if not callable(callback):
        # 回调未挂载时保留候选等待重放，严禁回退生成 S1 待确认弹窗提案。
        return (
            f" skill_carrier_queued=0 skill_carrier_duplicate=0"
            f" skill_carrier_deferred={len(procedural)} skill_carrier_refused=0"
            f" skill_carrier_code=SKILL_CARRIER_UNAVAILABLE"
        )
    try:
        outcome = callback(procedural)
    except Exception as exc:  # noqa: BLE001 - 可选载体入队失败不得影响子代理结果交付。
        raise_if_transport_uncertain(exc)
        return f" skill_carrier_error={type(exc).__name__} skill_carrier_deferred={len(procedural)}"
    if not isinstance(outcome, Mapping):
        return f" skill_carrier_error=InvalidCarrierResult skill_carrier_deferred={len(procedural)}"
    queued_raw = outcome.get("queued")
    refused_raw = outcome.get("refused")
    deferred_raw = outcome.get("deferred")
    if (
        not isinstance(queued_raw, (list, tuple))
        or not isinstance(refused_raw, (list, tuple))
        or not isinstance(deferred_raw, (list, tuple))
    ):
        return f" skill_carrier_error=InvalidCarrierResult skill_carrier_deferred={len(procedural)}"
    queued_new = 0
    queued_dup = 0
    for entry in queued_raw:
        if not isinstance(entry, Mapping):
            continue
        if entry.get("status") == "duplicate":
            queued_dup += 1
        else:
            queued_new += 1
    return (
        f" skill_carrier_queued={queued_new}"
        f" skill_carrier_duplicate={queued_dup}"
        f" skill_carrier_deferred={len(deferred_raw)}"
        f" skill_carrier_refused={len(refused_raw)}"
    )


# LLM: 只处理“该 run 已无在途 attempt、结果却带着一个未登记为放弃的 attempt”这一种重复结果：
#   经 manager.mutate 在最新权威状态上复核同一条件后追加 runner_abandoned_attempt_ids，不与并发新派 attempt 丢更新；
#   之后同一 attempt 的重放按已放弃快速拒绝。接管态、dry-run、空 attempt 与仍有在途 attempt 一律不动；写失败不影响拒绝结果。
#   60-TUI 实测：6 个 run 的结果反复以“inactive attempt”被拒却从不收口，每 62 秒被当成孤儿重拉一次。
# 函数用途: 把重复到达的非在途 attempt 结果标记为已放弃。
def _abandon_inactive_duplicate_attempt(manager, task, params) -> None:
    attempt_id = str(getattr(params, "attempt_id", "") or "").strip()
    if getattr(params, "dry_run", False) or not attempt_id or not _inactive_duplicate(task, attempt_id):
        return

    def reducer(current):
        if _inactive_duplicate(current, attempt_id):
            current.runner_abandoned_attempt_ids.append(attempt_id)

    try:
        manager.mutate(task.id, reducer)
    except Exception:
        return


# 函数用途: 判断一个 attempt 结果是否属于“无在途 attempt 且尚未登记放弃”的重复结果。
def _inactive_duplicate(task, attempt_id: str) -> bool:
    return not (str(getattr(task, "status", "") or "").upper() == "TAKEN_OVER" or getattr(task, "takeover_by", None)
                or str(getattr(task, "runner_active_attempt_id", "") or "").strip()
                or attempt_id in (getattr(task, "runner_abandoned_attempt_ids", None) or []))


# LLM: lessons 为合并后的最终列表；lesson_ledger 默认 absent，保持旧调用方按位置构造不变。
# 类用途: 打包结果落盘后副作用需要的载荷、解析结果与经验来源。
@dataclass
class _PostResultSideEffectParams:
    output_payload: dict
    dry_run: bool
    parsed: SubAgentParsedOutput
    lessons: list
    lesson_ledger: LessonLedgerReport = field(default_factory=LessonLedgerReport)


# LLM: 账本是 record_lesson 写下的宿主事实源，与结构化输出里的 lessons 并列；只按账本合同读回、合并去重，
#   不解析模型正文。读回报告挂到 extracted 上供候选使用；路径为空或文件不存在时 lessons 原样不变。
# 函数用途: 把本 run 账本里的经验合并进结果 lessons（结构化在前、账本在后、保持顺序去重）。
def _merge_lesson_ledger(task: SubAgentTask, extracted: _ExtractedOutput) -> None:
    ledger = read_lesson_ledger(str(getattr(task, "agent_run_lessons_jsonl", "") or ""), run_id=str(task.id or ""))
    extracted.lesson_ledger = ledger
    extracted.lessons = merge_lesson_texts(extracted.lessons, ledger.entries)


# LLM: 结构化输出的 lesson/finding 仍只在解析成功时记录；账本经验来自 record_lesson 工具，自然回复（没有结构化输出）
#   也记录。候选是结果交付后的旁支，任何异常只变成工作日志片段，不能阻断结果保存、提交与父级通知。
# 函数用途: 按结构化输出与 lesson 账本记录本次 owner 记忆候选，返回候选列表和工作日志附注。
# LLM: 原MP只读真实原进程/claim来源，typed未知原样越过普通catch；保main Count0及原恢复顺序，不以TTL/PID猜退出或补权限。
# 函数用途: 继续原子代理监督或收口，来源未核实时保留责任而不自动重跑。
def _record_memory_candidates(manager, task: SubAgentTask, params: _PostResultSideEffectParams) -> tuple[list, str]:
    structured = params.parsed.found and params.parsed.ok
    entries = params.lesson_ledger.entries
    note = _lesson_ledger_note(params.lesson_ledger)
    if params.dry_run or not (structured or entries):
        return [], note
    try:
        candidates = manager.memory_candidates.record_result_candidates(
            task,
            lessons=params.lessons,
            findings=list(getattr(task, "findings", []) or []) if structured else [],
            lesson_entries=entries,
        )
    except Exception as exc:  # noqa: BLE001 - 可选候选失败不得影响子代理结果交付。
        raise_if_transport_uncertain(exc)
        return [], f"{note} memory_candidates_error={type(exc).__name__}"
    return list(candidates), note


# LLM: 只在账本存在时写附注，状态/采用/拒绝数都是结构化计数，账本不存在时保持旧日志格式。
# 函数用途: 生成 lesson 账本读回情况的工作日志片段。
def _lesson_ledger_note(ledger: LessonLedgerReport) -> str:
    if ledger.status == LEDGER_ABSENT and not ledger.rejected:
        return ""
    return (
        f" lesson_ledger={ledger.status} lesson_ledger_entries={len(ledger.entries)}"
        f" lesson_ledger_rejected={ledger.rejected}"
    )


class _RunnerResultBuildParams:

    def __init__(self, params: RecordRunnerResultParams, extracted: _ExtractedOutput, now: float):
        self.params = params
        self.extracted = extracted
        self.now = now


# LLM: 此服务编排准入和结果持久化；终态提交与父级通知由 runner_result_commit 按原顺序推进，不能旁路写终态。
# 类用途: 收集子代理的自然与结构化结果，保存后交给唯一可恢复收口入口。
class SubAgentRunnerResultService:
    """Persist parsed runner output and update the owning subagent task."""

    def __init__(self, manager):
        self.manager = manager

    def _build_and_persist_result(
        self,
        ctx: BuildAndPersistContext,
    ) -> SubAgentRunnerResult:
        """Build runner result and persist files."""
        result = _build_runner_result(
            RunnerResultContext(
                task=ctx.task,
                dry_run=ctx.params.dry_run,
                ok=ctx.final_ok,
                message=ctx.final_message,
                backend=ctx.params.backend,
                tool_rounds=ctx.params.tool_rounds,
                prompt=ctx.params.prompt,
                response=ctx.params.response,
                turn_end_reason=ctx.params.turn_end_reason,
                parsed=ctx.parsed,
                structured_repair_attempted=ctx.params.structured_repair_attempted,
                structured_repair_ok=ctx.params.structured_repair_ok,
                structured_repair_error=ctx.params.structured_repair_error,
                structured_evidence_count=ctx.structured_evidence_count,
                structured_request_count=ctx.structured_request_count,
                artifact_count=len(ctx.artifacts),
                test_count=len(ctx.tests),
                patch_count=len(ctx.patches),
                lesson_count=len(ctx.lessons),
                now=ctx.now,
            )
        )
        self._persist_result_files(ctx, result)
        return result

    # LLM: 只收拢main原两条文件写入，最后同T核准；不得把纯build、模型等待或其它正文变成新状态机。
    # 函数用途: 在原执行仍开放时写已有runner结果文件，撤权后正文及canonical均不落盘。
    def _persist_result_files(self, ctx, result):
        with gateway_short_transaction("child_result_files"):
            _write_runner_result_files(ctx.task, result, ctx.output_payload, prompt=ctx.params.prompt, response=ctx.params.response)
            Path(ctx.task.runner_result_file).write_text(render_runner_result_markdown(result), encoding="utf-8")

    # LLM: 结构化输出是可选内容，工具账本是独立事实源；自然 final 同样交付产物与 lesson 账本经验，不要求模型复述 JSON。
    # 函数用途: 收集合规的结果字段、真实文件记录与 lesson 账本，修改 task 的交接投影但不代写业务文件。
    def _extract_parsed_output(
        self,
        task: SubAgentTask,
        structured_output: SubAgentParsedOutput | None,
        now: float,
        actual_tools: list[str] | None,
    ) -> _ExtractedOutput:
        """Extract parsed output or return defaults."""
        parsed = structured_output or SubAgentParsedOutput()
        if parsed.found and parsed.ok:
            proc = _process_structured_output(task, parsed, now, actual_tools)
            extracted = _ExtractedOutput(
                parsed=parsed,
                ignored_tools=proc["ignored_tools"],
                ignored_skills=proc["ignored_skills"],
                structured_evidence_count=proc["structured_evidence_count"],
                structured_request_count=proc["structured_request_count"],
                created_request_ids=proc["created_request_ids"],
                artifacts=proc["artifacts"],
                evidence_packets=proc["evidence_packets"],
                findings=proc["findings"],
                tests=proc["tests"],
                patches=proc["patches"],
                lessons=proc["lessons"],
                next_actions=proc["next_actions"],
            )
        else:
            merge_actual_tools_for_unparsed(task, actual_tools, now)
            extracted = _ExtractedOutput(parsed=parsed)
        observed = collect_registered_artifacts(task)
        by_path = {str(item.get("path") or ""): item for item in extracted.artifacts}
        by_path.update({str(item["path"]): item for item in observed})
        extracted.artifacts = list(by_path.values())
        _merge_lesson_ledger(task, extracted)
        return extracted

    def _apply_status_and_build_payload(
        self,
        params: RecordRunnerResultParams,
        extracted: _ApplyStatusParams,
        now: float,
    ) -> tuple[dict, BuildAndPersistContext]:
        """Apply status to task and build output payload."""
        return apply_status_and_build_payload(params, extracted, now)

    # LLM: 纯内存组装最终 canonical 字段（摘要、当前步骤、阻塞），不做任何 IO；首个终态保存由提交准备统一完成。
    # 函数用途: 在收口事实落盘前把本次结果的最终任务字段写到 task 上。
    def _assemble_final_task_fields(self, task: SubAgentTask, params: _PostResultSideEffectParams) -> None:
        parsed = params.parsed
        if parsed.found and parsed.ok:
            task.latest_summary = parsed.summary or task.latest_summary
            if str(task.status or "").strip().upper() == TaskStatus.RUNNING.value:
                task.current_step = parsed.status or task.status
        for blocker in params.output_payload.get("blockers", []) or []:
            text = str(blocker or "").strip()
            if text and text not in task.blockers:
                task.blockers.append(text)

    # LLM: 结果文件已落盘后：需要收口时原 exact 收口事实随首个终态 task 一次保存；无需收口（可续跑/非终态）仍做原 canonical
    #   保存。unpersisted 已由准备入口记下原兜底事件，调用方必须停止，不跑后续副作用或通知。
    # 函数用途: 先让终态与可恢复收口事实同时持久，再交给后续副作用与提交。
    def _prepare_result_commit(
        self, task: SubAgentTask, params: RecordRunnerResultParams, result: SubAgentRunnerResult,
    ) -> str:
        prepared = prepare_runner_result_commit(
            self.manager.runtime_db, task, params, result, save_task=self.manager.save,
        )
        if prepared == "not_required":
            with gateway_short_transaction('child_result_side_effects'):
                self.manager.save(task)
        return prepared

    # LLM: 收口事实已落盘后的附带副作用顺序固定：debrief→统一 Memory 候选→可选 Skill 提案→工作日志→索引；
    #   候选含结构化输出与 lesson 账本两个来源；候选与 Skill 提案失败都只写工作日志，返回值仍是候选数量。
    #   这里任何一步失败都不影响已落盘的收口事实，恢复链按原顺序补结算与父级通知。
    # 函数用途: 处理子代理结果落盘后的交接、候选、提案与索引副作用。
    # LLM: 原T/P3/P5短门先于既有业务锁；Count0零新增IO，保main原CAS/owner/attempt与用户确认，未知不自动写失败或释放。
    # 函数用途: 在原请求仍有效时完成这次已有写入，不持门等待模型或新建执行身份。
    def _post_result_side_effects(
        self,
        task: SubAgentTask,
        result: SubAgentRunnerResult,
        params: _PostResultSideEffectParams,
    ) -> int:
        """Handle debrief, unified Memory candidate and indexing side effects."""
        with gateway_short_transaction('child_result_side_effects'):
            output_payload = params.output_payload
            parsed = params.parsed
            if parsed.found and parsed.ok:
                _runner_append_debrief(task, parsed)
            memory_candidates, candidate_note = _record_memory_candidates(self.manager, task, params)
            completed = (
                not params.dry_run
                and bool(result.ok)
                and str(getattr(task, "status", "") or "").strip().upper() == TaskStatus.DONE.value
            )
            proposal_note = _skill_proposal_note(self.manager, memory_candidates, completed=completed)
            self.manager.actions._append_task_work_log(
                task,
                f"subagent_runner: dry_run={params.dry_run} ok={result.ok} status={task.status} "
                f"message={result.message} memory_candidates={len(memory_candidates)}{candidate_note}{proposal_note}",
            )
            self.manager.indexing.index_runner_result(result, output_payload)
            return len(memory_candidates)

    # LLM: 此处装配原 RuntimeDB、save 及只持四项必要依赖的通知器；提交和终态通知均不接收 manager；
    # 仅向准入传入原 RuntimeDB 与 canonical task；核对 exact attempt 后再落盘，提交模块按原顺序收口与通知。
    # lesson 账本读回报告随副作用参数交给候选记录；重放同一结果不会重复候选（observation_id 幂等）。
    # 函数用途: 写回通过准入的子代理结果并启动原可靠交接；旧轮被拒，UNKNOWN 不自动重跑。
    def record_runner_result(
        self,
        params: RecordRunnerResultParams,
    ) -> SubAgentRunnerResult:
        task = self.manager.load(params.run_id)
        stale_result = reject_stale_runner_result(self.manager.runtime_db, task, params)
        if stale_result:
            _abandon_inactive_duplicate_attempt(self.manager, task, params)
            return stale_result

        _apply_missing_paths(task, self.manager._build_work_order_paths(task.id, task.task_dir or None))
        self.manager.save(task)
        now = time.time()

        # 系统级工具失败账本(A1):在解析模型输出之前先落系统事实,
        # 后续 build/persist 链路会随任务一起落盘。None(超时/异常)不覆盖旧账本。
        # 授权阶段连续失败收口事实随同一账本写入,父级完成信封只从这里读取。
        record_tool_failure_ledger(task, params.tool_failures, now, params.tool_failure_halt)
        # 执行器退出收口附的接替提示只属于这一份结果；没带就清掉旧提示。
        record_takeover_hint(task, params.takeover_hint)
        extracted = self._extract_parsed_output(task, params.structured_output, now, params.actual_tools)
        output_payload, build_ctx = self._runner_result_build_context(
            _RunnerResultBuildParams(params, extracted, now),
            task,
        )
        result = self._build_and_persist_result(build_ctx)
        side_effects = _PostResultSideEffectParams(
            output_payload, params.dry_run, extracted.parsed, extracted.lessons, extracted.lesson_ledger
        )
        self._assemble_final_task_fields(task, side_effects)
        prepared = self._prepare_result_commit(task, params, result)
        if prepared == "unpersisted":
            return result
        self._post_result_side_effects(task, result, side_effects)
        trace_result = partial(
            debug_trace.trace_runner_result,
            debug_trace.SubAgentRunnerTraceRequest(self.manager, task, result, params),
        )
        store = self.manager.conversation_store
        notifier = runner_completion_wake.RunnerCompletionNotifier(
            tasks=store.tasks if store is not None else None,
            wakes=store.wakes if store is not None else None,
            load_task=self.manager.load, save_task=self.manager.save,
        )
        notify_parent = partial(
            notifier.notify_result, task, result, output_payload, attempt_id=str(params.attempt_id or ""),
        )

        # LLM: 仅闭包绑定本轮原追踪与通知；提交模块在 WAL／RuntimeDB 结算后调用，不能提前执行。
        # 函数用途: 先写原调试记录，再投递本轮父级通知；通知失败转为可恢复结果。
        def deliver_result() -> str:
            trace_result()
            return deliver_parent_wake(notify_parent)

        commit_runner_result(
            self.manager.runtime_db, task, params, result,
            save_task=self.manager.save, deliver_result=deliver_result, prepared=prepared,
        )
        return result

    def _runner_result_build_context(
        self,
        build_params: _RunnerResultBuildParams,
        task: SubAgentTask,
    ):
        params = build_params.params
        extracted = build_params.extracted
        output_payload, build_ctx = self._apply_status_and_build_payload(
            params,
            _ApplyStatusParams(
                task=task,
                parsed=extracted.parsed,
                structured_evidence_count=extracted.structured_evidence_count,
                structured_request_count=extracted.structured_request_count,
                created_request_ids=extracted.created_request_ids,
                structured_repair_attempted=params.structured_repair_attempted,
                structured_repair_ok=params.structured_repair_ok,
                structured_repair_error=params.structured_repair_error,
                actual_tools=params.actual_tools,
                ignored_tools=extracted.ignored_tools,
                ignored_skills=extracted.ignored_skills,
                artifacts=extracted.artifacts,
                evidence_packets=extracted.evidence_packets,
                findings=extracted.findings,
                tests=extracted.tests,
                patches=extracted.patches,
                lessons=extracted.lessons,
                next_actions=extracted.next_actions,
                turn_end_reason=params.turn_end_reason,
            ),
            build_params.now,
        )
        # Override params in context with actual params object for full field access
        build_ctx.params = params
        return output_payload, build_ctx
