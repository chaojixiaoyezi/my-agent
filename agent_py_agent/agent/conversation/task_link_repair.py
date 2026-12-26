"""日常整理只核实已登记的活动编号，不领取执行，也不按目标或相邻任务补身份。"""
from __future__ import annotations

import json
from pathlib import Path

from ..common.nofollow_fs import read_bytes_beneath
from ..common.opaque_id import is_opaque_id
from ..contracts.protocol_status import SUBAGENT_TASK_STATUSES, SUBAGENT_TERMINAL_STATUSES
from ..runtime_db.operations import AGENT_RUN_TERMINAL_STATUSES
from ..runtime_db.repository import RuntimeRepository
from ..subagents.services.agent_run_state import canonical_state_path_from_payload, is_agent_state_locator
from ..user_space.kept_file_families import extract_user_owner_root
from .models import ConversationThread, ThreadTaskLink


def _run_payload(owner, workspace, run_id, remaining, costs):
    def read(path):
        limit = None if remaining is None else remaining - costs["bytes"]
        raw = read_bytes_beneath(owner, path.relative_to(owner).parts, max_bytes=limit)
        if raw is None:
            return None
        costs["bytes"] += len(raw)
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError(f"运行记录应为对象 {path}")
        return payload

    record = read(workspace / run_id / "task.json")
    if record is None:
        record = read(owner / "agents" / run_id / "state.json")
    if record is None or not is_agent_state_locator(record):
        return record
    canonical = canonical_state_path_from_payload(record, workspace=owner)
    if (record.get("run_id") != run_id or canonical is None
            or record.get("canonical_state_ref") != str(canonical)):
        raise ValueError(f"运行定位与同户原件不符 run_id={run_id}")
    payload = read(canonical)
    if payload is None:
        raise ValueError(f"运行定位缺少原件 {canonical}")
    return payload


def link_from_run(store, thread: ConversationThread, run_id: str, remaining, costs) -> ThreadTaskLink | None:
    root = store.storage.root
    owner = Path(thread.owner_home)
    if (not thread.owner_id or not owner.is_absolute() or not is_opaque_id(run_id, kind="run_id")
            or not root.is_relative_to(owner) or owner.resolve() != owner):
        return None
    relative = root.relative_to(owner).parts
    scope = extract_user_owner_root(root.parts)
    if scope and (scope[0] != owner or owner.parts[-len(Path(thread.owner_id).parts):] != Path(thread.owner_id).parts):
        return None
    if relative != ("conversations",) and not (
        len(relative) == 5 and relative[:3] == ("workspace", "runtime", "workspaces")
        and relative[-1] == "conversations"
    ):
        return None
    workspace = Path(store._subagent_workspace or root.parent / "subagents")
    payload = _run_payload(owner, workspace, run_id, remaining, costs)
    db = owner / "runtime.db"
    if db.is_symlink():
        return None
    row = (RuntimeRepository(db, read_only=True, existing_only=True).task_link_run(run_id)
           if db.is_file() else None)
    if row is None and payload is None:
        return None
    ended = False
    if row is not None:
        if (row["owner_id"], row["thread_id"]) != (thread.owner_id, thread.thread_id):
            return None
        ended = row["status"] in AGENT_RUN_TERMINAL_STATUSES
        if ended:
            if row["attempt_status"] != row["status"] or not row["ended_at"]:
                return None
        elif (row["status"] not in {"created", "running"} or row["attempt_status"] not in {"pending", "running"}
              or row["ended_at"] != 0):
            return None
    if payload is None:
        # 子运行共用父任务的目标，无独立正文时不能把父任务的目标抄给子运行。
        goal = "" if row["parent_agent_run_id"] else row["goal"]
        return ThreadTaskLink(thread.thread_id, run_id, goal, row["status"] if ended else "active", row["created_at"])
    attrs = payload.get("attributes")
    status = payload.get("status")
    if (payload.get("id") != run_id or payload.get("owner") != thread.owner_id
            or not isinstance(attrs, dict) or attrs.get("conversation_thread_id") != thread.thread_id
            or not isinstance(status, str) or status not in SUBAGENT_TASK_STATUSES):
        return None
    terminal = status in SUBAGENT_TERMINAL_STATUSES
    if (terminal and payload.get("runner_active_attempt_id") != "") or (row is not None and ended != terminal):
        return None
    return ThreadTaskLink(thread.thread_id, run_id, str(payload.get("goal") or ""),
                          status.lower() if terminal else "active", float(payload.get("created_at") or 0),
                          str(payload.get("task_dir") or ""))
