"""同一 owner 的正常任务在运行目录和任务记录两种分页中都能结算。"""

import json
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace

from agent_py_agent.agent.conversation.models import TASK_LINK_PACK_ORIGIN
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.task_promotion import promote_current_conversation_task
from agent_py_agent.agent.user_space import owner_maintenance, task_record_pack
from agent_py_agent.agent.user_space.run_dir_pack import read_packed_run_files
from agent_py_agent.agent.user_space.run_workspace import (
    FinishRunWorkspaceRequest,
    finish_run_workspace,
)
from agent_py_agent.tests.support.slice_clock import product_clock as product_clock
from agent_py_agent.tests.test_fr_monitor_run_pack import _maintain
from agent_py_agent.tests.test_fr_monitor_run_pack import env as env


def _owner_thread(owner):
    if owner.channel == "local":
        return owner.store, owner.thread
    store = ConversationStore(owner.root / "workspace/runtime/workspaces/scoped/conversations")
    thread = store.threads.get_or_create({
        "canonical_user_id": owner.identity.owner_id, "owner_id": owner.home.owner_id,
        "owner_home": str(owner.root), "channel": "feishu", "channel_conversation_id": "calendar-turn",
        "channel_user_id": owner.identity.owner_id, "now": datetime.now(UTC).timestamp(),
    })
    return store, thread.thread_id


def _settled_run(owner, store, thread, task):
    params = SimpleNamespace(
        task_attributes={"conversation_thread_id": thread}, task_id=task, run_id=task, request_id=task,
        prompt="整理合成分页记录", root_user_prompt="整理合成分页记录", host_channel_actor=None, source="gateway",
    )
    agent = SimpleNamespace(
        root=Path(owner.home.owner_workspace_dir), home_paths=owner.home,
        config=SimpleNamespace(run_task_workspace_enabled=True), conversation_store=store,
        subagents=None, _current_run_params=params, _current_run_task_workspace="",
    )
    link = promote_current_conversation_task(agent)
    assert link is not None and link.pack_origin == TASK_LINK_PACK_ORIGIN and link.task_path
    root = Path(link.task_path)
    assert finish_run_workspace(FinishRunWorkspaceRequest(
        root=root, request_id=task, run_id=task, task_id=task, status="DONE",
    )) is not None
    with store.tasks.transition_guard(task):
        assert store.tasks.update_status({
            "task_id": task, "status": "completed", "now": datetime.now(UTC).timestamp(),
        }).status == "completed"
    return root


# 每片的毫秒额度走逻辑钟：机器慢时运行页多拍才做完，任务记录页会跟着多走几拍，就看不到两种分页的先后了。
def test_settled_promoted_runs_cross_task_pack_pages(env, monkeypatch, record_property, product_clock):
    store, thread = _owner_thread(env)
    tasks = ("calendar-first", "calendar-second", "calendar-last")
    roots = [_settled_run(env, store, thread, task) for task in tasks]
    members = {root / "work" / "state.json": (root / "work" / "state.json").read_bytes() for root in roots}
    marker_path = Path(env.home.owner_home_dir) / "data" / "maintenance.json"
    first_run_day = min(date.fromisoformat(root.parent.name) for root in roots)
    # +26h 在日末会跨两个本地日；按实际目录的次日午间排一次已过宽限的维护。
    check_at = datetime.combine(first_run_day + timedelta(days=1), time(hour=12)).astimezone()

    # 仍走正式分页，第一拍刻意只给任务记录页最小预算。
    monkeypatch.setattr(task_record_pack, "_TASK_RECORD_PACK_PAGE_MS", 0)
    receipt = _maintain(env, now=check_at)
    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    dates = {
        "owner": env.channel,
        "run_days": sorted({root.parent.name for root in roots}),
        "maintenance_local": datetime.fromtimestamp(check_at.timestamp()).isoformat(),
        "maintenance_utc": check_at.astimezone(UTC).isoformat(),
        "since": marker["run_workspace_locks"]["since"],
        "packed_runs": receipt["packed_runs"],
    }
    record_property("tpr_calendar", dates)
    assert dates["since"] == first_run_day.isoformat(), dates
    assert receipt["packed_runs"] == len(roots) and all(not root.exists() for root in roots), dates
    assert store.storage.task_path(tasks[-1]).exists()
    assert read_packed_run_files(members) == members

    for _ in range(64):
        phase = marker["storage_maintenance"]["task_record_pack"]
        if phase["pending"] is not True:
            break
        assert owner_maintenance.run_owner_retention_if_due(env.home, now=check_at.timestamp()).ran
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
    else:
        raise AssertionError(phase)

    assert all(not store.storage.task_path(task).exists() for task in tasks)
    assert [store.tasks.load(task).status for task in tasks] == ["completed"] * len(tasks)
