# 模块用途: 维护原子代理写入与收口，原执行撤权后拒绝迟到副作用。

# LLM: 此服务是初次结果提交的依赖装配边界；runner 结果服务先核对 exact attempt，再组装并保存结果；运行账结算和父级通知交给唯一提交模块按原顺序推进。
#   lesson 账本（record_lesson 工具写的 lessons.jsonl）在提取阶段读回并合并进 lessons；自然回复同样交回经验。
# 模块用途: 保存通过准入的子代理本轮结果与文件交接，调用既有可恢复收口链。
from __future__ import annotations

"""Runner result recording and debrief persistence service."""

import logging
import sqlite3
import time
from dataclasses import dataclass, field
from functools import partial

from ...common import nofollow_fs
from ...common.disk_full import is_disk_full
from ...memory_archive import agent_run_workspace as _run_ws
from ...runtime_db.executor_liveness import (
    attempt_result_owed,
    retain_attempt_result,
    retire_attempt_result,
    unwritten_attempts,
)
from .. import debug_trace, runner_completion_wake
from ..direct_parent_lifecycle import terminal_lessons, terminal_snapshot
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
from ..models import (
    SubAgentParsedOutput,
    SubAgentRunnerResult,
    SubAgentTask,
    TaskStatus,
)
from ..result_processors import (
    RunnerResultContext,
    _build_runner_result,
    _process_structured_output,
    _write_runner_result_files,
    merge_actual_tools_for_unparsed,
)
from ..result_registered_artifacts import collect_registered_artifacts
from ..runner_rendering import _render_runner_item_line, render_runner_result_markdown
from ..runner_result_admission import reject_stale_runner_result
from ..tool_failure_ledger import record_tool_failure_ledger
from ..utils import _apply_missing_paths
from .executor_recovery import record_takeover_hint
from .runner_result_commit import commit_runner_result, prepare_runner_result_commit
from .runtime_closeout import deliver_parent_wake


class RunnerResultStorageFull(RuntimeError):
    """业务已经结束；原结果现在由本进程的收尾车道保管，不可另造失败或重跑业务。"""

    error_code = "SUBAGENT_RESULT_STORAGE_FULL"


def _may_pass(exc) -> bool:
    if isinstance(exc, sqlite3.Error):
        # absent: 不是数据库自己报出来的错误没有错误码，也就不是文件损坏。
        return getattr(exc, "sqlite_errorcode", 0) & 0xFF not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)
    return isinstance(exc, OSError) and not isinstance(exc, FileNotFoundError)


def recover_unwritten_runner_results(manager) -> set[tuple[str, str]]:
    """按原 owner 监督锁推进尚未写成的原结果；准入仍由 canonical exact attempt 裁决。"""
    from ...conversation.wake_poison import WAKE_VERDICT_FAILURE, verdict_for_error

    workspace = manager.workspace
    pending = set()
    for key, record in unwritten_attempts(workspace).items():
        params, finished_at = record
        try:
            manager.runner_result._record_runner_result(params, finished_at)
        except (OSError, ValueError, KeyError, RuntimeError, sqlite3.Error) as exc:
            # 一份写不成的结果不能挡住本人其余子代理的恢复。磁盘仍满、锁忙会过去，继续保管；
            # 目录已删、账损坏等再等也写不成，放手给原有的死亡恢复如实结案；读写报别的错（描述符用完、磁盘报错、库暂时打不开）都可能过去。
            lost = verdict_for_error(exc).kind == WAKE_VERDICT_FAILURE and not _may_pass(exc)
            logging.getLogger(__name__).warning("subagent_result_write_%s run=%s attempt=%s error=%r",
                                                "given_up" if lost else "deferred", *key, exc)
            if not lost:
                pending.add(key)
                continue
        retire_attempt_result(workspace, record)
    return pending


def _runner_append_debrief(task, parsed, owner_home: str = "") -> None:
    """Append runner debrief content without following symlinks."""
    groups = (("## Runner Artifacts", parsed.artifacts, _render_runner_item_line), ("## Runner Tests", parsed.tests, _render_runner_item_line),
              ("## Runner Patches", parsed.patches, _render_runner_item_line), ("## Runner Lessons", parsed.lessons, lambda x: f"- {x}"),
              ("## Runner Next Actions", parsed.next_actions, lambda x: f"- {x}"))
    sections = [line for title, items, fn in groups if items for line in (title, *(fn(x) for x in items))]
    if not sections or not task.debrief_file:
        return
    root, parts = _run_ws.resolve_agent_run_subpath(task.debrief_file, task_root=task.task_workspace_dir, owner_home=owner_home, create_home=True, for_write=True)
    head = "" if nofollow_fs.regular_file_exists_beneath(root, parts) else "# DEBRIEF\n\n"
    nofollow_fs.append_text_beneath(root, parts, f"{head}\n## Runner Structured Output\n\n- created_at: {time.time()}\n- run_id: {task.id}\n\n" + "\n\n".join(sections) + "\n")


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
        if _still_reserved(manager.runtime_db, attempt_id):
            return
        manager.mutate(task.id, reducer)
    except Exception:
        return


# LLM: 只读 RuntimeDB 的准确执行轮：pending 且未结束 = 预留了、从没激活过。数据库被锁、句柄用尽时启动失败，派工池会带着这个编号
#   交回一份 BLOCKED 结果；孤儿监督随后沿用同一预留重派（reserve_runner_start）。这时把编号写进放弃名单，重派出来的执行轮
#   一激活就被自己的停止核对拦下，任务永远停在 RUNNING（12-25 锁库 30 秒实测两个子代理）。读不到时由调用方原样放过，也不放弃。
# 函数用途: 判断一份“非在途”结果说的执行轮其实还没启动过，编号仍留给重派使用。
def _still_reserved(repo, attempt_id: str) -> bool:
    attempt = repo.get_attempt(attempt_id) if repo is not None else None
    return attempt is not None and attempt["status"] == "pending" and not attempt["ended_at"]


# 函数用途: 判断一个 attempt 结果是否属于“无在途 attempt 且尚未登记放弃”的重复结果。
def _inactive_duplicate(task, attempt_id: str) -> bool:
    return not (str(getattr(task, "status", "") or "").upper() == "TAKEN_OVER" or getattr(task, "takeover_by", None)
                or str(getattr(task, "runner_active_attempt_id", "") or "").strip()
                or attempt_id in (getattr(task, "runner_abandoned_attempt_ids", None) or []))


# LLM: lesson_ledger 默认 absent，保持旧调用方按位置构造不变。
# 类用途: 打包结果落盘后副作用需要的载荷、解析结果与经验来源。
@dataclass
class _PostResultSideEffectParams:
    output_payload: dict
    dry_run: bool
    parsed: SubAgentParsedOutput
    lesson_ledger: LessonLedgerReport = field(default_factory=LessonLedgerReport)


# LLM: 账本是 record_lesson 写下的宿主事实源，与结构化输出里的 lessons 并列；只按账本合同读回、合并去重，
#   不解析模型正文。读回报告挂到 extracted 上供日志使用；路径为空或文件不存在时 lessons 原样不变。
# 函数用途: 把本 run 账本里的经验合并进结果 lessons（结构化在前、账本在后、保持顺序去重）。
def _merge_lesson_ledger(task: SubAgentTask, extracted: _ExtractedOutput) -> None:
    ledger = read_lesson_ledger(str(getattr(task, "agent_run_lessons_jsonl", "") or ""), run_id=str(task.id or ""))
    extracted.lesson_ledger = ledger
    extracted.lessons = merge_lesson_texts(extracted.lessons, ledger.entries)


def _merge_terminal_lessons(manager, task: SubAgentTask, ctx: BuildAndPersistContext) -> None:
    children = {}
    if task.child_ids:
        report = manager.list_runs_by_ids_report(task.child_ids)
        children = {child.id: child for child in report.runs}
        if report.load_errors:
            ctx.output_payload["lesson_snapshot_errors"] = len(report.load_errors)
    if handoff := terminal_lessons(task, ctx.lessons, children):
        ctx.output_payload.update(handoff)
        ctx.lessons = handoff["lessons"]
        ctx.output_payload["structured_output"]["lesson_count"] = len(ctx.lessons)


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
        _run_ws.run_aux_write(lambda: _write_runner_result_files(ctx.task, result, ctx.output_payload, prompt=ctx.params.prompt, response=ctx.params.response))
        if ctx.task.runner_result_file:
            _run_ws.run_aux_write(lambda: _run_ws.write_agent_run_text_nofollow(
                ctx.task.runner_result_file, render_runner_result_markdown(result),
                task_root=ctx.task.task_workspace_dir, owner_home=_run_ws.field_path_text(self.manager, "owner_scope_root", "owner_home_dir")))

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
        if not params.dry_run:
            if preview := terminal_snapshot(params.output_payload):
                task.attributes["completion_lessons"] = preview
            else:
                task.attributes.pop("completion_lessons", None)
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
            self.manager.save(task)
        return prepared

    # 经验和发现只在任务结果中交接，写入用户记忆由主代理决定。
    def _post_result_side_effects(
        self,
        task: SubAgentTask,
        result: SubAgentRunnerResult,
        params: _PostResultSideEffectParams,
    ) -> None:
        output_payload = params.output_payload
        parsed = params.parsed
        if parsed.found and parsed.ok:
            _run_ws.run_aux_write(lambda: _runner_append_debrief(task, parsed, _run_ws.field_path_text(self.manager, "owner_scope_root", "owner_home_dir")))
        _run_ws.run_aux_write(lambda: self.manager.actions._append_task_work_log(
            task, f"subagent_runner: dry_run={params.dry_run} ok={result.ok} status={task.status} message={result.message}{_lesson_ledger_note(params.lesson_ledger)}"))
        self.manager.indexing.index_runner_result(result, output_payload)

    # LLM: 此处装配原 RuntimeDB、save 及只持四项必要依赖的通知器；提交和终态通知均不接收 manager；
    # 仅向准入传入原 RuntimeDB 与 canonical task；核对 exact attempt 后再落盘，提交模块按原顺序收口与通知。
    # 函数用途: 写回通过准入的子代理结果并启动原可靠交接；旧轮被拒，UNKNOWN 不自动重跑。
    def record_runner_result(
        self,
        params: RecordRunnerResultParams,
    ) -> SubAgentRunnerResult:
        if params.attempt_id and attempt_result_owed(self.manager.workspace, params.run_id, params.attempt_id):
            raise RunnerResultStorageFull(f"执行轮 {params.attempt_id} 的原结果已等候提交，不以另一份结果替换。")
        finished_at = time.time()
        try:
            return self._record_runner_result(params, finished_at)
        except (OSError, sqlite3.Error) as exc:
            if not is_disk_full(exc) or params.dry_run or not params.attempt_id:
                raise
            retain_attempt_result(self.manager.workspace, params, finished_at)
            raise RunnerResultStorageFull(
                f"子代理 {params.run_id} 执行轮 {params.attempt_id} 的结果尚未写入：磁盘空间不足，"
                "恢复空间后由原收尾车道提交，不重新执行。"
            ) from exc

    def _record_runner_result(self, params, now) -> SubAgentRunnerResult:
        task = self.manager.load(params.run_id)
        stale_result = reject_stale_runner_result(self.manager.runtime_db, task, params)
        if stale_result:
            _abandon_inactive_duplicate_attempt(self.manager, task, params)
            return stale_result

        _apply_missing_paths(task, self.manager._build_work_order_paths(task.id, task.task_dir or None))
        self.manager.save(task)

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
        if not params.dry_run:
            _merge_terminal_lessons(self.manager, task, build_ctx)
        result = self._build_and_persist_result(build_ctx)
        side_effects = _PostResultSideEffectParams(
            output_payload, params.dry_run, extracted.parsed, extracted.lesson_ledger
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
