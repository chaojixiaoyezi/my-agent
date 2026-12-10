"""归档取消轮次的清理范围按原运行身份保留。"""
import subprocess
import sys
import time
from contextlib import ExitStack

import pytest

from agent_py_agent.agent.scheduler.repository import (
    ARCHIVED_CANCEL_RETRY_LIMIT_COUNT,
    SchedulerRunFinish,
)
from agent_py_agent.agent.tooling.process_registry import capture_process_birth_token
from agent_py_agent.tests.test_scheduler_cancelled_subagent_cleanup_convergence import (
    _child,
    _legacy_cancelled,
)
from agent_py_agent.tests.test_scheduler_str3_review import _prepare
from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import OWNERS, _case, _ticker


def _running_round(agent, repo, job, now):
    run = repo.reserve_manual_run(job["job_id"], now=now)
    ready = max(now, float(run["dispatch_after"]))
    agent.scheduler_service.enqueue_ready_runs(now=ready)
    store = agent.conversation_store
    signal = next(item for item in store.wakes.pending() if item.root_task_id == run["run_id"])
    claim = agent.scheduler_service.claim_wake(signal, now=ready).claim
    assert claim is not None
    repo.mark_run_running(run["run_id"], claim.claim_id, now=ready)
    return repo.get_active_run(run["run_id"]), ready


def _archive_cancelled(agent, repo, job, run, ready, action):
    getattr(repo, action)(job["job_id"], expected_version=repo.get_job(job["job_id"])["version"])
    terminal = repo.finish_run(run["run_id"], run["claim_id"], SchedulerRunFinish(
        status="cancelled", now=ready + 1, response="", delivery_status="suppressed",
    ))
    agent.conversation_store.wakes.mark_handled(run["wake_signal_id"])
    assert terminal["status"] == "cancelled" and terminal["started_at"]
    assert repo.effect_run(run["run_id"])["status"] == "cancelled"
    assert terminal["run_id"] in repo.get_job(job["job_id"], include_deleted=True)["cancel_pending_run_ids"]
    return terminal


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("action", ("cancel_job_runs", "delete_job"))
def test_archived_cancelled_round_retries_only_to_limit(tmp_path, owner, action, monkeypatch):
    agent, repo, job = _case(tmp_path, owner)
    run, ready = _running_round(agent, repo, job, time.time())
    child = _child(agent, run)
    with ExitStack() as stack:
        runner = stack.enter_context(subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"],
            stdin=subprocess.PIPE, start_new_session=True,
        ))
        stack.callback(runner.stdin.close)
        birth = capture_process_birth_token(runner.pid)
        assert birth
        _legacy_cancelled(agent, child, pid=runner.pid, birth=birth,
                          session_attempt=f"legacy-attempt-{child.id[-6:]}")
        terminal = _archive_cancelled(agent, repo, job, run, ready, action)
        runner.stdin.close()
        runner.wait(timeout=10)
    clock = [1000.0]
    _ticker(agent, monkeypatch, clock=clock)
    original = agent.scheduler_service.cancellation_handler
    calls = []

    def observe(item):
        calls.append(item["run_id"])
        return original(item)

    monkeypatch.setattr(agent.scheduler_service, "cancellation_handler", observe)
    for _ in range(ARCHIVED_CANCEL_RETRY_LIMIT_COUNT + 8):
        _prepare(agent, clock, ready + 2)
    assert calls == [terminal["run_id"]] * ARCHIVED_CANCEL_RETRY_LIMIT_COUNT
    job = repo.get_job(job["job_id"], include_deleted=True)
    assert job["cancel_cleanup_checks"][terminal["run_id"]]["outcome"] == "unknown"
    assert terminal["run_id"] in job["cancel_pending_run_ids"]
    assert repo.effect_run(terminal["run_id"]) == terminal


@pytest.mark.parametrize("owner", OWNERS)
def test_archived_cancelled_round_can_verify_cleanup_without_task_link(tmp_path, owner, monkeypatch):
    agent, repo, job = _case(tmp_path, owner)
    run, ready = _running_round(agent, repo, job, time.time())
    terminal = _archive_cancelled(agent, repo, job, run, ready, "cancel_job_runs")
    store = agent.conversation_store
    if store.tasks.load_report(run["run_id"])[0] is not None:
        store.storage.task_path(run["run_id"]).unlink()
    assert store.tasks.load_report(run["run_id"]) == (None, None)
    clock = [1000.0]
    _ticker(agent, monkeypatch, clock=clock)
    for _ in range(8):
        _prepare(agent, clock, ready + 2)
    assert repo.get_job(job["job_id"])["cancel_pending_run_ids"] == []
    assert repo.effect_run(run["run_id"]) == terminal
