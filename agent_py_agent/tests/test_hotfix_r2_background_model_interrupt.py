"""验证模型等待中断后，原后台执行权由获准的接班进程精确核收。"""

import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends.base import ModelResponse
from agent_py_agent.agent.concurrency.interrupt import interrupt_by_name, wait_interruptibly
from agent_py_agent.agent.conversation.background_restart_recovery import recover_background_handoff
from agent_py_agent.agent.conversation.background_shutdown import BackgroundShutdown
from agent_py_agent.agent.conversation.run_claim import conversation_claim_interrupt_name
from agent_py_agent.agent.conversation.runtime import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.conversation.wake_poison import WAKE_ADMISSION_HOST_RESTART_PARK
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.daemon_metadata import build_process_identity
from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.restart_service import (
    restart_completed_path,
    submit_restart_request,
)
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.cli.gateway_restart_handover import (
    drain_for_requested_restart,
    finalize_restart_cleanup,
)


def _agent(root):
    return SimpleAgent(AgentConfig(
        my_agent_home=str(root), enable_tools=False, orphan_supervision_interval_seconds=0,
        gateway_restart_handover_timeout_seconds=2.5,
    ), root)


class _WaitingBackend:
    name = "waiting-model"

    def __init__(self):
        self.entered = threading.Event()
        self.interrupted = threading.Event()

    def generate(self, *args, **kwargs):
        self.entered.set()
        try:
            wait_interruptibly(6)
        except InterruptedError:
            self.interrupted.set()
            raise
        raise AssertionError("模型等待应由原领取的中断唤醒")


class _ResumedBackend:
    name = "resumed-model"

    def __init__(self):
        self.calls = 0

    def generate(self, *args, **kwargs):
        self.calls += 1
        return ModelResponse(text="接班后完成原唤醒", backend=self.name)


def _tick(agent, control, thread_id):
    store = agent.conversation_store
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store)
    scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": store})
    with control.observe(agent.subagents.runtime_db, lane=(agent.home_paths.owner_id, thread_id)):
        return scheduler.tick_thread(thread_id)


def _closeout_events(repo, task_run_id):
    with repo._runtime_connection() as conn:
        return conn.execute(
            "SELECT event_type, attempt_id, payload_json FROM runtime_events WHERE task_run_id=? "
            "AND event_type IN ('agent_run.completed','task_run.closed') ORDER BY seq",
            (task_run_id,),
        ).fetchall()


def _interrupt_progress(root, stop_mode):
    agent = _agent(root)
    repo, store = agent.subagents.runtime_db, agent.conversation_store
    owner = agent.home_paths.owner_id
    thread = store.threads.get_or_create({"canonical_user_id": owner, "channel": "internal"})
    thread_id = thread.thread_id
    control = BackgroundShutdown()
    # 先经同一入口完成一轮。后续轮的 create_attempt 会取得实际执行锁。
    agent.backend = _ResumedBackend()
    store.wakes.raise_signal({"thread_id": thread_id, "reason": "progress"})
    assert len(_tick(agent, control, thread_id)) == 1

    agent.backend = backend = _WaitingBackend()
    wake = store.wakes.raise_signal({"thread_id": thread_id, "reason": "progress"})

    with ThreadPoolExecutor(max_workers=1) as executor:
        job = executor.submit(_tick, agent, control, thread_id)
        backend.entered.wait()
        claim = store.claims.load(thread_id)
        authority = claim["runtime_authority"]
        attempt_id, agent_run_id = authority["attempt_id"], authority["agent_run_id"]
        run = repo.get_agent_run(agent_run_id)
        task_run_id = run["task_run_id"]
        prior_closeouts = _closeout_events(repo, task_run_id)
        assert not claim["task_id"] and not wake.root_task_id
        assert store.tasks.load(authority["task_id"]) is None
        assert repo.unsettled_attempt_operations(attempt_id) == []
        assert repo.get_attempt(attempt_id)["status"] == "running"
        original_lock = repo.get_agent_run_exec_lock(agent_run_id)
        assert original_lock is not None

        if stop_mode == "restart":
            identity = build_process_identity()
            paths = gateway_paths_from_root(root / "gateway")
            paths.root.mkdir(exist_ok=True)
            context = SimpleNamespace(paths=paths, agent=agent, process_identity=identity,
                                      process_started_at=1., background_shutdown=control)
            write_json_file_atomic(paths.state, {"pid": os.getpid(), "process_identity": identity, "started_at": 1.})
            submit_restart_request(paths, target_pid=os.getpid(), requester={}, reason="", cooldown_seconds=0,
                                   operation="stop_for_update", config=agent.config)
            report = drain_for_requested_restart(context, identity)
            assert report is not None, read_json_file(paths.state).get("restart_drain")
            proof_seconds = report["final_proof_deadline"] - time.monotonic()
            marker = report["restart"]
            ref, = marker["background_resume_refs"]
            assert ref["runtime_authority"] == authority and ref["pending_wake"] == wake.wake_signal_id
            assert ref["attempt_generation"] == repo.get_attempt(attempt_id)["attempt_generation"]
        if stop_mode == "manual":
            interrupt_by_name(conversation_claim_interrupt_name(claim["claim_id"]))
        else:
            control.stop()
        backend.interrupted.wait()
        assert job.result() == []

    events = _closeout_events(repo, task_run_id)[len(prior_closeouts):]
    assert store.wakes.pending_one(wake.wake_signal_id) is not None
    if stop_mode == "restart":
        assert [row["event_type"] for row in events] == []
        assert repo.get_attempt(attempt_id)["status"] == "running"
        assert repo.get_task_run(task_run_id)["closed_at"] == 0
        assert repo.get_agent_run_exec_lock(agent_run_id) == original_lock
        assert store.claims.load(thread_id)["last_runtime_facts"]["admission"] == WAKE_ADMISSION_HOST_RESTART_PARK
        final = finalize_restart_cleanup(context, marker, {
            "drain_complete": False, "background_blockers": control.blockers(), "alive_threads": [],
        }, proof_deadline=time.monotonic() + proof_seconds)  # 上面逐条核对是用例自己花的时间，不占交接核验的预算
        assert final["status"] == "safe_background_handoff", final
        assert final["handover_allowed"] is True
    else:
        assert [row["event_type"] for row in events] == ["agent_run.completed", "task_run.closed"]
        assert repo.get_attempt(attempt_id)["status"] == "cancelled"
        assert repo.get_task_run(task_run_id)["closed_at"] > 0
        assert repo.get_agent_run_exec_lock(agent_run_id) is None
        assert store.claims.load(thread_id)["status"] == "cancelled"


def test_approved_handoff_interrupt_preserves_progress_for_exact_successor(tmp_path):
    code = (
        "from pathlib import Path; import sys; "
        "from agent_py_agent.tests.test_hotfix_r2_background_model_interrupt import _interrupt_progress; "
        "_interrupt_progress(Path(sys.argv[1]), 'restart')"
    )
    flags = ["-S"] if sys.flags.no_site else []
    if not getattr(sys, "_is_gil_enabled", lambda: True)():
        flags.extend(("-X", "gil=0"))
    predecessor = subprocess.run(
        [sys.executable, *flags, "-B", "-c", code, str(tmp_path)], capture_output=True, text=True, timeout=55,
    )
    assert predecessor.returncode == 0, predecessor.stdout + predecessor.stderr
    marker = read_json_file(restart_completed_path(gateway_paths_from_root(tmp_path / "gateway")))
    ref, = marker["background_resume_refs"]
    authority = ref["runtime_authority"]
    attempt_id, agent_run_id = authority["attempt_id"], authority["agent_run_id"]
    successor = _agent(tmp_path)
    successor.backend = backend = _ResumedBackend()
    repo, store = successor.subagents.runtime_db, successor.conversation_store
    run = repo.get_agent_run(agent_run_id)
    task_run_id = run["task_run_id"]
    assert recover_background_handoff(successor, marker) == {
        "recovered": [{"claim_id": ref["claim_id"], "wake_id": ref["pending_wake"]}], "rejected": [],
    }
    assert repo.get_attempt(attempt_id)["status"] == "cancelled"
    assert repo.get_agent_run_exec_lock(agent_run_id) is None
    event, = [row for row in _closeout_events(repo, task_run_id) if row["attempt_id"] == attempt_id]
    assert event["event_type"] == "agent_run.completed"
    assert json.loads(event["payload_json"])["runtime_reason"] == "gateway_restart_park"
    assert repo.get_task_run(task_run_id)["closed_at"] == 0

    control = BackgroundShutdown()
    assert len(_tick(successor, control, ref["thread_id"])) == 1
    assert _tick(successor, control, ref["thread_id"]) == []
    assert backend.calls == 1
    assert store.wakes.pending_one(ref["pending_wake"]) is None
    assert store.claims.load(ref["thread_id"])["claim_id"] != ref["claim_id"]
    resumed = repo.get_agent_run(agent_run_id)
    assert resumed["status"] == "done"
    assert resumed["task_run_id"] == task_run_id
    assert resumed["current_attempt_generation"] == ref["attempt_generation"] + 1


@pytest.mark.parametrize("stop_mode", ["manual", "host"])
def test_ordinary_background_interrupt_still_closes_execution(tmp_path, stop_mode):
    _interrupt_progress(tmp_path, stop_mode)
