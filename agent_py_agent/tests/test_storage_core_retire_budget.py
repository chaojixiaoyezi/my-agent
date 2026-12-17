"""页时钟只管下一户，当前户的核验耗时不能挤掉任一组的退源片。"""
from __future__ import annotations

import time
from collections import Counter, OrderedDict
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.io.sqlite_scope import sqlite_owner_lane
from agent_py_agent.agent.memory_store import reference_pins, retention_scan_budget
from agent_py_agent.agent.user_space import core_state as core
from agent_py_agent.agent.user_space import local_store_short_body as bodies
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.agent.user_space import storage_activation as activation
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.tests import test_storage_export_rerun as rerun
from agent_py_agent.tests import test_storage_second_rollback as cycle
from agent_py_agent.tests.test_storage_enabled import MAIN, SHORT, _finish, _seed, _store
from agent_py_agent.tests.test_storage_enabled import home as home


class _Clock:
    now = 1_800_000_000

    def monotonic(self):
        return self.now

    time = monotonic

    def __getattr__(self, name):
        return getattr(time, name)


@pytest.fixture
def clock(monkeypatch):
    # 只替换持有或消费这两个截止点的模块，不动测试框架和其它任务的时钟。
    clock = _Clock()
    for module in (activation, state, json_io, retention_scan_budget):
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(bodies, "monotonic", clock.monotonic)
    return clock


def _feishu(home, index):
    root = ensure_owner_home(home, OwnerIdentity.provider_user("feishu", f"example{index:02}")).home_dir
    _seed(root)
    return root


def _core_reasons(home):
    with control.snapshot(home) as db:
        details = control.read(db, "domains:" + MAIN)
    return tuple(details[d.name] for d in core.DOMAINS)


@pytest.mark.parametrize("seconds", [3, 30])
def test_slow_pending_workspace_does_not_exhaust_core_or_hold_feishu(home, clock, monkeypatch, seconds):
    main = home / "owners" / MAIN
    user = _feishu(home, 1)
    runner = activation.Activation(home)
    check = bodies.WorkspacePass.check
    attempts, visits, outcomes = [], [], []

    def slow(work, root):
        if root == main:
            attempts.append(beat)
            clock.now += seconds
            return "references_pending"
        visits.append(beat)
        return check(work, root)

    monkeypatch.setattr(bodies.WorkspacePass, "check", slow)
    for beat in range(900):
        runner.tick()
        if len(attempts) > len(outcomes):
            outcomes.append(_core_reasons(home))
        if len(outcomes) == 20:
            break
        clock.now += 60
    assert (Counter(outcomes), visits) == ({("ready",) * 3: 20}, [2]), (attempts, Counter(outcomes), visits)
    assert activation._raised(user)
    assert not any((main / d.sources[0].pattern).exists() for d in core.DOMAINS)


def test_generation_is_outside_the_first_retire_budget(home, clock, monkeypatch):
    promote = activation.raise_storage_generation

    def slow(path):
        clock.now += 3
        return promote(path)

    monkeypatch.setattr(activation, "raise_storage_generation", slow)
    activation.Activation(home).tick()
    assert _core_reasons(home) == ("ready",) * 3


@pytest.mark.parametrize(("checking", "core_time"), [(3, 0), (0, 3)])
def test_ready_workspace_gets_its_own_slice(home, clock, monkeypatch, checking, core_time):
    main = home / "owners" / MAIN
    runner = activation.Activation(home)
    _finish(runner)
    # 已经发布的核心库可以在本片绑定；不把首次建库后的正常 yielded 当作退源。
    store, path, key = _store(main, "one")
    check, activate = bodies.WorkspacePass.check, state.activate
    run_slice = bodies.LocalStoreMigration.activate
    attempts, checks = [], Counter()

    def slow(work, root):
        reason = check(work, root)
        checks[reason] += 1
        clock.now += checking
        return reason

    def timed(root, domain, **options):
        outcome = activate(root, domain, **options)
        if domain == core.DOMAINS[-1]:
            clock.now += core_time
        return outcome

    def observe(root, **options):
        # 只计通过了真实资格核验、确实拿到一片的调用，不把引用续验记作退源。
        result = run_slice(root, **options)
        attempts.append((options["deadline_s"] - clock.now, result[SHORT.name][0].state))
        return result

    monkeypatch.setattr(bodies.WorkspacePass, "check", slow)
    monkeypatch.setattr(state, "activate", timed)
    monkeypatch.setattr(bodies.LocalStoreMigration, "activate", staticmethod(observe))
    runner.notify(MAIN)
    for _ in range(120):
        runner.tick()
        if not path.exists() or len(attempts) == 20:
            break
        clock.now += 60
    evidence = checks, Counter(attempts)
    assert checks["ready"] == len(attempts) > 0, evidence
    assert all(seconds == 2 and code != "RETIRE_BUDGET_EXHAUSTED" for seconds, code in attempts), evidence
    assert attempts[-1][1] == "imported", evidence
    assert not path.exists() and store.get_record(key).content == "合成短文"


def test_page_still_stops_starting_owners_at_two_seconds(home, clock, monkeypatch):
    users = [_feishu(home, index) for index in range(16)]
    runner = activation.Activation(home)
    runner.tick()
    check, visits = bodies.WorkspacePass.check, []
    retire, slices = state.retire_source, []

    def observe(root, domain, **options):
        result = retire(root, domain, **options)
        slices.append((root, domain.name, options["deadline_s"] - clock.now, result.state))
        return result

    def slow(work, root):
        visits.append(root)
        clock.now += 1
        return check(work, root)

    monkeypatch.setattr(bodies.WorkspacePass, "check", slow)
    monkeypatch.setattr(state, "retire_source", observe)
    start = clock.now
    runner.tick()
    assert clock.now - start == 2 and visits == users[:2]
    with control.snapshot(home) as db:
        queued = [home / "owners" / key for key, in db.execute("SELECT owner FROM queue ORDER BY rowid")]
    # 第二户获准时页只剩 1 秒，核验完刚好到期；它的三份旧件仍应实际退掉。
    assert slices == [(root, d.name, 2, "retired") for root in users[:2] for d in core.DOMAINS]
    assert queued == users[2:]


def test_explicit_absolute_deadline_is_still_honoured(home, clock):
    main = home / "owners" / MAIN
    details = {}
    with sqlite_owner_lane(main):
        activation._activate(main, {}, clock.now, activation.current_layout(), details, OrderedDict())
    assert [details[d.name] for d in core.DOMAINS] == ["RETIRE_BUDGET_EXHAUSTED"] * 3


@pytest.mark.parametrize("case", [
    "RETIRE_SOURCE_MISSING", "RETIRE_ASIDE_UNVERIFIED", "RETIRE_LOCK_BUSY",
    "RETIRE_RECHECK_REQUIRED", "RETIRE_SOURCE_KEPT", "idle", "missing", "witness",
])
def test_main_goes_first_but_its_result_does_not_stop_other_owners(tmp_path, monkeypatch, clock, capsys, case):
    monkeypatch.setattr(cycle, "OWNERS", (*cycle.OWNERS, "providers/feishu/users/ou_synth_0003"))
    ctx = cycle._home(tmp_path, monkeypatch)
    main, *users = ctx.roots
    raised = case.startswith("RETIRE_")
    if case == "missing":
        main.rename(tmp_path / "away")
    elif not raised:
        for domain in core.DOMAINS:
            cycle._file(main, domain).unlink()
        if case == "idle":
            (main / "workspace").rename(tmp_path / "away")

    retire, activate = state.retire_source, activation._activate
    visits = {root: [] for root in ctx.roots}

    def outcome(root, domain, **options):
        # 只注入调度层所见的退源结果；原件真实留在原位，不伪造或丢弃待核实的暂存件。
        if root == main and domain == core.MAINTENANCE:
            return state.RetireResult(case)
        return retire(root, domain, **options)

    def observe(root, *args):
        visits[root].append(beat)
        return activate(root, *args)

    with monkeypatch.context() as step:
        # 模拟每拍相隔一分钟；让合成来源从首轮就越过热窗，避免同批快扫额外续验。
        age_ns = int((reference_pins.CACHE_TRUST_AGE_SECONDS + 1) * 1_000_000_000)
        step.setattr(reference_pins, "time", SimpleNamespace(time_ns=lambda: time.time_ns() + age_ns))
        step.setattr(state, "retire_source", outcome)
        step.setattr(activation, "_activate", observe)
        for beat in range(60):
            ctx.runner.tick()
            clock.now += 60

    first = tuple(visits[root][0] if visits[root] else None for root in users)
    with control.snapshot(ctx.home) as db:
        saved = [control.read(db, "domains:" + owner, {}) for owner in cycle.OWNERS[1:]]
    codes = [tuple(row.get(d.name) for d in control.domains()) for row in saved]
    status = control.status(ctx.home, owner=MAIN)["domains"]
    if case != "missing":
        assert visits[main][0] == 0 and activation._raised(main) == raised
        reason = case if raised else "idle"
        assert status[core.MAINTENANCE.name]["reason"] == reason
        assert status[core.MAINTENANCE.name]["message"] == control.REASONS[reason]
        if case == "witness":
            assert status[SHORT.name]["reason"] == "LOCAL_STORE_OWNER_WITNESS_REQUIRED"
    else:
        assert not visits[main] and not main.exists()

    # 在检查首访断言前先走完整 CLI 和重入；未迁过任何户时没有历史交接回执。
    calls = []
    for _ in range(2):
        rc, steps = rerun._json(capsys)
        calls.append((rc, steps[-1]["step"], steps[-1]["reason"], steps[-1].get("owners")))
    evidence = f"{case=} {first=} {codes=} {calls=} main={visits[main]}"
    expected = 0 if case == "missing" else 2 if case in control.RETRY or case == "RETIRE_SOURCE_KEPT" else 1
    assert first == (expected,) * 3, evidence
    body = "ready" if raised else "LOCAL_STORE_MAIN_GENERATION_REQUIRED"
    assert codes == [("ready", "ready", "ready", body)] * 3, evidence
    assert calls == [(0, "handoff", "ok", None), (0, "handoff", "handed_off", 3 + int(raised))], evidence
    assert control.status(ctx.home)["reason"] == "handed_off" and not control.pending(ctx.home)
    for root in users + ([main] if raised else []):
        assert cycle.wiring.markers(root) == ctx.before[root]
        assert all(cycle._file(root, domain).is_file() for domain in core.DOMAINS)
