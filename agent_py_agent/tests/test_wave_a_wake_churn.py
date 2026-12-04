"""用真实 owner 文件和 SQLite 总账检验多片唤醒对账的确定性交错。"""

import json
from concurrent.futures import Future
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery
from agent_py_agent.agent.common.json_io import write_private_json_file_atomic
from agent_py_agent.agent.conversation import runtime
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.owner_scoped_pool import _config_with_owner
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space.owner_resolver import owner_identity_from_owner_id


class _InlineDiscoveryExecutor:
    def submit(self, discover):
        future = Future()
        future.set_result(discover())
        return future


def _run_state(day, run_id, *, status):
    path = day / run_id / "work" / "state.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"task_id": run_id, "status": status}), encoding="utf-8")
    return path


def _task_run_close_events(repo, task_run_id):
    with repo._runtime_connection() as conn:
        return [
            json.loads(row["payload_json"])
            for row in conn.execute(
                "SELECT payload_json FROM runtime_events WHERE task_run_id = ? AND event_type = 'task_run.closed'",
                (task_run_id,),
            )
        ]


@pytest.mark.parametrize(
    ("owner_id", "channel"),
    [("local/main", "chat"), ("providers/feishu/users/tenant-user", "feishu")],
    ids=["local-main", "feishu-scoped"],
)
@pytest.mark.parametrize("rewrite_link", [False, True], ids=["ledger-churn", "ledger-and-link-churn"])
def test_wake_reconcile_converges_during_ledger_churn(tmp_path, monkeypatch, owner_id, channel, rewrite_link):
    config = _config_with_owner(
        AgentConfig(model_backend="echo", enable_tools=False, my_agent_home=str(tmp_path / "home")),
        owner_identity_from_owner_id(owner_id),
    )
    agent = SimpleAgent(config, tmp_path)
    assert agent.home_paths.owner_id == owner_id
    store = agent.conversation_store
    repo = agent.subagents.runtime_db
    scheduler = runtime._BackgroundSchedulerTickMixin()
    scheduler.runtime = SimpleNamespace(agent=agent)
    scheduler.store = store

    runs = agent.home_paths.owner_home_dir / "runs"
    today = date.today()
    rewrite_day = runs / (today - timedelta(days=1)).isoformat()
    growing_day = runs / today.isoformat()
    changing = _run_state(rewrite_day, "changing-run", status="RUNNING")
    for index in range(3 * 128):
        _run_state(growing_day, f"history-{index:04}", status="DONE")

    # 根据实际文件系统的枚举顺序选后页叶子，避免假定目录按文件名或创建顺序排列。
    page = owner_wake_discovery.directory_page
    _, checkpoint, complete = page(growing_day, (), {}, 128, require_dir_fd=False)
    assert not complete
    later_names, _, _ = page(growing_day, (), checkpoint, 128, require_dir_fd=False)
    goal_task = later_names[-1]
    goal_state = growing_day / goal_task / "work" / "state.json"
    write_private_json_file_atomic(goal_state, {"task_id": goal_task, "status": "RUNNING"})

    channel_user = "local-agent" if channel == "chat" else "tenant-user"
    thread = store.threads.get_or_create({
        "canonical_user_id": channel_user,
        "channel": channel,
        "channel_conversation_id": "wake-churn",
        "channel_user_id": channel_user,
        "owner_id": owner_id,
        "owner_home": str(agent.home_paths.owner_home_dir),
    })
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": goal_task, "work_kind": "goal"})
    goal = store.goals.create({"thread_id": thread.thread_id, "task_id": goal_task, "objective": "推进目标"})
    assert goal.status == "active"
    assert repo.list_pending_wakes() == []
    if rewrite_link:
        store.tasks.bind({"thread_id": thread.thread_id, "task_id": "unrelated-link"})
        unrelated = store.storage.tasks_dir / "unrelated-link.json"
        unrelated_payload = json.loads(unrelated.read_text(encoding="utf-8"))

    orphan = repo.record_run_creation(
        owner_id=owner_id, goal="恢复执行总账", conversation_task_id="gwreq-orphan", run_id="gwreq-orphan", role="main",
    )
    repo.settle_agent_run(agent_run_id=orphan["agent_run_id"], status="done", attempt_id=orphan["attempt_id"])
    orphan_task_run = orphan["task_run_id"]
    assert _task_run_close_events(repo, orphan_task_run) == []

    scan = owner_wake_discovery.unfinished_task_ids_slice
    scan_cursors = []
    goal_on_later_page = False

    def record_page(root, parts, cursor, limit, **kwargs):
        nonlocal goal_on_later_page
        names, checkpoint, complete = page(root, parts, cursor, limit, **kwargs)
        if root == growing_day and goal_task in names and cursor:
            goal_on_later_page = True
        return names, checkpoint, complete

    def record_slice(owner_home, **kwargs):
        assert kwargs["entry_limit"] == 128
        scan_cursors.append(kwargs["cursor"])
        return scan(owner_home, **kwargs)

    monkeypatch.setattr(owner_wake_discovery, "unfinished_task_ids_slice", record_slice)
    monkeypatch.setattr(owner_wake_discovery, "directory_page", record_page)
    monkeypatch.setattr(runtime, "_wake_reconcile_discovery_executor", _InlineDiscoveryExecutor)
    # 每拍之间原子提交叶子新版本并创建当天的 run 目录，写入持续到两项补偿均落库。
    for turn in range(80):
        scheduler._advance_wake_reconcile(now=1000.0 + turn, deadline=float("inf"))
        wakes = repo.list_pending_wakes()
        closed = _task_run_close_events(repo, orphan_task_run)
        if wakes and closed:
            break
        write_private_json_file_atomic(changing, {"task_id": "changing-run", "status": "RUNNING", "version": turn})
        _run_state(growing_day, f"new-run-{turn + 1:03}", status="DONE")
        if rewrite_link:
            write_private_json_file_atomic(unrelated, {**unrelated_payload, "updated_at": 1000.0 + turn})

    assert any(cursor is not None for cursor in scan_cursors)
    assert [(row["root_task_id"], row["kind"]) for row in wakes] == [(goal_task, "goal_tick")]
    assert [(event["operator"], event["reason"]) for event in closed] == [
        ("wake-discovery-task-run-reconcile", "no_conversation_task"),
    ]
    assert goal_on_later_page
    with repo._runtime_connection() as conn:
        task_run = conn.execute("SELECT status, closed_at FROM task_runs WHERE task_run_id = ?", (orphan_task_run,))
        row = task_run.fetchone()
        assert row["status"] == "done" and row["closed_at"] > 0
