"""定时执行准入、原领取复核及停机标记使用同一持久事实。"""
from __future__ import annotations

import errno
import os
import time
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.concurrency.interrupt import register_interruptible, set_interrupt
from agent_py_agent.agent.conversation import background_shutdown
from agent_py_agent.agent.conversation.background_shutdown import (
    BackgroundAdmissionClosed,
    BackgroundCommitRefused,
    BackgroundShutdown,
    observe_background_claim,
)
from agent_py_agent.agent.conversation.claim_execution_binding import ClaimExecutionBinding
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts import restart_service
from agent_py_agent.agent.gateway_parts.daemon_metadata import build_process_identity
from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.scheduler import execution, tool_work
from agent_py_agent.agent.scheduler import repository as scheduler_repository
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest, SchedulerRepository
from agent_py_agent.agent.scheduler.service import SchedulerService
from agent_py_agent.cli import gateway_restart_handover as handover


@pytest.fixture
def restart_context(tmp_path):
    restart_service.reset_restart_drain_state()
    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.root.mkdir()
    identity = build_process_identity()
    assert identity["start_time"] is not None
    write_json_file_atomic(paths.state, {"pid": os.getpid(), "process_identity": identity, "started_at": 1.})
    yield SimpleNamespace(
        paths=paths, process_identity=identity, background_shutdown=BackgroundShutdown(),
        agent=SimpleNamespace(config=SimpleNamespace(), home_paths=SimpleNamespace(root=tmp_path)),
    )
    restart_service.reset_restart_drain_state()


@pytest.fixture
def scheduled_slice(tmp_path, scheduler_kind):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.get_or_create({"canonical_user_id": "owner", "channel": "local"})
    repository = SchedulerRepository(tmp_path / "scheduler", owner_provider="local", owner_kind="user", owner_id="owner")
    service = SchedulerService(repository, conversation_store=store, monitor_jitter_window_seconds=0)
    schedule = {"kind": "every", "every_seconds": 600, "anchor_at": 1000, "timezone": "UTC"}
    options = {}
    if scheduler_kind == "tool":
        options["rules"] = [{"id": "probe", "name": "定时检查", "use_llm": False, "schedule": schedule,
                             "tool": {"name": "run_command", "arguments": {"command": "printf ok"}}}]
    if scheduler_kind == "target":
        options["execution_target"] = {"kind": "script", "asset_id": "scheduled_script", "pinned_version": 1}
    repository.create_job(SchedulerJobCreateRequest(
        name="定时任务", prompt="执行一次", thread_id=thread.thread_id,
        schedule=schedule, now=900, delivery={"mode": "none"}, **options,
    ))
    service.enqueue_ready_runs(now=1000)
    wake, = store.wakes.pending()
    claim_result = service.claim_wake(wake, now=1001)
    assert claim_result.status == "claimed"
    scheduler_claim = claim_result.claim
    assert scheduler_claim.run["use_llm"] is (scheduler_kind == "model")
    assert (scheduler_claim.run.get("execution_target") is not None) is (scheduler_kind == "target")
    row = store.claims.acquire({"thread_id": wake.thread_id, "task_id": scheduler_claim.run_id})
    conversation_claim = ClaimExecutionBinding(store.claims, wake.thread_id, row["claim_id"], wake.thread_id)
    return SimpleNamespace(store=store, service=service, wake=wake, scheduler_claim=scheduler_claim,
                           conversation_claim=conversation_claim, lane=("owner", wake.thread_id))


def _observe_claim(case):
    observe_background_claim(case.conversation_claim,
        pending_wakes=((case.wake.wake_signal_id, case.store.wakes.pending_one),),
        scheduler_claim=(case.scheduler_claim, case.service.repository.restart_handoff_run))


def _approve(control, *, deadline):
    proofs = control.prepare_restart_resume(control.blockers(), deadline=deadline)
    assert len(proofs) == 1
    return proofs


def _persist_pending_restart(context, proofs):
    request = restart_service.submit_restart_request(
        context.paths, target_pid=os.getpid(), requester={}, reason="", cooldown_seconds=0,
        operation="stop_for_update", config=context.agent.config,
    )["request"]
    return restart_service.mark_restart_drained(
        context.paths, {**request, "background_resume_refs": proofs},
        old_pid=os.getpid(), old_process_started_at=1., active_turns_at_exit=1,
        old_process_identity=context.process_identity, cleanup_result={"status": "pending"},
        unresolved_operation_refs=context.background_shutdown.blockers(),
    )


@dataclass(frozen=True)
class _Dependencies:
    run_once: object
    terminal_task: object


def _run_work(case, monkeypatch, calls):
    def record_work(*args, **kwargs):
        calls.append("started")

    monkeypatch.setattr(execution, "execute_scheduled_target", record_work)
    monkeypatch.setattr(tool_work, "execute_scheduled_tool", record_work)
    agent = SimpleNamespace(conversation_store=case.store)
    deps = execution.with_scheduled_work(_Dependencies(record_work, record_work), agent,
                                        case.service, case.scheduler_claim, case.wake, now=1001)
    return deps.run_once({"thread_id": case.wake.thread_id, "task_id": case.scheduler_claim.run_id,
                          "reason": case.wake.reason, "wake_signal": case.wake})


@pytest.mark.parametrize("scheduler_kind", ["model", "tool", "target"])
def test_scheduled_start_commit_refuses_after_handoff_approval(restart_context, scheduled_slice, monkeypatch):
    case = scheduled_slice
    control = restart_context.background_shutdown
    deadline = time.monotonic() + 5
    proofs = []
    original_check = background_shutdown.check_background_admission

    def approve_after_first_check():
        original_check()
        proofs.extend(_approve(control, deadline=deadline))

    with control.observe(None, lane=case.lane):
        _observe_claim(case)
        monkeypatch.setattr(background_shutdown, "check_background_admission", approve_after_first_check)
        calls = []
        with pytest.raises(BackgroundCommitRefused):
            _run_work(case, monkeypatch, calls)
        assert calls == []
        run = case.service.repository.get_active_run(case.scheduler_claim.run_id)
        assert run["status"] == "claimed" and not run["started_at"]
        assert proofs[0]["scheduler_claim"]["claim_id"] == case.scheduler_claim.claim_id
        assert control.verify_restart_resume(proofs, deadline=deadline) == []


@pytest.mark.parametrize("scheduler_kind", ["tool", "target"])
@pytest.mark.parametrize("stop", ["restart_pause", "interrupt"])
def test_scheduled_native_execution_rechecks_after_start_commit(restart_context, scheduled_slice, monkeypatch, stop):
    case = scheduled_slice
    control = restart_context.background_shutdown
    original_mark = case.service.repository.mark_run_running

    def stop_after_mark(*args, **kwargs):
        original_mark(*args, **kwargs)
        if stop == "restart_pause":
            control.pause_for_restart(deadline=time.monotonic())
        else:
            set_interrupt(True)

    with control.observe(None, lane=case.lane), register_interruptible("scheduled-native-handoff-test"):
        _observe_claim(case)
        monkeypatch.setattr(case.service.repository, "mark_run_running", stop_after_mark)
        calls = []
        with pytest.raises(BackgroundAdmissionClosed if stop == "restart_pause" else InterruptedError):
            _run_work(case, monkeypatch, calls)
        assert calls == []
        run = case.service.repository.get_active_run(case.scheduler_claim.run_id)
        assert run["status"] == "running" and run["started_at"] == 1001


@pytest.mark.parametrize(("scheduler_kind", "change"), [
    ("model", "unchanged"), ("model", "running"), ("tool", "running"), ("target", "running"),
    ("model", "reissued"),
])
def test_finalize_rechecks_original_scheduler_claim(restart_context, scheduled_slice, change):
    context = restart_context
    case = scheduled_slice
    control = context.background_shutdown
    claim = case.scheduler_claim
    deadline = time.monotonic() + 5
    repository = case.service.repository
    with control.observe(None, lane=case.lane):
        _observe_claim(case)
        proofs = _approve(control, deadline=deadline)
        marker = _persist_pending_restart(context, proofs)
        # 模拟另一个写者在交接初检后、旧进程停放前提交同一运行的新事实。
        if change == "running":
            repository.mark_run_running(claim.run_id, claim.claim_id, now=1002)
        elif change == "reissued":
            assert repository.release_run_claim(claim.run_id, claim.claim_id, now=1002)
            replacement = case.service.claim_wake(case.wake, now=1003).claim
            assert replacement.claim_id != claim.claim_id
            assert replacement.run["claim_epoch"] > claim.run["claim_epoch"]
        control.stop()
        final = handover.finalize_restart_cleanup(context, marker, {
            "drain_complete": False, "alive_threads": [], "background_blockers": control.blockers(),
        }, proof_deadline=deadline)
    persisted = read_json_file(restart_service.restart_completed_path(context.paths))
    expected = "safe_background_handoff" if change == "unchanged" else "incomplete"
    assert persisted["cleanup_result"]["status"] == final["status"] == expected
    assert final["handover_allowed"] is (change == "unchanged")
    if change != "unchanged":
        assert {"reason": "background_restart_scheduler_unverified", "ref": proofs[0]["lane"],
                "claim_id": case.conversation_claim.claim_id, "pending_wake": case.wake.wake_signal_id
                } in persisted["unresolved_operation_refs"]
        assert restart_service.consume_restart_marker(context.paths, old_pid_alive=lambda _: False) is None
    assert case.store.wakes.pending_one(case.wake.wake_signal_id) is not None


@pytest.mark.parametrize("phase", ["prepare", "finalize"])
def test_missing_thread_retains_original_wake_and_incomplete_proof(restart_context, tmp_path, phase):
    context = restart_context
    control = context.background_shutdown
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.get_or_create({"canonical_user_id": "owner", "channel": "local"})
    thread_id = thread.thread_id
    wake = store.wakes.raise_signal({"thread_id": thread_id, "reason": "progress"})
    row = store.claims.acquire({"thread_id": thread_id})
    claim = ClaimExecutionBinding(store.claims, thread_id, row["claim_id"], thread_id)
    deadline = time.monotonic() + 5
    with control.observe(None, lane=("owner", thread_id)):
        observe_background_claim(claim, pending_wakes=((wake.wake_signal_id, store.wakes.pending_one),))
        blockers = control.blockers()
        lane = blockers[0]["ref"]
        expected = {"reason": "background_restart_wake_unverified", "ref": lane, "claim_id": claim.claim_id,
                    "pending_wake": wake.wake_signal_id, "error_type": "KeyError"}
        if phase == "finalize":
            proofs = _approve(control, deadline=deadline)
            marker = _persist_pending_restart(context, proofs)
            assert marker["cleanup_result"]["status"] == "pending"
        store.storage.thread_path(thread_id).unlink()
        original_claim = store.storage.background_claim_path(thread_id)
        assert read_json_file(original_claim)["claim_id"] == claim.claim_id
        assert store.wakes.pending_one(wake.wake_signal_id) is not None
        if phase == "prepare":
            assert control.prepare_restart_resume(blockers, deadline=deadline) == []
            assert expected in blockers
            return
        control.stop()
        result = handover.finalize_restart_cleanup(context, marker, {
            "drain_complete": False, "alive_threads": [], "background_blockers": control.blockers(),
        }, proof_deadline=deadline)
    persisted = read_json_file(restart_service.restart_completed_path(context.paths))
    assert persisted["cleanup_result"]["status"] == result["status"] == "incomplete"
    assert persisted["cleanup_result"]["handover_allowed"] is False
    assert expected in persisted["unresolved_operation_refs"]
    assert expected in result["unresolved_operation_refs"]


@pytest.mark.parametrize("phase", ["prepare", "finalize"])
@pytest.mark.parametrize("scheduler_kind", ["model"])
def test_scheduler_store_eio_retains_original_wake_and_incomplete_proof(
    restart_context, scheduled_slice, monkeypatch, phase,
):
    context = restart_context
    case = scheduled_slice
    control = context.background_shutdown
    repository = case.service.repository
    deadline = time.monotonic() + 5
    read_store = scheduler_repository.read_atomic_store_bytes
    faults = []

    def read_with_one_fault(path):
        if path == repository.store_path and not faults:
            faults.append(path)
            raise OSError(errno.EIO, "injected scheduler store read failure")
        return read_store(path)

    with control.observe(None, lane=case.lane):
        _observe_claim(case)
        blockers = control.blockers()
        expected = {"reason": "background_restart_scheduler_unverified", "ref": blockers[0]["ref"],
                    "claim_id": case.conversation_claim.claim_id, "pending_wake": case.wake.wake_signal_id,
                    "error_type": "SchedulerStateError", "error_code": "SCHEDULER_STORE_UNREADABLE"}
        if phase == "finalize":
            proofs = _approve(control, deadline=deadline)
            marker = _persist_pending_restart(context, proofs)
            control.stop()
        before = repository.store_path.read_bytes()
        monkeypatch.setattr(scheduler_repository, "read_atomic_store_bytes", read_with_one_fault)
        if phase == "prepare":
            assert control.prepare_restart_resume(blockers, deadline=deadline) == []
            assert expected in blockers
            assert not restart_service.restart_completed_path(context.paths).exists()
        else:
            result = handover.finalize_restart_cleanup(context, marker, {
                "drain_complete": False, "alive_threads": [], "background_blockers": blockers,
            }, proof_deadline=deadline, publish_deadline=deadline)
            persisted = read_json_file(restart_service.restart_completed_path(context.paths))
            assert persisted["cleanup_result"]["status"] == result["status"] == "incomplete"
            assert not persisted["cleanup_result"]["handover_allowed"]
            assert expected in result["unresolved_operation_refs"]
            assert expected in persisted["unresolved_operation_refs"]
            assert restart_service.consume_restart_marker(context.paths, old_pid_alive=lambda _: False) is None
        assert faults == [repository.store_path]
        assert repository.store_path.read_bytes() == before
        assert case.store.wakes.pending_one(case.wake.wake_signal_id) == case.wake
