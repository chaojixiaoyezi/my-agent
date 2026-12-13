"""后台重启须先核原持久来源，再给同代接班。"""
import errno
import os
import threading
import time
from concurrent.futures import Future
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.concurrency import restart_gate
from agent_py_agent.agent.conversation.background_shutdown import (
    BackgroundCommitRefused,
    BackgroundShutdown,
    commit_transition_gate,
    observe_background_claim,
)
from agent_py_agent.agent.conversation.claim_execution_binding import (
    ClaimExecutionBinding,
    current_claim_execution,
)
from agent_py_agent.agent.conversation.models import BackgroundMainAgentReport, ConversationThread
from agent_py_agent.agent.conversation.runtime import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts import daemon_metadata
from agent_py_agent.agent.gateway_parts import io as gateway_io
from agent_py_agent.agent.gateway_parts import restart_service
from agent_py_agent.agent.gateway_parts.daemon_metadata import build_process_identity
from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.memory_store.curator_lease import renew_curator_lease
from agent_py_agent.agent.memory_store.curator_state import MemoryCuratorStateStore
from agent_py_agent.cli import gateway_restart_handover as handover
from agent_py_agent.tests._restart_marker import consume_for_generation


@pytest.fixture
def context(tmp_path):
    restart_service.reset_restart_drain_state()
    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.root.mkdir()
    identity = {"pid": os.getpid(), "start_time": "old-birth", "host_id": "test"}
    config = SimpleNamespace(gateway_restart_handover_timeout_seconds=2.5,
                             gateway_restart_turn_wait_seconds=20, gateway_restart_drain_timeout_seconds=600)
    write_json_file_atomic(paths.state, {"pid": os.getpid(), "process_identity": identity, "started_at": 1.})
    yield SimpleNamespace(paths=paths, process_identity=identity, process_started_at=1.,
                          background_shutdown=BackgroundShutdown(),
                          agent=SimpleNamespace(config=config, home_paths=SimpleNamespace(root=tmp_path)))
    restart_service.reset_restart_drain_state()


def _request(context, operation):
    return restart_service.submit_restart_request(
        context.paths, target_pid=os.getpid(), requester={}, reason="", cooldown_seconds=0,
        operation=operation, config=context.agent.config,
    )["request"]


@pytest.mark.parametrize("operation", ["restart", "stop_for_update"])
def test_pending_wake_is_retained_in_exact_handoff(context, tmp_path, capsys, operation, monkeypatch):
    store = ConversationStore(tmp_path / "conversations")
    thread_id = "thread"
    store.threads.write(ConversationThread(thread_id=thread_id, canonical_user_id="owner"))
    wake = store.wakes.raise_signal({"thread_id": thread_id, "reason": "progress"})
    row = store.claims.acquire({"thread_id": thread_id})
    claim = ClaimExecutionBinding(store.claims, thread_id, row["claim_id"], thread_id)
    owner_lane = ("owner", thread_id)
    control = context.background_shutdown
    future = Future()
    control.bind(SimpleNamespace(_inflight={owner_lane: future}))
    source = _request(context, operation)
    with control.observe(None, lane=owner_lane):
        observe_background_claim(claim, pending_wakes=((wake.wake_signal_id, store.wakes.pending_one),))
        item = next(iter(control.slices))
        started = time.monotonic()
        report = handover.drain_for_requested_restart(context, context.process_identity)
        assert report is not None, read_json_file(context.paths.state).get("restart_drain")
        marker = report["restart"]
        elapsed = time.monotonic() - started
        assert 0 < elapsed < context.agent.config.gateway_restart_handover_timeout_seconds
        assert marker["request_id"] == source["request_id"]
        assert marker["background_resume_refs"][0]["pending_wake"] == wake.wake_signal_id
        assert marker["background_resume_refs"][0]["claim_id"] == claim.claim_id
        assert not item.draining and not item.restart_parked
        assert not future.done()
        assert {row["reason"] for row in marker["unresolved_operation_refs"]} == {
            "background_slice_running", "background_future_unsettled",
        }
        assert wake.wake_signal_id == store.wakes.pending_one(wake.wake_signal_id).wake_signal_id
        assert consume_for_generation(monkeypatch, context, alive=False) is None
        control.stop()
        assert item.restart_parked and item.draining
        # 这个 future 和 observe 均在本线程构造，不会自行退出。直接观察原阻塞，
        # 保留本次用例给最终证明的时间；真实关闭等待由其他回归覆盖。
        final = handover.finalize_restart_cleanup(context, marker, {
            "drain_complete": False, "background_blockers": control.blockers(), "alive_threads": [],
        }, proof_deadline=report["final_proof_deadline"])
        assert final["status"] == "safe_background_handoff" and final["handover_allowed"]
        assert consume_for_generation(monkeypatch, context, alive=True) is None
        successor = consume_for_generation(monkeypatch, context, alive=False)
        assert successor["background_resume_refs"] == marker["background_resume_refs"]
        notice = capsys.readouterr().err
        assert "后台会话或定时任务" in notice and "续办" in notice and marker["request_id"] in notice
        assert row["claim_id"] not in notice and wake.wake_signal_id not in notice
        store.claims.finish({"thread_id": thread_id, "claim_id": claim.claim_id, "status": "cancelled"})
    reopened = ConversationStore(tmp_path / "conversations")
    pending = reopened.wakes.pending_one(wake.wake_signal_id)
    assert pending is not None and pending.thread_id == thread_id
    restart_service.reset_restart_drain_state()
    replayed = []

    def complete_original_wake(request):
        running = current_claim_execution()
        assert running is not None and running.claim_id != claim.claim_id
        assert request["wake_signal"].wake_signal_id == pending.wake_signal_id
        replayed.append(running.claim_id)
        return BackgroundMainAgentReport(
            thread_id, "", request["reason"], "已续跑", "internal", "", request["now"],
        )

    runtime = BackgroundMainAgentRuntime(agent=SimpleNamespace(), store=reopened)
    runtime.run_once = complete_original_wake
    scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": reopened})
    assert len(scheduler.tick_thread(thread_id)) == 1
    assert scheduler.tick_thread(thread_id) == []
    assert len(replayed) == 1
    assert reopened.wakes.pending_one(wake.wake_signal_id) is None


def test_hard_background_blocker_never_interrupts_live_slice(context):
    control = context.background_shutdown
    future = Future()
    assert future.set_running_or_notify_cancel()
    control.bind(SimpleNamespace(_curator_inflight={"original-curator": future}))
    _request(context, "stop_for_update")
    with control.observe(None, lane=("owner", "thread")):
        item = next(iter(control.slices))
        assert handover.drain_for_requested_restart(context, context.process_identity) is None
        assert not item.draining and not item.restart_parked and not future.done()
        assert not control.restart_paused and not restart_gate.tool_gate_closed()
        assert not restart_service.restart_completed_path(context.paths).exists()
        cancelled = read_json_file(context.paths.state)["restart_drain"]
        assert cancelled["reason"] == "background_unsettled"
        assert cancelled["service_cleanup_started"] is False


def test_no_work_immediately_records_clean_handoff(context, monkeypatch):
    _request(context, "stop_for_update")
    no_sleep = SimpleNamespace(time=time.time, monotonic=time.monotonic,
                              sleep=lambda seconds: pytest.fail(f"空闲排空不应等待 {seconds} 秒"))
    monkeypatch.setattr(restart_service, "time", no_sleep)
    marker = handover.drain_for_requested_restart(context, context.process_identity)["restart"]
    cleanup = handover.finalize_restart_cleanup(context, marker, {
        "drain_complete": True, "background_blockers": [], "alive_threads": [],
    })
    assert cleanup["status"] == "clean_drain" and cleanup["handover_allowed"]


def test_late_hard_blocker_refuses_prepared_handoff(context, monkeypatch):
    request = _request(context, "stop_for_update")
    marker = restart_service.mark_restart_drained(
        context.paths,
        {**request, "background_resume_refs": [{"lane": "original", "pending_wake": "wake-id", "resume": True}]},
        old_pid=os.getpid(), old_process_started_at=1., active_turns_at_exit=1,
        old_process_identity=context.process_identity, cleanup_result={"status": "pending"},
    )
    cleanup = handover.finalize_restart_cleanup(context, marker, {
        "drain_complete": False, "alive_threads": [],
        "background_blockers": [{"reason": "background_operation_unsettled", "ref": "original"}],
    })
    assert not cleanup["handover_allowed"]
    assert consume_for_generation(monkeypatch, context, alive=False) is None


def test_running_writer_prevents_handoff_even_with_legacy_force(context):
    release, writing = threading.Event(), threading.Event()

    def writer():
        with restart_gate.tool_execution_admission(label={"operation_id": "write-original"}):
            writing.set()
            assert release.wait(10.)

    owner = threading.Thread(target=writer)
    owner.start()
    try:
        assert writing.wait(1.)
        context.agent.config.gateway_restart_force_on_drain_timeout = True
        # 排空即取消是 graceful 合同；fast 到期带未退写入强制交接见 test_decisive_gateway_stop_restart.py。
        context.agent.config.gateway_restart_mode = "graceful"
        _request(context, "restart")
        assert handover.drain_for_requested_restart(context, context.process_identity) is None
        assert not restart_gate.tool_gate_closed()
        drain = read_json_file(context.paths.state)["restart_drain"]
        assert drain["reason"] == "drain_timeout"
        assert not drain["service_cleanup_started"]
    finally:
        release.set()
        owner.join(5.)
    assert not owner.is_alive()


@pytest.mark.parametrize("wrong_birth", [False, True])
def test_offline_update_waits_for_exact_predecessor_exit(context, tmp_path, capsys, monkeypatch, wrong_birth):
    control = context.background_shutdown
    store = ConversationStore(tmp_path / "conversations")
    thread_id = "thread"
    store.threads.write(ConversationThread(thread_id=thread_id, canonical_user_id="owner"))
    wake = store.wakes.raise_signal({"thread_id": thread_id, "reason": "progress"})
    row = store.claims.acquire({"thread_id": thread_id})
    claim = ClaimExecutionBinding(store.claims, thread_id, row["claim_id"], thread_id)
    observations = []
    original_identity = {**context.process_identity, "start_time": "different"} if wrong_birth else context.process_identity
    monkeypatch.setattr(handover, "build_process_identity", lambda pid: original_identity)

    def predecessor_alive(identity):
        assert identity == original_identity
        pid = identity["pid"]
        request = restart_service.pending_restart_request(context.paths, pid=pid)
        observations.append(request)
        if request:
            assert request["operation"] == "stop_for_update"
            report = handover.drain_for_requested_restart(context, context.process_identity)
            if wrong_birth:
                assert report is None
                assert read_json_file(context.paths.state)["restart_drain"]["reason"] == "restart_target_generation_changed"
                assert not restart_service.restart_completed_path(context.paths).exists()
                return True
            assert report is not None, read_json_file(context.paths.state).get("restart_drain")
            marker = report["restart"]
            control.stop()
            finalized = handover.finalize_restart_cleanup(context, marker, {
                "drain_complete": False, "alive_threads": [], "background_blockers": control.blockers(),
            }, proof_deadline=report["final_proof_deadline"])
            assert finalized["handover_allowed"], finalized["unresolved_operation_refs"]
        return wrong_birth

    monkeypatch.setattr(daemon_metadata, "process_identity_is_live", predecessor_alive)
    monkeypatch.setattr(handover, "is_pid_alive", lambda pid: pid == os.getpid())
    with control.observe(None, lane=("owner", thread_id)):
        observe_background_claim(claim, pending_wakes=((wake.wake_signal_id, store.wakes.pending_one),))
        result = handover.safe_stop_for_update(context.agent, context.paths, os.getpid())
        assert result == (2 if wrong_birth else 0)
        assert sum(request is not None for request in observations) == 1
        output = capsys.readouterr()
        assert "正在等待当前回合和后台任务收尾" in output.out
        assert "记忆整理" in output.out and "下次启动" not in output.out
        if wrong_birth:
            assert "restart_target_generation_changed" in read_json_file(context.paths.state)["restart_drain"]["reason"]


@pytest.mark.parametrize("future_kind", ["session", "curator"])
def test_queued_future_handoff_reselects_without_claiming_source(context, future_kind):
    control = context.background_shutdown
    future = Future()
    if future_kind == "curator":
        control.bind(SimpleNamespace(_curator_inflight={"curator-id": future}))
    else:
        control.bind(SimpleNamespace(_inflight={("owner", "thread"): future}))
    _request(context, "stop_for_update")
    marker = handover.drain_for_requested_restart(context, context.process_identity)["restart"]
    assert not future.done() and control.restart_paused
    assert not control.admit_maintenance_stage()
    with pytest.raises(InterruptedError):
        with control.observe(None, lane=("owner", "thread")):
            pytest.fail("排空后队列不得领取原来源")
    with pytest.raises(InterruptedError):
        with control.observe_curator("curator-id", None):
            pytest.fail("排空后队列不得创建策展租约")
    proof, = marker["background_resume_refs"]
    assert proof["reselect_lane"] is True and proof["resume"] is True
    assert "pending_wake" not in proof and "curator_lease_id" not in proof
    result = handover.finalize_restart_cleanup(context, marker, {
        "drain_complete": False, "alive_threads": [], "background_blockers": control.blockers(),
    })
    assert result["status"] == "safe_background_handoff"


@pytest.mark.parametrize("wrong_identity", [False, True])
def test_curator_handoff_requires_original_durable_lease(context, tmp_path, wrong_identity):
    identity = build_process_identity()
    assert identity["start_time"] is not None
    if not wrong_identity:
        context.process_identity = identity
        write_json_file_atomic(context.paths.state, {
            "pid": os.getpid(), "process_identity": identity, "started_at": 1.,
        })
    else:
        # 续点核不上时 graceful 取消重启；fast 会带未结后台事实强制交接（见 test_decisive_gateway_stop_restart.py）。
        context.agent.config.gateway_restart_mode = "graceful"
    store = MemoryCuratorStateStore(tmp_path / "memory" / "curator" / "state.json")
    _state, lease = store.acquire(reason="interval", config_revision="test", lease_seconds=60)
    lease_id = lease["lease_id"]
    renew_curator_lease(store, lease_id, 60)
    original = store.restart_lease_snapshot()
    control = context.background_shutdown
    future = Future()
    assert future.set_running_or_notify_cancel()
    control.bind(SimpleNamespace(_curator_inflight={"curator-id": future}))
    _request(context, "restart")
    with control.observe_curator("curator-id", store):
        report = handover.drain_for_requested_restart(context, context.process_identity)
        assert store.restart_lease_snapshot() == original
        if wrong_identity:
            assert report is None and not control.restart_paused
            return
        assert report is not None, read_json_file(context.paths.state).get("restart_drain")
        proof, = report["restart"]["background_resume_refs"]
        assert proof["curator_lease_id"] == lease_id
        assert proof["curator_run_id"] == original.active_lease["run_id"]
        assert proof["pending_generation"] == original.pending_reason_generations["interval"]
        with pytest.raises(BackgroundCommitRefused):
            commit_transition_gate(lambda: pytest.fail("已核策展续点后不得开始发布"),
                                   owner="memory_curator", watermark=lease_id)
        result = handover.finalize_restart_cleanup(context, report["restart"], {
            "drain_complete": False, "alive_threads": [], "background_blockers": control.blockers(),
        })
        assert result["status"] == "safe_background_handoff"


@pytest.mark.parametrize("raises", [False, True])
@pytest.mark.parametrize("phase", ["paused", "approved", "stopped"])
def test_curator_empty_or_failure_settlement_respects_commit_gate(
    context, tmp_path, raises, phase,
):
    from agent_py_agent.agent.memory_store import curator as module
    from agent_py_agent.agent.memory_store.curator_lease import release_curator_lease
    from agent_py_agent.agent.memory_store.curator_models import MemoryCuratorConfig

    store = MemoryCuratorStateStore(tmp_path / "memory" / "curator" / "state.json")
    state, lease = store.acquire(reason="interval", config_revision="test", lease_seconds=60)
    run = module._run_context("interval", state, lease)
    run.route["_effective_config"] = MemoryCuratorConfig()
    control = context.background_shutdown
    future = Future()
    control.bind(SimpleNamespace(_curator_inflight={"current": future}))
    executing, release = threading.Event(), threading.Event()
    wrote_failure = []

    def execute(_run, **_options):
        executing.set()
        assert release.wait(3)
        if raises:
            raise ValueError("provider response")
        return SimpleNamespace(status="empty")

    def commit_failure(_run, _exception):
        wrote_failure.append(True)
        release_curator_lease(store, run.lease_id)
        return SimpleNamespace(status="failed")

    curator = SimpleNamespace(state_store=store, _execute=execute, _commit_failure=commit_failure,
                              _result=lambda **facts: SimpleNamespace(**facts))

    def run_curator():
        if future.set_running_or_notify_cancel():
            try:
                with control.observe_curator("current", store):
                    result = module.MemoryCuratorService._run_leased(curator, run)
                future.set_result(result)
            except BaseException as exc:
                future.set_exception(exc)

    worker = threading.Thread(target=run_curator)
    worker.start()
    try:
        assert executing.wait(3)
        blockers = control.pause_for_restart(deadline=time.monotonic())
        before = store.restart_lease_snapshot()
        if phase == "approved":
            proof, = control.prepare_restart_resume(blockers, process_identity=build_process_identity())
            assert proof["curator_lease_id"] == run.lease_id
        elif phase == "stopped":
            control.stop()
        release.set()
        status = future.result(3)[0].status
        if phase == "paused":
            assert control.restart_paused and status == ("failed" if raises else "empty")
            assert bool(wrote_failure) == raises
            assert not store.restart_lease_snapshot().active_lease
        else:
            assert status == "not_due"
            assert not wrote_failure and store.restart_lease_snapshot() == before
    finally:
        release.set()
        control.stop()
        worker.join(3)


def test_cancelled_restart_survives_repeated_state_read_eio(context, tmp_path, monkeypatch, caplog):
    paths = context.paths
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.get_or_create({"canonical_user_id": "owner", "channel": "local"})
    request = restart_service.submit_restart_request(
        paths, target_pid=os.getpid(), requester={
            "thread_id": thread.thread_id, "conversation_store_root": str(tmp_path / "conversations"),
        }, reason="", cooldown_seconds=0, operation="stop_for_update", config=context.agent.config,
    )["request"]
    state_path = restart_service.restart_state_path(paths)
    original_state = state_path.read_bytes()
    read_state = gateway_io._read_json_dict_unlocked_report
    faults = []

    def read_with_fault(path):
        if path == state_path:
            request_record = read_json_file(restart_service.restart_request_path(paths))
            faults.append(request_record.get("status"))
            raise OSError(errno.EIO, "injected restart state read failure")
        return read_state(path)

    monkeypatch.setattr(gateway_io, "_read_json_dict_unlocked_report", read_with_fault)
    assert handover.drain_for_requested_restart(context, context.process_identity) is None
    state = read_json_file(paths.state)
    assert faults == ["cleanup_started", None]
    assert state_path.read_bytes() == original_state
    assert state["pid"] == os.getpid()
    assert state["restart_drain"]["phase"] == "cancelled"
    assert state["restart_drain"]["reason"] == "restart_marker_unavailable"
    assert state["restart_drain"]["service_cleanup_started"] is False
    assert "gateway_restart_cancel_summary_deferred" in caplog.text
    assert restart_service.pending_restart_request(paths, pid=os.getpid()) is None
    assert handover.drain_for_requested_restart(context, context.process_identity) is None
    assert not restart_service.restart_draining()
    assert not restart_gate.tool_gate_closed()
    with context.background_shutdown.observe(None, lane=("owner", thread.thread_id)):
        wake, = store.wakes.pending()
        assert wake.reason == restart_service.CANCELLED_EVENT_TYPE
        assert wake.metadata["restart_request_id"] == request["request_id"]
    assert restart_service.consume_restart_marker(paths, old_pid_alive=lambda _pid: False) is None
