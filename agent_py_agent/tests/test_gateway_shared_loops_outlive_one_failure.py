"""所有用户共用的后台循环：一个作业怎么结束都不能带走循环；开机时一次构造失败只推迟几秒；线程没了必须看得出来。"""
import sqlite3
import sys
import threading
import time
from collections import OrderedDict
from concurrent.futures import CancelledError, Future
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.concurrency.daemon_executor import (
    DurableDaemonThreadPoolExecutor,
    JobEndedError,
    job_result,
)
from agent_py_agent.agent.conversation.background_shutdown import BackgroundShutdown
from agent_py_agent.agent.gateway_parts.loop_health import (
    evaluate_background_main_stall,
    loop_health,
)
from agent_py_agent.cli import gateway_loops


@pytest.fixture(autouse=True)
def _own_health():
    loop_health.reset()
    yield
    loop_health.reset()


def _wait(ready, seconds=20):
    deadline = time.monotonic() + seconds
    while not ready() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert ready()


def _finished(job):
    """在真实共用池里跑完一个作业，返回循环要收取的 Future。"""
    with DurableDaemonThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(job)


def _plugin_calls_sys_exit():
    sys.exit("plugin tool: usage error")


def _supervisor(**fields):
    supervisor = object.__new__(gateway_loops._BackgroundMainSupervisor)
    supervisor.__dict__.update(fields)
    return supervisor


def test_one_users_job_that_calls_sys_exit_is_only_that_jobs_failure(capsys):
    supervisor = _supervisor(_inflight=OrderedDict({
        ("owner-a", "thread-a"): _finished(_plugin_calls_sys_exit),
        ("owner-a", gateway_loops._SCHEDULER_LANE_ID): _finished(_plugin_calls_sys_exit),
        ("owner-b", "thread-b"): _finished(lambda: ["report of owner b"]),
    }))

    assert supervisor._collect_finished_ticks() == ["report of owner b"]
    assert not supervisor._inflight
    log = capsys.readouterr().err
    assert "gateway_background_main.owner_result" in log and "gateway_background_main.scheduler_lane" in log
    assert log.count("SystemExit") >= 2 and "plugin tool: usage error" in log


@pytest.mark.parametrize("collect", [
    lambda future: gateway_loops._GatewayOrphanReconciler._consume_sweep_result(future, "owner"),
    lambda future: _supervisor(_base_agent=SimpleNamespace())._apply_owner_discovery(future, None, 60.0),
], ids=["orphan_sweep", "owner_discovery"])
def test_other_shared_loops_keep_running_too(collect):
    assert collect(_finished(_plugin_calls_sys_exit)) is None


def test_job_result_keeps_values_ordinary_errors_and_cancellation():
    assert job_result(_finished(lambda: 7)) == 7
    with pytest.raises(KeyError, match="own error"):
        job_result(_finished(lambda: {}["own error"]))
    with pytest.raises(JobEndedError, match="SystemExit") as ended:
        job_result(_finished(_plugin_calls_sys_exit))
    assert isinstance(ended.value.__cause__, SystemExit)
    cancelled = Future()
    cancelled.cancel()
    with pytest.raises(CancelledError):
        job_result(cancelled)


def _busy_twice(calls, build):
    def construct(*args):
        calls.append(time.monotonic())
        if len(calls) <= 2:
            raise sqlite3.OperationalError("database is locked")
        return build(*args)
    return construct


def test_background_main_starts_by_itself_after_the_database_was_busy_at_start(tmp_path, monkeypatch, capsys):
    """真实构造器：头两次中途失败，同一个停机控制仍能绑定第三次造好的调度器。"""
    calls, ticks, stop = [], [], threading.Event()
    agent = SimpleNamespace(config=SimpleNamespace(), delivery_service=None, home_paths=SimpleNamespace(
        root=tmp_path, global_index_dir=tmp_path / "global_index", owners_dir=tmp_path / "owners"))
    control = BackgroundShutdown()
    context = SimpleNamespace(agent=agent, background_shutdown=control)
    monkeypatch.setattr(gateway_loops._BackgroundMainSupervisor, "_new_owner_scheduler",
                        _busy_twice(calls, lambda self, base: SimpleNamespace(runtime=SimpleNamespace(agent=base))))
    monkeypatch.setattr(gateway_loops._BackgroundMainSupervisor, "tick", lambda self: ticks.append(self))
    for lane in ("orphan_reconcile_loop", "owner_maintenance_loop", "storage_migration_loop", "scheduler_due_loop",
                 "older_data_pass"):
        monkeypatch.setattr(gateway_loops, f"_start_{lane}", lambda *_: None)

    thread = threading.Thread(target=gateway_loops._gateway_background_main_loop, args=(context, stop), daemon=True)
    thread.start()
    try:
        _wait(lambda: ticks)
        assert len(calls) == 3 and control.supervisor is ticks[0]
        assert loop_health.snapshot()["background_main_state"] == "running"
        assert "database is locked" in capsys.readouterr().err
    finally:
        stop.set()
        thread.join(20)
    assert not thread.is_alive()
    assert evaluate_background_main_stall(loop_health.snapshot())["background_main_stalled"] is False


@pytest.mark.parametrize("start,controller", [
    ("_start_scheduler_due_loop", "_GatewaySchedulerDueController"),
    ("_start_owner_maintenance_loop", "_GatewayOwnerMaintenanceController"),
    ("_start_orphan_reconcile_loop", "_GatewayOrphanReconciler"),
    ("_start_storage_migration_loop", "_GatewayStorageMigrationController"),
])
def test_helper_lane_starts_by_itself_after_the_database_was_busy_at_start(monkeypatch, start, controller):
    calls, stop, ran = [], threading.Event(), threading.Event()

    def run(stop_event):
        ran.set()
        stop_event.wait(20)

    built = SimpleNamespace(interval=1.0, cpu_budget=0.25, owners_dir="owners", run=run)
    monkeypatch.setattr(gateway_loops, controller, _busy_twice(calls, lambda context: built))
    lane = gateway_loops._start_lane(getattr(gateway_loops, start), SimpleNamespace(), stop, "lane")
    try:
        assert ran.wait(20) and len(calls) == 3
    finally:
        stop.set()
        lane.join(20)
    assert not lane.is_alive()


def test_status_says_when_the_background_thread_is_gone():
    assert evaluate_background_main_stall(loop_health.snapshot())["background_main_state"] == "not_started"

    def dies():
        loop_health.mark_background_main_started()

    thread = threading.Thread(target=dies)
    thread.start()
    thread.join()
    gone = evaluate_background_main_stall(loop_health.snapshot())
    assert gone["background_main_state"] == "exited" and gone["background_main_stalled"] is True
    assert gone["background_main_stall_reason"] == "exited"
