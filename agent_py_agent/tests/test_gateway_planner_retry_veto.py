"""按 owner 计准备、提交和就绪次数；只走后台规划，不消费持久唤醒。"""
import time
from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

from agent_py_agent.agent.backends.errors import ModelNotConfiguredError, ProviderConnectionError
from agent_py_agent.agent.conversation import BackgroundMainAgentScheduler, ConversationStore
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.local_storage import owner_read_index as index
from agent_py_agent.agent.runtime_db.operations import RuntimeRecoveryRequiredError
from agent_py_agent.agent.user_space.owner_quota import OwnerQuotaUnavailable
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.cli import gateway_lane_retry
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.tests.test_scheduler_planner_due_index import _fake_notices
from agent_py_agent.tests.test_scheduler_planner_due_index import planner as planner


@pytest.fixture(params=["local/main", "feishu"])
def case(planner, request, monkeypatch):
    p = planner
    sup = p.sup
    del sup._thread_lane_can_retry  # 复用索引夹具，但资格判断必须用真实车道。
    monkeypatch.setattr(gateway_lane_retry, "time", loops.time)
    sup._wake_event = NS(is_set=lambda: False)
    config = sup._base_agent.config
    config.background_owner_workers = 2
    config.background_admin_threads_per_owner = config.background_threads_per_owner = 1
    config.background_idle_owner_max_backoff_seconds = 60
    if request.param == "local/main":
        owner, key = p.add(0, 0.), "base"
        scheduler = sup._base_scheduler
    else:
        p.add(0, 120.)
        owner, key = p.add(5, 0., owner=OwnerIdentity.provider_user("feishu", "synthetic")), 5
        scheduler = sup._owner_schedulers[key]
    c = NS(key=key, owner=owner, sup=sup, scheduler=scheduler, clock=p.clock, ready=["held"],
           plans=[], commits=[], admitted=[], checks=[], model=False, fingerprint="first", generation=1)
    scheduler.prepare_tick = lambda **kw: c.plans.append(c.clock[0])
    scheduler.ready_thread_ids = lambda **kw: c.ready[:kw["limit"]]
    scheduler.store.threads = NS(require=lambda tid: NS(metadata={"user_activity_generation": c.generation}))
    scheduler.store.wakes = NS(pending=lambda: [NS(thread_id=tid) for tid in c.ready])
    note = sup._note_owner_plan

    def record(k, signature, delay, stamp):
        if k == key:
            c.commits.append(delay)
        note(k, signature, delay, stamp)

    def read_model(agent, thread_id):
        c.checks.append(thread_id)
        return c.model

    sup._note_owner_plan = record
    sup._submit_thread_candidates = lambda rows, **kw: c.admitted.extend(
        tid for k, _, ids in rows if k == key for tid in ids)
    monkeypatch.setattr(loops, "thread_model_is_configured", read_model)
    monkeypatch.setattr(loops, "thread_model_fingerprint", lambda *_: c.fingerprint)
    return c


def _fail(c, kind, tid="held", delay=60.):
    error = {"model": ModelNotConfiguredError(), "environment": ProviderConnectionError(),
             "storage": OwnerQuotaUnavailable(), "input": RuntimeRecoveryRequiredError("synthetic"),
             "timer": RuntimeError()}[kind]
    # 真实存储重试在第六次达到 30 秒上限，不手工改写失败表。
    for _ in range(6 if kind == "storage" else 1):
        c.sup._lane_retry.failed(str(c.key), tid, error, delay=delay,
                                 wait_for_inbound_marker=loops._thread_inbound_marker(c.scheduler, tid))


def _visit(c):
    return c.sup._plan_owner_threads(
        c.key, c.scheduler, 1, active_threads=set(), active_agents=set(),
        planned_at=loops.time.time(), planned_mono=c.clock[0], deadline=c.clock[0] + 1,
    )


@pytest.mark.parametrize("kind", ["model", "environment", "storage", "input", "timer"])
@pytest.mark.parametrize("sibling", [False, True])
def test_thirty_forced_visits(case, kind, sibling):
    c = case
    _fail(c, kind)
    if sibling:
        c.ready.append("healthy")
    for _ in range(30):
        c.admitted.extend(_visit(c) or ())
        c.clock[0] += 1
    assert (len(c.plans), c.commits.count(0.), len(c.admitted)) == (
        (30, 30, 30) if sibling else (1, 0, 0))
    assert c.admitted == (["healthy"] * 30 if sibling else [])
    assert len(c.commits) == len(c.plans)
    if kind == "model":
        assert c.checks == ["held"] * len(c.plans)
    if not sibling:
        assert 0 < c.commits[0] <= (30 if kind in {"model", "input", "storage"} else 60)
        if kind in {"environment", "storage", "timer"}:
            c.clock[0] = 130. if kind == "storage" else 160.
            assert _visit(c) == ["held"]
        else:
            assert _visit(c) == []  # 无通知兜底只能复核条件，不能按时间强行解禁。


@pytest.mark.parametrize("kind", ["model", "environment", "input"])
def test_keyed_change_rechecks_the_same_thread_immediately(case, kind):
    c = case
    _fail(c, kind)
    c.sup._submit_ready_thread_ticks()
    assert not c.admitted
    c.clock[0] += .125
    c.model, c.fingerprint, c.generation = True, "changed", 2
    c.sup._registry.record(c.owner)
    c.sup._submit_ready_thread_ticks()
    assert c.admitted == ["held"]
    assert len(c.plans) == 2


def test_mixed_veto_uses_earliest_deadline_and_does_not_clear_the_other_pause(case):
    c = case
    _fail(c, "model")
    _fail(c, "timer", "earlier", 3.25)
    c.ready.append("earlier")
    assert _visit(c) == []
    assert c.commits == [3.25]
    c.clock[0] += 3.249
    assert _visit(c) is None
    c.clock[0] = 103.25
    assert _visit(c) == ["earlier"]
    assert c.checks == ["held", "held"]


def test_snapshot_is_read_only_and_a_new_failure_cannot_inherit_a_stale_timer(case, monkeypatch):
    c = case
    _fail(c, "environment")
    retry = c.sup._lane_retry
    owner = str(c.key)
    before = retry.snapshot(owner)
    assert before["held"].fingerprint is None
    with pytest.raises(TypeError):
        before["held"] = None
    snapshots = []
    snapshot = retry.snapshot

    def capture(label):
        snapshots.append(label)
        return snapshot(label)

    monkeypatch.setattr(retry, "snapshot", capture)
    c.scheduler.prepare_tick = lambda **kw: _fail(c, "timer", delay=1.25)
    assert _visit(c) == []
    assert snapshots == [owner] and c.commits == [0.]
    c.scheduler.prepare_tick = lambda **kw: None
    assert _visit(c) == []
    assert c.commits[-1] == 1.25
    assert before["held"].fingerprint is None
    c.clock[0] += 1.25
    assert _visit(c) == ["held"]


def test_unfinished_page_cannot_hide_a_sibling(case):
    c = case
    _fail(c, "input")
    c.scheduler.gateway_ready_planning_incomplete = lambda: True
    assert _visit(c) == [] and c.commits == [0.]
    c.ready.append("healthy")
    assert _visit(c) == ["healthy"]


def test_unlisted_future_timer_bounds_idle_without_a_stale_due_spin(case):
    c = case
    _fail(c, "timer", delay=3.25)
    c.ready.clear()
    c.sup._owner_idle_streaks[c.key] = 5
    assert _visit(c) == [] and c.commits == [3.25]
    c.clock[0] += 3.25
    assert _visit(c) == [] and c.commits[-1] > 0
    c.clock[0] += .125
    assert _visit(c) is None


@pytest.mark.parametrize("action", ["input", "stop"])
def test_first_visit_with_durable_input_or_stop(case, action, tmp_path, monkeypatch):
    c = case
    monkeypatch.setattr(time, "monotonic", loops.time.monotonic)
    home = tmp_path / "owners" / ("local/main" if c.key == "base" else "providers/feishu/users/synthetic")
    store = ConversationStore(home / "conversations")
    agent = c.scheduler.runtime.agent
    agent.config.background_claim_ttl_seconds = 30
    agent.home_paths = NS(owner_home_dir=home, owner_id=home.relative_to(tmp_path / "owners").as_posix())
    agent.conversation_store = store
    native = BackgroundMainAgentScheduler({"runtime": NS(agent=agent), "store": store})
    c.scheduler.store = store
    c.scheduler.ready_thread_ids = native.ready_thread_ids
    c.scheduler.gateway_ready_planning_incomplete = native.gateway_ready_planning_incomplete
    store.threads.write(ConversationThread(thread_id="held", canonical_user_id="synthetic"))
    held = store.wakes.raise_signal({"thread_id": "held", "reason": "session_message"})
    # 计时规划仅读已覆盖索引。先走原维护读口建空观察索引，排除首次冷修复续页。
    assert store.observations.planning_pending_page(limit=1) == ([], None)
    _fail(c, "input")
    try:
        c.sup._submit_ready_thread_ticks()
        assert not c.admitted and store.wakes.pending_one(held.wake_signal_id) is not None
        assert not native.gateway_ready_planning_incomplete()
        assert c.sup._owner_next_check_at[c.key] > c.clock[0]
        c.clock[0] += .125
        if action == "input":
            store.threads.update_atomic("held", lambda row: replace(row, metadata={"user_activity_generation": 2}))
            c.sup._registry.record(c.owner)
            expected = "held"
        else:
            # 这里验证调度器给出的到期停止车道可在另一车道等输入时被提交，不实际执行停止。
            expected = "cancel"
            store.threads.write(ConversationThread(thread_id=expected, canonical_user_id="synthetic"))
            stop = store.wakes.raise_signal({"thread_id": expected, "reason": "scheduled_job_due",
                                             "urgency": "urgent", "metadata": {"cancel_requested_at": 999.}})
            index.note_pending_projection_dirty(store.storage.root, "schedule")
        c.sup._submit_ready_thread_ticks()
        assert c.admitted == [expected]
        assert store.wakes.pending_one(held.wake_signal_id) is not None
        if action == "stop":
            assert store.wakes.pending_one(stop.wake_signal_id) is not None
    finally:
        native.close_gateway_ready_planning()


@pytest.mark.parametrize("event", ["continuation", "keyed", "overflow"])
def test_discovery_does_not_reprobe_unrelated_sleepers(planner, event, monkeypatch, tmp_path):
    p = planner
    sup = p.sup
    for i in range(4):
        p.add(i)
    ready = sup._sync_planner_membership(p.clock[0])
    epoch = ready.epoch
    hints = sup._wake_hints = _fake_notices()
    hints.backstop = 30.
    signaled = [] if event == "continuation" else [True]
    sup._wake_event = NS(is_set=lambda: bool(signaled), clear=signaled.clear)
    sup._base_agent.home_paths = NS(owners_dir=tmp_path)
    sup._wake_rescan_interval = 30.
    sup._wake_discovery_cursor = "continuation"
    sup._next_wake_rescan_at = p.clock[0]
    pages = []
    monkeypatch.setattr(loops, "_owner_discovery_executor",
                        lambda: NS(submit=lambda *a, **kw: pages.append(kw["after_cursor"])))
    if event != "continuation":
        hints._enqueue_runtime_notice(("local", "user", "idle-3"), tmp_path, 1, changed=True)
    if event == "overflow":
        hints._enqueue_runtime_notice(("local", "user", "idle-2"), tmp_path, 1, changed=True)
    sup._maybe_seed_wake_pending_owners()
    sup._submit_ready_thread_ticks()
    assert pages == ["continuation"]
    assert ready.epoch == epoch + int(event == "overflow")
    if event != "overflow":
        assert p.visits == ([3] if event == "keyed" else [])
        assert not ready.probe_due(p.clock[0])
    else:
        assert ready.probe_due(p.clock[0])
