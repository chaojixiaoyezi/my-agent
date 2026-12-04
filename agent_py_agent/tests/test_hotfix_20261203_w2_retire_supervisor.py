from concurrent.futures import Future
from threading import Event, get_ident
from types import SimpleNamespace

from agent_py_agent.agent import owner_wake_discovery
from agent_py_agent.agent.gateway_parts import owner_retention
from agent_py_agent.agent.owner_scoped_pool import OwnerScopedAgentPool
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.cli import gateway_loops


def test_supervisor_dispatches_base_and_owner_lanes_during_slow_retirement(tmp_path, monkeypatch):
    main_thread = get_ident()
    facts_started, release_facts = Event(), Event()
    trim_started, release_trim = Event(), Event()
    late_started, release_late = Event(), Event()
    base_started, next_base_started = Event(), Event()
    dispatch = {
        "base-first": base_started,
        "base-next": next_base_started,
        "late-owner": late_started,
    }
    plan = {}
    facts = []
    gc_calls = []
    config = AgentConfig(owner_agent_idle_seconds=60, background_owner_workers=4)
    base = SimpleNamespace(config=config, delivery_service=object())
    monkeypatch.setattr(gateway_loops, "_build_background_scheduler",
                        lambda agent, _channels: SimpleNamespace(runtime=SimpleNamespace(agent=agent)))
    supervisor = gateway_loops._BackgroundMainSupervisor(SimpleNamespace(agent=base))
    pool = supervisor._owner_pool = OwnerScopedAgentPool(config, tmp_path)

    def build(_config, _root, owner, _workspace):
        home = tmp_path / owner.owner_id
        home.mkdir()
        return SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=home))

    pool._builder = build
    owners = [OwnerIdentity.provider_user("test", f"owner-{index}") for index in range(8)]
    agents = []
    for owner in owners:
        agent = pool.get(owner)
        agents.append(agent)
        supervisor._registry.record(owner)
        supervisor._owner_schedulers[id(agent)] = gateway_loops._build_background_scheduler(agent, None)
    with pool._lock:
        for key in pool._last_used:
            pool._last_used[key] -= 120

    def hard_facts(home, **_kwargs):
        assert get_ident() != main_thread
        facts.append(home)
        facts_started.set()
        assert release_facts.wait(5)
        return owner_wake_discovery.OwnerRetirementState.SETTLED

    def trim(pad):
        assert pad == 0 and get_ident() != main_thread
        trim_started.set()
        assert release_trim.wait(5)

    def execute(_scheduler, _label, thread_id):
        dispatch[thread_id].set()
        if thread_id == "late-owner":
            assert release_late.wait(5)
        return []

    monkeypatch.setattr(owner_wake_discovery, "owner_retirement_readiness", hard_facts)
    monkeypatch.setattr(owner_retention, "_glibc_malloc_trim", lambda: trim)
    monkeypatch.setattr(owner_retention.gc, "collect", lambda: gc_calls.append(get_ident()))
    monkeypatch.setattr(supervisor, "_maybe_seed_wake_pending_owners", lambda: None)
    monkeypatch.setattr(supervisor, "_sync_owner_schedulers", lambda: None)
    monkeypatch.setattr(supervisor, "_run_due_curators", lambda: None)
    monkeypatch.setattr(supervisor, "_plan_owner_threads", lambda key, *_args, **_kw: plan.pop(key, []))
    monkeypatch.setattr(supervisor, "_safe_thread_tick", execute)

    try:
        plan[gateway_loops._BASE_SCHEDULER_KEY] = ["base-first"]
        assert supervisor.tick() is False
        assert facts_started.wait(5)
        assert base_started.wait(5) and not release_facts.is_set()

        owner_id = id(agents[0])
        plan[owner_id] = ["late-owner"]
        supervisor._thread_plan_order.rotate(-supervisor._thread_plan_order.index(owner_id))
        supervisor.tick()
        assert late_started.wait(5)
        assert supervisor._owner_retirement_busy(owner_id)

        checking = supervisor._owner_retire_maintenance.future
        release_facts.set()
        checking.result(timeout=5)
        plan[gateway_loops._BASE_SCHEDULER_KEY] = ["base-next"]
        supervisor._thread_plan_order.rotate(
            -supervisor._thread_plan_order.index(gateway_loops._BASE_SCHEDULER_KEY),
        )
        supervisor.tick()
        assert trim_started.wait(5)
        assert next_base_started.wait(5) and not release_trim.is_set()
        assert pool.active_count() == 1 and pool.peek(owners[0]) is agents[0]
        assert supervisor._registry.snapshot() == [owners[0]]
        assert len(facts) == 8 and not gc_calls

        finished = supervisor._owner_retire_maintenance.future
        release_trim.set()
        ended_at = finished.result(timeout=5)
        supervisor.tick()
        assert supervisor._next_owner_retire_at == ended_at + 5.0
    finally:
        release_facts.set()
        release_trim.set()
        release_late.set()
        supervisor.shutdown()
    assert supervisor._owner_retire_maintenance is None


def test_retirement_busy_uses_actual_agent_and_reaps_each_lane_once():
    supervisor = object.__new__(gateway_loops._BackgroundMainSupervisor)
    supervisor._inflight = {}
    supervisor._shutdown_control = SimpleNamespace(stopping=False)
    futures = [Future(), Future()]
    iterator = iter(futures)
    supervisor._executor = SimpleNamespace(submit=lambda *_args: next(iterator))
    agent = object()
    scheduler = SimpleNamespace(runtime=SimpleNamespace(agent=agent))
    alias = object()
    supervisor._submit_thread_candidates([(alias, scheduler, ["first", "second"])], available=2)
    assert supervisor._owner_retirement_busy(id(agent))
    assert not supervisor._owner_retirement_busy(id(alias))

    futures[0].set_result([])
    supervisor._collect_finished_ticks()
    assert supervisor._owner_retirement_busy(id(agent))
    futures[1].set_result([])
    supervisor._collect_finished_ticks()
    assert not supervisor._owner_retirement_busy(id(agent))
    assert not supervisor._retire_agents_by_lane and not supervisor._retire_lane_counts
