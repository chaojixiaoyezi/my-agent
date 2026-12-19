"""带旧排队轮、投影欠账和有效会话的两类 owner 均能沿后台执行入口开工。"""
import json
import time

import pytest

from agent_py_agent.agent.scheduler.repository import _terminal_misfire_run
from agent_py_agent.tests.test_scheduler_online_due import _register
from agent_py_agent.tests.test_scheduler_pickup_lag import _background_scheduler
from agent_py_agent.tests.test_scheduler_runtime import _Backend, _RetryDelivery
from agent_py_agent.tests.test_scheduler_stall_watchdog import _tick
from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import OWNERS, _case


@pytest.mark.parametrize("owner", OWNERS)
def test_stale_slot_to_background_execution_while_history_is_rebuilding(tmp_path, owner, monkeypatch):
    agent, repo, job = _case(tmp_path, owner)
    agent.config.enable_tools = False
    agent.backend = _Backend()
    agent.delivery_service = _RetryDelivery()
    agent.delivery_service.status = "sent"
    job = repo.update_job(job["job_id"], expected_version=job["version"], now=900, patch={
        "schedule": {"kind": "every", "every_seconds": 120, "anchor_at": 1000, "timezone": "UTC"},
        "misfire_grace_seconds": 60, "policy": {"queue_timeout_seconds": 300},
    })
    stale, = repo.reserve_due_runs(now=1000)
    with repo._mutation_scope() as (store, admission):
        for n in range(940):
            key = f"job_{n:032x}"
            store["jobs"][key] = {**job, "job_id": key, "alias": f"job{2000 + n}",
                                  "status": "paused", "paused_at": 1000, "next_run_at": 0}
        repo._write_store_unlocked(store, admission)
    row = _terminal_misfire_run(job, scheduled_for=400, now=800)
    prefix = b"srun_" + b"f" * 32
    row.update(run_id=prefix.decode(), response="合成过期监控结果" * 60)
    line = (json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n").encode()
    with repo.history_path.open("ab") as out:
        for n in range(128 * 1024 * 1024 // len(line) + 1):
            out.write(line.replace(prefix, f"srun_{n:032x}".encode()))
        start = out.tell()
    repo._history_index.backfill(max_rows=1)
    service = agent.scheduler_service
    monkeypatch.setattr(service, "_gateway_history_repair", lambda **kw: {"complete": False}, raising=False)
    remove = _register(repo, 3043, monkeypatch)
    scheduler = _background_scheduler(agent)
    try:
        for slot in (3040, 3160):
            for _ in range(256):
                _tick(agent, slot + 3)
                ready = [wake for wake in agent.conversation_store.wakes.pending()
                         if wake.metadata.get("scheduler_job_id") == job["job_id"]
                         and wake.metadata.get("scheduler_run_id")
                         and (repo.get_active_run(wake.root_task_id) or {}).get("wake_signal_id") == wake.wake_signal_id]
                if ready:
                    break
            assert ready
            assert not repo._history_index.checkpoint().complete
            with monkeypatch.context() as clock:
                clock.setattr(time, "time", lambda: slot + 4)
                scheduler.tick_thread(ready[0].thread_id, now=slot + 4)
            assert not repo._history_index.checkpoint().complete
        with repo.history_path.open("rb") as history:
            history.seek(start)
            rows = [json.loads(entry) for entry in history]
        assert [(r["scheduled_for"], r["status"]) for r in rows] == [
            (1000, "skipped"), (3040, "done"), (3160, "done")]
        assert rows[0]["run_id"] == stale["run_id"] and rows[0]["error_code"] == "SCHEDULER_QUEUE_EXPIRED"
        assert all(0 <= r["started_at"] - r["scheduled_for"] < 30 for r in rows[1:])
        assert len(agent.backend.prompts) == 2
    finally:
        remove()
