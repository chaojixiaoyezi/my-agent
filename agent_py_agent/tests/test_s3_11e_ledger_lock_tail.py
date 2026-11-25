"""S3-11e：容量账本锁的尾延迟——锁内不分配、唤醒与队头移交在放锁之后、锁内 CPU 时长按采样公布。

锁定：
- 计数键在票据构造时（锁外）算好：账本里存的就是票据上的同一键对象；归还按构造时的键扣减；库对象的首次哈希在锁外
  （3.14 起元组缓存哈希，锁内查表完全不再调用库对象的 __hash__）。
- sqlite_cache_has_room 的 _absolute() 与所得 Path 的首次哈希都在取账本锁之前。
- 归还在放锁之后才 notify 等待者；推进序号时账本锁正被别人占着，等待者也不会漏掉唤醒；并发登记与推进不丢唤醒。
- FIFO 队头移交在放锁之后置位，进入顺序就是排队顺序，不越过队头。
- /status 的 health.sqlite 在 ledger_hold 旁公布 ledger_hold_cpu（reserve / release 两个标签，每种操作按 1/N 采样）；
  锁内让出 CPU 只抬高墙钟时长，不抬高 CPU 时长。
"""
from __future__ import annotations

import random
import threading
import time
from pathlib import Path

import pytest

from agent_py_agent.agent.gateway_parts import status_health
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.observability import health_metrics
from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred

_WAIT = 2.0


# 函数用途: 探测解释器是否缓存元组哈希（3.14 起缓存）：缓存时锁内查表不会再调用元素的 __hash__。
def _tuple_hash_is_cached() -> bool:
    calls = []

    class _Counted:
        def __hash__(self):
            calls.append(1)
            return 1

    key = (_Counted(),)
    hash(key)
    hash(key)
    return len(calls) == 1


_TUPLE_HASH_CACHED = _tuple_hash_is_cached()


# 函数用途: 独立账本；FD 软限放宽；等待上限放宽到 _WAIT，便于区分"被唤醒"与"到期返回"。
@pytest.fixture(autouse=True)
def ledger(monkeypatch):
    fresh = sqlite_pool._CapacityLedger()
    monkeypatch.setattr(sqlite_pool, "_CAPACITY", fresh)
    monkeypatch.setattr(sqlite_pool, "_fd_soft_limit", lambda: 100_000)
    monkeypatch.setattr(sqlite_pool, "SQLITE_POOLED_CAPACITY_WAIT_SECONDS", _WAIT)
    return fresh


# 函数用途: 本用例专用的墙钟与 CPU 持锁直方图，计数不受其他用例影响。
@pytest.fixture
def hold_histograms(monkeypatch):
    wall = health_metrics.ShardedHistogram("test_s3_11e_ledger_hold")
    cpu = health_metrics.ShardedHistogram("test_s3_11e_ledger_hold_cpu")
    monkeypatch.setattr(health_metrics, "SQLITE_LEDGER_HOLD", wall)
    monkeypatch.setattr(health_metrics, "SQLITE_LEDGER_HOLD_CPU", cpu)
    return wall, cpu


# 函数用途: 在守护线程里运行 target，返回 (线程, 结果盒)；结果盒记返回值或异常与耗时。
def _in_thread(target):
    box = {}

    def run():
        started = time.monotonic()
        try:
            box["value"] = target()
        except BaseException as error:  # noqa: BLE001 - 交给主线程断言
            box["error"] = error
        box["elapsed"] = time.monotonic() - started

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, box


# 函数用途: 轮询等到 predicate 为真，超时即断言失败。
def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.001)


# 函数用途: 构造一次每库容量拒绝，供 FIFO 等待用例作为排队原因。
def _refusal():
    return RuntimeDatabaseDeferred("sqlite_connection_capacity_database",
                                   effect_scope="database_connection_admission", effect_outcome="not_started")


# 类用途: 库对象替身：每次被哈希时记下当时账本锁是否被持有（单线程用例里即本线程是否在锁内）。
class _HashProbe:
    def __init__(self, ledger):
        self.ledger, self.locked = ledger, []

    def __hash__(self):
        self.locked.append(self.ledger.lock.locked())
        return 0x5311E

    def __eq__(self, other):
        return self is other


# 类用途: 包住等待格里的条件变量，记下 notify_all 时账本锁是否被持有；其余属性转给原条件变量。
class _NotifyProbe:
    def __init__(self, condition, ledger):
        self._condition, self._ledger, self.locked = condition, ledger, []

    def notify_all(self):
        self.locked.append(self._ledger.lock.locked())
        self._condition.notify_all()

    def __getattr__(self, name):
        return getattr(self._condition, name)


# (1) 账本里存的计数键就是票据构造时算好的同一对象（锁内没有另拼元组）。
def test_counter_keys_are_the_tickets_precomputed_objects(ledger):
    source = object()
    ticket = sqlite_pool.reserve_connection("postgres", "pg-main", fds=0, source=source,
                                            db_limit=4, process_limit=4, source_limit=4)
    for counter, key in ((ledger.by_type, ticket.type_key), (ledger.by_db, ticket.db_key),
                         (ledger.by_source, ticket.source_key)):
        stored = [candidate for candidate in counter if candidate == key]
        assert len(stored) == 1 and stored[0] is key, (counter, key)
    assert ticket.db_key == ("postgres", "pg-main", "ordinary") and ticket.source_key == (source, "ordinary")
    ticket.release()
    assert not ledger.by_type and not ledger.by_db and not ledger.by_source


# (2) 归还按构造时的键扣减，不在锁内按字段重新拼键（这里构造后改动字段，按字段拼键会扣错格）。
def test_release_uses_the_keys_computed_at_construction(tmp_path, ledger):
    ticket = sqlite_pool.reserve_sqlite_connection(tmp_path / "keys.sqlite", fds=0)
    ticket.lane = "renewal"
    ticket.release()
    assert not ledger.by_type and not ledger.by_db, (dict(ledger.by_type), dict(ledger.by_db))


# (3) 库对象的首次哈希（真实 Path 要解析并格式化路径）发生在账本锁外；元组缓存哈希时锁内完全不再哈希它。
def test_first_hash_of_the_database_happens_outside_the_lock(ledger):
    database = _HashProbe(ledger)
    sqlite_pool.reserve_connection("sqlite", database, fds=0, db_limit=4, process_limit=4).release()
    assert database.locked and database.locked[0] is False, database.locked
    if _TUPLE_HASH_CACHED:
        assert not any(database.locked), database.locked


# (4) sqlite_cache_has_room 先在锁外求绝对路径并哈希一次，锁内只读计数。
def test_cache_room_resolves_the_path_before_taking_the_lock(tmp_path, monkeypatch, ledger):
    seen = []
    real_absolute = sqlite_pool._absolute

    class _ProbePath(type(Path())):
        def __hash__(self):
            seen.append(("hash", ledger.lock.locked()))
            return super().__hash__()

    def absolute(path):
        seen.append(("absolute", ledger.lock.locked()))
        return _ProbePath(real_absolute(path))

    monkeypatch.setattr(sqlite_pool, "_absolute", absolute)
    assert sqlite_pool.sqlite_cache_has_room(tmp_path / "room.sqlite")
    assert seen[:2] == [("absolute", False), ("hash", False)], seen


# (5) 归还唤醒等该库的等待者：notify 在放开账本锁之后，等待者及时返回。
def test_release_notifies_waiters_after_dropping_the_ledger_lock(tmp_path, ledger):
    database = sqlite_pool._absolute(tmp_path / "wake.sqlite")
    holder = sqlite_pool.reserve_sqlite_connection(database, fds=0)
    snapshot = ledger.progress(database)
    waiter, box = _in_thread(lambda: ledger.wait_for_progress((database, snapshot), _WAIT))
    _wait_for(lambda: database in ledger.wakeups)
    slot = ledger.wakeups[database]
    probe = slot[0] = _NotifyProbe(slot[0], ledger)
    time.sleep(0.02)
    holder.release()
    waiter.join(_WAIT * 2)
    assert box.get("value") is True and box["elapsed"] < _WAIT / 2, box
    assert probe.locked == [False]
    assert database not in ledger.wakeups


# (6) 推进序号那一刻账本锁正被别人占着：推进完成后等待者仍被唤醒，而不是睡到期限（不漏唤醒，推进先于 notify）。
@pytest.mark.parametrize("operation", ["note_progress", "release"])
def test_progress_behind_a_busy_ledger_lock_still_wakes_the_waiter(tmp_path, ledger, operation):
    database = sqlite_pool._absolute(tmp_path / "busy.sqlite")
    holder = sqlite_pool.reserve_sqlite_connection(database, fds=0)
    snapshot = ledger.progress(database)
    waiter, box = _in_thread(lambda: ledger.wait_for_progress((database, snapshot), _WAIT))
    _wait_for(lambda: database in ledger.wakeups)
    time.sleep(0.05)
    with ledger.lock:
        notifier, done = _in_thread(
            (lambda: ledger.note_progress(database)) if operation == "note_progress" else holder.release)
        time.sleep(0.1)
    notifier.join(_WAIT)
    waiter.join(_WAIT * 2)
    assert "error" not in done, done
    assert box.get("value") is True and box["elapsed"] < _WAIT / 2, box
    if operation == "note_progress":
        holder.release()


# (7) 入睡前已有相关进展就立即返回，不登记等待格。
def test_progress_before_sleeping_returns_at_once(tmp_path, ledger):
    database = sqlite_pool._absolute(tmp_path / "early.sqlite")
    snapshot = ledger.progress(database)
    ledger.note_progress(database)
    started = time.monotonic()
    assert ledger.wait_for_progress((database, snapshot), _WAIT) is True
    assert time.monotonic() - started < _WAIT / 4 and not ledger.wakeups


# (8) 并发登记与推进：每轮所有等待者先取快照，再与一次进展通知随机交错；每个等待者都及时醒来（不丢唤醒）。
def test_concurrent_registration_and_progress_never_lose_a_wakeup(tmp_path, ledger):
    database = sqlite_pool._absolute(tmp_path / "race.sqlite")
    rounds, count = 25, 8
    barrier = threading.Barrier(count + 1, timeout=_WAIT * 3)
    slow = []

    def waiter(index):
        scope = database if index % 2 else sqlite_pool._ANY_DATABASE
        try:
            for _ in range(rounds):
                snapshot = ledger.progress(database)
                barrier.wait()
                started = time.monotonic()
                moved = ledger.wait_for_progress((scope, snapshot), _WAIT)
                if not moved or time.monotonic() - started > _WAIT / 2:
                    slow.append((index, moved, round(time.monotonic() - started, 3)))
                barrier.wait()
        except threading.BrokenBarrierError:
            return

    rng = random.Random(0x311E)
    threads = [threading.Thread(target=waiter, args=(index,), daemon=True) for index in range(count)]
    for thread in threads:
        thread.start()
    try:
        for _ in range(rounds):
            barrier.wait()
            time.sleep(rng.random() * 0.002)
            ledger.note_progress(database)
            barrier.wait()
            if slow:
                break
    finally:
        barrier.abort()
        for thread in threads:
            thread.join(_WAIT * 2)
    assert not slow, slow
    assert not ledger.wakeups


# (9) FIFO 队头移交在放锁之后置位，后来者按排队顺序依次进入，没有越过队头。
def test_fifo_handoff_is_signalled_after_the_lock_and_keeps_the_order(ledger):
    key = (Path("/s3-11e/fifo.sqlite"), "ordinary")
    entered, head_in, release_head = [], threading.Event(), threading.Event()
    signalled = []

    def head():
        with ledger.fifo_turn(key, time.monotonic() + _WAIT, _refusal()):
            entered.append(0)
            head_in.set()
            release_head.wait(_WAIT)

    def follower(index):
        try:
            with ledger.fifo_turn(key, time.monotonic() + _WAIT, _refusal()):
                entered.append(index)
                time.sleep(0.005)
        except RuntimeDatabaseDeferred:
            entered.append(("refused", index))

    threads = [threading.Thread(target=head, daemon=True)]
    threads[0].start()
    assert head_in.wait(_WAIT)
    for index in (1, 2, 3):
        thread = threading.Thread(target=follower, args=(index,), daemon=True)
        thread.start()
        threads.append(thread)
        _wait_for(lambda index=index: len(ledger.waiters.get(key, ())) == index + 1)
    for ready, _reason in list(ledger.waiters[key])[1:]:
        real_set = ready.set

        def recording_set(real_set=real_set):
            signalled.append(ledger.lock.locked())
            real_set()

        ready.set = recording_set
    release_head.set()
    for thread in threads:
        thread.join(_WAIT * 2)
    assert entered == [0, 1, 2, 3], entered
    assert signalled == [False, False, False], signalled
    assert key not in ledger.waiters


# (10) 多线程争用少数库（每库上限 1，必然排队等待）：全部及时准入，结束后账本计数、等待格与队列都归零。
def test_contended_reservations_all_complete_and_leave_the_ledger_balanced(tmp_path, monkeypatch, ledger):
    monkeypatch.setattr(sqlite_pool, "SQLITE_CONNECTIONS_PER_DB_COUNT", 1)
    paths = [tmp_path / f"contended-{index}.sqlite" for index in range(2)]
    stop, errors, done = threading.Event(), [], []

    def worker(index):
        path = paths[index % len(paths)]
        for _ in range(40):
            if stop.is_set():
                return
            try:
                ticket = sqlite_pool.reserve_sqlite_connection_waiting(path, wait_seconds=_WAIT)
            except RuntimeDatabaseDeferred as error:
                errors.append(error.reason)
                continue
            time.sleep(0.0002)
            ticket.release()
        done.append(index)

    threads = [threading.Thread(target=worker, args=(index,), daemon=True) for index in range(6)]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + 20
    try:
        for thread in threads:
            thread.join(max(0.0, deadline - time.monotonic()))
    finally:
        stop.set()
        for thread in threads:
            thread.join(_WAIT * 2)
    assert sorted(done) == list(range(6)) and not errors, (done, errors)
    assert not ledger.by_type and not ledger.by_db and not ledger.wakeups and not ledger.waiters


# (11) /status 的 health.sqlite 在 ledger_hold 旁公布 ledger_hold_cpu：两种操作各按 1/N 采样，墙钟语义不变（每次都记）。
def test_cpu_hold_is_published_beside_the_wall_hold(tmp_path, hold_histograms):
    every = sqlite_pool._LEDGER_CPU_SAMPLE_EVERY_COUNT
    assert every > 1
    for _ in range(2 * every):
        sqlite_pool.reserve_sqlite_connection(tmp_path / "sampled.sqlite", fds=0).release()
    published = status_health._sqlite_summary()
    for operation in ("reserve", "release"):
        assert published["ledger_hold"][operation]["count"] == 2 * every
        assert published["ledger_hold_cpu"][operation]["count"] == 2, published["ledger_hold_cpu"]
        assert published["ledger_hold_cpu"][operation]["p99_ms"] is not None
    assert set(published["ledger_hold_cpu"]) == {"reserve", "release"}


# (12) 持锁期间让出 CPU（等同于被抢占）：墙钟持锁时长随之变长，CPU 持锁时长不变——据此区分抢占与锁内工作。
def test_off_cpu_time_inside_the_lock_shows_in_the_wall_hold_only(tmp_path, monkeypatch, ledger, hold_histograms):
    monkeypatch.setattr(sqlite_pool, "_LEDGER_CPU_SAMPLE_EVERY_COUNT", 1)
    ledger.reserve_cpu_countdown = 1
    original = sqlite_pool._CapacityLedger._refusal

    def descheduled(self, *args, **kwargs):
        time.sleep(0.03)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(sqlite_pool._CapacityLedger, "_refusal", descheduled)
    sqlite_pool.reserve_sqlite_connection(tmp_path / "slept.sqlite", fds=0).release()
    published = status_health._sqlite_summary()
    assert published["ledger_hold"]["reserve"]["max_ms"] >= 25.0, published["ledger_hold"]
    assert published["ledger_hold_cpu"]["reserve"]["max_ms"] < 10.0, published["ledger_hold_cpu"]
