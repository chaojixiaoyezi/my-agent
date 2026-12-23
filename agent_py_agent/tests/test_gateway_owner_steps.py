"""一个用户的目录不响应时，共享后台循环只跳过他：别人的监控照跑，他自己的等目录恢复后接着做一次。"""
import random
import time
from collections import OrderedDict
from threading import Event, current_thread
from types import SimpleNamespace as NS

import pytest

from agent_py_agent.agent.gateway_parts import owner_steps
from agent_py_agent.agent.gateway_parts.owner_steps import (
    OwnerStepLate,
    OwnerStepOver,
    OwnerSteps,
    changing_loop_tables,
)
from agent_py_agent.cli import gateway_loops as loops


@pytest.fixture(autouse=True)
def short_patience(monkeypatch):
    monkeypatch.setattr(owner_steps, "OWNER_STEP_PATIENCE_SECONDS", 0.3)
    monkeypatch.setattr(owner_steps, "OWNER_STEP_NEXT_PATIENCE_SECONDS", 0.1)
    monkeypatch.setattr(loops, "OWNER_STEP_NEXT_PATIENCE_SECONDS", 0.0)


def _back(steps, key):
    for _ in range(1000):
        if not steps.late(key):
            return
        Event().wait(0.02)
    pytest.fail("迟到的一步没有回来")


def test_a_step_that_does_not_come_back_keeps_only_its_own_thread():
    folder, left = Event(), []
    steps = OwnerSteps(lambda thread: lambda: left.append((thread, current_thread())))

    def hanging():
        assert folder.wait(20)
        return current_thread()

    with pytest.raises(OwnerStepLate):
        steps.run("slow", hanging)
    others = {steps.run(name, current_thread) for name in ("b", "c", "d")}
    with pytest.raises(OwnerStepLate):
        steps.run("slow", lambda: pytest.fail("还没回来的一步不能再排一次"))
    assert steps.late("slow") and not steps.late("b") and len(others) == 1

    folder.set()
    _back(steps, "slow")
    late = steps._late["slow"].value
    late.join(20)
    assert left == [(late, late)] and late not in others and not late.is_alive()
    assert steps.run("slow", current_thread) in others, "恢复后从头再做，和别人用同一条线程"
    steps.close()


def test_a_late_step_cannot_change_the_tables_of_the_loop_any_more():
    folder, table, steps = Event(), {}, OwnerSteps()

    def hanging():
        with changing_loop_tables():
            table["before"] = 1
        assert folder.wait(20)
        try:
            with changing_loop_tables():
                table["after"] = 1
        except Exception:
            pytest.fail("业务里的 except Exception 不能接住")

    with pytest.raises(OwnerStepLate):
        steps.run("slow", hanging)
    folder.set()
    _back(steps, "slow")
    assert table == {"before": 1} and isinstance(steps._late["slow"].error, OwnerStepOver)
    steps.run("slow", hanging)
    assert table == {"before": 1, "after": 1}
    with changing_loop_tables():
        table["loop"] = 1
    steps.close()


def test_the_loop_and_a_late_step_never_change_a_table_at_the_same_time(monkeypatch):
    monkeypatch.setattr(owner_steps, "OWNER_STEP_PATIENCE_SECONDS", 0.0005)
    monkeypatch.setattr(owner_steps, "OWNER_STEP_NEXT_PATIENCE_SECONDS", 0.0005)
    steps, chance, inside, came_back, late = OwnerSteps(), random.Random(7), [], 0, 0

    def change(who):
        inside.append(who)
        assert inside == [who], "两边同时在改"
        for _ in range(chance.randrange(200)):
            pass
        assert inside.pop() == who

    def step():
        for _ in range(chance.randrange(1, 6)):
            Event().wait(chance.random() * 0.0004)
            with changing_loop_tables():
                change("step")
        return "whole"

    until = time.monotonic() + 3
    while time.monotonic() < until:
        try:
            assert steps.run(object(), step) == "whole"
            came_back += 1
        except OwnerStepLate:
            late += 1
        change("loop")
    assert came_back > 50 and late > 50
    steps.close()


def test_errors_come_through_and_a_step_inside_a_step_runs_in_place():
    steps = OwnerSteps()
    with pytest.raises(PermissionError, match="folder"):
        steps.run("a", lambda: (_ for _ in ()).throw(PermissionError("folder")))
    outer, inner = steps.run("a", lambda: (current_thread(), steps.run("b", current_thread)))
    assert outer is inner is not current_thread()
    steps.close()


@pytest.fixture
def case(tmp_path):
    host = object.__new__(loops._BackgroundMainSupervisor)
    host._base_agent = NS(config=NS(background_idle_owner_max_backoff_seconds=10, background_owner_workers=8,
                                    background_threads_per_owner=2, background_admin_threads_per_owner=2))
    host._owner_pool, host._registry = None, None
    host._lane_retry, host._shutdown_control = loops.BackgroundLaneRetry(), NS(stopping=False)
    host._inflight, host._active_by_owner = OrderedDict(), {}
    delivered, asked = [], []

    def scheduler(label):
        queue = tmp_path / label
        queue.mkdir()
        s = NS(runtime=NS(agent=NS()), store=NS(wake_queue_dir=queue), label=label, due=["round"], folder=Event())
        s.folder.set()

        def prepare_tick(**_options):
            asked.append(label)
            assert s.folder.wait(20)

        s.prepare_tick = prepare_tick
        s.ready_thread_ids = lambda **_options: list(s.due)
        return s

    a, b, c = (scheduler(label) for label in ("main", "b", "c"))
    host._base_scheduler, host._owner_schedulers = a, {id(b): b, id(c): c}

    def accept(rows, *, available):
        for _key, s, ids in rows:
            for thread_id in ids:
                delivered.append((s.label, thread_id))
                s.due.remove(thread_id)
            ids.clear()

    host._submit_thread_candidates = accept
    yield NS(host=host, a=a, b=b, c=c, delivered=delivered, asked=asked)
    for s in (a, b, c):
        s.folder.set()
    loops._owner_steps(host).close()


def _turns(host, until):
    for _ in range(200):
        host._submit_ready_thread_ticks()
        if until():
            return
        Event().wait(0.02)
    pytest.fail("有界拍数内没有等到")


def test_one_hanging_folder_does_not_hold_up_the_rounds_of_the_others(case):
    host, b = case.host, case.b
    b.folder.clear()
    _turns(host, lambda: ("main", "round") in case.delivered and ("c", "round") in case.delivered)
    case.a.due.append("next")
    case.c.due.append("next")
    host._owner_next_check_at = {key: at for key, at in host._owner_next_check_at.items() if key == id(b)}
    _turns(host, lambda: ("main", "next") in case.delivered and ("c", "next") in case.delivered)
    assert case.asked.count("b") == 1 and not [row for row in case.delivered if row[0] == "b"]

    b.folder.set()
    _turns(host, lambda: ("b", "round") in case.delivered)
    assert case.delivered.count(("b", "round")) == 1


def test_a_round_that_started_meanwhile_is_not_handed_over_again(case):
    host, b = case.host, case.b
    b.due.append("second")
    b.folder.clear()
    _turns(host, lambda: ("c", "round") in case.delivered)
    host._active_by_owner[id(b)] = {"round"}
    b.folder.set()
    _turns(host, lambda: ("b", "second") in case.delivered)
    assert ("b", "round") not in case.delivered


def test_a_person_who_leaves_while_his_folder_hangs_is_closed_only_afterwards(case):
    host, b, closed = case.host, case.b, []
    b.close_gateway_ready_planning = lambda: closed.append("b")
    b.folder.clear()
    _turns(host, lambda: ("c", "round") in case.delivered)
    host._retiring_schedulers, host._scheduler_order, host._retire_lane_counts = {}, OrderedDict(), {}

    host._retire_scheduler_batch({id(b)})
    assert closed == [] and host._retiring_schedulers == {id(b): b} and host._late_retirements == {id(b)}

    b.folder.set()
    _back(loops._owner_steps(host), ("plan", id(b)))
    host._retire_scheduler_batch({id(b)})
    assert closed == ["b"] and id(b) not in host._owner_schedulers


def test_connections_stay_with_the_thread_that_opened_them(case):
    host, folder, steps = case.host, Event(), loops._owner_steps(case.host)

    def scope_of(key):
        host._planner_sqlite_scope(key)
        return host._owner_planner_sqlite_scopes[key]

    first = steps.run("x", lambda: scope_of("other"))
    with pytest.raises(OwnerStepLate):
        steps.run("slow", lambda: folder.wait(20) and scope_of("slow"))
    second = steps.run("x", lambda: scope_of("other"))
    assert second is not first and second.thread is not first.thread and not first.closed

    folder.set()
    first.thread.join(20)
    assert first.closed and isinstance(steps._late["slow"].error, OwnerStepOver)
    assert host._owner_planner_sqlite_scopes == {"other": second} and not second.closed
    host._drop_owner_planner_scope("other")
    assert second.closed
