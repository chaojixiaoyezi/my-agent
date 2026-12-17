"""临时双渠道：只由已提交的投影跃迁唤醒等待户，通知不是证明或计时到期。"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent_py_agent.agent.gateway_parts import compact_operations
from agent_py_agent.agent.local_storage import LocalStore, records
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionReport
from agent_py_agent.agent.user_space import local_store_short_body as bodies
from agent_py_agent.agent.user_space import owner_maintenance as maintenance
from agent_py_agent.agent.user_space import storage_activation as activation
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.tests.test_storage_core_retire_budget import clock as clock
from agent_py_agent.tests.test_storage_enabled import MAIN, _finish, _seed
from agent_py_agent.tests.test_storage_enabled import home as home
from agent_py_agent.tests.test_storage_projection_bounds import _notes, _step

_PENDING = "LOCAL_STORE_PROJECTION_PENDING"
_USER = "providers/feishu/users/ou_projection"
_STATE = records._ProjectionState


def _ledger(home):
    with control.snapshot(home) as db:
        bookings = {row[0]: tuple(row[1:]) for row in db.execute(
            "SELECT owner,due,delay,proofs FROM owner_rechecks")}
        queue = [tuple(row) for row in db.execute("SELECT rowid,owner,proofs FROM queue ORDER BY rowid")]
        return bookings, queue


def _store(root, name="one"):
    store = LocalStore(root / f"workspace/runtime/workspaces/{name}/local_store/local.db")
    _notes(store, 0, 257)
    return store


def _state(store):
    with store._connection() as db:
        return records._projection_state(db)


def _waiting(home, clock, monkeypatch, feishu=False):
    base = home_paths(home)
    identity = OwnerIdentity.provider_user("feishu", "ou_projection") if feishu else None
    owner = _USER if feishu else MAIN
    root = home / "owners" / owner
    if feishu:
        assert ensure_owner_home(home, identity).home_dir == root
        _seed(root)
    store = _store(root)
    agent = SimpleNamespace(home_paths=base, config=SimpleNamespace(owner_maintenance_scan_interval_seconds=60))
    controller = loops._GatewayOwnerMaintenanceController(SimpleNamespace(agent=agent))
    runner = controller._storage_pass = activation.Activation(home)
    _finish(runner)
    for delay in (60, 120, 240, 480, 960, 1920):
        bookings, queue = _ledger(home)
        assert not queue and bookings[owner][:2] == (clock.now + delay, delay)
        clock.now += delay
        _finish(runner)
    assert _ledger(home) == ({owner: (clock.now + 3600, 3600, "{}")}, [])
    # 固定日维护中与本题无关的分支；保留真实库选择、续点、TTL 事务、维护回执及网关提交门。
    monkeypatch.setattr(maintenance, "apply_owner_retention", lambda *a, **kw: MemoryRetentionReport(True, ()))
    monkeypatch.setattr(maintenance, "_derived_refs", lambda *a: ())
    monkeypatch.setattr(maintenance, "retirement_due", lambda *a, **kw: False)
    monkeypatch.setattr(maintenance, "_advance_local_fts_projection", lambda *a: None)
    monkeypatch.setattr(maintenance, "_run_owner_event_slice", lambda *a, **kw: {})
    monkeypatch.setattr(maintenance, "_backfill_hung_runs", lambda *a, **kw: {})
    monkeypatch.setattr(maintenance, "_reclaim_text_vector_cache_orphans", lambda *a: (0, ""))
    monkeypatch.setattr(maintenance, "run_owner_storage_maintenance_slice", lambda *a, **kw: {
        "schema_generation": 1, "partial": False, "capacity_maintenance_deferred": True})
    monkeypatch.setattr(controller, "_maintain_egress_audit", lambda *a: None)
    monkeypatch.setattr(controller, "_advance_scoped_scheduler_history", lambda *a: None)
    monkeypatch.setattr(compact_operations, "idle_compact_maintenance_tick", lambda *a, **kw: None)

    def maintain():
        reports = []
        if identity is None:
            controller._maintain_base_owner(clock.now, reports, float("inf"))
        else:
            controller._run_scoped_owner(identity, clock.now, reports)
        report, = reports
        assert report.ran and report.apply_outcome == "applied"
        assert "projection_opened" not in json.dumps(report.to_dict())
        marker = maintenance._maintenance_marker(root / "data/maintenance.json", context="test")
        assert "projection_opened" not in json.dumps(marker)
        return report

    return SimpleNamespace(home=home, root=root, owner=owner, store=store, runner=runner,
                           controller=controller, maintain=maintain)


@pytest.mark.parametrize("feishu", [False, True])
@pytest.mark.parametrize("continuation", [False, True])
def test_hour_wait_ends_on_next_visit_after_commit(home, clock, monkeypatch, feishu, continuation):
    ctx = _waiting(home, clock, monkeypatch, feishu)
    original, empty = _ledger(home)
    old_wake = ctx.runner._wake
    if continuation:
        assert not ctx.maintain().carried
        assert _state(ctx.store) is _STATE.UNBUILT
        assert ctx.runner._wake is old_wake and _ledger(home) == (original, empty)
    else:
        assert _step(ctx.store)["phase"] == "scan"
    # 两库同拍开门也只能通知本户一次。
    sibling = _store(ctx.root, "other") if not continuation else None
    if sibling:
        assert _step(sibling)["phase"] == "scan"
    delivered = []
    gate = loops._commit_gateway_background
    notify = getattr(ctx.runner, "notify_projection", None)

    def trace_gate(*a, **kw):
        delivered.append(("enter", kw["watermark"]))
        result = gate(*a, **kw)
        delivered.append(("exit", kw["watermark"]))
        return result

    def observe(owner):
        path = ctx.root / "data/maintenance.json"
        delivered.append(("notify", owner, maintenance.CoreStateIO.maintenance.route(path).scoped,
                          _state(ctx.store)))
        return notify(owner)

    monkeypatch.setattr(loops, "_commit_gateway_background", trace_gate)
    monkeypatch.setattr(ctx.runner, "notify_projection", observe, raising=False)
    assert ctx.maintain().carried is continuation
    assert _state(ctx.store) is _STATE.VERIFIABLE
    if sibling:
        assert _state(sibling) is _STATE.VERIFIABLE
    bookings, queue = _ledger(home)
    assert bookings == original and [row[1:] for row in queue] == [(ctx.owner, "{}")]
    assert [item for item in delivered if item[0] == "notify"] == [
        ("notify", ctx.owner, False, _STATE.VERIFIABLE)]
    assert delivered.index(("exit", "retention")) < next(
        i for i, item in enumerate(delivered) if item[0] == "notify")
    assert not ctx.runner.idle and ctx.runner._wake is not old_wake
    assert ctx.maintain().carried  # 已开 → 已开，不再通知
    assert sum(item[0] == "notify" for item in delivered) == 1
    assert _ledger(home) == (bookings, queue)
    if continuation:
        ctx.controller._storage_pass = activation.Activation(home)  # 入队后重启，不带内存提示
    visits = Mock(wraps=activation._activate)
    monkeypatch.setattr(activation, "_activate", visits)
    ctx.controller._tick_storage()
    assert [call.args[0] for call in visits.call_args_list] == [ctx.root]
    assert visits.call_args.args[1] == {} and clock.now == bookings[ctx.owner][0] - 3600
    assert control.status(home, owner=ctx.owner)["domains"][bodies.state.LOCAL_STORE_SHORT_BODY.name]["reason"] != _PENDING


def test_three_states_two_checks_each_and_redirty_is_not_authority(home, clock, monkeypatch):
    ctx = _waiting(home, clock, monkeypatch)
    assert _step(ctx.store)["phase"] == "scan"
    _notes(ctx.store, 300, 385)
    checks, hints = [], []
    probe = records._projection_state
    notify = getattr(ctx.runner, "notify_projection", None)

    def observe(db):
        state = probe(db)
        checks.append((state, db.in_transaction))
        return state

    def send(owner):
        hints.append(owner)
        return notify(owner)

    with monkeypatch.context() as step:
        step.setattr(records, "_projection_state", observe)
        step.setattr(ctx.runner, "notify_projection", send, raising=False)
        for expected in (1, 1, 2):
            ctx.maintain()
            assert hints == [MAIN] * expected
    assert checks == [(state, True) for state in (_STATE.UNBUILT, _STATE.OVER_LIMIT,
        _STATE.OVER_LIMIT, _STATE.OVER_LIMIT, _STATE.OVER_LIMIT, _STATE.VERIFIABLE)]
    assert len(_ledger(home)[1]) == 1
    # 回调后的新一轮重建仍然关闭资格。原等待不会变成直接写入或放行。
    ctx.store.prune_derived_records(before=1, max_scan=1, protected_refs=())
    assert _state(ctx.store) is _STATE.UNBUILT
    ctx.controller._tick_storage()
    assert _ledger(home) == ({MAIN: (clock.now + 3600, 3600, "{}")}, [])
    assert control.status(home)["domains"][bodies.state.LOCAL_STORE_SHORT_BODY.name]["reason"] == _PENDING


@pytest.mark.parametrize("fault", ["store", "marker"])
def test_no_hint_when_commit_fails(home, clock, monkeypatch, fault):
    ctx = _waiting(home, clock, monkeypatch)
    assert _step(ctx.store)["phase"] == "scan"
    before = _ledger(home)
    wake = ctx.runner._wake
    failed = []

    def refuse(*args):
        failed.append(True)
        raise sqlite3.OperationalError("synthetic rollback")

    if fault == "store":
        transaction = records._derived_transaction

        def fail(store, operation):
            def rollback(db):
                operation(db)
                assert records._projection_state(db) is _STATE.VERIFIABLE
                refuse()
            return transaction(store, rollback)

        monkeypatch.setattr(records, "_derived_transaction", fail)
        ctx.maintain()
        assert _state(ctx.store) is _STATE.UNBUILT
    else:
        monkeypatch.setattr(maintenance, "_publish_marker", refuse)
        with pytest.raises(sqlite3.OperationalError, match="synthetic rollback"):
            ctx.maintain()
        assert _state(ctx.store) is _STATE.VERIFIABLE
    assert failed == [True] and ctx.runner._wake is wake and _ledger(home) == before


@pytest.mark.parametrize("reason", ["LOCAL_STORE_ACTIVATION_RETRY", "LOCAL_STORE_ACTIVATION_HELD",
                                    "busy", "without_booking"])
def test_only_the_booked_owner_reason_counts(home, clock, reason):
    runner = activation.Activation(home)
    with control.ledger(home) as db, db:
        short = {bodies.state.LOCAL_STORE_SHORT_BODY.name: _PENDING}
        if reason == "without_booking":
            control.record(db, MAIN, _PENDING, short)
        else:
            for _ in range(11):
                activation._record(db, MAIN, reason, short, {})
    before, token = _ledger(home), runner._wake
    runner.notify_projection(MAIN)
    assert _ledger(home) == before and runner._wake is token


def test_interleaved_notifications_preserve_proofs_order_and_sibling_waits(home, clock, monkeypatch):
    runner = activation.Activation(home)
    proof = {"toy": ["original", 1]}
    with control.ledger(home) as db, db:
        for _ in range(11):
            activation._record(db, MAIN, _PENDING, {}, proof)
    root = home / "owners" / MAIN
    sibling = root / "workspace/runtime/workspaces/held/local_store/local.db"
    plan = runner._plans[root] = bodies.WorkspacePass().plan
    plan.visit, plan.recheck_at, plan.timed_recheck = 3, 17, (17, sibling)
    plan.held[sibling] = (16, 17, False)
    original, empty = _ledger(home)
    assert original == {MAIN: (clock.now + 3600, 3600, json.dumps(proof))} and not empty
    runner.notify(_USER)
    token = runner._wake
    ledger = control.ledger
    committed = []

    @contextmanager
    def nested(*args):
        # 第一个提交后、通知尚未返回时，另一连接先给兄弟户排队，再重送同一通知。
        with ledger(*args) as db:
            yield db
            if not committed:
                committed.append((_ledger(home), runner._wake is token))
                runner.notify("providers/feishu/groups/other")
                runner.notify_projection(MAIN)

    monkeypatch.setattr(control, "ledger", nested)
    runner.notify_projection(MAIN)
    bookings, queue = _ledger(home)
    assert bookings == original and committed == [((bookings, queue[:2]), True)]
    assert [row[1:] for row in queue] == [
        (_USER, "{}"), (MAIN, json.dumps(proof)), ("providers/feishu/groups/other", "{}")]
    assert (plan.visit, plan.recheck_at, plan.timed_recheck, plan.held) == (
        3, 17, (17, sibling), {sibling: (16, 17, False)})
