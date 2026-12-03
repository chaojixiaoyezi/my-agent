"""验证真实 Gateway 维护定时器会续推冷调度历史。"""

import json
import sqlite3
import threading
import time
from contextlib import closing
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.scheduler.repository import SchedulerRepository, SchedulerRunFinish
from agent_py_agent.agent.settings.config import AgentConfig, load_config
from agent_py_agent.agent.settings.parameter_registry import parameter_registry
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
    try:
        hints.start()
        worker.start()
        limit = time.monotonic() + 20
        observed_pending = False
        while time.monotonic() < limit:
            snapshot = health.snapshot()
            observed_pending |= snapshot.get("history_pending") is True
            if snapshot.get("scheduler_history_index", {}).get("complete"):
                break
            stop.wait(0.025)
        assert observed_pending
        assert snapshot["history_pending"] is False
        assert snapshot["scheduler_history_index"] == repo._history_index.checkpoint().status
        assert hints.events["scheduler_due"].wait(1)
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
