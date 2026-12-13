
from __future__ import annotations

"""模块用途: 定义父子 Agent 共用的地址、工具、写入和恢复协议。

LLM: TaskEnvelope 只承载执行与权限事实；不得恢复 acceptance
或 verification 字段作为启动、完成或恢复门。历史 SubAgentTask 中的同名
字段只是持久化兼容，不进入当前协议包。
"""

from dataclasses import asdict, dataclass
from dataclasses import field as dataclass_field

from ..model_visible_refs import current_model_ref, current_model_text
from .model_capabilities import capability_request_counts_as_open
from .models import SubAgentTask
from .protocol_write_contract import build_write_contract


@dataclass(frozen=True)
class ProtocolIssue:

    kind: str
    code: str
    field: str = ""
    message: str = ""
    severity: str = "error"
    details: dict[str, object] = dataclass_field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class TaskAddress:

    schema_version: str
    run_id: str
    root_id: str
    parent_id: str = ""
    depth: int = 0
    lineage: list[str] = dataclass_field(default_factory=list)
    attempt_id: str = ""
    workspace_ref: str = ""
    session_id: str = ""
    thread_id: str = ""

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class TaskEnvelope:

    schema_version: str
    address: TaskAddress
    goal: str
    role: str
    display_name: str = ""
    plan: list[str] = dataclass_field(default_factory=list)
    tool_contract: dict[str, object] = dataclass_field(default_factory=dict)
    write_contract: dict[str, object] = dataclass_field(default_factory=dict)
    context_refs: dict[str, object] = dataclass_field(default_factory=dict)
    audit: dict[str, object] = dataclass_field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        payload = asdict(self)
        payload["address"] = self.address.to_dict()
        return payload


def index_tasks_for_lineage(tasks: list[SubAgentTask]) -> dict[str, SubAgentTask]:
    """只索引本次可见行，保持空 id 忽略、重复 id 取最后一行的协议。"""
    return {key: item for item in tasks if (key := _task_text(item, "id"))}


def build_task_address(task: SubAgentTask, *, all_tasks: list[SubAgentTask] | None = None) -> TaskAddress:
    return _task_address(task, index_tasks_for_lineage(all_tasks or []))


def _task_address(task: SubAgentTask, by_id: dict[str, SubAgentTask]) -> TaskAddress:
    run_id = _task_text(task, "id")
    return TaskAddress(
        schema_version="subagent_task_address.v1",
        run_id=run_id,
        root_id=_task_text(task, "root_id") or run_id,
        parent_id=_task_text(task, "parent_id"),
        depth=_task_int(task, "depth"),
        lineage=_lineage_for_task(task, by_id),
        attempt_id=_task_text(task, "runner_active_attempt_id") or _attempt_from_task(task),
        workspace_ref=_workspace_ref(task),
        session_id=_task_text(task, "subagent_session_id"),
        thread_id=_task_text(task, "agent_thread_id"),
    )


def build_task_envelope(task: SubAgentTask, *, all_tasks: list[SubAgentTask] | None = None) -> TaskEnvelope:
    return indexed_task_envelope(task, index_tasks_for_lineage(all_tasks or []))


def indexed_task_envelope(task: SubAgentTask, by_id: dict[str, SubAgentTask]) -> TaskEnvelope:
    return TaskEnvelope(
        schema_version="subagent_task_envelope.v1",
        address=_task_address(task, by_id),
        goal=current_model_text(_task_text(task, "goal")),
        role=_task_text(task, "role"),
        display_name=_task_text(task, "agent_name"),
        plan=[current_model_text(item) for item in _task_list(task, "plan")],
        tool_contract=_tool_contract(task),
        write_contract=build_write_contract(task),
        context_refs=_context_refs(task),
        audit={"created_at": _task_float(task, "created_at"), "updated_at": _task_float(task, "updated_at"), "contract_version": "v1"},
    )


def _task_text(task: object, name: str) -> str:
    return str(getattr(task, name, "") or "")


def _task_list(task: object, name: str) -> list:
    value = getattr(task, name, [])
    return list(value) if isinstance(value, (list, tuple, set)) else []


def _task_int(task: object, name: str) -> int:
    try:
        return int(getattr(task, name, 0) or 0)
    except (TypeError, ValueError):
        return 0


def _task_float(task: object, name: str) -> float:
    try:
        return float(getattr(task, name, 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _lineage_for_task(task: SubAgentTask, by_id: dict[str, SubAgentTask]) -> list[str]:
    task_id = _task_text(task, "id")
    lineage = [task_id] if task_id else []
    current = task
    seen = {task_id}
    while parent_id := _task_text(current, "parent_id"):
        if parent_id in seen or parent_id not in by_id:
            break
        current = by_id[parent_id]
        lineage.append(parent_id)
        seen.add(parent_id)
    lineage.reverse()
    return lineage


def _attempt_from_task(task: SubAgentTask) -> str:
    attempts = _task_int(task, "runner_attempts")
    return f"{_task_text(task, 'id')}:attempt-{attempts}"


def _workspace_ref(task: SubAgentTask) -> str:
    for field in ("agent_run_workspace_dir", "task_workspace_dir", "task_dir"):
        if ref := current_model_ref(_task_text(task, field)):
            return ref
    return ""


def _tool_contract(task: SubAgentTask) -> dict[str, object]:
    return {
        "allowed_tools": _task_list(task, "allowed_tools"),
        "used_tools": _task_list(task, "used_tools"),
        "controlled_exec_grant_ids": [
            grant.id for grant in _task_list(task, "capability_grants") if "controlled_exec" in list(getattr(grant, "tools", []) or [])
        ],
        "open_request_count": len([item for item in _task_list(task, "capability_requests") if _request_is_open(item)]),
        "grant_count": len(_task_list(task, "capability_grants")),
        "gap_count": len(_task_list(task, "capability_gaps")),
    }


def _context_refs(task: SubAgentTask) -> dict[str, object]:
    refs = {
        "checkpoint": current_model_ref(_task_text(task, "agent_run_checkpoint_json") or _task_text(task, "checkpoint_ref")),
        "summary": current_model_ref(_task_text(task, "agent_run_summary_md")),
        "context_bundle": _first_context_bundle_ref(task),
        "final_report": current_model_ref(_task_text(task, "agent_run_final_report_md")),
        "task_dir": current_model_ref(_task_text(task, "task_dir")),
    }
    return {key: value for key, value in refs.items() if value}


def _first_context_bundle_ref(task: SubAgentTask) -> str:
    for item in _task_list(task, "context_packs"):
        ref = _context_pack_ref(item)
        if ref:
            return ref
    return ""


def _context_pack_ref(item: object) -> str:
    if not isinstance(item, dict):
        return ""
    return current_model_ref(item.get("context_bundle_json") or item.get("ref") or "")


def _request_is_open(item: object) -> bool:
    return capability_request_counts_as_open(getattr(item, "status", "OPEN"))


__all__ = [
    "ProtocolIssue",
    "TaskAddress",
    "TaskEnvelope",
    "build_task_address",
    "build_task_envelope",
]
