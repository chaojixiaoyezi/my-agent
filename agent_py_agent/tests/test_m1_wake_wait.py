"""回放父轮等待、同线程独立定时任务和已认领的技术接续取消。"""

import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.backends.base import EchoBackend
from agent_py_agent.agent.conversation import FakeDeliveryService, runtime
from agent_py_agent.agent.conversation.host_notices import pending_host_notices
from agent_py_agent.agent.conversation.wake_attempt_tracking import WakeAttemptTracker
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.subagents.capability_route_service import capability_resolution_signal
from agent_py_agent.agent.subagents.model_capabilities import CapabilityGap, CapabilityRequest

ROOT = "wake-parent"


@pytest.fixture(params=["local", "feishu"])
def scene(tmp_path, request, monkeypatch):
    provider = request.param
    user = "main" if provider == "local" else "ou_fixture"
    agent = SimpleAgent(AgentConfig(
        model_backend="echo", enable_tools=False, enable_plugins=False, my_agent_home=str(tmp_path / "home"),
        my_agent_owner_provider=provider, my_agent_owner_kind="main" if provider == "local" else "user",
        my_agent_owner_id=user,
    ), tmp_path)
    # 保留独立注入的合成后端，线程配置切换时也不引用宿主模型。
    agent.backend = EchoBackend()
    monkeypatch.setattr(agent.backend, "generate", lambda *a, **kw: ModelResponse(text="合成完成", backend="echo"))
    from agent_py_agent.agent.agent_core.orchestration.background import dispatch

    starts = []

    def record_start(agent, tasks, params):
        run_ids = [item.id for item in tasks]
        starts.extend(run_ids)
        return {"status": "started", "run_ids": run_ids}

    monkeypatch.setattr(dispatch, "auto_start_tasks", record_start)
    channels = agent.delivery_service = FakeDeliveryService()
    store = agent.conversation_store
    home = agent.home_paths.owner_home_dir
    thread = store.threads.get_or_create({
        "canonical_user_id": user, "channel": provider, "channel_conversation_id": "oc_fixture",
        "channel_user_id": user, "owner_id": agent.home_paths.owner_id, "owner_home": str(home),
        "workspace_root": str(tmp_path), "now": 900.0,
    })
    tid = thread.thread_id
    folder = home / "runs" / "2026-01-01" / "fixture"
    state = folder / "work" / "state.json"
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"task_id": ROOT, "status": "RUNNING", "progress": 0.0}), encoding="utf-8")
    store.tasks.bind({"thread_id": tid, "task_id": ROOT, "goal": "父工作", "status": "active",
                      "task_path": str(folder), "work_kind": "run", "now": 900.0})
    service = agent.scheduler_service
    service.monitor_jitter_window_seconds = 0
    rt = runtime.BackgroundMainAgentRuntime(agent=agent, store=store, channels=channels)
    scheduler = runtime.BackgroundMainAgentScheduler({"runtime": rt, "store": store, "scheduler_service": service})
    try:
        yield SimpleNamespace(store=store, scheduler=scheduler, agent=agent, tid=tid, state=state, manager=agent.subagents, starts=starts)
    finally:
        scheduler.close_gateway_ready_planning()
        service.monitor_pool.shutdown()


def _child(scene, name):
    child = scene.manager.create_run(
        goal=name, thought="合成", plan=["合成"], owner=scene.agent.home_paths.owner_id, parent_id=ROOT, root_id=ROOT,
        attributes={"conversation_thread_id": scene.tid, "conversation_task_id": ROOT},
    )
    child.status = "PENDING"
    scene.manager.save(child)
    scene.store.tasks.bind({"thread_id": scene.tid, "task_id": child.id, "goal": name, "status": "active"})
    return child


def _resolution(scene, outcome, *, extra_open=False, unresolved=False):
    child = _child(scene, "等答复")
    child.failure_type = "capability_request"
    child.capability_requests = [
        CapabilityRequest(
            id="req", from_run_id=child.id, problem="合成", needed_capability="合成",
            status="CLOSED" if outcome == "denied" else "GAP",
        )
    ]
    if unresolved:
        # 终态不能被旧快照逆转；从首次登记起就保留未决事实，模拟迟到的结果信封。
        child.capability_requests[0].status = "OPEN"
    if extra_open:
        child.capability_requests.append(
            CapabilityRequest(id="open", from_run_id=child.id, problem="合成", needed_capability="合成", status="OPEN")
        )
    if outcome == "gap":
        child.capability_gaps = [
            CapabilityGap(id="gap", run_id=child.id, missing_capability="合成", source_task=child.id,
                          why_failed="合成", request_id="req", status="OPEN")
        ]
    payload = capability_resolution_signal(scene.tid, child, None, outcome=outcome, request_ids=["req"])
    signal = scene.store.wakes.raise_signal({**payload, "now": 1000.0})
    child.attributes["capability_resolution_wake"] = {
        "schema_version": "capability_resolution_wake.v1", "decision": "deny" if outcome == "denied" else "route",
        "outcome": outcome, "request_ids": ["req"], "wake_signal_id": signal.wake_signal_id, "status": "raised",
    }
    scene.manager.save(child)
    return child.id, signal


def _finish(scene, signal):
    claim = scene.store.claims.acquire({"thread_id": scene.tid, "task_id": ROOT, "reason": signal.reason, "now": 1001.0})
    scene.store.claims.finish({"thread_id": scene.tid, "claim_id": claim["claim_id"], "status": "finished", "now": 1002.0})
    report = runtime.BackgroundMainAgentReport(scene.tid, ROOT, signal.reason, "", "", "", 1002.0, task_status="active")
    runtime._complete_wake_report(scene.scheduler, signal, report, lifecycle_reason=signal.reason, now=1003.0)
    return report


@pytest.mark.parametrize("outcome", ["denied", "gap"])
def test_matching_finished_resolution_settles_once(scene, outcome):
    run_id, signal = _resolution(scene, outcome)
    report = _finish(scene, signal)
    loaded = scene.manager.load(run_id)
    assert not scene.starts
    assert loaded.status == "BLOCKED"
    assert loaded.blockers and loaded.current_step
    assert scene.store.tasks.load(run_id).status == "blocked"
    assert json.loads(scene.state.read_text())["status"] == "PENDING"
    assert scene.store.tasks.load(ROOT).status == "active"
    assert loaded.capability_requests[0].status == ("CLOSED" if outcome == "denied" else "GAP")
    assert len(pending_host_notices(scene.store, scene.tid)) == 1
    runtime._complete_wake_report(scene.scheduler, signal, report, lifecycle_reason=signal.reason, now=1004.0)
    assert scene.manager.load(run_id).state_revision == loaded.state_revision
    assert len(pending_host_notices(scene.store, scene.tid)) == 1


@pytest.mark.parametrize("outcome", ["denied", "gap"])
@pytest.mark.parametrize("case", ["extra_open", "later_request", "paused", "in_flight", "stale_receipt"])
def test_never_infer_a_new_decision(scene, outcome, case):
    run_id, signal = _resolution(scene, outcome, extra_open=case == "extra_open", unresolved=case == "later_request")
    child = scene.manager.load(run_id)
    if case == "paused":
        child.status = "PAUSED"
    elif case == "in_flight":
        child.status = "RUNNING"
    elif case == "stale_receipt":
        child.attributes["capability_resolution_wake"]["wake_signal_id"] += "-old"
    scene.manager.save(child)
    before = scene.manager.load(run_id)
    if case == "later_request":
        assert before.capability_requests[0].status == "OPEN"
    _finish(scene, signal)
    assert scene.manager.load(run_id).state_revision == before.state_revision
    assert not pending_host_notices(scene.store, scene.tid)
    assert not scene.starts


@pytest.mark.parametrize("kind", ["cutoff", "ordinary", "mismatch", "deferred"])
def test_only_repeated_cancelled_exact_cutoff_reaches_stop(scene, kind):
    key = f"cutoff:{ROOT}:once"
    signal = scene.store.wakes.raise_signal({
        "thread_id": scene.tid, "root_task_id": ROOT, "reason": "ordinary" if kind == "ordinary" else "technical_cutoff_continue",
        "dedupe_key": key, "metadata": {"cutoff_receipt_key": key if kind != "mismatch" else key + "-other"},
        "now": 1000.0,
    })
    for i in range(5):
        assert scene.store.wakes.pending_one(signal.wake_signal_id)
        tracker = WakeAttemptTracker(scene.scheduler, (signal,), 1001.0 + i * 400.0)
        tracker.begin(f"claim-{i}")
        tracker.settled("cancelled", "authority_recovery_required" if kind == "deferred" else "")
        tracker.finish(None)
    if kind == "cutoff":
        assert scene.store.wakes.delivery_receipt(scene.tid, key) == "failed_permanently"
        assert len(pending_host_notices(scene.store, scene.tid)) == 1
        assert not scene.store.wakes.pending_one(signal.wake_signal_id)
    else:
        assert scene.store.wakes.pending_one(signal.wake_signal_id)


def test_only_plain_waiters_are_submitted_to_the_normal_runner_gate(scene):
    stopped, signal = _resolution(scene, "gap")
    ready = [_child(scene, "待继续甲").id, _child(scene, "待继续乙").id]
    _finish(scene, signal)
    assert sorted(scene.starts) == sorted(ready)
    assert scene.manager.load(stopped).status == "BLOCKED"


def test_older_parent_does_not_get_first_slice_ahead_of_due_job(scene, monkeypatch):
    _run_id, signal = _resolution(scene, "gap")
    repo = scene.agent.scheduler_repository
    # 没写归属的老聊天换不了自己的会话，任务和聊天还排同一条队。
    scene.agent.scheduler_service.own_thread_provider = None
    job, _ = repo.create_job(SchedulerJobCreateRequest(
        name="合成", prompt="报告进度", thread_id=scene.tid, source_thread_id=scene.tid,
        schedule={"kind": "every", "every_seconds": 120, "anchor_at": 1001, "timezone": "UTC"},
        now=900, delivery={"mode": "none"},
    ))
    scene.agent.scheduler_service.enqueue_ready_runs(now=1002)
    run = next(item for item in repo.queued_runs(now=1002) if item["job_id"] == job["job_id"])
    wake_id = run["wake_signal_id"]
    assert scene.store.wakes.pending_one(wake_id)
    original = scene.scheduler._run_wake_signal
    order = []

    def run_one(member, *, now):
        order.append(member.wake_signal_id)
        if member.wake_signal_id == signal.wake_signal_id:
            return None
        assert member.wake_signal_id == wake_id
        return original(member, now=now)

    monkeypatch.setattr(scene.scheduler, "_run_wake_signal", run_one)
    reports = []
    runtime._consume_pending_wake_signals(scene.scheduler, reports, 1002, target_thread_id=scene.tid)
    assert order[0] == wake_id
    assert not scene.store.wakes.pending_one(wake_id)
    assert [report.task_id for report in reports] == [run["run_id"]]
    assert scene.store.wakes.pending_one(signal.wake_signal_id)
