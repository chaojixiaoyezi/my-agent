"""一个用户的目录不响应时，共享后台循环只跳过他：别人的监控照跑，他自己的等目录恢复后接着做一次。"""
import random
import time
from collections import OrderedDict
from functools import partial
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
    folder, left, mine = Event(), [], []
    steps = OwnerSteps(lambda thread: lambda: left.append((thread, current_thread())))

    def hanging():
        mine.append(current_thread())
        assert folder.wait(20)

    with pytest.raises(OwnerStepLate):
        steps.run("slow", hanging)
    others = {steps.run(name, current_thread) for name in ("b", "c", "d")}
    with pytest.raises(OwnerStepLate):
        steps.run("slow", lambda: pytest.fail("还没回来的一步不能再排一次"))
    assert steps.late("slow") and not steps.late("b") and len(others) == 1

    folder.set()
    _back(steps, "slow")
    (late,) = mine
    late.join(20)
    assert left == [(late, late)] and late not in others and not late.is_alive()
    assert steps.run("slow", current_thread) in others, "恢复后从头再做，和别人用同一条线程"
    steps.close()


def test_a_late_step_cannot_change_the_tables_of_the_loop_any_more():
    folder, table, refused, steps = Event(), {}, [], OwnerSteps()

    def hanging():
        with changing_loop_tables():
            table["before"] = 1
        assert folder.wait(20)
        try:
            with changing_loop_tables():
                table["after"] = 1
        except Exception:
            pytest.fail("业务里的 except Exception 不能接住")
        except OwnerStepOver:
            refused.append(1)
            raise

    with pytest.raises(OwnerStepLate):
        steps.run("slow", hanging)
    folder.set()
    _back(steps, "slow")
    assert table == {"before": 1} and refused == [1]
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

    until = time.monotonic() + 40
    while (came_back < 50 or late < 50) and time.monotonic() < until:
        try:
            assert steps.run(object(), step) == "whole"
            came_back += 1
        except OwnerStepLate:
            late += 1
        change("loop")
    assert came_back >= 50 and late >= 50
    steps.close()


def test_a_folder_that_answers_at_the_moment_of_the_hand_over_does_not_end_the_loop(monkeypatch):
    folder = Event()

    class Step(owner_steps._Step):
        """循环每看一眼，看到的都是目录恢复之前的样子；看完以后那一步就跑到底。"""

        def _look(self, name):
            seen = self.__dict__[name]
            if self.__dict__.get("handing_over"):
                folder.set()
                while not self.__dict__["done"]:
                    Event().wait(0.001)
            return seen

        done = property(lambda self: self._look("done"), lambda self, value: self.__dict__.__setitem__("done", value))
        refused = property(lambda self: self._look("refused"), lambda self, value: self.__dict__.__setitem__("refused", value))

        def take_back(self):
            super().take_back()
            self.handing_over = True

    def hanging():
        assert folder.wait(20)
        with changing_loop_tables():
            pytest.fail("循环已经不等了")

    monkeypatch.setattr(owner_steps, "_Step", Step)
    steps = OwnerSteps()
    with pytest.raises(OwnerStepLate):
        steps.run("slow", hanging)
    steps.close()


def test_people_with_slow_folders_together_get_only_a_share_of_the_loop(monkeypatch):
    monkeypatch.setattr(owner_steps, "OWNER_STEP_PATIENCE_SECONDS", 20)
    steps, clock, asked = OwnerSteps(), [100.0], []
    monkeypatch.setattr(owner_steps, "monotonic", lambda: clock[0])

    def slow(name):
        asked.append(name)
        Event().wait(0.3)
        clock[0] += 0.3  # 他的目录每一步要这么久

    steps._late.add("hangs")
    for name in ("one", "two"):
        with pytest.raises(OwnerStepLate):  # 别人的目录还没回应，先只等 0.1 秒
            steps.run(name, partial(slow, name))
        _back(steps, name)
    steps.run("one", partial(slow, "one"))  # 回来过的等满时间，不然一直做不完
    with pytest.raises(OwnerStepLate):
        steps.run("two", partial(slow, "two"))
    assert asked == ["one", "two", "one"], "刚为一个慢用户等过，先让给别人"
    clock[0] += 5 * 0.3 + 0.01
    with pytest.raises(OwnerStepLate):
        steps.run("one", partial(slow, "one"))
    steps.run("two", partial(slow, "two"))
    assert asked == ["one", "two", "one", "two"], "轮到下一个，刚等过的那件事不能老占着"
    clock[0] += 700
    steps._returned.put("new")
    assert not steps.late("new") and set(steps._slow) == {"new"}, "很久没再轮到的不再记着"
    steps.close()


def test_the_return_of_a_person_does_not_wait_for_the_folders_of_others():
    folder, others, steps = Event(), Event(), None
    steps = OwnerSteps(lambda _thread: lambda: others.wait(20))  # 旧线程收尾时要动别人的目录，那边也不响应
    with pytest.raises(OwnerStepLate):
        steps.run("slow", lambda: folder.wait(20))
    folder.set()
    _back(steps, "slow")
    assert steps.run("slow", lambda: "planned") == "planned"
    others.set()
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


def test_a_slow_folder_is_planned_although_another_one_never_answers(case):
    ready = case.b.ready_thread_ids
    case.b.ready_thread_ids = lambda **options: Event().wait(0.2) or ready(**options)
    case.c.folder.clear()
    _turns(case.host, lambda: case.asked.count("c") and ("b", "round") in case.delivered)


def test_what_the_last_process_left_is_checked_before_his_first_plan(case, monkeypatch):
    b, checked = case.b, []

    def check(agent):
        if agent is b.runtime.agent:
            checked.append(case.asked.count("b"))
            if len(checked) == 1:
                raise BlockingIOError("synthetic: 账本正忙")

    monkeypatch.setattr(loops, "_check_what_the_last_process_left", check)
    _turns(case.host, lambda: len(checked) == 1 and ("c", "round") in case.delivered)
    assert ("b", "round") not in case.delivered, "没核对成就不能领旧唤醒"
    case.host._owner_next_check_at.clear()
    _turns(case.host, lambda: ("b", "round") in case.delivered)
    b.due.append("next")
    case.host._owner_next_check_at.clear()
    _turns(case.host, lambda: ("b", "next") in case.delivered)
    assert checked == [0, 0], "核对成了就不再重复"


def test_a_late_look_at_the_memory_of_a_person_submits_nothing(monkeypatch):
    folder, submitted, candidate = Event(), [], NS()
    deferred = []
    host = NS(_base_agent=NS(config=NS()), _curator_tokens={id(candidate): ("key", 1)},
              _registry=NS(defer_curator=lambda *row: deferred.append(row)))
    monkeypatch.setattr(loops, "_curator_candidate_is_admitted", lambda *_a, **_k: folder.wait(20))
    monkeypatch.setattr(loops, "_submit_curator_candidate", lambda *_a, **_k: submitted.append(1))
    def look():
        return loops._submit_due_curators(host, [("agent", candidate)], 1, set(), None)
    look()
    folder.set()
    _back(loops._owner_steps(host), ("curator", loops._curator_candidate_dedup_key(candidate)))
    assert submitted == [] and len(deferred) == 1, "工位已经让给别人，迟到的一步不能再占一个"
    look()
    assert submitted == [1]
    loops._owner_steps(host).close()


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
    host, folder, refused, steps = case.host, Event(), [], loops._owner_steps(case.host)

    def scope_of(key):
        host._planner_sqlite_scope(key)
        return host._owner_planner_sqlite_scopes[key]

    def hanging():
        assert folder.wait(20)
        with pytest.raises(OwnerStepOver):
            scope_of("slow")
        refused.append(1)

    first = steps.run("x", lambda: scope_of("other"))
    with pytest.raises(OwnerStepLate):
        steps.run("slow", hanging)
    second = steps.run("x", lambda: scope_of("other"))
    assert second is not first and second.thread is not first.thread and not first.closed

    folder.set()
    first.thread.join(20)
    assert first.closed and refused == [1]
    assert host._owner_planner_sqlite_scopes == {"other": second} and not second.closed
    host._drop_owner_planner_scope("other")
    assert second.closed
