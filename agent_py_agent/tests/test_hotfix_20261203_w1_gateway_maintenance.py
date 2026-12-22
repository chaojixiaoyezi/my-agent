"""验证真实 Gateway 维护定时器会续推冷调度历史。"""

import json
import sqlite3
import threading
import time
from contextlib import closing
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.concurrency import lock_order
from agent_py_agent.agent.io import readonly_sqlite, sqlite_pool
from agent_py_agent.agent.scheduler import history_index
from agent_py_agent.agent.scheduler.repository import SchedulerRepository, SchedulerRunFinish
from agent_py_agent.agent.settings.config import AgentConfig, load_config
from agent_py_agent.agent.settings.parameter_registry import parameter_registry
from agent_py_agent.agent.user_space import owner_maintenance
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.cli import gateway_loops
from agent_py_agent.tests.test_scheduler_service import _create, _setup


@pytest.mark.parametrize("bad_retention_policy", [False, True])
def test_history_timer_advances_through_grace_and_wakes_scheduler(tmp_path, monkeypatch, bad_retention_policy):
    home = ensure_my_agent_home(tmp_path / "home")
    if bad_retention_policy:
        home.owner_retention_json.write_text("{incomplete")
    _, thread, _ = _setup(tmp_path / "conversation")
    repo = SchedulerRepository(
        home.owner_scheduler_dir, owner_provider=home.owner_provider,
        owner_kind=home.owner_kind, owner_id=home.owner_id,
    )
    job = _create(repo, thread.thread_id, name="first job")
    run = repo.reserve_manual_run(job["job_id"], now=900)
    claim = repo.claim_run(run["run_id"], lease_seconds=30, now=905)
    repo.finish_run(run["run_id"], claim["claim_id"], SchedulerRunFinish(
        status="done", response="x" * 128, now=906,
    ))
    repo._history_index.path.unlink()
    terminal = json.loads(repo.history_path.read_bytes())
    with repo.history_path.open("wb") as stream:
        for sequence in range(10_000):
            stream.write((json.dumps({**terminal, "run_id": f"srun_{sequence:032x}"}) + "\n").encode())
    assert repo.history_path.stat().st_size > 10_000_000
    agent = SimpleNamespace(home_paths=home, config=SimpleNamespace(owner_maintenance_scan_interval_seconds=60))
    context = SimpleNamespace(agent=agent)
    health = type(gateway_loops.loop_health)()
    monkeypatch.setattr(gateway_loops, "loop_health", health)
    controller = gateway_loops._GatewayOwnerMaintenanceController(context)
    hints = gateway_loops._OwnerWakeHints(context)
    hints.bind_controller("maintenance", controller)
    stop = threading.Event()
    worker = threading.Thread(target=controller.run, args=(stop,))
    logical_now = time.monotonic()

    def monotonic():
        return logical_now if threading.current_thread() is worker else time.monotonic()

    # 文件锁、SQLite 和维护循环必须在同一时间域；真正唤醒的 TimerService 仍用原时钟。
    clock = SimpleNamespace(monotonic=monotonic, monotonic_ns=time.monotonic_ns,
                            time=time.time, time_ns=time.time_ns, sleep=time.sleep)
    for module in (gateway_loops, owner_maintenance, history_index, json_io, lock_order, readonly_sqlite, sqlite_pool):
        monkeypatch.setattr(module, "time", clock)

    maintain = history_index.SchedulerHistoryIndex.maintain
    cursors = []
    fallbacks = []

    def maintain_slice(index, **options):
        nonlocal logical_now
        if index.source == repo.history_path:
            cursors.append(options["checkpoint"].cursor)
            if bad_retention_policy and len(cursors) == 2:
                # CI 单片可能耗完还没推进；保留原 75ms 和字节限额，只在合成第二片耗掉实际期限。
                logical_now = options["io_deadline"]
        return maintain(index, **options)

    monkeypatch.setattr(history_index.SchedulerHistoryIndex, "maintain", maintain_slice)
    maintenance_event = hints.events["maintenance"]
    wait = maintenance_event.wait

    def wait_for_maintenance(delay):
        nonlocal logical_now
        if (bad_retention_policy and len(cursors) == 2 and not fallbacks
                and not maintenance_event.is_set() and not controller._scheduler_history_needs_wake()):
            fallbacks.append((delay, health.snapshot()["scheduler_history_index"]))
            # 原定时器负责有推进的续片；仅把真正请求的普通等待推进到其到期。
            logical_now += delay
            return False
        return wait(delay)

    monkeypatch.setattr(maintenance_event, "wait", wait_for_maintenance)
    scheduler_event = hints.events["scheduler_due"]
    set_scheduler_event = scheduler_event.set
    scheduler_notified = threading.Event()
    wake_checkpoints = []

    def notify_scheduler():
        set_scheduler_event()
        if threading.current_thread() is worker:
            wake_checkpoints.append(health.snapshot()["scheduler_history_index"])
            scheduler_notified.set()

    monkeypatch.setattr(scheduler_event, "set", notify_scheduler)
    try:
        hints.start()
        worker.start()
        assert scheduler_notified.wait(20), (cursors, fallbacks, health.snapshot()["scheduler_history_index"])
        snapshot = health.snapshot()
        assert snapshot["history_pending"] is False
        assert snapshot["scheduler_history_index"] == repo._history_index.checkpoint().status
        assert wake_checkpoints == [snapshot["scheduler_history_index"]]
        assert wake_checkpoints[0]["cursor"] == wake_checkpoints[0]["size"]
        assert len(cursors) >= 2 and cursors[0] == 0 < cursors[1]
        assert cursors == sorted(cursors)
        if bad_retention_policy:
            [(delay, stalled)] = fallbacks
            assert delay == controller.interval
            assert stalled["complete"] is False and stalled["cursor"] == cursors[1] == cursors[2]
        else:
            assert not fallbacks
        assert gateway_loops._startup_grace_active(controller)
    finally:
        stop.set()
        hints.close()
        worker.join(5)
    assert not worker.is_alive()


def test_cancel_retry_ceiling_uses_deployment_configuration(tmp_path):
    path = tmp_path / "agent_config.yaml"
    path.write_text("scheduler_cancel_retry_max_seconds: 120\n")
    assert load_config(path).scheduler_cancel_retry_max_seconds == 120
    path.write_text("scheduler_cancel_retry_max_seconds: 0\n")
    assert load_config(path).scheduler_cancel_retry_max_seconds == AgentConfig().scheduler_cancel_retry_max_seconds
    assert parameter_registry()["scheduler_cancel_retry_max_seconds"].description



def test_history_sqlite_busy_defers_without_a_dispatch_error(tmp_path, monkeypatch):
    health = type(gateway_loops.loop_health)()
    monkeypatch.setattr(gateway_loops, "loop_health", health)
    dispatcher = gateway_loops._RequestDispatcher.__new__(gateway_loops._RequestDispatcher)
    db_path = tmp_path / "history-projection.sqlite3"
    with closing(sqlite3.connect(db_path)) as writer, closing(sqlite3.connect(db_path, timeout=0)) as competing:
        writer.execute("BEGIN IMMEDIATE")

        def write_projection():
            competing.execute("BEGIN IMMEDIATE")

        monkeypatch.setattr(gateway_loops, "_maintain_gateway_history_repairs", write_projection)
        assert dispatcher._history_repair_step() > 0
        backoff = dispatcher._history_backoff
        first = backoff.delay()
        assert dispatcher._history_repair_step() >= backoff.delay() > first > 0

    snapshot = health.snapshot()
    assert snapshot["loop_deferral_counts"]["dispatcher"] == 2
    assert snapshot["dispatch_tick_errors"] == 0
