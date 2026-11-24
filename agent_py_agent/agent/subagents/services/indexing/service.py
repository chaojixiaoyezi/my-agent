from __future__ import annotations

# LLM: 子代理领域拥有任务及事实文件的索引重建；TTL复用持久化判据，显式LocalStore不改变写入目标或异常合同。
# 模块用途: 集中子代理索引与事件投影，不修改或删除canonical任务事实。

"""indexing and event logging service.

这里集中处理 LocalStore 写入、报告索引、任务索引等逻辑。
SubAgentManager 通过当前服务组合调用这里。
"""

import json
import logging
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ....runtime_errors import runtime_error_report

if TYPE_CHECKING:
    from ...models import ChannelProbeResult, SubAgentExecutionContext, SubAgentTask
    from ...reports import (
        ActionApplyRecord,
        CapabilityRouteRecord,
        DispatchRecord,
        DispatchWatchRecord,
        ParentPlannerRecord,
        SubAgentRunnerResult,
    )

from .records import (
    DataclassRecordIndexParams,
    IndexReportParams,
    LocalRecordParams,
    index_action_apply_via,
    index_capability_route_via,
    index_channel_probe_via,
    index_dataclass_record_via,
    index_runner_result_via,
)

_LOGGER = logging.getLogger(__name__)


# LLM: 服务绑定既有manager；任务索引沿原best-effort写入，重建事实文件的异常仍向维护调用者传播。
# 类用途: 维护子代理任务、报告及本地事件索引，为CLI提供完整重建操作。
class SubAgentIndexingService:
    """Indexing and local event logging service."""

    def __init__(self, manager: Any):
        self.manager = manager

    def log_local_record(
        self,
        *,
        params: LocalRecordParams,
    ) -> None:
        """Write a subagent event to LocalStore; failures do not affect the file ledger."""
        if not hasattr(self.manager, "local_store"):
            return
        if self.manager.local_store is None:
            return
        # 只在给出精简载荷时多传一个关键字，既有的 log_record 替身与旧调用方不受影响。
        extra = {} if params.event_payload is None else {"event_payload": params.event_payload}
        try:
            self.manager.local_store.log_record(
                source_type=params.source_type,
                source_id=params.source_id,
                title=params.title,
                content=params.content,
                metadata=params.metadata or {},
                event_type=params.event_type,
                **extra,
            )
        except Exception as exc:
            report = runtime_error_report(exc, context="subagent_index.local_store.log_record")
            report.update(
                {
                    "source_type": params.source_type,
                    "source_id": params.source_id,
                    "event_type": params.event_type,
                }
            )
            _LOGGER.warning("subagent local index write failed: %s", report)

    def index_task(self, task: SubAgentTask) -> None:
        """Index a task into the local store."""
        title = f"Subagent {task.id}: {task.goal}"
        metadata = _task_index_metadata(task)
        self.log_local_record(
            params=LocalRecordParams(
                source_type="subagent_run",
                source_id=task.id,
                title=title,
                content=_task_index_content(task),
                metadata=metadata,
                event_type="subagent_run_saved",
                event_payload=_task_event_payload(title, metadata),
            ),
        )

    def index_report(
        self,
        params: IndexReportParams,
    ) -> None:
        """Index a report into the local store."""
        try:
            payload = asdict(params.report)
        except TypeError:
            # not a dataclass - convert via __dict__ or use str representation
            payload = {"str": str(params.report), "repr": repr(params.report)}
        content = json.dumps(payload, ensure_ascii=False, indent=2)
        self.log_local_record(
            params=LocalRecordParams(
                source_type=params.source_type,
                source_id=params.source_id,
                title=params.title,
                content=content,
                metadata={
                    "dry_run": bool(payload.get("dry_run", False)) if isinstance(payload, dict) else False,
                    "generated_at": payload.get("generated_at", 0) if isinstance(payload, dict) else 0,
                    "summary": payload.get("summary", {}) if isinstance(payload, dict) else {},
                },
                event_type=params.event_type,
            ),
        )

    def _index_dataclass_record(
        self,
        params: DataclassRecordIndexParams,
    ) -> None:
        """Index a dataclass record."""
        index_dataclass_record_via(self, params)

    def index_action_apply(self, record: ActionApplyRecord) -> None:
        index_action_apply_via(self, record)

    def index_capability_route(self, record: CapabilityRouteRecord) -> None:
        index_capability_route_via(self, record)

    def index_dispatch_record(self, record: DispatchRecord) -> None:
        _index_dispatch_record_via(self, record)

    def index_dispatch_watch_record(self, record: DispatchWatchRecord) -> None:
        _index_dispatch_watch_record_via(self, record)

    def index_parent_planner_record(self, record: ParentPlannerRecord) -> None:
        _index_parent_planner_record_via(self, record)

    def index_execution_context(self, context: SubAgentExecutionContext) -> None:
        _index_execution_context_via(self, context)

    def index_runner_result(self, result: SubAgentRunnerResult, output_payload: dict[str, object]) -> None:
        index_runner_result_via(self, result, output_payload)

    def index_channel_probe(self, result: ChannelProbeResult) -> None:
        index_channel_probe_via(self, result)

    # LLM: 只跳过过期白名单派生全文，非白名单patch_review仍回填；事实写入使用CLI传入的实际库，异常不吞。
    # 函数用途: 从原任务与四类事实文件重建索引，返回原计数，不删除任何canonical文件。
    def rebuild_subagent_index(self, *, local_store: Any) -> int:
        from ....local_storage.records import DERIVED_PRUNABLE_SOURCE_TYPES
        from ..persistence.projections import _task_projection_expired

        count = 0
        for task in self.manager.list_runs():
            expired = _task_projection_expired(task)
            if not expired:
                self.index_task(task)
                count += 1
            task_dir = Path(task.task_dir)
            for rel_path, source_type in {
                "WORK_LOG.md": "subagent_work_log",
                "execution_context.json": "subagent_execution_context",
                "reports/runner_result.json": "subagent_runner_result",
                "reports/patch_review.json": "subagent_patch_review",
            }.items():
                if expired and source_type in DERIVED_PRUNABLE_SOURCE_TYPES:
                    continue
                path = task_dir / rel_path
                if not path.exists():
                    continue
                content = path.read_text(encoding="utf-8", errors="replace")
                source_id = task.id if rel_path == "execution_context.json" else f"{task.id}:{rel_path}"
                local_store.log_record(
                    source_type=source_type,
                    source_id=source_id,
                    title=f"{source_type} {task.id}",
                    content=content,
                    metadata={"run_id": task.id, "path": str(path), "rebuilt": True},
                    event_type=f"{source_type}_rebuilt",
                )
                count += 1
        return count

    def select_runs(self, run_ids: list[str] | None) -> list[SubAgentTask]:
        """Select runs by id, filtering out ineligible statuses."""
        from ...manager import select_current_runs
        from ...models import DISPATCH_INELIGIBLE_STATUSES, SUBAGENT_TASK_STATUSES

        if run_ids is None:
            return select_current_runs(
                self.manager, lambda task: task.status not in DISPATCH_INELIGIBLE_STATUSES,
                statuses=tuple(sorted(SUBAGENT_TASK_STATUSES - DISPATCH_INELIGIBLE_STATUSES)),
            )
        if not run_ids:
            return []
        runs: list[SubAgentTask] = []
        for run_id in run_ids:
            task = _load_eligible_run(self.manager, run_id, DISPATCH_INELIGIBLE_STATUSES)
            if task is not None:
                runs.append(task)
        return runs


def _task_index_content(task: SubAgentTask) -> str:
    content_lines = _task_index_header_lines(task)
    content_lines.extend(_task_index_list_section("plan", task.plan))
    content_lines.extend(_task_index_list_section("acceptance_checks", task.acceptance_checks))
    content_lines.extend(["evidence:"])
    content_lines.extend(f"- [{item.kind}] {item.summary}" for item in task.evidence)
    content_lines.extend(["capability_requests:"])
    content_lines.extend(
        f"- {item.id} {item.needed_capability} {item.problem} status={item.status}"
        for item in task.capability_requests
    )
    content_lines.extend(["capability_gaps:"])
    content_lines.extend(
        f"- {item.id} {item.missing_capability} {item.why_failed} status={item.status}"
        for item in task.capability_gaps
    )
    content_lines.append(f"task_dir: {task.task_dir}")
    content_lines.append(f"output_json: {task.output_json}")
    return "\n".join(content_lines)


def _load_eligible_run(
    manager: Any,
    run_id: str,
    ineligible_statuses: set[str],
) -> SubAgentTask | None:
    try:
        task = manager.load(run_id)
    except FileNotFoundError:
        return None
    return None if task.status in ineligible_statuses else task


def _index_dispatch_record_via(
    service: SubAgentIndexingService,
    record: DispatchRecord,
) -> None:
    title = f"Dispatch {record.step}/{record.action} {record.run_id or 'global'}"
    service._index_dataclass_record(
        DataclassRecordIndexParams(
            "subagent_dispatch", record.id, title, record, "subagent_dispatch_logged",
        ),
    )


def _index_dispatch_watch_record_via(
    service: SubAgentIndexingService,
    record: DispatchWatchRecord,
) -> None:
    title = f"Dispatch watch cycle {record.cycle}"
    service._index_dataclass_record(
        DataclassRecordIndexParams(
            "subagent_dispatch_watch", record.id, title, record, "subagent_dispatch_watch_logged",
        ),
    )


def _index_parent_planner_record_via(
    service: SubAgentIndexingService,
    record: ParentPlannerRecord,
) -> None:
    title = f"Parent planner {record.decision}"
    service._index_dataclass_record(
        DataclassRecordIndexParams(
            "parent_planner", record.id, title, record, "parent_planner_logged",
        ),
    )


def _index_execution_context_via(
    service: SubAgentIndexingService,
    context: SubAgentExecutionContext,
) -> None:
    title = f"Execution context {context.run_id}"
    service._index_dataclass_record(
        DataclassRecordIndexParams(
            "subagent_execution_context", context.run_id, title, context, "subagent_execution_context_written",
        ),
    )


def _task_index_header_lines(task: SubAgentTask) -> list[str]:
    return [
        "# Subagent Run",
        f"id: {task.id}",
        f"goal: {task.goal}",
        f"status: {task.status}",
        f"verification_status: {task.verification_status}",
        f"channel_status: {task.channel_status}",
        f"owner: {task.owner}",
        f"supervisor: {task.supervisor}",
        f"final_owner: {task.final_owner}",
        f"parent_id: {task.parent_id}",
        f"root_id: {task.root_id}",
        f"thought: {task.thought}",
    ]


def _task_index_list_section(name: str, values: list[str]) -> list[str]:
    return [f"{name}:", *(f"- {item}" for item in values)]


# 事件载荷里 goal 与 title 各自保留的字符数；完整原文在同一 record 行的 metadata 与正文里。
SUBAGENT_EVENT_TEXT_PREVIEW_CHARS = 160


def _text_preview(value: object) -> str:
    text = str(value or "")
    limit = SUBAGENT_EVENT_TEXT_PREVIEW_CHARS
    return text if len(text) <= limit else text[:limit] + "…"


# LLM: S2-7：每次保存都会写 record_upserted 与 subagent_run_saved 两条事件（各进 SQL 与 JSONL）。完整 metadata 与正文
#   已在同一 record 行里，可按 record_id 取回；这条事件只留身份与状态字段（都很小），goal 与 title 截成摘要并记原长度。
#   键名不变，接替关系等可选键照旧只在有值时出现。
# 函数用途: 生成 subagent_run_saved 的精简事件载荷。
def _task_event_payload(title: str, metadata: dict[str, object]) -> dict[str, object]:
    goal = str(metadata.get("goal") or "")
    return {**metadata, "goal": _text_preview(goal), "goal_chars": len(goal), "title": _text_preview(title)}


# LLM: subagent_run_saved 事件的 payload。接替关系（takeover_by / superseded_by）只在有值时带上，供时间线、审计等投影看到；
#   权威位置仍是任务记录里的 takeover_records，这里不新增事件类型、不改已有键。改键须同步 test_subagent_done_supersede。
# 函数用途: 生成写进本地索引和事件日志的子代理状态摘要。
# LLM: canonical收口欠账投影到TTL顶层；runtime收口转bool，存在的别名原样透传，不能把False或空字典洗掉。
def _task_index_metadata(task: SubAgentTask) -> dict[str, object]:
    attrs = dict(getattr(task, "attributes", None) or {})
    metadata: dict[str, object] = {
        "run_id": task.id,
        "goal": task.goal,
        "status": task.status,
        "verification_status": task.verification_status,
        "channel_status": task.channel_status,
        "root_id": task.root_id,
        "parent_id": task.parent_id,
        "depth": task.depth,
        "evidence_count": len(task.evidence),
        "capability_request_count": len(task.capability_requests),
        "capability_gap_count": len(task.capability_gaps),
        "task_dir": task.task_dir,
        "updated_at": task.updated_at,
        "runtime_closeout_pending": bool(attrs.get("runtime_closeout_pending"))
            or isinstance(attrs.get("runtime_closeout_pending"), dict),
    }
    for key in ("wake_pending", "notification_pending", "notify_pending", "pending_closeout", "closeout_pending",
                "parent_notified", "completion_notified", "closeout_status", "notification_status"):
        if key in attrs:
            metadata[key] = attrs[key]
    for key in ("takeover_by", "superseded_by"):
        value = str(getattr(task, key, "") or "").strip()
        if value:
            metadata[key] = value
    return metadata
