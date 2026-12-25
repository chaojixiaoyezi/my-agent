"""原 wake 锁预算及后台外发与收口的重启交错回归。"""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.background_execution import BackgroundExecutionResult
from agent_py_agent.agent.conversation.background_shutdown import (
    BackgroundShutdown,
    observe_background_claim,
)
from agent_py_agent.agent.conversation.channels import FakeDeliveryService
from agent_py_agent.agent.conversation.claim_execution_binding import ClaimExecutionBinding
from agent_py_agent.agent.conversation.runtime import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.wake_poison import WAKE_ADMISSION_HOST_RESTART_PARK
from agent_py_agent.agent.gateway_parts.io import locked_file_transition
from agent_py_agent.agent.gateway_parts.restart_service import _set_phase, reset_restart_drain_state


@pytest.fixture
def background(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.get_or_create({
        "canonical_user_id": "owner", "channel": "feishu",
        "channel_conversation_id": "chat-test", "channel_user_id": "actor-test",
    })
    wake = store.wakes.raise_signal({"thread_id": thread.thread_id, "reason": "progress"})
    control = BackgroundShutdown()
    channels = FakeDeliveryService()
    runtime = BackgroundMainAgentRuntime(agent=SimpleNamespace(), store=store, channels=channels)
    scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": store})
    yield SimpleNamespace(control=control, store=store, thread=thread.thread_id,
                          lane=("owner", thread.thread_id), wake=wake.wake_signal_id,
                          channels=channels, runtime=runtime, scheduler=scheduler)
    reset_restart_drain_state()


def _claimed_slice(background):
    row = background.store.claims.acquire({"thread_id": background.thread})
    return ClaimExecutionBinding(background.store.claims, background.thread, row["claim_id"], background.thread)


def _slice_tick(background):
    with background.control.observe(None, lane=background.lane):
        return background.scheduler.tick_thread(background.thread)


def _result():
    return BackgroundExecutionResult(
        response="模型完成结果", tool_call_count=0, tool_success_count=0, material_progress_count=0,
        delivery_artifacts=(), message_tool_deliveries=(), operation_verification={},
        assistant_commentaries=(), display_snapshot={},
    )


def test_pending_wake_lock_obeys_restart_deadline(background):
    control, store = background.control, background.store
    claim = _claimed_slice(background)
    locked = threading.Event()
    unlock = threading.Event()
    path = store.wakes._find_path(background.wake)

    def hold():
        with locked_file_transition(path):
            locked.set()
            assert unlock.wait(4)

    with ThreadPoolExecutor(max_workers=1) as executor, control.observe(None, lane=background.lane):
        held = executor.submit(hold)
        try:
            assert locked.wait(3)
            observe_background_claim(claim, pending_wakes=((background.wake, store.wakes.pending_one),))
            started = time.monotonic()
            blockers = control.pause_for_restart(deadline=started, cleanup_deadline=started + .10)
            assert control.prepare_restart_resume(blockers) == []
            assert time.monotonic() - started < .6
            assert blockers[-1] == {
                "reason": "background_restart_wake_deadline", "ref": blockers[0]["ref"],
                "claim_id": claim.claim_id, "pending_wake": background.wake,
                "error_type": "GatewayLockDeadlineExpired",
            }
            assert not held.done()
            control.resume_after_restart_cancel()
            assert not control.restart_paused
        finally:
            unlock.set()
            held.result(timeout=3)
    assert store.wakes.pending_one(background.wake) is not None


@pytest.mark.parametrize("late", ["result", "error"])
def test_approved_handoff_parks_late_background_settlement(background, monkeypatch, late):
    at_model = threading.Event()
    release_model = threading.Event()

    def model(*args, **kwargs):
        at_model.set()
        assert release_model.wait(4)
        if late == "error":
            raise ValueError("受控的普通失败")
        return _result()

    monkeypatch.setattr(background.runtime, "_run_agent", model)
    control, store = background.control, background.store
    with ThreadPoolExecutor(max_workers=1) as executor:
        job = executor.submit(_slice_tick, background)
        try:
            assert at_model.wait(3)
            _set_phase("exiting")
            deadline = time.monotonic() + 1
            blockers = control.pause_for_restart(deadline=time.monotonic(), cleanup_deadline=deadline)
            refs = control.prepare_restart_resume(blockers, deadline=deadline)
            assert len(refs) == 1 and refs[0]["pending_wake"] == background.wake
            control.stop()
            assert time.monotonic() < control.deadline <= deadline
            release_model.set()
            assert control.wait() == []
            assert job.result(timeout=3) == []
            claim = store.claims.load(background.thread)
            assert claim["status"] == "cancelled"
            assert claim["last_runtime_facts"]["admission"] == WAKE_ADMISSION_HOST_RESTART_PARK
            assert control.verify_restart_resume(refs, deadline=deadline) == []
            assert not background.channels.adapter("feishu").sent_messages
            assert store.wakes.pending_one(background.wake) is not None
        finally:
            release_model.set()


def test_delivery_and_wake_ack_share_handoff_gate(background, monkeypatch):
    sent = threading.Event()
    release_ack = threading.Event()
    control, store = background.control, background.store
    original_run = background.runtime.run_once

    def run(*args):
        report = original_run(*args)
        assert report.delivery_status == "sent"
        sent.set()
        assert release_ack.wait(4)
        return report

    monkeypatch.setattr(background.runtime, "_run_agent", lambda *args, **kwargs: _result())
    monkeypatch.setattr(background.runtime, "run_once", run)
    with ThreadPoolExecutor(max_workers=1) as executor:
        job = executor.submit(_slice_tick, background)
        try:
            assert sent.wait(3)
            _set_phase("exiting")
            now = time.monotonic()
            blockers = control.pause_for_restart(deadline=now, cleanup_deadline=now + 1)
            assert "background_commit_in_flight" in {row["reason"] for row in blockers}
            assert control.prepare_restart_resume(blockers) == []
            assert store.wakes.pending_one(background.wake) is not None
            assert len(background.channels.adapter("feishu").sent_messages) == 1
            control.resume_after_restart_cancel()
        finally:
            release_ack.set()
        assert len(job.result(timeout=3)) == 1
    assert store.wakes.pending_one(background.wake) is None
    assert background.scheduler.tick_thread(background.thread) == []
    assert len(background.channels.adapter("feishu").sent_messages) == 1


def test_final_verifier_requires_same_pending_wake(background):
    control, store = background.control, background.store
    claim = _claimed_slice(background)
    with control.observe(None, lane=background.lane):
        observe_background_claim(claim, pending_wakes=((background.wake, store.wakes.pending_one),))
        now = time.monotonic()
        blockers = control.pause_for_restart(deadline=now, cleanup_deadline=now + 1)
        refs = control.prepare_restart_resume(blockers)
        assert len(refs) == 1
        store.wakes.mark_handled(background.wake)
        assert control.verify_restart_resume(refs) == [{
            "reason": "background_restart_wake_unverified", "ref": blockers[0]["ref"],
            "claim_id": claim.claim_id, "pending_wake": background.wake,
        }]


def test_ordinary_stop_refuses_new_delivery_and_releases_original_claim(background, monkeypatch):
    at_model = threading.Event()
    release_model = threading.Event()

    def model(*args, **kwargs):
        at_model.set()
        assert release_model.wait(4)
        return _result()

    monkeypatch.setattr(background.runtime, "_run_agent", model)
    control, store = background.control, background.store
    with ThreadPoolExecutor(max_workers=1) as executor:
        job = executor.submit(_slice_tick, background)
        try:
            assert at_model.wait(3)
            control.stop()
        finally:
            release_model.set()
        assert job.result(timeout=3) == []
    claim = store.claims.load(background.thread)
    assert (claim["status"], claim["last_runtime_facts"]["admission"]) == ("cancelled", WAKE_ADMISSION_HOST_RESTART_PARK)
    assert store.wakes.pending_one(background.wake) is not None
    assert not background.channels.adapter("feishu").sent_messages
    background.control = BackgroundShutdown()  # 接班进程：停机不是这条来源自己失败，不罚等，马上接着做
    assert len(_slice_tick(background)) == 1
    assert len(background.channels.adapter("feishu").sent_messages) == 1


@pytest.mark.parametrize("late", ["result", "error"])
def test_actual_runtime_closeout_cannot_publish_after_handoff(tmp_path, monkeypatch, late):
    from agent_py_agent.agent.backends.base import ModelResponse
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig

    class Backend:
        name = "restart-test"

        def generate(self, *args, **kwargs):
            return ModelResponse(text="待交付的真实运行结果", backend=self.name)

    agent = SimpleAgent(
        AgentConfig(enable_tools=False, orphan_supervision_interval_seconds=0), tmp_path,
    )
    agent.backend = Backend()
    store, repo = agent.conversation_store, agent.subagents.runtime_db
    thread_id = store.threads.get_or_create({
        "canonical_user_id": "owner", "channel": "feishu",
        "channel_conversation_id": "chat-test", "channel_user_id": "actor-test",
    }).thread_id
    wake = store.wakes.raise_signal({"thread_id": thread_id, "reason": "progress"})
    channels, control = FakeDeliveryService(), BackgroundShutdown()
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=channels)
    scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": store})
    original_context = agent._build_finalize_context
    at_closeout = threading.Event()
    release_closeout = threading.Event()

    def build_context(*args, **kwargs):
        at_closeout.set()
        assert release_closeout.wait(5)
        if late == "error":
            raise ValueError("模型运行后的普通失败")
        return original_context(*args, **kwargs)

    def tick():
        with control.observe(repo, lane=("owner", thread_id)):
            return scheduler.tick_thread(thread_id)

    monkeypatch.setattr(agent, "_build_finalize_context", build_context)
    with ThreadPoolExecutor(max_workers=1) as executor:
        job = executor.submit(tick)
        try:
            # 到达收口前要走完冷启动的整轮真实调度与模型调用（CI 负载下超过 4 秒）；这里等的是“到达收口”这一事实，
            #   不是时限：本轮若没到收口就结束，立即带原结果/异常失败，真卡住由 pytest-timeout 兜底。
            while not at_closeout.wait(0.05):
                assert not job.done(), ("本轮在到达收口前已结束", job.exception() or job.result())
            now = time.monotonic()
            blockers = control.pause_for_restart(deadline=now, cleanup_deadline=now + 2)
            refs = control.prepare_restart_resume(blockers)
            assert len(refs) == 1
            proof = refs[0]
            attempt_id = proof["runtime_authority"]["attempt_id"]
            assert proof["attempt_generation"] == repo.get_attempt(attempt_id)["attempt_generation"]
            assert repo.get_attempt(attempt_id)["status"] == "running"
            control.stop()
        finally:
            release_closeout.set()
        assert job.result(timeout=3) == []
    assert store.claims.load(thread_id)["last_runtime_facts"]["admission"] == WAKE_ADMISSION_HOST_RESTART_PARK
    assert repo.get_attempt(attempt_id)["status"] == "running"
    assert control.verify_restart_resume(refs) == []
    assert store.wakes.pending_one(wake.wake_signal_id) is not None
    assert not channels.adapter("feishu").sent_messages


def test_restart_pause_between_scheduler_and_conversation_claim_returns_original_lease(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation import runtime as runtime_module
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
    from agent_py_agent.agent.settings import AgentConfig

    now = time.time()
    agent = SimpleAgent(AgentConfig(enable_tools=False, orphan_supervision_interval_seconds=0), tmp_path)
    store, repository, service = agent.conversation_store, agent.scheduler_repository, agent.scheduler_service
    thread = store.threads.get_or_create({"canonical_user_id": "owner", "channel": "internal"})
    repository.create_job(SchedulerJobCreateRequest(
        name="排空领取", prompt="本轮不应开工", thread_id=thread.thread_id, source_task_id="",
        schedule={"kind": "every", "every_seconds": 300, "anchor_at": now, "timezone": "UTC"},
        misfire_grace_seconds=60, skill_refs=[], source_request_id="restart-lease", now=now - 1,
    ))
    service.enqueue_ready_runs(now=now)
    wake, = store.wakes.pending()
    run_id = wake.metadata["scheduler_run_id"]
    control = BackgroundShutdown()
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store)
    scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": store, "scheduler_service": service})
    original_claim = runtime_module._claim_scheduler_wake
    claimed = []

    def pause_after_claim(*args, **kwargs):
        state = original_claim(*args, **kwargs)
        assert state.claim is not None
        assert repository.get_active_run(run_id)["status"] == "claimed"
        claimed.append(state.claim.claim_id)
        tick = time.monotonic()
        control.pause_for_restart(deadline=tick, cleanup_deadline=tick + 1)
        return state

    monkeypatch.setattr(runtime_module, "_claim_scheduler_wake", pause_after_claim)
    with control.observe(agent.subagents.runtime_db, lane=("owner", thread.thread_id)):
        assert scheduler.tick_thread(thread.thread_id, now=now) == []
    assert len(claimed) == 1
    assert store.wakes.pending_one(wake.wake_signal_id) is not None
    assert store.claims.load(thread.thread_id) == {}
    run = repository.get_active_run(run_id)
    assert run["status"] == "queued"
    assert not run["claim_id"] and not run["started_at"]
    history, errors = repository.history(limit=10)
    assert history == [] and errors == []
