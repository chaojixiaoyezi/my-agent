"""用真正退出的前驱和持久账本验证后台交接条件。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.background_restart_recovery import (
    BackgroundHandoffRecoveryError,
    recover_background_handoff,
)
from agent_py_agent.agent.conversation.background_shutdown import (
    BackgroundShutdown,
    observe_background_claim,
)
from agent_py_agent.agent.conversation.claim_execution_binding import (
    ClaimExecutionBinding,
    bind_claim_execution,
    publish_claim_runtime_authority,
)
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts.daemon_metadata import build_process_identity
from agent_py_agent.agent.gateway_parts.restart_service import COMPLETED_SCHEMA
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest, SchedulerRepository
from agent_py_agent.agent.scheduler.service import SchedulerService
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.agent.user_space.runtime_paths import resolve_runtime_paths_for_agent


def _components(root, scoped):
    host = home_paths(root)
    owner = OwnerIdentity.local_user("sandbox") if scoped else OwnerIdentity.local_main()
    home = home_paths_with_owner(host, resolve_owner_home(host.root, owner))
    paths = resolve_runtime_paths_for_agent(SimpleNamespace(), home.owner_home_dir, home).paths
    store = ConversationStore(paths["conversation_workspace"], compact_root=home.owner_compact_dir)
    scheduler = SchedulerRepository(
        home.owner_scheduler_dir, owner_provider=home.owner_provider, owner_kind=home.owner_kind, owner_id=home.owner_id,
    )
    repo = RuntimeRepository(runtime_db_path(home.owner_home_dir))
    return home, store, scheduler, repo


def _scheduler_predecessor(store, scheduler, thread_id):
    scheduler.create_job(SchedulerJobCreateRequest(
        name="待交接工作", prompt="执行一次", thread_id=thread_id, source_task_id="",
        schedule={"kind": "every", "every_seconds": 600, "anchor_at": 1000, "timezone": "UTC"},
        misfire_grace_seconds=60, source_request_id="handoff", now=900,
    ))
    service = SchedulerService(scheduler, conversation_store=store)
    wake_id, = service.enqueue_ready_runs(now=1000)
    wake = store.wakes.pending_one(wake_id)
    scheduler_claim = service.claim_wake(wake, lease_seconds=60, now=1001).claim
    scheduler.mark_run_running(scheduler_claim.run_id, scheduler_claim.claim_id, now=1001)
    return wake, scheduler_claim


def _predecessor(root, scoped, late_mutation, source):
    from agent_py_agent.agent.user_space import kept_files

    kept_files.declare_writable_process()
    home, store, scheduler, repo = _components(root, scoped)
    thread = store.threads.create(canonical_user_id=home.owner_id)
    thread_id = thread.thread_id
    if source == "scheduled":
        wake, scheduler_claim = _scheduler_predecessor(store, scheduler, thread_id)
        run_id, task_id, runtime_thread_id = scheduler_claim.run_id, scheduler_claim.run_id, thread_id
        scheduler_proof = (scheduler_claim, scheduler.restart_handoff_run)
    else:
        wake = store.wakes.raise_signal({"thread_id": thread_id, "reason": "progress"})
        run_id, task_id, runtime_thread_id = f"bg-main-{thread_id}", "", ""
        scheduler_proof = None
    wake_id = wake.wake_signal_id
    row = store.claims.acquire({"thread_id": thread_id, "task_id": task_id})
    claim = ClaimExecutionBinding(store.claims, thread_id, row["claim_id"], thread_id)
    task = repo.create_task(owner_id=home.owner_id, task_id=run_id, thread_id=runtime_thread_id)
    task_run = repo.create_task_run(task_id=task["task_id"])
    run = repo.create_agent_run(task_run_id=task_run["task_run_id"], run_id=run_id, role="main")
    attempt = repo.create_attempt(run["agent_run_id"], invocation_source="background_main_agent")
    control = BackgroundShutdown()
    identity = build_process_identity()
    with control.observe(repo, lane=("predecessor", thread_id)), bind_claim_execution(claim):
        publish_claim_runtime_authority({
            "invocation_run_id": run_id, "run_id": run_id, "task_id": run_id,
            "attempt_id": attempt["attempt_id"], "agent_run_id": run["agent_run_id"],
        })
        observe_background_claim(claim, pending_wakes=((wake_id, store.wakes.pending_one),),
                                 scheduler_claim=scheduler_proof)
        refs = control.prepare_restart_resume(control.blockers(), process_identity=identity, deadline=time.monotonic() + 2)
        assert len(refs) == 1
        if late_mutation:
            with repo.transaction() as conn:
                conn.execute("INSERT INTO resource_mutations(mutation_id, canonical_scope, state, attempt_id, updated_at) "
                             "VALUES('late', 'test-scope', 'DIRTY', ?, ?)", (attempt["attempt_id"], time.time()))
        marker = {
            "schema": COMPLETED_SCHEMA, "request_id": "restart-test", "old_pid": os.getpid(),
            "old_process_identity": identity, "background_resume_refs": refs,
            "cleanup_result": {"status": "safe_background_handoff", "handover_allowed": True,
                               "predecessor_exit_required": True},
        }
        print(json.dumps(marker), flush=True)
        # 旧进程留下真实 running 行。显式退出绕过两份 finally。
        os._exit(0)


def _exited_predecessor(root, scoped=False, *, late_mutation=False, source="scheduled"):
    code = (
        "from pathlib import Path; import sys; "
        "from agent_py_agent.tests.test_hotfix_r1_background_restart_recovery import _predecessor; "
        "_predecessor(Path(sys.argv[1]), sys.argv[2] == '1', sys.argv[3] == '1', sys.argv[4])"
    )
    flags = [] if sys._is_gil_enabled() else ["-X", "gil=0"]
    exited = subprocess.run(
        [sys.executable, *flags, "-B", "-c", code, str(root), str(int(scoped)), str(int(late_mutation)), source],
        capture_output=True, text=True, timeout=30, check=True,
    )
    marker = json.loads(exited.stdout.splitlines()[-1])
    home, store, scheduler, repo = _components(root, scoped)
    if scoped:
        agent = SimpleNamespace(home_paths=home_paths(root))
    else:
        agent = SimpleNamespace(home_paths=home, conversation_store=store, scheduler_repository=scheduler)
    return agent, marker, store, scheduler, repo, marker["background_resume_refs"][0]


@pytest.mark.parametrize("scoped", [False, True])
def test_exited_predecessor_restores_exact_runtime_and_scheduler_generation(tmp_path, scoped):
    agent, marker, store, scheduler, repo, ref = _exited_predecessor(tmp_path, scoped)
    authority, predecessor = ref["runtime_authority"], ref["scheduler_claim"]
    attempt_id, run_id = authority["attempt_id"], predecessor["run_id"]
    assert repo.get_attempt(attempt_id)["status"] == "running"
    assert repo.get_agent_run_exec_lock(authority["agent_run_id"]) is not None
    assert scheduler.get_active_run(run_id)["status"] == "running"

    first = recover_background_handoff(agent, marker)
    assert first == {"recovered": [{"claim_id": ref["claim_id"], "wake_id": ref["pending_wake"]}], "rejected": []}
    assert recover_background_handoff(agent, marker) == first
    assert repo.get_attempt(attempt_id)["status"] == "cancelled"
    assert repo.get_agent_run_exec_lock(authority["agent_run_id"]) is None
    assert repo.recover_stale_attempts() == []
    assert scheduler.recover_interrupted_executions(now=1062) == []
    assert scheduler.get_active_run(run_id)["status"] == "queued"
    assert store.claims.load(ref["thread_id"])["status"] == "cancelled"

    service = SchedulerService(scheduler, conversation_store=store)
    wake = store.wakes.pending_one(ref["pending_wake"])
    claimed = service.claim_wake(wake, now=1002).claim
    assert claimed.run["claim_epoch"] == predecessor["claim_epoch"] + 1
    assert not scheduler.release_run_claim(run_id, predecessor["claim_id"])
    assert store.claims.acquire({"thread_id": ref["thread_id"], "task_id": ref["task_id"]})["claim_id"] != ref["claim_id"]
    retry = repo.create_attempt(authority["agent_run_id"], invocation_source="background_main_agent")
    assert retry["attempt_generation"] == ref["attempt_generation"] + 1
    # 同一轮重来：原样重复的调用取回上一次的回执。
    assert json.loads(repo.get_attempt(retry["attempt_id"])["metadata_json"])["restart_predecessors"] == [attempt_id]
    assert recover_background_handoff(agent, marker)["recovered"] == []
    assert repo.get_attempt(retry["attempt_id"])["status"] == "running"


@pytest.mark.parametrize("unsettled", (False, True))
def test_unplanned_dead_runner_runs_again_unless_an_effect_is_open(tmp_path, unsettled):
    agent, _marker, store, scheduler, repo, ref = _exited_predecessor(tmp_path, late_mutation=unsettled)
    authority, predecessor = ref["runtime_authority"], ref["scheduler_claim"]
    assert recover_background_handoff(agent, None)["recovered"] == []
    assert repo.recover_stale_attempts() == [authority["agent_run_id"]]
    assert repo.get_attempt(authority["attempt_id"])["status"] == "unknown"
    assert scheduler.recover_interrupted_executions(now=1062) == [predecessor["run_id"]]
    assert store.wakes.pending_one(ref["pending_wake"]) is not None
    if unsettled:
        assert scheduler.history()[0][0]["status"] == "unknown"
        return
    assert scheduler.get_active_run(predecessor["run_id"])["status"] == "queued" and not scheduler.history()[0]
    assert repo.get_attempt(authority["attempt_id"])["status"] == "recovered"
    assert repo.create_attempt(authority["agent_run_id"], invocation_source="background_main_agent")


def test_thread_wake_without_root_task_recovers_its_exact_attempt(tmp_path):
    agent, marker, store, _scheduler, repo, ref = _exited_predecessor(tmp_path, source="progress")
    authority = ref["runtime_authority"]
    assert not ref["task_id"] and not ref["wake_task_id"] and not repo.get_task(authority["task_id"])["thread_id"]
    assert recover_background_handoff(agent, marker)["recovered"]
    assert repo.get_attempt(authority["attempt_id"])["status"] == "cancelled"
    assert store.wakes.pending_one(ref["pending_wake"]) is not None
    # 会话级后台轮的下一次执行可能是另一件工作，不能取回这一次的回执。
    later = repo.create_attempt(authority["agent_run_id"], invocation_source="background_main_agent")
    assert "restart_predecessors" not in json.loads(repo.get_attempt(later["attempt_id"])["metadata_json"])


@pytest.mark.parametrize("violation, reason", [
    ("wake", "background_wake_not_pending"),
    ("generation", "background_attempt_identity_changed"),
    ("schedule_epoch", "background_scheduler_run_identity_changed"),
    ("effect", "background_attempt_effect_unsettled"),
])
def test_handoff_rejects_changed_source_or_unsettled_effect(tmp_path, violation, reason):
    agent, marker, store, scheduler, repo, ref = _exited_predecessor(tmp_path, late_mutation=violation == "effect")
    authority, predecessor = ref["runtime_authority"], ref["scheduler_claim"]
    if violation == "wake":
        store.wakes.mark_handled(ref["pending_wake"])
    elif violation == "generation":
        ref["attempt_generation"] += 1
    elif violation == "schedule_epoch":
        predecessor["claim_epoch"] += 1
    assert recover_background_handoff(agent, marker)["rejected"][0]["reason"] == reason
    assert repo.get_attempt(authority["attempt_id"])["status"] == "running"
    assert scheduler.get_active_run(predecessor["run_id"])["status"] == "running"
    assert store.claims.load(ref["thread_id"])["status"] == "running"


def test_handoff_retries_original_scheduler_after_partial_startup(tmp_path, monkeypatch):
    agent, marker, store, scheduler, repo, ref = _exited_predecessor(tmp_path)
    authority, predecessor = ref["runtime_authority"], ref["scheduler_claim"]
    original = scheduler.recover_background_restart_run

    def interrupted(claim, *, settle, **kwargs):
        if settle:
            raise BlockingIOError("测试暂不可写调度原账")
        return original(claim, settle=settle, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(scheduler, "recover_background_restart_run", interrupted)
        with pytest.raises(BackgroundHandoffRecoveryError) as error:
            recover_background_handoff(agent, marker)
    assert error.value.details["cause"]["error_type"] == "BlockingIOError"
    assert repo.get_attempt(authority["attempt_id"])["status"] == "cancelled"
    assert scheduler.get_active_run(predecessor["run_id"])["status"] == "running"
    assert store.wakes.pending_one(ref["pending_wake"]) is not None
    assert recover_background_handoff(agent, marker)["rejected"] == []
    assert scheduler.get_active_run(predecessor["run_id"])["status"] == "queued"
