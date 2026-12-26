"""实际的进程清单、后台派工和定时入口。计费后再从磁盘和队列改变事实。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import cache_freshness, step_looks
from agent_py_agent.agent.conversation.im_task_status import im_task_status_facts
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
from agent_py_agent.agent.tooling import process_session_store as process
from agent_py_agent.agent.user_space.owner_maintenance import owner_retention_maintenance_at
from agent_py_agent.tests.test_fc_owner_idle_calls import _make_owner_scheduler
from agent_py_agent.tests.test_g029_proc_session_cache import _EXIT, _put
from agent_py_agent.tests.test_hist_quiet import _history
from agent_py_agent.tests.test_process_session_store import _running
from agent_py_agent.tests.test_quiet_owner_probe import _file_operations

KEPT_VIEW = False
OWNERS = pytest.mark.parametrize("kind", ("main", "user"))
HISTORY = pytest.mark.parametrize("count", (45_000, 450_000))


@OWNERS
@HISTORY
def test_process_list_without_a_ledger(tmp_path, kind, count, monkeypatch, capsys):
    home = tmp_path / "owners" / ("local/main" if kind == "main" else "providers/feishu/users/quiet")
    _history(home, count)
    store = process.ProcessSessionStore(process.process_session_store_root(home, home))
    submissions = []
    read = store._bounded_list_read

    def observe(key, operation, deadline, unavailable):
        submissions.append(key)
        return read(key, operation, deadline, unavailable)

    monkeypatch.setattr(store, "_bounded_list_read", observe)
    with step_looks.one_step():
        (records, errors), empty = _file_operations(monkeypatch, lambda: store.list_records(active_only=True))
        assert not records and not errors and not store.root.exists()
        missing = len(submissions)
        assert store.list_records(max_ms=0)[1]
        # 没有使用本进程的写口，甚至还在上一次的读取步骤内。
        subprocess.run([sys.executable, "-I", "-c", """
import sys
from pathlib import Path
path = Path(sys.argv[1])
path.parent.mkdir(parents=True)
path.write_text(sys.argv[2])
""", str(store.record_path("bg-new")), json.dumps(_running("bg-new"))], check=True)
        records, errors = store.list_records(active_only=True)
        assert not errors and [record["session_id"] for record in records] == ["bg-new"]
    old = time.time() - 60
    for i in range(count // 45):
        _put(store, _running(f"bg-old-{i}", **_EXIT), old)
    os.utime(store.root, (old, old))
    records, errors = store.list_records(active_only=True, max_ms=60_000)
    assert not errors and [record["session_id"] for record in records] == ["bg-new"]
    result, present = _file_operations(monkeypatch, lambda: store.list_records(active_only=True))
    assert result == (records, errors)
    (store.root / process._REDO_FILE).write_text("{")
    assert store.list_records(active_only=True)[1]
    with capsys.disabled():
        print("process", kind, count, "missing", dict(empty), missing, "existing", dict(present), flush=True)
    assert sum(empty.values()) == 1 and missing == 0
    assert sum(present.values()) <= 3


@OWNERS
@HISTORY
def test_idle_submission_guards_and_due_wakeup(tmp_path, kind, count, monkeypatch, capsys):
    _, agent, service, scheduler, thread_id = _make_owner_scheduler(tmp_path, kind)
    home = agent.home_paths.owner_home_dir
    _history(home, count)
    store = agent.conversation_store
    thread = store.threads.require(thread_id)
    scope = SimpleNamespace(channel="tui" if kind == "main" else "feishu", user_id=thread.canonical_user_id,
                            conversation_id="conv-102")
    status = im_task_status_facts(agent, thread, scope)
    if kind == "main":
        assert not status
    else:
        assert status["queued"] == status["running"] == status["waiting_input"] == 0
        assert "route_mode" in status
    now = time.time()
    assert owner_retention_maintenance_at(home, now=now) is not None
    agent.scheduler_repository.create_job(SchedulerJobCreateRequest(
        name="日程检查", thread_id=thread_id, prompt="检查工作变化",
        schedule={"kind": "every", "every_seconds": 600, "anchor_at": now, "timezone": "UTC"}, now=now))
    clock = SimpleNamespace(time=lambda: time.time() + 10, time_ns=lambda: time.time_ns() + 10_000_000_000)
    monkeypatch.setattr(cache_freshness, "time", clock)

    def ready():
        with step_looks.one_step():
            return scheduler.ready_thread_ids(now=now + 10, limit=4, deadline=time.monotonic() + 2)

    def due():
        with step_looks.one_step():
            return service.tick_slice_idle(now=now + 10)

    for _ in range(8):
        service.prepare_tick_slice(now=now + 1, deadline=time.monotonic() + 2, limit=16, direct_history=True)
        future = getattr(getattr(service, "round_supervision", None), "future", None)
        if future is not None:
            future.result(timeout=5)
        if due():
            break
    assert due()
    for _ in range(3):
        assert not ready()
    empty, planner = _file_operations(monkeypatch, ready)
    idle, monitor = _file_operations(monkeypatch, due)
    with capsys.disabled():
        print("workers", kind, count, "ready", dict(planner), "due", dict(monitor), flush=True)
    assert not empty and idle
    store.wakes.raise_signal(dict(thread_id=thread_id, root_task_id="task-wake", reason="session_message",
                                  urgency="urgent", dedupe_key="wake"))
    assert ready() == (thread_id,)
    assert not service.tick_slice_idle(now=now + 600)
    assert sum(planner.values()) <= 5 and sum(monitor.values()) <= 5


@OWNERS
@HISTORY
def test_fixed_monitor_waits_then_runs(tmp_path, kind, count, monkeypatch, capsys):
    from agent_py_agent.tests import test_monitor_pre_script_e2e as monitor

    space = monitor.P._space(tmp_path, kind)
    agent = space.agent
    _history(agent.home_paths.owner_home_dir, count)
    monitor._save_script(space, "sum_check", "assert sum(range(1000000)) == 499999500000\n", effects="read_only")
    job_id = monitor._create_monitor(space, "sum_check")
    repo, service = agent.scheduler_repository, agent.scheduler_service
    due = repo.get_job(job_id)["next_run_at"]
    service._gateway_history_repair = repo._advance_history_index_slice
    with monkeypatch.context() as patch:
        clock = SimpleNamespace(time=lambda: time.time() + 10, time_ns=lambda: time.time_ns() + 10_000_000_000)
        patch.setattr(cache_freshness, "time", clock)
        for _ in range(8):
            service.prepare_tick_slice(now=due - 10, deadline=time.monotonic() + 2, limit=16, direct_history=True)
            future = getattr(getattr(service, "round_supervision", None), "future", None)
            if future is not None:
                future.result(timeout=5)
            if service.tick_slice_idle(now=due - 1):
                break
        idle, guard = _file_operations(monkeypatch, lambda: service.tick_slice_idle(now=due - 1))
        assert idle and not service.tick_slice_idle(now=due)
    run, = repo.reserve_due_runs(now=due)
    done, actual = _file_operations(monkeypatch, lambda: monitor._round(space, job_id, reserved=run))
    with capsys.disabled():
        print("monitor", kind, count, "guard", dict(guard), "active", dict(actual), flush=True)
    rows, errors = repo.history(job_id=job_id)
    row = next(item for item in rows if item["run_id"] == done.run_id)
    assert not errors and not done.model
    assert row["status"] == "done" and row["delivery_reason"] == "pre_script_quiet"
    assert sum(guard.values()) <= 5
