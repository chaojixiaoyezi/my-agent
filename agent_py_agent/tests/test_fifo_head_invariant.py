"""S1-2：FIFO 队头不变量。

醒来后在锁下确认自己是队头才进入；唤醒只来自队头移交与取消，其余唤醒清零后按原 deadline 重等。
随机交错（含取消判断被屏蔽的等待者、早到与晚到的取消）的性质测试默认跑 1 万轮，互斥与到达顺序都不得违例。
"""
from __future__ import annotations

import os
import random
import threading
import time
from pathlib import Path

import pytest

from agent_py_agent.agent.concurrency.interrupt import set_interrupt
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred

# 性质测试轮数；门禁要求 1 万轮，可用环境变量临时调小做排查。
_ROUNDS = int(os.environ.get("MY_AGENT_FIFO_PROPERTY_ROUNDS") or 10_000)
_KEY = (Path("/s12/owners/a/local.db"), "ordinary")


def _refusal():
    return RuntimeDatabaseDeferred("sqlite_connection_capacity_database",
                                   effect_scope="database_connection_admission", effect_outcome="not_started")


@pytest.fixture
def mask(monkeypatch):
    """按线程屏蔽取消判断，模拟“唤醒照常、取消判断被屏蔽”的上下文（例如收尾屏蔽）。"""
    real = sqlite_pool.check_read_cancelled
    local = threading.local()

    def check():
        if not getattr(local, "on", False):
            real()

    monkeypatch.setattr(sqlite_pool, "check_read_cancelled", check)
    return local


def _wait(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("fifo round stalled")
        time.sleep(0.0002)


def _round(rng, mask):
    ledger = sqlite_pool._CapacityLedger()
    count = rng.randint(2, 5)
    plan = [{"masked": rng.random() < 0.5, "hold": rng.random() * 0.0002} for _ in range(count)]
    lock, release_head = threading.Lock(), threading.Event()
    state = {"inside": 0, "entered": [], "left": {}, "overlaps": []}

    def worker(index):
        mask.on = plan[index]["masked"]
        try:
            with ledger.fifo_turn(_KEY, time.monotonic() + 10, _refusal(), cancellable=True):
                with lock:
                    if state["inside"]:
                        state["overlaps"].append((index, list(state["entered"])))
                    state["inside"] += 1
                    state["entered"].append(index)
                if index == 0:
                    release_head.wait(10)
                else:
                    time.sleep(plan[index]["hold"])
                with lock:
                    state["inside"] -= 1
        except (InterruptedError, RuntimeDatabaseDeferred) as error:
            state["left"][index] = type(error).__name__
        finally:
            mask.on = False

    threads = []
    for index in range(count):
        thread = threading.Thread(target=worker, args=(index,), name=f"fifo-{index}")
        thread.start()
        threads.append(thread)
        # 逐个确认入队，到达顺序就是线程编号。
        _wait(lambda: len(ledger.waiters.get(_KEY, ())) == index + 1)
    cancelled = {index for index in range(1, count) if rng.random() < 0.4}
    early = {index for index in cancelled if rng.random() < 0.5}
    try:
        for index in sorted(early):
            set_interrupt(True, thread_id=threads[index].ident)
        if early:
            time.sleep(rng.random() * 0.0005)
        release_head.set()
        for index in sorted(cancelled - early):
            set_interrupt(True, thread_id=threads[index].ident)
        for thread in threads:
            thread.join(10)
    finally:
        release_head.set()
        for index in cancelled:
            set_interrupt(False, thread_id=threads[index].ident)
    stuck = [thread.name for thread in threads if thread.is_alive()]
    return plan, cancelled, state, stuck, dict(ledger.waiters)


def _violations(plan, cancelled, state, stuck, waiters):
    found = []
    if state["overlaps"]:
        found.append(("overlap", state["overlaps"]))
    if state["entered"] != sorted(state["entered"]):
        found.append(("out_of_order", state["entered"]))
    if stuck or waiters:
        found.append(("stuck", stuck, waiters))
    for index, row in enumerate(plan):
        entered, left = index in state["entered"], state["left"].get(index)
        if entered == bool(left):
            found.append(("enter_xor_leave", index, entered, left))
        # 未取消或取消判断被屏蔽的等待者必须按序进入；只有能看见取消的等待者可以离开，且只能因中断离开。
        if left and (index not in cancelled or row["masked"] or left != "InterruptedError"):
            found.append(("wrong_exit", index, left))
    return found


def test_fifo_property_random_interleavings_never_violate_the_head(mask):
    rng = random.Random(0x5E12)
    failures = []
    for number in range(_ROUNDS):
        result = _round(rng, mask)
        if found := _violations(*result):
            failures.append((number, found))
            if len(failures) >= 5:
                break
    assert not failures, failures


def test_spurious_wake_of_a_non_head_waiter_waits_for_the_handoff():
    ledger = sqlite_pool._CapacityLedger()
    events, head_in, release_head = [], threading.Event(), threading.Event()

    def head():
        with ledger.fifo_turn(_KEY, time.monotonic() + 10, _refusal()):
            events.append("head-enter")
            head_in.set()
            release_head.wait(10)
            events.append("head-exit")

    def waiter():
        with ledger.fifo_turn(_KEY, time.monotonic() + 10, _refusal()):
            events.append("waiter-enter")

    first = threading.Thread(target=head)
    first.start()
    assert head_in.wait(10)
    second = threading.Thread(target=waiter)
    second.start()
    _wait(lambda: len(ledger.waiters.get(_KEY, ())) == 2)
    ledger.waiters[_KEY][1][0].set()
    second.join(0.2)
    assert second.is_alive() and events == ["head-enter"]
    release_head.set()
    first.join(10)
    second.join(10)
    assert events == ["head-enter", "head-exit", "waiter-enter"]
    assert _KEY not in ledger.waiters


def test_non_head_waiter_still_refuses_at_its_original_deadline():
    ledger = sqlite_pool._CapacityLedger()
    head_in, release_head, outcome = threading.Event(), threading.Event(), []

    def head():
        with ledger.fifo_turn(_KEY, time.monotonic() + 10, _refusal()):
            head_in.set()
            release_head.wait(10)

    def waiter():
        started = time.monotonic()
        try:
            with ledger.fifo_turn(_KEY, started + 0.3, _refusal()):
                outcome.append("entered")
        except RuntimeDatabaseDeferred as refusal:
            outcome.append((refusal.reason, round(time.monotonic() - started, 1)))

    first = threading.Thread(target=head)
    first.start()
    assert head_in.wait(10)
    second = threading.Thread(target=waiter)
    second.start()
    _wait(lambda: len(ledger.waiters.get(_KEY, ())) == 2)
    # 中途的非队头唤醒不会重置期限。
    time.sleep(0.15)
    ledger.waiters[_KEY][1][0].set()
    second.join(10)
    release_head.set()
    first.join(10)
    assert outcome == [("sqlite_connection_capacity_database", 0.3)]
