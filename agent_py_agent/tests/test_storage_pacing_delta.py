"""发行注册表、一个本机户和多个飞书户；控制器的盘点、停服和安装均为记录替身。"""
from __future__ import annotations

import json
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent_py_agent.agent import local_storage
from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.local_storage import records
from agent_py_agent.agent.local_storage.schema import _read_local_state, _write_local_state
from agent_py_agent.agent.runtime_db import tool_result_blobs as blobs
from agent_py_agent.agent.user_space import storage_activation as activation
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.tests import test_storage_activation_heal as heal
from agent_py_agent.tests import test_storage_second_rollback as cycle
from agent_py_agent.tests.support.slice_clock import product_clock as product_clock
from agent_py_agent.tests.test_storage_core_retire_budget import clock as clock

_MAIN = cycle.OWNERS[0]
_HELD = "LOCAL_STORE_ACTIVATION_HELD"
_PENDING = "LOCAL_STORE_PROJECTION_PENDING"


@pytest.fixture
def ctx(tmp_path, monkeypatch, product_clock):
    # 一拍的两秒页按逻辑钟算：真实时间会让机器忙时少走几户、多出一拍，拍数就对不上了。
    ctx = cycle._home(tmp_path, monkeypatch)
    ctx.now = 1_800_000_000
    monkeypatch.setattr(activation, "time", SimpleNamespace(time=lambda: ctx.now, monotonic=time.monotonic))
    return ctx


def _beats(ctx, monkeypatch):
    opened, write = Mock(wraps=control.ledger), Mock(wraps=control.write)
    discover = Mock(wraps=activation.discover)
    monkeypatch.setattr(control, "ledger", opened)
    monkeypatch.setattr(control, "write", write)
    monkeypatch.setattr(activation, "discover", discover)
    found, opened_at, written, idle = [], [], [], []
    for minute in range(60):
        ctx.runner.tick()
        if discover.call_count:
            found.append(minute)
        if opened.call_count:
            opened_at.append(minute)
        if any(args[1] == "progress" for args, _ in write.call_args_list):
            written.append(minute)
        if ctx.runner.idle:
            idle.append(minute)
        for probe in (opened, write, discover):
            probe.reset_mock()
        ctx.now += 60
    return found, opened_at, written, idle


def test_main_body_backoff_does_not_revoke_core_readiness_or_restart_a_page(ctx, monkeypatch):
    # 本例在注册的 K2a 入口给定返回码，只测外层调度；真实工作区链路另测。
    migration, write = cycle.bodies.LocalStoreMigration, control.write
    eligible = migration.eligible
    attempts, checkpoints, pages = [], [], []
    cursors = [("feishu", "user", key.split("/")[-1]) for key in cycle.OWNERS[1:]]

    def page(owners, *, after_cursor, limit):
        assert owners == ctx.home / "owners"
        pages.append(after_cursor)
        if after_cursor == cursors[-1]:
            return discovery.OwnerHomeDiscoveryPage((), None, 0)
        index = 0 if after_cursor is None else 1
        target = discovery.OwnerHomeDiscoveryTarget(None, ctx.roots[1 + index])
        return discovery.OwnerHomeDiscoveryPage((target,), cursors[index], 1)

    def gate(root, *, work):
        # 把指定的两种阻塞注入同一个入口。若在 _entry 注入，会漏计引用仍在核验的访问。
        if root == ctx.roots[0]:
            attempts.append(ctx.now)
            work.reason = "foreground" if len(attempts) == 1 else _PENDING
            return False
        # 两户都需在主户进入退避后再来一片；只发现过并不能证明放行。
        if len(attempts) < 5:
            work.reason = "more"
            return False
        return eligible(root, work=work)

    def track(db, key, record):
        if key == "progress":
            checkpoints.append((record["main_checked"], record.get("after")))
        return write(db, key, record)

    monkeypatch.setattr(discovery, "discover_owner_home_page", page)
    monkeypatch.setattr(migration, "eligible", staticmethod(gate))
    monkeypatch.setattr(control, "write", track)
    start = ctx.now
    for _ in range(60):
        ctx.runner.tick()
        ctx.now += 60
    assert all(checked for checked, _ in checkpoints), checkpoints
    assert pages == [None, *cursors]
    assert tuple(checkpoints[5][1]) == cursors[-1]
    # 第 6 分钟给发现页；到期的主户随下一重试页继续，而不是重置到首页。
    assert [(t - start) // 60 for t in attempts] == [0, 1, 3, 5, 7, 9, 13, 21, 37]
    assert ctx.runner.idle and activation._raised(ctx.roots[0])
    assert all(cycle.state.domain_moved_exact(root, cycle.SHORT) for root in ctx.roots[1:])
    assert control.status(ctx.home)["counts"]["feishu"]["activated"] == 2


def _deferred_main(ctx, monkeypatch, case, *, notices=2):
    migration = cycle.bodies.LocalStoreMigration
    eligible = migration.eligible
    visits = {root: [] for root in ctx.roots}

    def observe(root, *, work):
        visits[root].append(ctx.now)
        if root == ctx.roots[0]:
            work.reason = _PENDING
            return False
        return eligible(root, work=work)

    monkeypatch.setattr(migration, "eligible", staticmethod(observe))
    cycle._finish(ctx.runner)
    assert activation._raised(ctx.roots[0])
    with control.ledger(ctx.home) as db, db:
        progress = control.read(db, "progress")
        assert progress["done"] and progress["main_checked"]
        key = "domains:" + _MAIN
        details = control.read(db, key)
        names = [d.name for d in cycle.core.DOMAINS]
        assert all(details[name] == "ready" for name in names) and details[cycle.SHORT.name] == _PENDING
        if case == "kept":
            details.update(dict.fromkeys(names, "idle"))
            details[names[0]] = "RETIRE_SOURCE_KEPT"
        elif case == "incomplete":
            del details[names[0]]
        elif case == "idle":
            details.update(dict.fromkeys(names, "idle"))
        control.write(db, key, details)
        # 只把已存在的主户等待移到封顶的最后一小时，保留真实升代、游标和复查证明。
        if case != "busy":
            ctx.now = progress["repass_at"] + 1
        assert db.execute("UPDATE owner_rechecks SET due=?,delay=3600 WHERE owner=? AND due IS NOT NULL",
                          (ctx.now + 3600, _MAIN)).rowcount == 1
    ctx.runner = activation.Activation(ctx.home)
    if case == "busy":
        # 独立于每日重扫，通知已入队，第一拍就要重验主户的头。
        for owner in cycle.OWNERS[1:1 + notices]:
            ctx.runner.notify(owner)
    for calls in visits.values():
        calls.clear()
    return visits


@pytest.mark.parametrize(("case", "expected"), [("repass", 0), ("kept", 0), ("busy", 1), ("repass_busy", 1)])
def test_deferred_main_only_waits_for_its_own_bodies(ctx, monkeypatch, case, expected):
    visits = _deferred_main(ctx, monkeypatch, case)
    start = ctx.now
    raised = activation._raised

    def once(root):
        if root == ctx.roots[0] and ctx.now == start:
            monkeypatch.setattr(activation, "_raised", raised)
            busy = sqlite3.OperationalError("busy")
            busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise busy
        return raised(root)

    if case in ("busy", "repass_busy"):
        monkeypatch.setattr(activation, "_raised", once)
    ctx.runner.tick()
    initial = control.status(ctx.home)
    for minute in range(1, 62):
        ctx.now = start + minute * 60
        ctx.runner.tick()
    first = tuple((visits[root][0] - start) // 60 if visits[root] else None for root in ctx.roots[1:])
    assert visits[ctx.roots[0]] == [start + 3600]
    assert first == (expected, expected), (first, initial["reason"], initial["cursor"])
    assert initial["reason"] != "main_required"
    if expected:
        # 日常通知不能撤销上一轮完成；已经到期的每日重扫则确实尚未完成。
        assert initial["cursor"]["done"] is (case == "busy")


@pytest.mark.parametrize("case", ["once", "denied", "burst", "slice_due"])
def test_header_retry_preserves_completed_round_and_paces_discovery(ctx, monkeypatch, case):
    from agent_py_agent.agent.memory_store import reference_pins, retention_scan_budget

    # 先让合成来源越过 mtime/ctime 的热窗，首轮验源就按稳定历史处理。
    # 否则同批快扫会因上次的热源再等一拍，与读头重试和 75 ms 引用片都无关。
    age_ns = int((reference_pins.CACHE_TRUST_AGE_SECONDS + 1) * 1_000_000_000)
    monkeypatch.setattr(reference_pins, "time", SimpleNamespace(time_ns=lambda: time.time_ns() + age_ns))
    visits = _deferred_main(ctx, monkeypatch, "busy", notices=1)
    start, clock = ctx.now, time.monotonic()
    spent = 0.0

    def monotonic():
        return clock + (ctx.now - start) + spent

    # ctx 已把 activation.time 换成 SimpleNamespace。调度、引用片和正文片共用拍内时钟。
    monkeypatch.setattr(activation.time, "monotonic", monotonic)
    monkeypatch.setattr(retention_scan_budget, "time", activation.time)
    monkeypatch.setattr(cycle.bodies, "monotonic", monotonic)
    if case == "slice_due":
        pins = cycle.bodies.current_retention_pins

        def spend_slice(*args, **kwargs):
            nonlocal spent
            if ctx.now == start + 185 and not spent:
                # 第二次读头已成功。只令甲刚领到的引用片到期，仍由实际核验和调度决定是否续办。
                budget = kwargs["scan_budget"]
                assert not budget.exhausted()
                spent = retention_scan_budget.RETENTION_SCAN_SLICE_MS / 1000
                assert budget.exhausted()
            return pins(*args, **kwargs)

        monkeypatch.setattr(cycle.bodies, "current_retention_pins", spend_slice)
    with control.snapshot(ctx.home) as db:
        repass = control.read(db, "progress")["repass_at"]
    raised = activation._raised
    burst = case in ("burst", "slice_due")
    remaining = 5 if burst else 1

    def header(root):
        nonlocal remaining
        if root == ctx.roots[0]:
            if case == "denied":
                if ctx.now < start + 3600:
                    raise PermissionError
            elif remaining:
                remaining -= 1
                busy = sqlite3.OperationalError("busy")
                busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise busy
        return raised(root)

    scan, write = Mock(wraps=activation.discover), Mock(wraps=control.write)
    pages = Mock(wraps=discovery.discover_owner_home_page)
    monkeypatch.setattr(discovery, "discover_owner_home_page", pages)
    monkeypatch.setattr(activation, "_raised", header)
    monkeypatch.setattr(activation, "discover", scan)
    monkeypatch.setattr(control, "write", write)
    if case == "denied":
        beats = [*range(20), 3599, 3600]
        expected = [0, 3600]
    elif burst:
        # 头三次下一拍再试，第 4、5 次等 60、120 秒。成功后另一条通知重新有短重试。
        beats = [0, 1, 2, 3, 4, 62, 63, 64, 182, 183, 184, 185, 186]
        expected = [0, 1, 2, 3, 63, 183, 184, 185]
        if case == "slice_due":
            expected.append(186)
    else:
        beats = [0, 1, 2, 3]
        expected = [0, 1]

    # 记录通知前后的排队和正文重试事实；不读取证明或正文。
    def own_status(db):
        queue = tuple(cycle.OWNERS.index(key) for key, in db.execute("SELECT owner FROM queue ORDER BY rowid"))
        reason, due, delay = db.execute(
            """SELECT r.reason,c.due,c.delay FROM results r LEFT JOIN owner_rechecks c ON c.owner=r.owner
               WHERE r.owner=?""", (cycle.OWNERS[1],)).fetchone()
        short = control.read(db, "domains:" + cycle.OWNERS[1])[cycle.SHORT.name]
        return queue, reason, short, due, delay

    scans, writes, rounds, settled, ledger = [], [], [], [], {}
    for second in beats:
        ctx.now = start + second
        if second == 184:
            remaining = 1
            ctx.runner.notify(cycle.OWNERS[1])
            with control.snapshot(ctx.home) as db:
                ledger["notify"] = own_status(db)
        ctx.runner.tick()
        scans.extend([second] * scan.call_count)
        writes.extend(second for args, _ in write.call_args_list if args[1] == "progress")
        scan.reset_mock()
        write.reset_mock()
        if ctx.runner.idle:
            settled.append(second)
        with control.snapshot(ctx.home) as db:
            progress = control.read(db, "progress")
            rounds.append((progress["done"], progress["main_checked"], progress.get("repass_at")))
            ledger[second] = own_status(db)
            if second == 0:
                first = progress["reason"]
            queued = db.execute("SELECT 1 FROM queue WHERE owner=?", (cycle.OWNERS[1],)).fetchone()
    actual = [[t - start for t in visits[root]] for root in ctx.roots]
    trace = f"{scans=} {writes=} {actual=} rounds={set(rounds)} {repass=}"
    trace += f" pages={pages.call_count} {ledger=}"
    assert pages.call_count == 0, trace
    assert scans == writes == expected, trace
    if case == "denied":
        assert actual == [[3600], [], []] and settled == beats[:-1], trace
        assert set(rounds[:-1]) == {(True, False, repass)}
        assert first == "main_required" and queued
    else:
        cleared = ((), "ready", "ready", None, None)
        notified = ((1,), "ready", "ready", None, None)
        assert ledger[0] == notified, trace
        expected_visits = [183, 185] if burst else [1]
        if burst:
            assert ledger[183] == ledger[186] == cleared, trace
            assert ledger["notify"] == ledger[184] == notified, trace
            if case == "slice_due":
                assert spent and ledger[185] == ((1,), "references_pending", "references_pending", None, 1), trace
                expected_visits.append(186)
            else:
                assert ledger[185] == cleared, trace
        assert actual == [[], expected_visits, []], trace
        assert set(rounds) == {(True, True, repass)}, trace
        assert first == "updating" and ctx.runner.idle and not queued


@pytest.mark.parametrize("case", ["lowered", "incomplete", "idle"])
def test_deferred_main_with_work_needs_generation_not_core_success(ctx, monkeypatch, case):
    visits = _deferred_main(ctx, monkeypatch, case)
    if case == "lowered":
        raised = activation._raised
        monkeypatch.setattr(activation, "_raised", lambda root: root != ctx.roots[0] and raised(root))
    ctx.runner.tick()
    ctx.now += 3599
    ctx.runner.tick()
    data = control.status(ctx.home)
    assert ctx.runner.idle and not visits[ctx.roots[0]]
    if case == "lowered":
        assert not any(visits.values())
        assert not data["cursor"]["main_checked"] and data["reason"] == "main_required"
    else:
        assert all(visits[root] for root in ctx.roots[1:])
        assert data["cursor"]["main_checked"] and data["reason"] != "main_required"


def test_restart_resumes_the_unvisited_page_of_a_previously_held_round(ctx, monkeypatch):
    visits = _deferred_main(ctx, monkeypatch, "idle")
    with control.ledger(ctx.home) as db, db:
        progress = control.read(db, "progress")
        progress.update(done=True, main_checked=False, repass_at=ctx.now + 86400, reason="main_required")
        control.write(db, "progress", progress)
    # 两秒页只保证保存未访户；允许续拍，但只跟进本轮真实排队的欠项，不能重访主户或已完成户。
    for _ in range(1 + len(ctx.roots[1:])):
        ctx.runner.tick()
        missing = {owner for owner, root in zip(cycle.OWNERS[1:], ctx.roots[1:], strict=True) if not visits[root]}
        if not missing:
            break
        with control.snapshot(ctx.home) as db:
            assert control.read(db, "progress")["reason"] == "RETIRE_BUDGET_EXHAUSTED"
            assert {owner for (owner,) in db.execute("SELECT owner FROM queue")} == missing
    assert not visits[ctx.roots[0]] and all(visits[root] == [ctx.now] for root in ctx.roots[1:])
    assert control.status(ctx.home)["cursor"]["main_checked"]


def _first_core_busy(ctx, monkeypatch):
    original = activation._entry
    attempts = []

    def busy(root, entry, *args):
        if root == ctx.roots[0] and not entry.prepare:
            attempts.append(ctx.now)
            if len(attempts) <= 4:
                return {d.name: "busy" for d in entry.domains}
        elif root == ctx.roots[0] and entry.prepare and len(attempts) <= 4:
            # 核心域尚未建库，本片没有可绑定的工作区，不能把见证缺席当作另一个失败。
            return {cycle.SHORT.name: "idle"}
        return original(root, entry, *args)

    monkeypatch.setattr(activation, "_entry", busy)
    return attempts


def test_raised_main_core_backoff_only_paces_main(ctx, monkeypatch):
    attempts = _first_core_busy(ctx, monkeypatch)
    cycle._finish(ctx.runner)
    assert len(attempts) == 4 and ctx.runner.idle
    assert control.status(ctx.home)["cursor"]["main_checked"]
    ctx.now += 59
    ctx.runner.tick()
    assert len(attempts) == 4 and all(activation._raised(root) for root in ctx.roots[1:])
    ctx.now += 1
    cycle._finish(ctx.runner)
    assert attempts[4] == ctx.now and all(activation._raised(root) for root in ctx.roots)


def test_missing_main_after_a_short_retry_gets_one_real_hour(ctx, monkeypatch):
    _first_core_busy(ctx, monkeypatch)
    ctx.runner.tick()
    assert not ctx.runner.idle
    ctx.roots[0].rename(ctx.home / "away")
    start = ctx.now
    found, opened, written, idle = _beats(ctx, monkeypatch)
    # 只有新放行的两户短正文等主户升代；它们各自退避，主户仍只等一小时。
    assert found == opened == written == [0, 1, 2, 3, 4, 6, 10, 18, 34], (found, opened, written)
    assert all(activation._raised(root) for root in ctx.roots[1:])
    assert all(not cycle.state.domain_moved_exact(root, cycle.SHORT) for root in ctx.roots[1:])
    assert not ctx.runner.idle and idle == list(range(3, 60))
    with control.snapshot(ctx.home) as db:
        row = db.execute("SELECT due,delay FROM owner_rechecks WHERE owner=?", (_MAIN,)).fetchone()
        assert tuple(row) == (start + 3600, 3600)
    visited = control.status(ctx.home)["cursor"]["visited"]
    (ctx.home / "away").rename(ctx.roots[0])
    ctx.runner.tick()
    assert control.status(ctx.home)["cursor"]["visited"] == visited + 1


@pytest.fixture
def trio(tmp_path, monkeypatch):
    monkeypatch.setattr(cycle, "OWNERS", (*cycle.OWNERS, "providers/feishu/users/ou_synth_0003"))
    return cycle._home(tmp_path, monkeypatch)


@pytest.mark.parametrize("notify", [False, True])
def test_disappearing_unraised_main_reopens_discovery_once(trio, clock, monkeypatch, notify):
    main, *users = trio.roots
    start, first = clock.now, {}
    activate = activation._activate

    def observe(root, *args):
        first.setdefault(root, clock.now - start)
        return activate(root, *args)

    pages = Mock(wraps=discovery.discover_owner_home_page)
    monkeypatch.setattr(discovery, "discover_owner_home_page", pages)
    monkeypatch.setattr(activation, "_activate", observe)
    # 在升代前耗尽三次立即重试，与上例升代后退源遇忙不同。
    with monkeypatch.context() as step:
        step.setattr(activation, "raise_storage_generation", Mock(side_effect=BlockingIOError))
        cycle._finish(trio.runner)
    cursor = control.status(trio.home)["cursor"]
    assert cursor["done"] and not cursor["main_checked"] and first == {main: 0}
    assert not activation._raised(main)
    main.rename(trio.home / "away")
    for second in (10, 59, 60, 61, 62, 63, 3659, 3660, 86399):
        clock.now = start + second
        if notify and second == 10:
            trio.runner.notify(cycle.OWNERS[1])
        trio.runner.tick()
        if second == 60:
            with control.snapshot(trio.home) as db:
                row = db.execute("SELECT due,delay FROM owner_rechecks WHERE owner=?", (_MAIN,)).fetchone()
                assert tuple(row) == (start + 3660, 3600)
    assert tuple(first.get(root) for root in users) == (10 if notify else 60,) * 3
    assert pages.call_count == 1 and all(activation._raised(root) for root in users)


def _idle_main(trio):
    main = trio.roots[0]
    for domain in cycle.core.DOMAINS:
        cycle._file(main, domain).unlink()
    (main / "workspace").rename(trio.home / "away")
    return main


def test_unraised_idle_main_defers_only_short_body_without_reopening_stores(trio, clock, monkeypatch):
    from agent_py_agent.agent.memory_store import reference_pins

    # 此例只量三次按小时复查；首次验源也要模拟已沉降的历史，
    # 否则上次热窗内的核验只对当拍有效，下拍可能需先续验引用。
    age_ns = int((reference_pins.CACHE_TRUST_AGE_SECONDS + 1) * 1_000_000_000)
    monkeypatch.setattr(reference_pins, "time", SimpleNamespace(time_ns=lambda: time.time_ns() + age_ns))
    main = _idle_main(trio)
    cycle._finish(trio.runner)
    for wait in (60, 120, 240, 480, 960, 1920):
        clock.now += wait
        trio.runner.tick()
    assert not activation._raised(main) and all(activation._raised(root) for root in trio.roots[1:])

    # 只统计每户 K2a 的额外盘点，不把每页必做的进程核验算进去。
    scans = Mock(wraps=cycle.bodies.discover_runtime_processes)
    opens = Mock(wraps=local_storage.LocalStore)
    activate = activation._activate
    visits = {root: [] for root in trio.roots[1:]}

    def observe(root, *args):
        before = scans.call_count, opens.call_count
        code = activate(root, *args)
        visits[root].append((code, scans.call_count - before[0], opens.call_count - before[1]))
        return code

    monkeypatch.setattr(cycle.bodies, "discover_runtime_processes", scans)
    monkeypatch.setattr(local_storage, "LocalStore", opens)
    monkeypatch.setattr(activation, "_activate", observe)
    for _ in range(3):
        clock.now += 3600
        trio.runner.tick()
    assert all([code for code, _, _ in rows] == ["LOCAL_STORE_MAIN_GENERATION_REQUIRED"] * 3
               for rows in visits.values())
    costs = tuple((sum(s for _, s, _ in rows), sum(o for _, _, o in rows)) for rows in visits.values())
    assert costs == ((0, 0),) * 3


@pytest.mark.parametrize("missing", [False, True])
def test_short_body_needs_its_own_witness_before_main_generation(trio, clock, missing):
    if missing:
        trio.roots[0].rename(trio.home / "away")
    else:
        _idle_main(trio)
    user = trio.roots[1]
    for domain in cycle.core.DOMAINS:
        cycle._file(user, domain).unlink()
    # 比较首访时的归因；误入立即重试后，下一次引用续验可能暂时覆盖首个原因。
    if not missing:
        trio.runner.tick()
    trio.runner.tick()
    status = control.status(trio.home, owner=cycle.OWNERS[1])["domains"][cycle.SHORT.name]
    assert status["reason"] == "LOCAL_STORE_OWNER_WITNESS_REQUIRED"
    assert status["state"] == "failed" and not activation._raised(user)
    with control.snapshot(trio.home) as db:
        row = db.execute("SELECT due,delay FROM owner_rechecks WHERE owner=?", (cycle.OWNERS[1],)).fetchone()
        assert tuple(row) == (clock.now + 3600, 3600)


def test_held_workspace_sleeps_between_due_beats_and_recovers(ctx, monkeypatch):
    # 先让健康的两个同伴完成，避免把它们的正常续片统计成挂起户空转。
    cycle._first(ctx)
    migration = cycle.bodies.LocalStoreMigration
    eligible = migration.eligible
    held, attempts, siblings = True, [], []

    def gate(root, *, work):
        if root == ctx.roots[1]:
            attempts.append(ctx.now)
            if held:
                work.reason = _HELD
                return False
        else:
            siblings.append(ctx.now)
        return eligible(root, work=work)

    monkeypatch.setattr(migration, "eligible", staticmethod(gate))
    ctx.runner.notify(cycle.OWNERS[1])
    start = ctx.now
    found, opened, written, idle = _beats(ctx, monkeypatch)
    expected = [0, 1, 2, 3, 4, 6, 10, 18, 34]
    assert found == opened == written == expected, (found, opened, written)
    assert [(t - start) // 60 for t in attempts] == expected and not siblings
    assert idle == list(range(3, 60))
    status = control.status(ctx.home, owner=cycle.OWNERS[1])["domains"][cycle.SHORT.name]
    assert status["state"] == "dormant" and status["reason"] == _HELD
    held = False
    ctx.now = start + 66 * 60 - 1
    assert ctx.runner.idle
    ctx.now += 1
    cycle._finish(ctx.runner)
    assert attempts[len(expected)] == attempts[-1] == ctx.now and cycle.state.domain_moved_exact(ctx.roots[1], cycle.SHORT)
    status = control.status(ctx.home, owner=cycle.OWNERS[1])["domains"][cycle.SHORT.name]
    assert status["reason"] == "ready"


def test_due_workspace_visits_the_actual_store_instead_of_multiplying_backoffs(ctx, monkeypatch):
    from agent_py_agent.agent.memory_store import retention_scan_budget

    # 真链路：不替换 eligible、_entry、_record、盘点结果或计划。只记录每户每拍的实访。
    root = ctx.roots[0]
    store = cycle.LocalStore(ctx.stores[root])
    sibling, healthy_file, key = heal._store(root, "sibling")
    cycle._first(ctx)
    assert not healthy_file.exists()
    with store._connection() as db:
        original = _read_local_state(db, records.SHORT_BODY_CURSOR)
        assert json.loads(original)["complete"] is True
    heal._broken(store, True)
    # 到期会重新核验引用。首轮迁移完成后才同步拍内时钟，避免主机停顿耗尽 75 ms 引用片。
    # 只在拍间推进时间，保留真实文件热窗和条目、字节预算。
    start, clock = ctx.now, time.monotonic()
    monkeypatch.setattr(activation.time, "monotonic", lambda: clock + (ctx.now - start))
    monkeypatch.setattr(retention_scan_budget, "time", activation.time)
    monkeypatch.setattr(cycle.bodies, "monotonic", activation.time.monotonic)
    visits, inventory = [], []
    activate, workspaces = activation._activate, cycle.bodies._workspaces

    def observe(owner, *args):
        code = activate(owner, *args)
        visits.append(((ctx.now - start) // 60, ctx.roots.index(owner), code))
        return code

    def count(owner):
        inventory.append(((ctx.now - start) // 60, ctx.roots.index(owner)))
        return workspaces(owner)

    monkeypatch.setattr(activation, "_activate", observe)
    monkeypatch.setattr(cycle.bodies, "_workspaces", count)
    ctx.runner.notify(_MAIN)
    found, opened, written, idle = _beats(ctx, monkeypatch)
    expected = [0, 1, 2, 3, 4, 6, 10, 18, 34]
    assert found == opened == written == expected, (found, opened, written, visits)
    assert idle == list(range(3, 60))
    assert visits == [(t, 0, _HELD) for t in expected]
    assert control.status(ctx.home)["counts"]["feishu"]["activated"] == 2
    with control.snapshot(ctx.home) as db:
        assert tuple(db.execute("SELECT due,delay FROM owner_rechecks WHERE owner=?", (_MAIN,)).fetchone()) == (
            start + 66 * 60, 32 * 60)
    # 此库已经完成首轮并有配套清单。修复须还原同一游标；只删游标的拒绝另测。
    with store._connection() as db:
        _write_local_state(db, records.SHORT_BODY_CURSOR, original)
        db.commit()
    ctx.now = start + 66 * 60 - 1
    assert ctx.runner.idle
    ctx.now += 1
    ctx.runner.tick()
    # 立即重试期间允许逐库避让；定时复查到期后，不能再把整户等待乘上空的工作区访次。
    assert inventory == [(t, 0) for t in [0, 2, *expected[4:], 66]], (inventory, visits)
    assert visits[len(expected)][:2] == (66, 0)
    heal._finish_after_rechecks(ctx.home, ctx.runner, ctx)
    assert heal._status(ctx.home)["reason"] == "ready"
    assert sibling.get_record(key).content == "合成短文" and not healthy_file.exists()
    with store._connection() as db:
        assert _read_local_state(db, records.SHORT_BODY_CURSOR) == original


def test_deleting_a_completed_cursor_does_not_allow_reuse_of_its_inventory(ctx):
    root = ctx.roots[0]
    cycle._first(ctx)
    store = cycle.LocalStore(ctx.stores[root])
    layout = activation.current_layout()
    assert cycle.bodies.activate_workspace(root, store, layout=layout)["state"] == "active"
    with store._connection() as db:
        before = db.execute("SELECT COUNT(*) FROM maintenance_short_bodies").fetchone()[0]
        assert json.loads(_read_local_state(db, records.SHORT_BODY_CURSOR))["complete"] is True
    heal._broken(store, False)
    # c01f64d38 在旧清单仍在却缺少游标时准确报告工作区状态改变；不得沿用清单或重建游标。
    assert cycle.bodies.activate_workspace(root, store, layout=layout) == {
        "state": "dormant", "reason": "LOCAL_STORE_WORKSPACE_CHANGED"}
    with store._connection() as db:
        assert _read_local_state(db, records.SHORT_BODY_CURSOR) is None
        assert db.execute("SELECT COUNT(*) FROM maintenance_short_bodies").fetchone()[0] == before


def test_due_workspace_does_not_consume_a_siblings_visits_or_rotation(ctx, monkeypatch):
    root = ctx.roots[0]
    left = cycle.LocalStore(ctx.stores[root])
    right, _, _ = heal._store(root, "sibling")
    cycle._first(ctx)
    heal._broken(left, True)
    heal._broken(right, True)
    ctx.runner.notify(_MAIN)
    for _ in range(4):
        ctx.runner.tick()
    assert ctx.runner.idle and heal._status(ctx.home)["reason"] == _HELD
    plan = ctx.runner._plans[root]
    before = dict(plan.held)
    assert len(before) == 2 and all(due > plan.visit + 1 for _, due, _ in before.values())
    now = plan.visit, plan.after, plan.fresh_pins
    observed = []
    check = cycle.bodies.WorkspacePass.check

    def observe(work, owner):
        assert owner == root and work.plan is plan
        observed.append(((plan.visit, plan.after, plan.fresh_pins), dict(plan.held)))
        return check(work, owner)

    monkeypatch.setattr(cycle.bodies.WorkspacePass, "check", observe)
    ctx.now += 59
    ctx.runner.tick()
    assert not observed and plan.held == before
    ctx.now += 1
    ctx.runner.tick()
    (snapshot, on_visit), = observed
    assert snapshot == now and plan.visit == now[0] + 1
    changed, = (p for p in before if before[p] != on_visit[p])
    delay, _, readable = before[changed]
    assert on_visit[changed] == (delay, plan.visit, readable)
    assert plan.held[changed][0] == delay * 2
    other, = set(before) - {changed}
    assert plan.held[other] == before[other]
    ctx.now += 120
    ctx.runner.tick()
    assert plan.held[other][0] == before[other][0] * 2
    assert plan.visit == now[0] + 2


@pytest.mark.parametrize("elapsed", [59, 60])
def test_notification_is_not_a_timer_but_can_share_an_elapsed_one(ctx, monkeypatch, elapsed):
    root = ctx.roots[0]
    cycle._first(ctx)
    heal._broken(cycle.LocalStore(ctx.stores[root]), True)
    ctx.runner.notify(_MAIN)
    for _ in range(4):
        ctx.runner.tick()
    plan = ctx.runner._plans[root]
    before = dict(plan.held)
    visit = plan.visit
    assert ctx.runner.idle and len(before) == 1 and plan.recheck_at > visit + 1
    inventory = Mock(wraps=cycle.bodies._workspaces)
    monkeypatch.setattr(cycle.bodies, "_workspaces", inventory)
    start = ctx.now
    ctx.now += elapsed
    ctx.runner.notify(_MAIN)
    assert heal._queue(ctx.home) and not ctx.runner.idle
    with control.snapshot(ctx.home) as db:
        assert tuple(db.execute("SELECT due,delay FROM owner_rechecks WHERE owner=?", (_MAIN,)).fetchone()) == (
            start + 60, 60)
    ctx.runner.tick()
    assert plan.visit == visit + 1 and not heal._queue(ctx.home)
    if elapsed < 60:
        assert plan.held == before and not inventory.called
    else:
        inventory.assert_called_once_with(root)
        assert plan.held[ctx.stores[root]][0] == before[ctx.stores[root]][0] * 2


def test_inventory_recheck_is_not_authority_to_move_a_store_with_the_same_deadline(ctx, monkeypatch):
    root = ctx.roots[0]
    path = ctx.stores[root]
    cycle._first(ctx)
    heal._broken(cycle.LocalStore(path), True)
    # 已有一个不可读库等第 9 访，接着第 3、5 访的全户盘点失败，也排到第 9 访。
    plan = cycle.bodies.WorkspacePass().plan
    plan.visit, plan.after, plan.fresh_pins = 2, path, True
    plan.held[path] = 8, 9, False
    ctx.runner._plans[root] = plan
    inventory = []
    workspaces = cycle.bodies._workspaces

    def count(owner):
        assert owner == root
        inventory.append(plan.visit)
        if len(inventory) <= 2:
            raise ValueError("inventory_unavailable")
        return workspaces(owner)

    monkeypatch.setattr(cycle.bodies, "_workspaces", count)
    ctx.runner.notify(_MAIN)
    for _ in range(4):
        ctx.runner.tick()
    assert ctx.runner.idle and inventory == [3, 5] and plan.recheck_at == 9
    assert plan.visit == 6 and plan.held == {path: (8, 9, False)}
    ctx.now += 60
    ctx.runner.tick()
    # 第一次实等只重新盘点，不能把恰好同访次的库也提前；重新盘点才得出该库是唯一积压。
    assert inventory == [3, 5, 7] and plan.held == {path: (8, 9, False)}
    assert (plan.visit, plan.after, plan.fresh_pins, plan.recheck_at) == (7, path, True, 9)
    ctx.now += 120
    ctx.runner.tick()
    assert inventory == [3, 5, 7, 8] and plan.held[path][0] == 16
    assert (plan.visit, plan.after, plan.fresh_pins) == (8, path, True)


@pytest.mark.parametrize("cause", ["unknown", "changed"])
def test_ambiguous_deadline_cannot_advance_another_waiting_store(ctx, cause):
    root = ctx.roots[0]
    left = ctx.stores[root]
    right = heal._store(root, "sibling")[0].db_path
    cycle._first(ctx)
    work = cycle.bodies.WorkspacePass()
    plan = work.plan
    plan.visit, plan.recheck_at = 2, 9
    plan.held = {left: (8, 9, False), right: (8, 9, False)}
    if cause == "changed":
        assert work._remaining() == _HELD
        # 先前排第一的库已经改期，不能用旧排期给另一个恰好同期限的库放行。
        plan.held[left] = 8, 10, False
    before = dict(plan.held)
    ctx.runner._plans[root] = plan
    ctx.runner.notify(_MAIN)
    for _ in range(4):
        ctx.runner.tick()
    assert ctx.runner.idle and plan.visit == 6
    ctx.now += 60
    ctx.runner.tick()
    assert (plan.visit, plan.recheck_at, plan.held) == (7, 9, before)


@pytest.mark.parametrize("generation", [None, "0", "1"])
def test_lowered_owner_can_publish_first_large_result_before_resume(ctx, monkeypatch, generation):
    for root in ctx.roots:
        if generation is not None:
            with cycle.RuntimeRepository(root / "runtime.db").transaction() as db:
                db.execute("INSERT INTO metadata VALUES('schema_generation',?)", (generation,))
        ctx.before[root] = cycle.wiring.markers(root)
    cycle._first(ctx)
    lowered = []
    restore = cycle.export.restore_storage_generation

    def interrupt(path, **kwargs):
        assert restore(path, **kwargs)
        lowered.append(path.parent)
        raise InterruptedError

    with monkeypatch.context() as patch:
        patch.setattr(cycle.export, "restore_storage_generation", interrupt)
        assert cycle.wiring.main(["storage", "export-back", "--all"]) == 1
    assert len(lowered) == 1 and control.pending(ctx.home)
    (root,) = lowered
    before = ctx.before[root]
    assert cycle.wiring.markers(root) == before
    result = {"output": "synthetic" * 8000}
    preview, blob = blobs.externalize_tool_result(result)
    assert blob is not None
    with blobs.locked_tool_result_blob_commit(root, blob):
        with cycle.RuntimeRepository(root / "runtime.db").transaction() as db:
            blobs.commit_tool_result_blob(db, root, "sample", blob, shard_locked=True)
    ctx.before[root] = ("2", "tool_result_blob.v1", generation or "absent")
    assert cycle.wiring.markers(root) == ctx.before[root]
    with control.snapshot(ctx.home) as db:
        rows = control.read(db, "pending")["owners"]
    targets = cycle.batch._inventory((ctx.home,))
    specs = cycle.batch._specs(rows, targets)
    spec = next(s for s in specs if s.root == root)
    assert spec.prior == dict(zip(cycle.wiring.HEADERS, before))
    cycle._export(ctx)
    assert blobs.rehydrate_tool_result(preview, root) == result
    with control.snapshot(ctx.home) as db:
        assert control.read(db, "handoff")["owners"] == 3


@pytest.mark.parametrize("case", ["raised", "other_owner", "other_prior", "missing_key"])
def test_only_the_exact_lowered_blob_header_advance_is_allowed(ctx, case):
    root = ctx.roots[0]
    domain = cycle.core.MAINTENANCE
    original = dict.fromkeys(cycle.wiring.HEADERS)
    current = dict(zip(cycle.wiring.HEADERS, ("2", "tool_result_blob.v1", "absent")))
    if case == "other_owner":
        current[cycle.wiring.HEADERS[1]] = "other"
    elif case == "other_prior":
        current[cycle.wiring.HEADERS[2]] = "1"
    elif case == "missing_key":
        del original[cycle.wiring.HEADERS[1]]
    row = {"key": "example", "epoch": "before", "prior": original,
           "domains": [[domain.name, domain.layout_version, 1]]}
    target = SimpleNamespace(scope="owner", owner_home=root)
    with pytest.raises(cycle.state.OwnerStateError, match="OWNER_STATE_EXPORT_INVENTORY_UNCONFIRMED"):
        cycle.batch._specs([row], {"example": (target, current, case == "raised")})
