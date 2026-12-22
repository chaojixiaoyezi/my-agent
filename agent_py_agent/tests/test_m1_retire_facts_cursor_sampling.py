"""退役取证与终态游标分别打开不同的库；只拖慢它们共用的 FD 校准。"""
from __future__ import annotations

import json
import threading
import time
from collections import OrderedDict
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery
from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.gateway_parts import io as gateway_io
from agent_py_agent.agent.gateway_parts import owner_retention, recovery, recovery_pending_index
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
from agent_py_agent.agent.io import readonly_sqlite, sqlite_pool
from agent_py_agent.agent.io.readonly_sqlite import ProjectionReadUnavailableError
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository


@pytest.fixture
def ledger(monkeypatch):
    registry, ledger = sqlite_pool._Registry(), sqlite_pool._CapacityLedger()
    monkeypatch.setattr(sqlite_pool, "_REGISTRY", registry)
    monkeypatch.setattr(sqlite_pool, "_CAPACITY", ledger)
    monkeypatch.setattr(sqlite_pool, "_fd_soft_limit", lambda: 100_000)
    monkeypatch.setattr(sqlite_pool, "_open_fds", lambda: [0, 1, 2])
    try:
        yield ledger
    finally:
        registry.retire_idle(float("inf"))
        assert not ledger.pending_fd and not ledger.live_fd and not ledger.waiters


def _wait_for_sample(entered):
    until = time.monotonic() + 3
    while not entered and time.monotonic() < until:
        time.sleep(0.001)
    assert entered


@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/fixture"])
@pytest.mark.parametrize("holder", ["facts", "cursor"])
def test_other_slice_defers_before_slow_fd_count_returns(tmp_path, monkeypatch, ledger, owner, holder):
    home = tmp_path / "owners" / owner
    RuntimeRepository(home / "runtime.db", instance_id="synthetic")
    key = ("local", "main", "main") if owner == "local/main" else ("feishu", "user", "fixture")
    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=home))
    candidate = owner_retention._OwnerIdleObservation(None, key, key, agent, agent, 0, 1, False)
    kept = OrderedDict()

    def verify():
        return owner_retention._verify_owner_retirement([candidate], kept)[0]

    assert verify() == [candidate]
    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    index = RecoveryPendingIndex(paths.root)
    # 已有写前登记但松散原件不在；首键按原语义核销，第二个键必须留给下一拍。
    for name in ("a-first", "b-next"):
        index.begin("terminal", name)

    page, outcomes = {}, {}
    entered, waiter_returned = threading.Event(), threading.Event()
    samples, attempts, errors, order = [], [], [], []
    reserve, work_state = ledger.reserve, RecoveryPendingIndex.terminal_work_state
    waiter = "cursor" if holder == "facts" else "facts"
    # CI's cursor checkpoint spends a separate 10 ms after the 200 ms page.
    # Pay only the sampler's logical budget; machine scheduling cannot spend either slice.
    start = time.monotonic()
    local = threading.local()

    def now():
        return getattr(local, "now", start)

    clock = SimpleNamespace(monotonic=now, time=time.time, time_ns=time.time_ns,
                            monotonic_ns=time.monotonic_ns, sleep=time.sleep)
    for module in (json_io, gateway_io, owner_retention, owner_wake_discovery,
                   recovery, recovery_pending_index, readonly_sqlite):
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(sqlite_pool, "_now", now)

    def note_waiter_return():
        order.append(("waiter_returned", now()))
        waiter_returned.set()

    def observe(ticket, *args):
        assert ticket.ledger is ledger
        reason = reserve(ticket, *args)
        attempts.append((ticket.database, reason, ticket.state))
        return reason

    def slow_count():
        assert ledger.sampling.locked() and not ledger.lock.locked()
        deadline = sqlite_pool._CHECKOUT_POLICY.fd_sample_deadline
        assert deadline > now()
        samples.append(deadline)
        assert len(samples) == 1
        entered.set()
        waiter_returned.wait()
        local.now = deadline
        order.append(("sample_returns", now()))
        return [0, 1, 2]

    def facts():
        try:
            if holder == "cursor":
                assert entered.wait(3)
            outcomes["facts"] = verify()
            if waiter == "facts":
                note_waiter_return()
        except BaseException as error:
            errors.append(error)
        finally:
            if waiter == "facts":
                waiter_returned.set()

    # 只在真实游标读的入口制造过期样本。候选读取和确认写入不注入竞争。
    worker = threading.Thread(target=facts)

    def at_cursor(current):
        ledger.fd_sample = None
        if owner != "local/main":
            # 仍在有效期，但距软限很近，必须按请求时刻发起第二次校准。
            ledger.fd_sample = (now() - 0.01, 99_930, ledger.live_fd)
        monkeypatch.setattr(ledger, "reserve", observe)
        monkeypatch.setattr(sqlite_pool, "_open_fds", slow_count)
        worker.start()
        if holder == "facts":
            assert entered.wait(3)
        return work_state(current)

    monkeypatch.setattr(RecoveryPendingIndex, "terminal_work_state", at_cursor)
    try:
        result = recovery.repair_gateway_terminal_projections(
            paths, agent=None, limit=1, slice_ms=200, page_report=page,
        )
        if waiter == "cursor":
            note_waiter_return()
    finally:
        waiter_returned.set()
        if worker.ident is not None:
            worker.join(5)
    assert not worker.is_alive() and not errors, errors
    assert {row[0] for row in attempts} == {home / "runtime.db", index.path}
    holder_budget_ms = 200 if holder == "cursor" else owner_retention.STORAGE_LANE_SLICE_MS
    assert samples == [start + holder_budget_ms / 1000]
    assert order == [("waiter_returned", start), ("sample_returns", samples[0])]
    assert [row[1:] for row in attempts] == [("fd_sampling_busy", ""), ("fd_sampling_deadline", "")]
    assert not ledger.sampling.locked() and not ledger.waiters
    assert not outcomes["facts"] and not kept
    assert result == (0, []) and page["selected"] == 1 and page["scan_pending"]
    cursor = paths.root / "projection_state" / "terminal_cursor.json"
    saved = json.loads(cursor.read_text())
    assert saved["last_name"] == "a-first.json" and not saved["caught_up"] and saved["settlement_pending"]

    monkeypatch.setattr(RecoveryPendingIndex, "terminal_work_state", work_state)
    monkeypatch.setattr(sqlite_pool, "_open_fds", lambda: [0, 1, 2])
    monkeypatch.setattr(recovery, "_TERMINAL_VISIT_PROGRESS", OrderedDict())
    assert verify() == [candidate]
    assert [key for key, _ in RecoveryPendingIndex(paths.root).page("terminal")] == ["b-next"]
    assert recovery.repair_gateway_terminal_projections(paths, agent=None, limit=1, slice_ms=500) == (0, [])
    assert RecoveryPendingIndex(paths.root).page("terminal") == ()


def test_near_limit_requires_fresh_count_and_keeps_reserve(tmp_path, monkeypatch, ledger):
    index = RecoveryPendingIndex(tmp_path)
    with index.connect():
        pass
    monkeypatch.setattr(sqlite_pool, "_fd_soft_limit", lambda: 1000)
    monkeypatch.setattr(sqlite_pool, "_open_fds", lambda: range(999))
    monkeypatch.setattr(sqlite_pool, "FD_SAMPLE_INTERVAL_SECONDS", 60)
    ledger.fd_sample = (time.monotonic() - 1, 930, 0)
    reader = RecoveryPendingIndex(tmp_path, deadline=time.monotonic() + 1, blocking=False)
    with pytest.raises(ProjectionReadUnavailableError) as refused:
        reader.terminal_work_state()
    assert refused.value.reason == "fd_reserve_exhausted" and ledger.fd_sample[1] == 999
    assert not ledger.pending_fd and not ledger.waiters
    monkeypatch.setattr(sqlite_pool, "_open_fds", lambda: [0, 1, 2])
    assert index.terminal_work_state() == (True, 0)


def test_failed_count_unwinds_sampler_and_slice(tmp_path, monkeypatch, ledger):
    index = RecoveryPendingIndex(tmp_path)
    with index.connect():
        pass
    ledger.fd_sample = None

    def unavailable():
        raise OSError("synthetic sample failure")

    monkeypatch.setattr(sqlite_pool, "_open_fds", unavailable)
    with pytest.raises(ProjectionReadUnavailableError):
        RecoveryPendingIndex(tmp_path, deadline=time.monotonic() + 1).terminal_work_state()
    assert not ledger.sampling.locked() and not ledger.pending_fd
    assert getattr(sqlite_pool._CHECKOUT_POLICY, "fd_sample_deadline", None) is None
    monkeypatch.setattr(sqlite_pool, "_open_fds", lambda: [0, 1, 2])
    assert index.terminal_work_state() == (True, 0)


def test_unbounded_read_still_waits_for_one_fresh_sample(tmp_path, monkeypatch, ledger):
    index = RecoveryPendingIndex(tmp_path)
    with index.connect():
        pass
    ledger.fd_sample = None
    calls = []

    def count():
        calls.append(time.monotonic())
        time.sleep(0.1)
        return [0, 1, 2]

    monkeypatch.setattr(sqlite_pool, "_open_fds", count)
    sampler = threading.Thread(target=ledger.calibrate, args=(0,))
    sampler.start()
    try:
        _wait_for_sample(calls)
        assert index.terminal_work_state() == (True, 0)
    finally:
        sampler.join(3)
    assert not sampler.is_alive() and len(calls) == 1
