"""唤醒发现与对账的双渠道运行时回归。"""

import json
import math
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.conversation import runtime
from agent_py_agent.agent.runtime_db import input_lifecycle
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import runtime_db_path


@pytest.fixture(params=[("local", "main"), ("providers", "feishu", "users", "cold")], ids=["local-main", "feishu"])
def owner_home(tmp_path, request):
    return tmp_path.joinpath("owners", *request.param)


def _scheduler(owner_home, repo, load_report):
    scheduler = runtime._BackgroundSchedulerTickMixin()
    scheduler.runtime = SimpleNamespace(agent=SimpleNamespace(
        home_paths=SimpleNamespace(owner_home_dir=owner_home),
        subagents=SimpleNamespace(runtime_db=repo),
        conversation_store=SimpleNamespace(tasks=SimpleNamespace(
            load_report=load_report,
            transition_guard=lambda task_id, *, blocking: nullcontext(),
        )),
    ))
    return scheduler


@pytest.mark.parametrize("state", ["pending", "pending_backoff", "claimed"])
def test_cold_owner_discovers_effective_runtime_input_deadline(owner_home, tmp_path, monkeypatch, state):
    repo = RuntimeRepository(runtime_db_path(owner_home))
    wake = dict(repo.upsert_wake(root_task_id="waiting", kind="task_input_deadline", next_due_at=1000.0))
    effective_due = wake["next_due_at"]
    if state != "pending":
        wake = repo.claim_runtime_wake(wake, now=1000.0)
        assert wake is not None
        if state == "pending_backoff":
            effective_due = 1020.0
            assert repo.settle_runtime_wake(wake, retry_after=effective_due)
            wake = repo.read_runtime_wake(wake["wake_id"])
        else:
            effective_due = math.nextafter(wake["lease_until"], math.inf)

    clock = [math.nextafter(effective_due, -math.inf)]
    monkeypatch.setattr(discovery.time, "time", lambda: clock[0])
    deadlines = []
    assert discovery._owner_has_hard_facts(owner_home, deadline_out=deadlines) is False
    assert min(deadlines) == effective_due
    assert repo.due_runtime_wakes(now=clock[0]) == []
    feishu = owner_home.name == "cold"
    if feishu:
        assert not discovery.discover_wake_pending_owner_page(tmp_path / "owners").hard_owners

    clock[0] = effective_due

    def no_future_scan(*_args):
        pytest.fail("已到期的字条由索引正查证实，无需扫描未来期限")

    monkeypatch.setattr(input_lifecycle, "_next_runtime_wake", no_future_scan)
    assert discovery._owner_has_hard_facts(owner_home) is True
    if feishu:
        page = discovery.discover_wake_pending_owner_page(tmp_path / "owners")
        assert [(owner.provider, owner.owner_kind, owner.owner_id) for owner in page.hard_owners] == [
            ("feishu", "user", "cold"),
        ]
    assert repo.due_runtime_wakes(now=clock[0]) == [wake]
    assert repo.read_runtime_wake(wake["wake_id"]) == wake


def test_reconcile_preserves_active_sleep_when_run_directory_is_unreadable(owner_home, monkeypatch):
    repo = RuntimeRepository(runtime_db_path(owner_home))
    root = owner_home / "runs"
    state = root / "2026-12-04" / "run" / "work" / "state.json"
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"task_id": "sleeping", "status": "RUNNING"}))
    links = owner_home / "workspace" / "runtime" / "workspaces" / "active" / "conversations" / "tasks"
    links.mkdir(parents=True)
    (links / "sleeping.json").write_text(json.dumps({
        "task_id": "sleeping", "status": "active", "task_path": str(state.parents[1]),
    }))
    wake = dict(repo.upsert_wake(root_task_id="sleeping", next_due_at=5000.0, root_thread_id="thread"))

    read = discovery.read_bytes_beneath
    rejected = []

    # 函数用途: 现在按路径打开账本，在同一运行目录的读入口注入拒绝访问。
    def fail_runs(path, parts, *, max_bytes=None):
        if path.joinpath(*parts) == state:
            rejected.append(path)
            raise PermissionError("runs 目录读取失败")
        return read(path, parts, max_bytes=max_bytes)

    def load_report(task_id):
        pytest.fail(f"不完整扫描不得核对 {task_id} 的待处理闹钟")

    monkeypatch.setattr(discovery, "read_bytes_beneath", fail_runs)
    scheduler = _scheduler(owner_home, repo, load_report)
    for _ in range(16):
        scheduler._reconcile_wake_queue(now=1000.0)
        if scheduler.__dict__.get("_wake_reconcile_scan") is None:
            break
    assert rejected and scheduler.__dict__.get("_wake_reconcile_scan") is None
    assert repo.read_runtime_wake(wake["wake_id"]) == wake


def test_reconcile_keeps_goal_wake_beyond_pending_snapshot(owner_home, monkeypatch):
    repo = RuntimeRepository(runtime_db_path(owner_home))
    with repo.transaction() as conn:
        conn.executemany(
            "INSERT INTO wake_queue (wake_id, root_task_id, next_due_at, created_at, updated_at) VALUES(?, ?, 2000, 1, 1)",
            [(f"wake-{index}", f"task-{index}") for index in range(1000)],
        )
    wake = dict(repo.upsert_wake(
        root_task_id="goal", next_due_at=5000.0, kind="sleep", root_run_id="run", root_thread_id="thread",
    ))
    assert all(row["wake_id"] != wake["wake_id"] for row in repo.list_pending_wakes(limit=1000))

    link = SimpleNamespace(status="active", thread_id="thread")

    def load_report(task_id):
        return (link if task_id == "goal" else None), None

    scheduler = _scheduler(owner_home, repo, load_report)
    scheduler._task_has_active_goal = lambda task_id: task_id == "goal"
    scheduler._task_work_kind = lambda task_id: "task"
    monkeypatch.setattr(discovery, "unfinished_task_ids_slice", lambda *args, **kwargs: discovery.UnfinishedTaskScan(
        task_ids=("goal",), complete=True, stop_reason="complete",
    ))

    scheduler._reconcile_wake_queue(now=1000.0)

    assert repo.read_runtime_wake(wake["wake_id"]) == wake
    assert [row for row in repo.list_pending_wakes(limit=1001) if row["root_task_id"] == "goal"] == [wake]
