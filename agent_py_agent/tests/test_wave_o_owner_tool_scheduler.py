"""用确定性交错验证普通 TUI 与飞书共享工具调度额度。"""

import threading
from queue import Queue
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.tooling import owner_tool_scheduler as scheduler

_TIMEOUT = 10
_TUI = "local/main"
_FEISHU = "providers/feishu/users/ou_wave_o"


@pytest.fixture(autouse=True)
def _idle_scheduler():
    def wait_idle():
        with scheduler._DISPATCH_CONDITION:
            assert scheduler._DISPATCH_CONDITION.wait_for(lambda: not scheduler._GLOBAL_ACTIVE, _TIMEOUT)

    wait_idle()
    yield
    wait_idle()


class _Gate:
    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()

    def __call__(self):
        self.entered.set()
        assert self.release.wait(_TIMEOUT), "测试未释放在途工作"


def _owner(tmp_path, scope):
    return scheduler.OwnerToolScheduler.for_owner(tmp_path / "owners" / scope, 1, max_parallel_global=1)


def _submit(owner, call_id, invoke, *, priority="normal"):
    return owner.submit(scheduler.ToolWorkItem(call_id, invoke), priority=priority)


@pytest.mark.parametrize("backlog_size", [32, 4096])
def test_one_released_slot_inspects_only_constant_owner_count(tmp_path, monkeypatch, backlog_size):
    normal, first_waiter = _Gate(), _Gate()
    holder = _owner(tmp_path, _TUI)
    _submit(holder, "holder", normal)
    backlog = []
    owner_reads = set()
    reservations = []
    try:
        assert normal.entered.wait(_TIMEOUT)
        first = _owner(tmp_path, _FEISHU)
        backlog.append(_submit(first, "first", first_waiter))
        for index in range(backlog_size - 1):
            scope = f"providers/feishu/users/ou_wave_o_{index}"
            backlog.append(_submit(_owner(tmp_path, scope), str(index), lambda: None))

        owner_type = scheduler.OwnerToolScheduler
        read_attribute = owner_type.__getattribute__
        reserve_worker = owner_type._reserve_worker

        def count_owner_reads(owner, name):
            if name in {"_queue", "_active", "_control_active", "limit"}:
                owner_reads.add(owner)
            return read_attribute(owner, name)

        def count_reservation(owner, reserve):
            reservations.append((owner, reserve))
            return reserve_worker(owner, reserve)

        monkeypatch.setattr(owner_type, "__getattribute__", count_owner_reads)
        monkeypatch.setattr(owner_type, "_reserve_worker", count_reservation)
        normal.release.set()
        assert first_waiter.entered.wait(_TIMEOUT)
        with scheduler._DISPATCH_CONDITION:
            assert reservations == [(first, False)]
            assert owner_reads == {holder, first}
    finally:
        for future in backlog[1:]:
            future.cancel()
        normal.release.set()
        first_waiter.release.set()


def test_slot_handoff_notifies_only_the_releasing_and_selected_owners(tmp_path, monkeypatch):
    holder = _owner(tmp_path, _TUI)
    selected = _owner(tmp_path, _FEISHU)
    unrelated = _owner(tmp_path, "providers/feishu/users/ou_unrelated")
    occupied, next_worker = _Gate(), _Gate()
    held = _submit(holder, "holder", occupied)
    notified = []

    def watch(condition, scope):
        notify_all = condition.notify_all

        def notify():
            notified.append(scope)
            notify_all()

        monkeypatch.setattr(condition, "notify_all", notify)

    try:
        assert occupied.entered.wait(_TIMEOUT)
        next_work = _submit(selected, "selected", next_worker)
        unrelated_work = [
            _submit(unrelated, f"unrelated-{index}", lambda: None)
            for index in range(2 * unrelated.limit)
        ]
        conditions = {
            "holder": holder._condition,
            "selected": selected._condition,
            "unrelated": unrelated._condition,
            "global": scheduler._DISPATCH_CONDITION,
        }
        assert len(set(conditions.values())) == len(conditions)
        for scope, condition in conditions.items():
            watch(condition, scope)

        occupied.release.set()
        assert next_worker.entered.wait(_TIMEOUT)
        with scheduler._DISPATCH_CONDITION:
            assert len(unrelated._queue) == 2 * unrelated.limit
            assert set(notified) == {"holder", "selected"}
    finally:
        occupied.release.set()
        next_worker.release.set()

    for future in (held, next_work, *unrelated_work):
        future.result(_TIMEOUT)


@pytest.mark.parametrize("first_scope,second_scope", [(_TUI, _FEISHU), (_FEISHU, _TUI)])
def test_pending_owner_takes_turn_ahead_of_current_owner_backlog(tmp_path, first_scope, second_scope):
    first, second = _owner(tmp_path, first_scope), _owner(tmp_path, second_scope)
    occupied = _Gate()
    runs = Queue()

    def note(call_id):
        runs.put(call_id)
        return call_id

    initial = _submit(first, "initial", occupied)
    try:
        assert occupied.entered.wait(_TIMEOUT)
        first_next = _submit(first, "first-next", lambda: note("first-next"))
        first_last = _submit(first, "first-last", lambda: note("first-last"))
        second_next = _submit(second, "second-next", lambda: note("second-next"))
    finally:
        occupied.release.set()

    initial.result(_TIMEOUT)
    for future in (first_next, first_last, second_next):
        future.result(_TIMEOUT)
    assert [runs.get_nowait() for _ in range(3)] == ["second-next", "first-next", "first-last"]


@pytest.mark.parametrize("first_scope,second_scope", [(_TUI, _FEISHU), (_FEISHU, _TUI)])
def test_control_reserve_is_independent_and_cancelled_work_does_not_consume_it(tmp_path, first_scope, second_scope):
    first, second = _owner(tmp_path, first_scope), _owner(tmp_path, second_scope)
    normal, control_a, control_b, control_c = (_Gate() for _ in range(4))
    held = _submit(first, "held-normal", normal)
    try:
        assert normal.entered.wait(_TIMEOUT)
        pending_normal = _submit(second, "pending-normal", lambda: "normal")
        running_a = _submit(first, "control-a", control_a, priority="control")
        running_b = _submit(first, "control-b", control_b, priority="control")
        assert control_a.entered.wait(_TIMEOUT)
        assert control_b.entered.wait(_TIMEOUT)
        cancelled = _submit(first, "cancelled-control", lambda: pytest.fail("执行了已取消控制项"), priority="control")
        next_control = _submit(second, "control-c", control_c, priority="control")
        with scheduler._DISPATCH_CONDITION:
            assert scheduler._GLOBAL_ACTIVE == 3
            assert scheduler._GLOBAL_CONTROL_ACTIVE == 2
        assert not next_control.running()
        assert cancelled.cancel()
        control_a.release.set()
        assert control_c.entered.wait(_TIMEOUT)
        assert not pending_normal.done()
        assert not pending_normal.running()
    finally:
        for gate in (normal, control_a, control_b, control_c):
            gate.release.set()

    for future in (held, running_a, running_b, next_control):
        future.result(_TIMEOUT)
    assert cancelled.cancelled()
    assert pending_normal.result(_TIMEOUT) == "normal"


@pytest.mark.parametrize("failed_phase", ["construct", "start"])
def test_worker_startup_outside_condition_and_failure_releases_both_limits(tmp_path, monkeypatch, failed_phase):
    first = _owner(tmp_path, _TUI)
    second = _owner(tmp_path, _FEISHU)
    occupied = _Gate()
    failures = Queue()
    observed = Queue()
    error = RuntimeError(f"worker {failed_phase} failed")

    def observe(phase):
        observed.put((phase, scheduler._DISPATCH_CONDITION._is_owned()))
        if phase == failed_phase and not failures.empty():
            failures.get_nowait()
            raise error

    class ObservedThread(threading.Thread):
        def __init__(self, *args, **kwargs):
            observe("construct")
            super().__init__(*args, **kwargs)

        def start(self):
            observe("start")
            super().start()

    monkeypatch.setattr(scheduler, "threading", SimpleNamespace(
        Thread=ObservedThread,
        current_thread=threading.current_thread,
    ))
    held = _submit(first, "holder", occupied)
    try:
        assert occupied.entered.wait(_TIMEOUT)
        failed = _submit(second, "failed", lambda: pytest.fail("执行了未能启动的工作项"))
        following = _submit(first, "following", lambda: "continued")
        failures.put(error)
    finally:
        occupied.release.set()

    held.result(_TIMEOUT)
    with pytest.raises(RuntimeError) as raised:
        failed.result(_TIMEOUT)
    assert raised.value is error
    assert following.result(_TIMEOUT) == "continued"
    assert _submit(second, "recovered", lambda: "recovered").result(_TIMEOUT) == "recovered"

    phases = []
    while not observed.empty():
        phases.append(observed.get_nowait())
    assert phases == [
        ("construct", False), ("start", False),
        *([("construct", False)] if failed_phase == "construct" else [("construct", False), ("start", False)]),
        ("construct", False), ("start", False),
        ("construct", False), ("start", False),
    ]
