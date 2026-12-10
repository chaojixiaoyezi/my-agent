"""验证归档取消从原轮次资源取得退出证明。"""
import json
import os
import subprocess
import sys
import time
from contextlib import ExitStack
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import BackgroundMainAgentScheduler
from agent_py_agent.agent.scheduler.control import cancel_scheduled_task
from agent_py_agent.agent.tooling.process_registry import (
    _process_instance_terminated,
    capture_process_birth_token,
)
from agent_py_agent.tests.test_scheduler_cancelled_subagent_cleanup_convergence import (
    _child,
    _legacy_cancelled,
)
from agent_py_agent.tests.test_scheduler_control_lifecycle import local_case
from agent_py_agent.tests.test_scheduler_str3_review import (
    _attention_wakes,
    _commit_settlement,
    _prepare,
)
from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import (
    OWNERS,
    _admin_chat_run_params,
    _case,
    _governance,
    _notices,
    _stuck_round,
    _waiting_due_round,
)


def _cooperative_round(tmp_path, owner, runner, monkeypatch):
    agent, repo, job = _case(tmp_path, owner)
    run = _waiting_due_round(agent, repo, job)
    run_id = run["run_id"]
    child = _child(agent, run)
    birth = capture_process_birth_token(runner.pid)
    assert birth and os.getpgid(runner.pid) == runner.pid
    _legacy_cancelled(agent, child, pid=runner.pid, birth=birth,
                      session_attempt=f"legacy-attempt-{child.id[-6:]}")
    repo.cancel_job_runs(job["job_id"], expected_version=repo.get_job(job["job_id"])["version"])
    stopped = cancel_scheduled_task(agent, repo, repo.get_active_run(run_id))
    pid_report = stopped["resources"]["children"]["cancelled"][0]["pid_report"]
    assert pid_report["status"] == "cooperative_requested" and pid_report["host_exited"] is False
    agent.conversation_store.wakes.mark_handled(run["wake_signal_id"])
    clock, current = _commit_settlement(agent, repo, job, repo.get_active_run(run_id), monkeypatch)
    assert runner.poll() is None
    assert repo.get_job(job["job_id"])["cancel_pending_run_ids"] == [run_id]
    return agent, repo, job, run, child, clock, current


@pytest.mark.parametrize("owner", OWNERS)
def test_archived_cooperative_runner_exit_settles_after_crash(tmp_path, owner, monkeypatch):
    with ExitStack() as stack:
        runner = stack.enter_context(subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"],
            stdin=subprocess.PIPE, start_new_session=True,
        ))
        stack.callback(runner.stdin.close)
        agent, repo, job, run, child, clock, current = _cooperative_round(tmp_path, owner, runner, monkeypatch)
        run_id = run["run_id"]
        terminal = repo.effect_run(run_id)
        runner.stdin.close()
        runner.wait(timeout=10)
    assert agent.subagents.load(child.id).attributes["runner_session"]["status"] == "running"
    for _ in range(12):
        _prepare(agent, clock, current)
    assert repo.get_job(job["job_id"])["cancel_pending_run_ids"] == []
    assert repo.effect_run(run_id) == terminal


@pytest.mark.parametrize("owner", OWNERS)
def test_archived_cleanup_uses_round_authority_after_task_link_removed(tmp_path, owner, monkeypatch):
    with ExitStack() as stack:
        runner = stack.enter_context(subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE,
        ))
        stack.callback(runner.stdin.close)
        agent, repo, job, run, _child_task = _stuck_round(tmp_path, owner, runner_pid=runner.pid)
        clock, current = _commit_settlement(agent, repo, job, run, monkeypatch)
        assert runner.poll() is None
        runner.stdin.close()
        runner.wait(timeout=10)
    run_id = run["run_id"]
    tasks = agent.conversation_store.tasks
    assert tasks.load_report(run_id)[0].status == "cancelled"
    agent.conversation_store.storage.task_path(run_id).unlink()
    assert tasks.load_report(run_id) == (None, None)
    assert repo.get_job(job["job_id"])["cancel_pending_run_ids"] == [run_id]
    for _ in range(12):
        _prepare(agent, clock, current)
    assert repo.get_job(job["job_id"])["cancel_pending_run_ids"] == []
    assert repo.effect_run(run_id)["status"] == "unknown"


@pytest.mark.parametrize("owner", OWNERS)
def test_archived_cleanup_waits_for_runner_descendant_in_separate_group(tmp_path, owner, monkeypatch):
    real_monotonic = time.monotonic
    descendant = "import os, sys; os.read(int(sys.argv[1]), 1)"
    parent = (
        "import subprocess, sys; "
        "fd = int(sys.argv[1]); "
        "child = subprocess.Popen([sys.executable, '-c', sys.argv[2], str(fd)], pass_fds=(fd,), start_new_session=True); "
        "print(child.pid, flush=True); sys.stdin.read()"
    )
    with ExitStack() as stack:
        read_fd, write_fd = os.pipe()
        pipe_in = stack.enter_context(os.fdopen(read_fd, "rb"))
        pipe_out = stack.enter_context(os.fdopen(write_fd, "wb"))
        runner = stack.enter_context(subprocess.Popen(
            [sys.executable, "-c", parent, str(read_fd), descendant], pass_fds=(read_fd,), text=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True,
        ))
        stack.callback(runner.stdin.close)
        pipe_in.close()
        child_pid = int(runner.stdout.readline())
        birth = capture_process_birth_token(child_pid)
        assert birth and os.getpgid(child_pid) == child_pid != runner.pid
        agent, repo, job, run, _child, clock, current = _cooperative_round(tmp_path, owner, runner, monkeypatch)
        runner.stdin.close()
        runner.wait(timeout=10)
        for _ in range(4):
            _prepare(agent, clock, current)
        run_id = run["run_id"]
        assert not _process_instance_terminated(child_pid, birth)
        assert repo.get_job(job["job_id"])["cancel_pending_run_ids"] == [run_id]

        pipe_out.close()
        deadline = real_monotonic() + 10
        while not _process_instance_terminated(child_pid, birth) and real_monotonic() < deadline:
            time.sleep(0.01)
        assert _process_instance_terminated(child_pid, birth)
        for _ in range(6):
            _prepare(agent, clock, current)
        assert repo.get_job(job["job_id"])["cancel_pending_run_ids"] == []


@pytest.mark.parametrize("owner", OWNERS)
def test_unreadable_runner_group_ends_automatic_retry_and_allows_admin_acknowledgement(tmp_path, owner, monkeypatch):
    from agent_py_agent.agent.conversation.runtime_reconciliation import (
        stale_scheduler_cancellations,
    )
    from agent_py_agent.agent.scheduler.recovery import prepare_repository
    from agent_py_agent.agent.tooling import process_registry

    with ExitStack() as stack:
        runner = stack.enter_context(subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"],
            stdin=subprocess.PIPE, start_new_session=True,
        ))
        stack.callback(runner.stdin.close)
        agent, repo, job, run, _child, clock, current = _cooperative_round(tmp_path, owner, runner, monkeypatch)
        runner.stdin.close()
        runner.wait(timeout=10)
    monkeypatch.setattr(process_registry, "_owned_group_has_live_members", lambda _group, _deadline: None)

    service = agent.scheduler_service
    original = service.cancellation_handler
    calls = []

    def stop(row):
        calls.append(row["run_id"])
        return original(row)

    monkeypatch.setattr(service, "cancellation_handler", stop)
    for _ in range(9):
        _prepare(agent, clock, current)
    service._tick_progress = prepare_repository(repo, agent.conversation_store, now=current)
    for _ in range(24):
        _prepare(agent, clock, current)
    run_id = run["run_id"]
    assert len(calls) < 24 and set(calls) == {run_id}
    from agent_py_agent.agent.scheduler.repository import ARCHIVED_CANCEL_RETRY_LIMIT_COUNT

    assert len(calls) == ARCHIVED_CANCEL_RETRY_LIMIT_COUNT
    terminal = repo.effect_run(run_id)
    job_state = repo.get_job(job["job_id"])
    assert job_state["cancel_pending_run_ids"] == [run_id]
    check = job_state["cancel_cleanup_checks"][run_id]
    assert check["outcome"] == "unknown" and check["runner_trees"]
    store = agent.conversation_store
    wake, = _attention_wakes(store)
    worker = BackgroundMainAgentScheduler({"runtime": SimpleNamespace(agent=agent), "store": store})
    assert worker.tick_thread(wake.thread_id, now=current) == []
    assert len(_notices(agent, job)) == 1

    preview, = stale_scheduler_cancellations(agent, older_than_seconds=0, apply=False)
    assert preview["eligible"] and preview["reason_code"] == "SCHEDULER_ROUND_CLEANUP_REVIEW"
    arguments = {"action": "settle_stale_attempts", "admin_authorized": True, "older_than_days": 0}
    if owner == "feishu-user":
        admin, *_ = local_case(tmp_path)
        assert admin.home_paths.root == agent.home_paths.root
        admin._current_run_params = _admin_chat_run_params(admin, "bound_admin_feishu")
        arguments.update(owner_id=agent.home_paths.owner_id, run_ids=[run_id])
        tool = admin.tools.tools["runtime_governance"]
        assert not tool.foreground_write_authorized(arguments)
        denied = _governance(admin, {**arguments, "admin_authorized": False})
        assert not denied.ok and denied.error_code == "ADMIN_CONTROL_DENIED"
        unrecognized = _governance(admin, {**arguments, "run_ids": ["srun_synthetic_missing"]})
        assert not unrecognized.ok
        assert repo.get_job(job["job_id"])["cancel_cleanup_checks"] == job_state["cancel_cleanup_checks"]
    else:
        admin = agent
        admin._current_run_params = _admin_chat_run_params(admin, "tui")
    outcome = _governance(admin, arguments)
    assert outcome.ok, outcome.output
    receipt, = json.loads(outcome.output)["scheduler_cancellations"]
    assert receipt["settled"] and receipt["settlement"]["cleanup_outcome"] == "unknown"
    duplicate, = stale_scheduler_cancellations(agent, older_than_seconds=0, apply=True)
    assert not duplicate["settled"] and duplicate["reason_code"] == "SCHEDULER_ROUND_CLEANUP_ACKNOWLEDGED"
    service._tick_progress = prepare_repository(repo, agent.conversation_store, now=current)
    for _ in range(4):
        _prepare(agent, clock, current)
    assert len(calls) == ARCHIVED_CANCEL_RETRY_LIMIT_COUNT
    job_state = repo.get_job(job["job_id"])
    assert job_state["cancel_pending_run_ids"] == [run_id]
    assert job_state["cancel_cleanup_checks"][run_id]["runner_trees"] == check["runner_trees"]
    assert repo.effect_run(run_id) == terminal
    assert len(_notices(agent, job)) == 1 and not _attention_wakes(store)
