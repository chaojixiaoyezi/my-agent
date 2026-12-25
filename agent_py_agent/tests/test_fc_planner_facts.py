"""后台规划只跟着“有没有新的事可做”走：他自己说话写了库，不会每写一次就重新规划一遍。"""

import os
from contextlib import nullcontext
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.owner_scoped_pool import ActiveOwnerRegistry, _missing_owner_home
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.cli.gateway_planner_ready import OwnerReadiness

KEPT_VIEW = False
HOMES = {
    "local": ("local", "main", "main", "owners/local/main", "conversations"),
    "feishu": ("feishu", "user", "hot", "owners/providers/feishu/users/hot",
               "workspace/runtime/workspaces/ws_feishu/conversations"),
}


@pytest.fixture(params=sorted(HOMES))
def hot(request, tmp_path, monkeypatch):
    provider, kind, name, home_part, store_part = HOMES[request.param]
    home = tmp_path / home_part
    home.mkdir(parents=True)
    with kept_files.writable_process_scope(True):
        store = ConversationStore(home / store_part)
        store.threads.write(ConversationThread(thread_id="t", canonical_user_id="u"))
        repository = RuntimeRepository(runtime_db_path(home))
        config = SimpleNamespace(my_agent_owner_provider=provider, my_agent_owner_kind=kind, my_agent_owner_id=name,
                                 background_idle_owner_max_backoff_seconds=16)
        agent = SimpleNamespace(config=config, subagents=None, store=None, home_paths=SimpleNamespace(
            owner_home_dir=home, owner_id=name))
        scheduler = SimpleNamespace(store=store, runtime=SimpleNamespace(agent=agent), scheduler_service=None,
                                    collaboration_store=SimpleNamespace(cases_dir=home / "collaboration/cases"))
        supervisor = object.__new__(loops._BackgroundMainSupervisor)
        supervisor._base_agent = agent
        supervisor._registry = SimpleNamespace(_lock=nullcontext(), _activity_at={}, _recorded_at={})
        supervisor._wake_event = Event()
        supervisor._lane_retry = loops.BackgroundLaneRetry()
        clock = [100.0]
        monkeypatch.setattr(loops.time, "monotonic", lambda: clock[0])
        yield SimpleNamespace(supervisor=supervisor, scheduler=scheduler, key=(provider, kind, name), clock=clock,
                              store=store, repository=repository, home=home, agent=agent)


def _plan(hot, delay, waits=False):
    for _ in range(2):  # 第一次打开他的库，日志文件跟着出现；真实的热用户早已开着
        signature = hot.supervisor._owner_planner_signature(hot.scheduler)
    hot.supervisor._owner_plan_backoff_state(hot.key, hot.scheduler, active=False)
    assert hot.supervisor._owner_plan_idle_delay(hot.scheduler, delay, 1000.0, frozenset(), paged=True, owner_key=hot.key) == delay
    assert hot.supervisor._owner_signals_wait[hot.key] is waits
    hot.supervisor._note_owner_plan(hot.key, signature, delay, hot.clock[0])


def _look(hot):
    wait, _cap, _signature, reset = hot.supervisor._owner_plan_backoff_state(hot.key, hot.scheduler, active=False)
    return wait, reset


def _own_commit(hot):
    with hot.repository.transaction() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS own_words(said REAL)")
        conn.execute("INSERT INTO own_words VALUES (?)", (hot.clock[0],))


def test_own_commits_bring_the_next_plan_forward_but_do_not_plan_each_time(hot):
    _plan(hot, 10)
    hot.clock[0] += 2.5
    _own_commit(hot)
    assert _look(hot) == (True, False)
    hot.clock[0] += 2.5
    _own_commit(hot)
    assert _look(hot) == (True, False)
    hot.clock[0] += 1.5
    assert _look(hot) == (False, False)


def test_while_a_wake_waits_every_commit_may_let_it_go_and_is_planned_at_once(hot):
    hot.store.wakes.raise_signal({"thread_id": "t", "urgency": "normal", "reason": "timer_due", "summary": "tick"})
    _plan(hot, 10, waits=True)
    hot.clock[0] += 2.5
    _own_commit(hot)
    assert _look(hot) == (False, True)


def test_a_new_wake_is_planned_at_the_next_look(hot):
    _plan(hot, 10)
    hot.clock[0] += 2.5
    hot.store.wakes.raise_signal({"thread_id": "t", "urgency": "normal", "reason": "timer_due", "summary": "tick"})
    assert _look(hot) == (False, True)


def test_a_new_observation_is_planned_at_the_next_look(hot):
    _plan(hot, 10)
    hot.clock[0] += 2.5
    hot.store.observations.append({"thread_id": "t", "requires_main_agent": True})
    assert _look(hot) == (False, True)


def test_a_look_while_nothing_was_written_costs_one_call(hot, monkeypatch):
    _plan(hot, 10)
    looks = []
    for name in ("stat", "lstat"):
        real = getattr(os, name)
        monkeypatch.setattr(os, name, lambda path, *a, _real=real, _name=name, **k: looks.append(str(path)) or _real(path, *a, **k))
    for _ in range(3):
        hot.clock[0] += 2.5
        looks.clear()
        assert _look(hot) == (True, False)
        assert [Path(path).name for path in looks] == ["runtime.db-wal"]


def test_the_schedule_file_is_looked_at_with_the_next_plan(hot):
    schedule = hot.home / "data/scheduler/store.json"
    hot.scheduler.scheduler_service = SimpleNamespace(repository=SimpleNamespace(store_path=schedule))
    _plan(hot, 10)
    schedule.parent.mkdir(parents=True)
    schedule.write_text("{}")
    hot.clock[0] += 2.5
    assert _look(hot) == (True, False)
    hot.clock[0] += 8
    assert _look(hot) == (False, True)


def test_the_planner_sees_a_home_that_was_removed(hot):
    assert _missing_owner_home(hot.agent) is None
    kept_files.close_connections(hot.home)
    hot.repository = None
    hot.home.rename(hot.home.with_name("away"))
    assert _missing_owner_home(hot.agent) is not None


def _talk(hot):
    hot.supervisor._registry._activity_at[hot.key] = hot.clock[0]
    hot.supervisor._bring_plan_forward(hot.key, hot.clock[0])


def test_talking_alone_brings_the_next_plan_forward_once(hot):
    _plan(hot, 10)
    for _ in range(3):
        hot.clock[0] += 1.0
        _talk(hot)
        _own_commit(hot)
        assert _look(hot) == (True, False)
    hot.clock[0] += 2.5
    assert _look(hot) == (False, False)


def test_a_wake_that_arrives_while_talking_is_planned_with_that_very_activity(hot):
    _plan(hot, 10)
    hot.clock[0] += 0.5
    _talk(hot)
    assert _look(hot) == (True, False)
    hot.clock[0] += 0.1
    hot.store.wakes.raise_signal({"thread_id": "t", "urgency": "normal", "reason": "timer_due", "summary": "tick"})
    _talk(hot)
    assert _look(hot) == (False, True)


def test_while_a_wake_waits_any_activity_plans_at_once(hot):
    hot.store.wakes.raise_signal({"thread_id": "t", "urgency": "normal", "reason": "timer_due", "summary": "tick"})
    _plan(hot, 10, waits=True)
    hot.clock[0] += 0.5
    _talk(hot)
    assert _look(hot) == (False, True)


def test_nobody_planned_yet_is_planned_at_once(hot):
    _talk(hot)
    assert _look(hot) == (False, False)


@pytest.mark.parametrize("due", [True, False])
def test_a_schedule_that_comes_due_is_planned_at_once(hot, due):
    provider, kind, name = hot.key
    registry = hot.supervisor._registry = ActiveOwnerRegistry(max_owners=4)
    ready = OwnerReadiness()
    ready.attach(hot.key, hot.scheduler)
    _plan(hot, 10)
    hot.clock[0] += 2.5
    if due:
        registry.claim_scheduler_due(hot.key, (1002.0, 1.0, 0.0), 1032.0)
        assert registry.planner_pending()
    if kind == "main":
        registry.note_main_activity()
    else:
        registry.record(SimpleNamespace(provider=provider, owner_kind=kind, owner_id=name))
    hot.supervisor._wake_planner_owners(ready, 4)
    assert _look(hot) == (not due, False)
    assert registry.take_planner_due(4) == []
