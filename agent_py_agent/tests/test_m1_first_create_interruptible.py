"""普通冷索引作业不属于来电：停止本次首派不能结束作业，也不能唤醒放行别的来电。"""
import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from threading import Event, Thread, current_thread

import pytest

from agent_py_agent.agent.common.cancellation import CancellationToken, bind_cancellation_token
from agent_py_agent.agent.concurrency.interrupt import register_interruptible, set_interrupt
from agent_py_agent.agent.gateway_parts.io import gateway_request_deadline_scope
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.services.persistence import service
from agent_py_agent.tests.test_hc65_owner_capacity_migration import _write_flat_legacy_run
from agent_py_agent.tests.test_m1_first_create_index_ready import _create, cold_project


def manager_with_legacy(root, count):
    for i in range(count):
        _write_flat_legacy_run(root, f"done-{i:04d}", "DONE")
    return SubAgentManager(root / "subagents", workspace_root=root, owner_home_dir=str(root / "home"))


def test_stop_while_indexing_2000_completed_runs(tmp_path, monkeypatch):
    manager = manager_with_legacy(tmp_path, 2000)
    job = manager.persistence._run_index_maintenance_thread
    assert job is not None
    entered, token, stop_time = Event(), CancellationToken(), []
    join = service._RunIndexMaintenanceRun.join

    def observed(run, timeout=None):
        assert not service.holds_any_creation_guard()
        entered.set()
        return join(run, timeout)

    def stop():
        if entered.wait(5):
            stop_time.append(time.perf_counter())
            token.cancel("synthetic-user-stop")

    stopper = Thread(target=stop)
    stopper.start()
    try:
        with monkeypatch.context() as patch, bind_cancellation_token(token), gateway_request_deadline_scope(1, http=True):
            patch.setattr(service._RunIndexMaintenanceRun, "join", observed)
            result = _create(manager)
            returned = time.perf_counter()
        stopper.join()
        assert stop_time
        facts = {"ms_after_stop": round((returned - stop_time[0]) * 1000, 3),
                 "code": result.reported_error_code, "effect": result.effect_outcome}
        assert result.reported_error_code == "CANCELLED", facts
        assert json.loads(result.output)["status"] == "cancelled"
        assert job.is_alive(), "停止只结束本次调用，不能把仍在读旧记录的作业当作完成"
    finally:
        stopper.join()
        job.join(90)
    coverage = manager.persistence.run_index.coverage()
    assert coverage["complete"] and coverage["offset"] == 2000
    assert manager.persistence.run_index.active_counts()[0] == 0


@pytest.mark.parametrize("stop_source", ["token", "thread"])
def test_only_the_stopped_waiter_leaves_the_shared_job(tmp_path, monkeypatch, stop_source):
    with cold_project(tmp_path, monkeypatch) as (manager, release, job):
        _exercise_waiters(manager, job, release, monkeypatch, stop_source)
    out = _create(manager)
    assert out.ok and len(json.loads(out.output)["created_run_ids"]) == 1, out.output
    assert manager.persistence.run_index.active_counts()[0] == 1


def _exercise_waiters(manager, job, release, monkeypatch, stop_source):
    waiters = {name: Event() for name in ("stopped", "peer")}
    thread_ids = {}
    join = service._RunIndexMaintenanceRun.join

    def observed(run, timeout=None):
        name = current_thread().name
        waiters[name].set()
        return join(run, timeout)

    token = CancellationToken()

    def call(name):
        thread = current_thread()
        thread.name = name
        thread_ids[name] = thread.ident
        context = bind_cancellation_token(token) if name == "stopped" and stop_source == "token" else nullcontext()
        with context, register_interruptible(name), gateway_request_deadline_scope(3 if name == "stopped" else 8, http=True):
            if name == "stopped":
                return _create(manager)
            manager.persistence.prepare_run_index_for_creation()
            return manager.persistence.run_index.active_counts()[0]

    with ThreadPoolExecutor(2) as pool, monkeypatch.context() as patch:
        patch.setattr(service._RunIndexMaintenanceRun, "join", observed)
        stopping = pool.submit(call, "stopped")
        try:
            assert waiters["stopped"].wait(5)
            peer = pool.submit(call, "peer")
            assert waiters["peer"].wait(5), peer.result()
            if stop_source == "token":
                token.cancel("stop-only-the-first-caller")
            else:
                set_interrupt(True, thread_ids["stopped"])
            stopped = stopping.result(5)
            assert stopped.reported_error_code == "CANCELLED", (stopped.reported_error_code, stopped.output)
            assert job.is_alive() and not peer.done()
        finally:
            release.set()
        assert peer.result(8) == 0
