"""K0 接线。只用临时户、代码注入的单个玩具域、合成盘点、停服和 exec 替身。"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent_py_agent.agent.common import installation_maintenance as install
from agent_py_agent.agent.common import json_io, process_spawn
from agent_py_agent.agent.common import runtime_process_discovery as fence
from agent_py_agent.agent.io.sqlite_scope import ensure_private_sqlite_birth
from agent_py_agent.agent.runtime_db import schema
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import core_state as core
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.agent.user_space import storage_export as export
from agent_py_agent.cli import update
from agent_py_agent.cli.parser import main

LOCAL = "local/main"
USER = "providers/feishu/users/ou_synth_0001"
STEPS = ["fast_stop", "discover", "export", "restore", "handoff"]
HEADERS = ("schema_generation", schema.TOOL_RESULT_BLOB_GENERATION_OWNER_KEY,
           schema.TOOL_RESULT_BLOB_PRIOR_GENERATION_KEY)


def _source(name, data):
    return [state.Row("item", 1, json.loads(data)["item"].encode())]


def _verify(name, data):
    return state.canonical_digest((state.Row("item", 1, json.loads(data.decode())["item"].encode()),))


def _export(rows):
    yield "toy.json", (json.dumps({"item": rows[0].value.decode()}, indent=2) + "\n").encode()


TOY = state.Domain("toy", 1, (state.Source("toy.json", writer_lock="json_io"),),
                   _source, _verify, _export, lambda rows: ())


def markers(root):
    with closing(sqlite3.connect((root / "runtime.db").as_uri() + "?mode=ro", uri=True)) as db:
        rows = dict(db.execute("SELECT key,value FROM metadata"))
    return tuple(rows.get(name) for name in HEADERS)


def seed(home, owner, generation):
    root = home / "owners" / owner
    root.mkdir(mode=0o700, parents=True)
    path = root / "runtime.db"
    ensure_private_sqlite_birth(path)
    with RuntimeRepository(path).transaction() as db:
        if generation is not None:
            db.execute("INSERT INTO metadata VALUES('schema_generation',?)", (generation,))
        if generation == "2":
            db.executemany("INSERT INTO metadata VALUES(?,?)", (
                (HEADERS[1], schema.TOOL_RESULT_BLOB_GENERATION_OWNER), (HEADERS[2], "absent")))
    json_io.write_private_json_file_atomic(root / "toy.json", {"item": "sample"})
    return markers(root)


def take_shells_for_older_packages(patch):
    """测试里的 .run 是空壳：当作认得全部监控设置的旧包，真的拆包另有 test_fc_older_package 测。"""
    from agent_py_agent.agent.scheduler.policy import POLICY_DEFAULTS
    from agent_py_agent.cli import older_package

    patch.setattr(older_package, "older_than_installed",
                  lambda package, prefix: older_package.OlderPackage("旧包", frozenset(POLICY_DEFAULTS)))


def setup_toy(prefix, patch):
    from agent_py_agent.agent.user_space import storage_activation as activation
    from agent_py_agent.agent.user_space import storage_control as control

    take_shells_for_older_packages(patch)
    events = []
    target = prefix / "runtime-toy"
    target.mkdir(parents=True)
    (target / "my-agent-release.json").write_text("{}")
    layout = fence.RuntimeLayout(target, prefix)
    proc = fence.RuntimeProcess(os.getpid(), 123, Path(target.name), "target", "exec_path")
    context = SimpleNamespace(events=events, result=fence.FenceResult("ready", targets=(proc,)),
                              stop=0, home=prefix / "data", prefix=prefix)

    def observe(value, *, inventory_factory):
        assert value == layout and inventory_factory is fence.HostInventory
        events.append("discover")
        return context.result

    def activate(root, *, ready, proof_for, deadline_s):
        assert ready and markers(root)[0] == "3"
        events.append(root.relative_to(context.home / "owners").as_posix())
        return {"toy": (state.activate(root, TOY, ready=ready), None)}

    def stop(command, **options):
        assert command == [str(prefix / "bin/my-agent"), "gateway", "stop", "--timeout", "10"]
        events.append("fast_stop")
        if hasattr(context, "stopped_result"):
            context.result = context.stopped_result
        return SimpleNamespace(returncode=context.stop)

    patch.setattr(fence, "discover_runtime_processes", observe)
    patch.setattr(activation, "current_layout", lambda prefix=None: layout)
    patch.setattr(install, "_private_release_marker", lambda: (prefix, True))
    patch.setattr(process_spawn, "spawn_run", stop)
    patch.setattr(install.os, "execvp", lambda *a: pytest.fail("no exec"))
    patch.setattr(control, "ENABLED", (control.Entry((TOY,), activate, lambda *a: None, lambda root: True),))
    context.runner = activation.Activation(context.home)
    return context


@pytest.fixture
def toy(tmp_path, monkeypatch):
    ctx = setup_toy(tmp_path.resolve(), monkeypatch)
    ctx.before = {LOCAL: seed(ctx.home, LOCAL, None), USER: seed(ctx.home, USER, "2")}
    return ctx


def finish(ctx):
    for _ in range(8):
        ctx.runner.tick()
        if ctx.runner.idle:
            return
    pytest.fail("pass did not finish")


def test_passive_update_validates_only(tmp_path, monkeypatch):
    package = tmp_path / "older.run"
    package.write_bytes(b"inert")
    take_shells_for_older_packages(monkeypatch)
    monkeypatch.setattr(install, "_private_release_marker", lambda: (tmp_path, True))
    monkeypatch.setattr(install.os, "execvp", lambda *a: pytest.fail("check must not exec"))
    monkeypatch.setattr(process_spawn, "spawn_run", lambda *a, **kw: pytest.fail("check must not stop"))
    assert update.cmd_update(SimpleNamespace(package=package, check=True)) == 0


def test_closed_registry_has_no_tick_io(tmp_path, monkeypatch):
    from agent_py_agent.agent.user_space import storage_control as control
    from agent_py_agent.cli.gateway_loops import _GatewayOwnerMaintenanceController as Controller

    monkeypatch.setattr(control, "ENABLED", ())
    scan, opens = Mock(), Mock()
    monkeypatch.setattr(control, "ledger", opens)
    monkeypatch.setattr(fence, "discover_runtime_processes", scan)
    controller = object.__new__(Controller)
    for _ in range(100):
        controller._tick_storage()
    assert scan.call_count == opens.call_count == 0


@pytest.mark.parametrize("reason", ["old_runtime_alive", "unattributed", "inventory_gap"])
def test_fence_then_resume_then_dirty(toy, monkeypatch, reason):
    from agent_py_agent.agent.user_space import storage_activation as activation
    from agent_py_agent.agent.user_space import storage_control as control

    ready = toy.result
    toy.result = fence.FenceResult(reason)
    toy.runner.tick()
    assert toy.events == ["discover"]
    assert control.status(toy.home)["reason"] == reason
    assert all(markers(toy.home / "owners" / k) == v for k, v in toy.before.items())
    toy.result = ready
    toy.runner = activation.Activation(toy.home)
    toy.runner.tick()
    assert toy.events[-2:] == ["discover", LOCAL]
    toy.runner = activation.Activation(toy.home)
    finish(toy)
    assert toy.events == ["discover", "discover", LOCAL, "discover", USER]
    assert all(row["activated"] == 1 for row in control.status(toy.home)["counts"].values())
    toy.events.clear()
    with monkeypatch.context() as patch:
        opens = Mock(wraps=control.ledger)
        patch.setattr(control, "ledger", opens)
        for _ in range(100):
            toy.runner.tick()
        assert not toy.events and not opens.call_count
    toy.runner.notify(USER)
    finish(toy)
    assert toy.events == ["discover", USER]


@pytest.mark.parametrize("code", ["busy", "delta_pending", "source_invalid", "source_unverified",
                                  "RETIRE_SOURCE_CHANGED", "RETIRE_SOURCE_REAPPEARED", "RETIRE_PROOF_CHANGED",
                                  "RETIRE_LOCK_BUSY", "RETIRE_ASIDE_UNVERIFIED"])
def test_per_owner_disposition(toy, monkeypatch, code):
    from agent_py_agent.agent.user_space import storage_control as control

    seen = []
    entry = control.ENABLED[0]

    def provider(root, domain, previous):
        seen.append(previous)
        return SimpleNamespace(binding=lambda: "fixture-grant")

    def invoke(root, **kwargs):
        outcome = entry.activate(root, **kwargs)
        if root.name == "main":
            return outcome
        kwargs["proof_for"](TOY)
        if len(seen) > 1:
            return outcome
        if code.startswith("RETIRE_"):
            return {"toy": (outcome["toy"][0], state.RetireResult(code))}
        return {"toy": (state.Result(code), None)}

    monkeypatch.setattr(control, "ENABLED", (control.Entry((TOY,), invoke, provider, lambda root: True),))
    toy.runner.tick()
    toy.runner.tick()
    report = control.status(toy.home)
    assert report["reason"] == code and report["counts"]["local"]["activated"] == 1
    with control.snapshot(toy.home) as db:
        row = db.execute("SELECT proofs FROM queue WHERE owner=?", (USER,)).fetchone()
    if code in control.RETRY:
        assert row and bool(json.loads(row[0])) == (code in {"RETIRE_PROOF_CHANGED", "RETIRE_LOCK_BUSY"})
        finish(toy)
        assert toy.events.count(USER) == 2
        assert seen == [None, "fixture-grant" if code in {"RETIRE_PROOF_CHANGED", "RETIRE_LOCK_BUSY"} else None]
    else:
        assert not row and toy.runner.idle and report["counts"]["feishu"]["failed"] == 1


def test_raised_local_failure_does_not_hide_provider_result(toy, monkeypatch):
    from agent_py_agent.agent.user_space import storage_control as control

    entry = control.Entry((TOY,), lambda *a, **kw: {"toy": (state.Result("source_invalid"), None)},
                          lambda *a: None, lambda root: True)
    monkeypatch.setattr(control, "ENABLED", (entry,))
    finish(toy)
    assert markers(toy.home / "owners" / USER)[0] == "3"
    assert all(row["failed"] == 1 for row in control.status(toy.home)["counts"].values())


@pytest.mark.parametrize("via_package", [False, True])
@pytest.mark.parametrize("fail", [None, *STEPS])
def test_rollback_steps_and_installer(toy, via_package, fail, monkeypatch, capsys):
    from agent_py_agent.agent.user_space import storage_control as control
    from agent_py_agent.agent.user_space import storage_handoff as batch

    finish(toy)
    events = toy.events
    events.clear()
    package = toy.prefix / "older.run"
    package.write_bytes(b"inert")

    class HandedOff(Exception):
        pass

    def handoff(program, argv):
        assert program == "bash" and argv == ["bash", str(package), "--update", "--prefix", str(toy.prefix)]
        assert not control.pending(toy.home)
        events.append("exec")
        raise HandedOff

    def hook(module, method, step):
        original = getattr(module, method)

        def called(*args, **kwargs):
            events.append(step)
            if step == fail:
                raise InterruptedError("private-test-detail")
            return original(*args, **kwargs)
        monkeypatch.setattr(module, method, called)

    monkeypatch.setattr(install.os, "execvp", handoff)
    hook(export, "_prepare", "export")
    hook(export, "restore_storage_generation", "restore")
    hook(batch, "handoff", "handoff")
    if fail == "fast_stop":
        toy.stop = 1
    if fail == "discover":
        toy.stopped_result = fence.FenceResult("ready", targets=toy.result.targets * 2)

    def run():
        if via_package:
            return update.cmd_update(SimpleNamespace(package=package, check=False))
        return main(["storage", "export-back", "--all"])

    if fail is None and via_package:
        with pytest.raises(HandedOff):
            run()
    else:
        assert run() == int(fail is not None)
    output = capsys.readouterr().out
    assert "private-test-detail" not in output
    lines = output.splitlines()
    expected = STEPS[:STEPS.index(fail) + 1] if fail else STEPS
    assert [line.split()[0] for line in lines] == expected
    assert events[:2] == ["discover", "fast_stop"]
    assert list(dict.fromkeys(events[1:])) == expected + (["exec"] if via_package and not fail else [])
    if fail:
        assert fail + "_failed" in lines[-1] and "exec" not in events
        if fail in ("export", "restore", "handoff"):
            assert control.pending(toy.home)
            assert update._check_package_storage(toy.prefix) == "storage_export_required"
            fail = None
            assert main(["storage", "export-back", "--all"]) == 0
        else:
            assert all(markers(toy.home / "owners" / key)[0] == "3" for key in toy.before)
            return
    assert not control.pending(toy.home)
    assert all(markers(toy.home / "owners" / key) == old for key, old in toy.before.items())


def test_a_newer_package_goes_on_with_the_layout_of_today(toy, monkeypatch, capsys):
    """同一版或更新的包认得现在的数据：不停服务、不导回，直接交给安装器；上次导回没做完时仍先接着做完。"""
    from agent_py_agent.agent.user_space import storage_control as control
    from agent_py_agent.cli import older_package

    finish(toy)
    monkeypatch.setattr(older_package, "older_than_installed", lambda package, prefix: None)
    package = toy.prefix / "newer.run"
    package.write_bytes(b"inert")

    class HandedOff(Exception):
        pass

    def handoff(program, argv):
        assert (program, argv) == ("bash", ["bash", str(package), "--update", "--prefix", str(toy.prefix)])
        raise HandedOff

    monkeypatch.setattr(install.os, "execvp", handoff)
    toy.events.clear()
    assert update.cmd_update(SimpleNamespace(package=package, check=True)) == 0
    with pytest.raises(HandedOff):
        update.cmd_update(SimpleNamespace(package=package, check=False))
    assert toy.events == [] and "导回" not in capsys.readouterr().out
    assert all(markers(toy.home / "owners" / key)[0] == "3" for key in toy.before)

    with monkeypatch.context() as patch:
        patch.setattr(export, "restore_storage_generation", Mock(side_effect=InterruptedError))
        assert main(["storage", "export-back", "--all"]) == 1
    assert control.pending(toy.home)
    with pytest.raises(HandedOff):
        update.cmd_update(SimpleNamespace(package=package, check=False))
    assert not control.pending(toy.home)
    assert all(markers(toy.home / "owners" / key) == old for key, old in toy.before.items())


@pytest.mark.parametrize("owner", [LOCAL, USER])
def test_rollback_skips_never_initialized_legacy_runtime_db(toy, owner, capsys):
    # 线上 local/main 自 10-22 起有一个 0 字节、0644 的 data/runtime.db；它是旧位置目标，没有任何表。
    stray = toy.home / "owners" / owner / "data" / "runtime.db"
    stray.parent.mkdir(exist_ok=True)
    stray.touch()
    stray.chmod(0o644)
    finish(toy)
    assert all(markers(toy.home / "owners" / key)[0] == "3" for key in toy.before)
    assert main(["storage", "export-back", "--all"]) == 0
    assert [line.split()[0] for line in capsys.readouterr().out.splitlines()] == STEPS
    assert all(markers(toy.home / "owners" / key) == old for key, old in toy.before.items())
    assert stray.stat().st_size == 0


def test_no_implicit_stop_or_unsafe_handoff(toy, capsys):
    finish(toy)
    toy.events.clear()
    assert main(["storage", "export-back"]) == 1
    assert main(["storage", "export-back", "--a"]) == 2
    assert main(["storage", "export-back", "--owner", LOCAL]) == 1
    assert main(["storage", "export-back", "--all", "--dry-run"]) == 0
    package = toy.prefix / "older.run"
    package.write_bytes(b"inert")
    assert update.cmd_update(SimpleNamespace(package=package, check=True)) == 1
    assert not toy.events
    me, = toy.result.targets
    toy.result = fence.FenceResult("ready", targets=(fence.RuntimeProcess(
        me.pid, me.start_ns, me.runtime_path, me.kind, "argv_path"),))
    assert update.cmd_update(SimpleNamespace(package=package)) == 1
    assert "discover_failed" in capsys.readouterr().out
    assert toy.events == ["discover"]
    assert all(markers(toy.home / "owners" / owner)[0] == "3" for owner in toy.before)


def _cold_clock(monkeypatch):
    # 只推进文件新鲜度判断的时钟，实际数据库、侧车、目录身份与版本仍由产品代码核验。
    from agent_py_agent.agent.common import cache_freshness

    monkeypatch.setattr(cache_freshness, "time", SimpleNamespace(
        time=lambda: time.time() + cache_freshness.CACHE_TRUST_AGE_SECONDS + 1))


def _cold_runtime(root):
    # 造样时 markers 的只读连接可留下空 WAL。最后一个普通读写连接正常关闭后才是冷样。
    with closing(sqlite3.connect(root / "runtime.db")) as db:
        db.execute("SELECT key FROM metadata LIMIT 1").fetchone()
    assert all(not (root / name).exists() for name in ("runtime.db-wal", "runtime.db-shm"))


def test_lazy_startup_and_verified_cold_users(toy, monkeypatch):
    from agent_py_agent.agent import owner_wake_discovery
    from agent_py_agent.agent.user_space import storage_control as control
    from agent_py_agent.cli.gateway_loops import _GatewayOwnerMaintenanceController as Controller

    monkeypatch.setattr(control, "ENABLED", ())
    for owner in (LOCAL, USER):
        _cold_runtime(toy.home / "owners" / owner)
    _cold_clock(monkeypatch)
    page = Mock(wraps=owner_wake_discovery.discover_owner_home_page)
    monkeypatch.setattr(owner_wake_discovery, "discover_owner_home_page", page)
    opens = Mock(wraps=control.runtime_snapshot)
    monkeypatch.setattr(control, "runtime_snapshot", opens)
    probe = Mock(wraps=state.domain_moved)
    monkeypatch.setattr(state, "domain_moved", probe)
    controller = object.__new__(Controller)
    controller._base_home = SimpleNamespace(root=toy.home)
    controller.run(SimpleNamespace(is_set=lambda: False))
    assert page.call_count == opens.call_count == 0
    for n, owner in enumerate((LOCAL, USER), 1):
        path = toy.home / "owners" / owner / "data/maintenance.json"
        for _ in range(100):
            assert not core.CoreStateIO.maintenance.route(path).routed()
        # 看不到状态库并非未迁移的证明；需先在该户运行库核实没有准备或发表见证。
        assert opens.call_count == n
    assert probe.call_count == 0


@pytest.mark.parametrize("debt", [LOCAL, USER])
def test_route_debt_and_unknown_never_silently_choose_legacy(toy, monkeypatch, caplog, capsys, debt):
    from agent_py_agent.agent.user_space import storage_control as control

    root = toy.home / "owners" / debt
    other = toy.home / "owners" / (LOCAL if debt == USER else USER)
    assert state.activate(root, TOY, ready=True).state == "imported"
    monkeypatch.setattr(control, "ENABLED", ())
    _cold_clock(monkeypatch)
    read = control._inventory_row
    visits = []

    def observe(path):
        visits.append(path)
        if path == other:
            raise state.OwnerStateError("OWNER_STATE_IDENTITY_CHANGED")
        return read(path)

    monkeypatch.setattr(control, "_inventory_row", observe)
    assert core.route(root / "toy.json", TOY).routed()
    assert "STORAGE_UNREGISTERED_MOVED_DOMAIN" in caplog.text
    assert control.needs_route(other, core.MAINTENANCE)
    assert "OWNER_STATE_IDENTITY_CHANGED" in caplog.text
    assert not control.needs_route(root, core.MAINTENANCE)
    assert control.needs_route(root, TOY) and visits == [root, other]
    assert "ou_synth" not in caplog.text
    visits.clear()
    main(["storage", "inspect", "--home", str(toy.home), "--owner", debt, "--json"])
    routes = json.loads(capsys.readouterr().out)["routes"]
    assert visits == [root] and routes["scope"] == "inspection"
    assert routes["decisions"] == routes["exact"] == 1
    assert routes["reasons"]["STORAGE_UNREGISTERED_MOVED_DOMAIN"]["count"] == 1
    main(["storage", "inspect", "--home", str(toy.home), "--json"])
    both = json.loads(capsys.readouterr().out)["routes"]
    assert both["decisions"] == both["exact"] == 2
    assert both["reasons"]["OWNER_STATE_IDENTITY_CHANGED"]["count"] == 1
    assert "ou_synth" not in str(both)
    main(["storage", "inspect", "--home", str(toy.home)])
    assert "OWNER_STATE_IDENTITY_CHANGED=1" in capsys.readouterr().out


def test_activation_and_export_drop_only_visited_slots(toy, monkeypatch):
    from agent_py_agent.agent.user_space import storage_control as control

    roots = [toy.home / "owners" / owner for owner in (LOCAL, USER)]
    for root in roots:
        assert not control.needs_route(root, core.MAINTENANCE)
        assert root in state._ROUTE_SLOTS
    toy.runner.tick()
    assert roots[0] not in state._ROUTE_SLOTS and roots[1] in state._ROUTE_SLOTS
    finish(toy)
    assert all(root not in state._ROUTE_SLOTS for root in roots)
    with monkeypatch.context() as patch:
        patch.setattr(control, "ENABLED", ())
        for root in roots:
            assert core.route(root / "toy.json", TOY).routed()
    assert main(["storage", "export-back", "--all"]) == 0
    monkeypatch.setattr(control, "ENABLED", ())
    for root in roots:
        assert root not in state._ROUTE_SLOTS
        assert not core.route(root / "toy.json", TOY).routed()


@pytest.mark.parametrize("owner", [LOCAL, USER])
def test_preparing_without_state_overrides_a_cold_decision(toy, monkeypatch, owner):
    from agent_py_agent.agent.user_space import storage_control as control

    monkeypatch.setattr(control, "ENABLED", ())
    _cold_clock(monkeypatch)
    root = toy.home / "owners" / owner
    _cold_runtime(root)
    assert not control.needs_route(root, TOY)
    assert "row" in state._ROUTE_SLOTS[root]
    with state._owner(root) as target:
        epoch = target.key + ":" + "0" * 32
    with closing(sqlite3.connect(root / "runtime.db")) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        db.execute("SELECT key FROM metadata LIMIT 1").fetchone()
        assert (root / "runtime.db-wal").exists()
        assert not control.needs_route(root, TOY)
        assert "row" not in state._ROUTE_SLOTS[root]
        db.execute("INSERT INTO metadata VALUES(?,?)", (state._PREPARE, epoch))
        db.commit()
        assert control.needs_route(root, TOY)
        with pytest.raises(state.OwnerStateError, match="OWNER_STATE_NOT_CONFIRMED"):
            core.route(root / "toy.json", TOY).routed()
    assert control.needs_route(root, TOY)
    assert not (root / "owner_state.sqlite3").exists()


def test_invalidated_read_cannot_repopulate_slot(toy, monkeypatch, caplog):
    from agent_py_agent.agent.user_space import storage_control as control

    root = toy.home / "owners" / LOCAL
    _cold_clock(monkeypatch)

    def detached(path):
        state._ROUTE_SLOTS.pop(path)
        return False, ()

    monkeypatch.setattr(control, "_inventory_row", detached)
    assert control.needs_route(root, core.MAINTENANCE)
    assert root not in state._ROUTE_SLOTS
    assert "STORAGE_ROUTE_INVENTORY_UNVERIFIED" in caplog.text


@pytest.mark.parametrize("owner", [LOCAL, USER])
def test_legacy_writers_always_recheck_inside_existing_lock(toy, monkeypatch, owner):
    from agent_py_agent.agent.user_space import storage_control as control

    root = toy.home / "owners" / owner
    _cold_runtime(root)
    monkeypatch.setattr(control, "ENABLED", ())
    _cold_clock(monkeypatch)
    exact = Mock(wraps=state.domain_moved_exact)
    monkeypatch.setattr(state, "domain_moved_exact", exact)
    for access in (core.CoreStateIO.maintenance, core.CoreStateIO.cursor, core.CoreStateIO.decision):
        path = root / access.domain.sources[0].pattern
        path.parent.mkdir(parents=True, exist_ok=True)
        assert not access.route(path).routed()
        assert "row" in state._ROUTE_SLOTS[root]
        with access.writer(path) as current:
            assert current.moved is False
            exact.assert_called_once_with(root, access.domain)
        exact.reset_mock()


def test_unstable_two_database_snapshot_does_not_exclude_unlisted_domain(toy, monkeypatch):
    from agent_py_agent.agent.user_space import storage_control as control

    root = toy.home / "owners" / LOCAL
    assert state.activate(root, TOY, ready=True).state == "imported"
    monkeypatch.setattr(control, "ENABLED", ())
    monkeypatch.setattr(control, "_route_stamp", lambda path: None)
    assert control.needs_route(root, TOY)
    assert control.needs_route(root, core.MAINTENANCE)
    assert "row" not in state._ROUTE_SLOTS[root]


def test_status_and_inspect_share_activation_without_identity(toy, monkeypatch, capsys):
    from agent_py_agent.cli import (
        common,
        local_status_payload,
        local_status_snapshot,
        local_status_view,
    )

    finish(toy)
    main(["storage", "inspect", "--home", str(toy.home), "--json"])
    data = json.loads(capsys.readouterr().out)["activation"]
    assert data["enabled_domains"] == ["toy"] and data["cursor"]["done"]
    assert data["discovery"] == "ready" and "ou_synth" not in str(data)
    assert all(r == {"activated": 1, "dormant": 0, "failed": 0} for r in data["counts"].values())
    ctx = SimpleNamespace(home_paths=SimpleNamespace(root=toy.home))
    snapshot = SimpleNamespace(coverage={}, running=SimpleNamespace(pid=None), state={},
                               phase="stopped", heartbeat={}, state_error=None, heartbeat_error=None)
    monkeypatch.setattr(common, "make_lightweight_cli_agent_context", lambda args: ctx)
    for name, value in (("gateway_paths", {}), ("read_gateway_status_snapshot", snapshot),
                        ("read_gateway_status_counts", ({}, {})), ("_local_store_status", ({}, [])),
                        ("_subagent_board", None), ("_capacity_residual", None), ("_gateway_build_identity", {})):
        monkeypatch.setattr(local_status_snapshot, name, Mock(return_value=value))
    # 466 起状态文本还会打印主机投递作废汇总；替身载荷补上空汇总（真实载荷总带这一项）。
    monkeypatch.setattr(local_status_payload, "build_status_payload",
                        lambda ctx: {"gateway": {}, "host_delivery_discards": {}})
    monkeypatch.setattr(local_status_payload, "build_status_suggestions", lambda payload: [])
    monkeypatch.setattr(local_status_view, "print_status_human", lambda ctx: None)
    assert main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["storage_activation"] == data
    assert main(["status"]) == 0
    line, = capsys.readouterr().out.splitlines()
    assert "toy" in line and "feishu=1/0/0" in line


def test_full_package_flag_required_before_active_action(toy):
    import argparse

    parser = argparse.ArgumentParser()
    update.add_update_subcommand(parser.add_subparsers())
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["update", "--p", "older.run"])
    assert exc.value.code == 2 and not toy.events
    args = parser.parse_args(["update", "--package", "older.run"])
    assert args.func is update.cmd_update and not args.check


def test_gateway_single_slice_and_existing_permissions(toy):
    from agent_py_agent.cli.gateway_loops import _GatewayOwnerMaintenanceController as Controller

    folder = toy.home / "system"
    folder.mkdir()
    folder.chmod(0o755)
    ctrl = object.__new__(Controller)
    ctrl._base_home = SimpleNamespace(root=toy.home)
    commits = []

    def commit(callback, *, watermark):
        commits.append(watermark)
        callback()

    ctrl._commit_base_maintenance = commit
    ctrl._tick_storage()
    assert toy.events == ["discover", LOCAL]
    ctrl._tick_storage()
    assert toy.events == ["discover", LOCAL, "discover", USER]
    ctrl._tick_storage()
    assert commits == ["storage_activation"] * 2
    assert folder.stat().st_mode & 0o777 == 0o755
    assert (folder / "storage-control.sqlite3").stat().st_mode & 0o777 == 0o600


def test_missing_main_allows_feishu_and_its_own_later_notification(tmp_path, monkeypatch):
    from agent_py_agent.agent.user_space import storage_control as control

    ctx = setup_toy(tmp_path.resolve(), monkeypatch)
    seed(ctx.home, USER, "1")
    finish(ctx)
    assert ctx.events == ["discover", USER] and control.status(ctx.home)["reason"] == "ready"
    assert markers(ctx.home / "owners" / USER)[0] == "3"
    seed(ctx.home, LOCAL, None)
    ctx.runner.notify(LOCAL)
    finish(ctx)
    assert ctx.events[-4:] == ["discover", LOCAL, "discover", USER]


def test_dirty_during_dirty_slice_survives_commit(toy, monkeypatch):
    from agent_py_agent.agent.user_space import storage_control as control

    finish(toy)
    toy.events.clear()
    entry, = control.ENABLED

    def notify_once(root, **kwargs):
        outcome = entry.activate(root, **kwargs)
        if toy.events.count(USER) == 1:
            toy.runner.notify(USER)
        return outcome

    monkeypatch.setattr(control, "ENABLED", (control.Entry((TOY,), notify_once, entry.proof_for, entry.eligible),))
    toy.runner.notify(USER)
    finish(toy)
    assert toy.events == ["discover", USER, "discover", USER]


def test_closed_registration_refuses_degraded_package_without_stopping(toy, monkeypatch, capsys):
    from agent_py_agent.agent.user_space import storage_control as control

    finish(toy)
    toy.events.clear()
    package = toy.prefix / "older.run"
    package.write_bytes(b"inert")
    monkeypatch.setattr(control, "ENABLED", ())
    assert update.cmd_update(SimpleNamespace(package=package)) == 1
    assert "disabled" in capsys.readouterr().out and not toy.events
    assert all(markers(toy.home / "owners" / owner)[0] == "3" for owner in (LOCAL, USER))


@pytest.mark.parametrize("owner", [LOCAL, USER])
def test_readable_legacy_modes_and_uncertain_route(tmp_path, monkeypatch, caplog, owner):
    from agent_py_agent.agent.user_space import storage_activation as activation
    from agent_py_agent.agent.user_space import storage_control as control

    home = tmp_path.resolve()
    root = home / "owners" / owner
    path = root / "runtime.db"
    if owner != LOCAL:
        (home / "owners" / LOCAL).mkdir(parents=True)
    # 只控制本次全新合成件的出生权限，不修复或重新赋权任何存量路径。
    previous = os.umask(0o022)
    try:
        root.mkdir(mode=0o755, parents=True)
        with path.open("xb"):
            pass
    finally:
        os.umask(previous)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.execute("INSERT INTO metadata VALUES('schema_generation','1')")
    assert not activation._raised(root)
    monkeypatch.setattr(control, "ENABLED", ())
    assert not control.needs_route(root, core.MAINTENANCE)
    (root / "data").mkdir()
    with core.CoreStateIO.maintenance.writer(root / "data/maintenance.json") as current:
        assert current.moved is False
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO metadata VALUES(?,?)", (state._WITNESS, "incomplete"))
    assert control.needs_route(root, core.MAINTENANCE)
    assert "OWNER_STATE_MISSING_WITH_WITNESS" in caplog.text
    assert root.stat().st_mode & 0o777 == 0o755
    assert path.stat().st_mode & 0o777 == 0o644


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_runtime_sidefile_requires_nonwritable_observation(tmp_path, suffix):
    from agent_py_agent.agent.io.readonly_sqlite import _regular_file_stat
    from agent_py_agent.agent.user_space import storage_control as control

    path = tmp_path.resolve() / "runtime.db"
    side = path.with_name(path.name + suffix)
    with side.open("xb"):
        pass
    before = side.stat()
    control._runtime_sidefiles(path, _regular_file_stat)
    for mode in (0o100664, 0o100646):
        def observe(leaf, *, require_owner, mode=mode):
            assert require_owner is True
            return SimpleNamespace(st_mode=mode) if leaf == side else None

        with pytest.raises(PermissionError, match="runtime_sidefile_unverified"):
            control._runtime_sidefiles(path, observe)
    assert side.stat() == before


def test_package_operator_scope_includes_explicit_home(toy, monkeypatch):
    from agent_py_agent.agent.user_space import storage_handoff as batch
    from agent_py_agent.cli.storage_export import package_scope

    assert package_scope(toy.prefix).roots == (toy.home,)
    custom = toy.prefix / "second-home"
    custom.mkdir()
    path = toy.home / "config/agent_config.yaml"
    path.parent.mkdir()
    path.write_text(f'my_agent_home: "{custom}"\n')
    assert package_scope(toy.prefix).roots == (toy.home, custom)
    finish(toy)
    toy.events.clear()
    package = toy.prefix / "older.run"
    package.write_bytes(b"inert")
    freeze = Mock(wraps=batch.freeze)
    monkeypatch.setattr(batch, "freeze", freeze)

    class Installed(Exception):
        pass

    def execute(program, command):
        assert program == "bash" and command[1] == str(package)
        toy.events.append("exec")
        raise Installed

    monkeypatch.setattr(install.os, "execvp", execute)
    with pytest.raises(Installed):
        update.cmd_update(SimpleNamespace(package=package))
    freeze.assert_called_once_with((toy.home, custom))
    assert toy.events[:3] == ["discover", "fast_stop", "discover"] and toy.events[-1] == "exec"
    assert all(markers(toy.home / "owners" / name) == old for name, old in toy.before.items())


@pytest.mark.parametrize("issue", ["invalid", "unreadable", "absent_root", "unstable"])
def test_package_unknown_metadata_never_stops_or_installs(toy, monkeypatch, issue):
    from agent_py_agent.agent.common import nofollow_fs
    from agent_py_agent.cli import storage_export

    finish(toy)
    toy.events.clear()
    package = toy.prefix / "older.run"
    package.write_bytes(b"inert")
    path = toy.home / "config/agent_config.yaml"
    path.parent.mkdir()
    home = toy.prefix / "missing" if issue == "absent_root" else toy.home
    path.write_text("my_agent_home: [bad" if issue == "invalid" else f'my_agent_home: "{home}"\n')
    if issue == "unreadable":
        monkeypatch.setattr(nofollow_fs, "read_bytes_snapshot_beneath", Mock(side_effect=PermissionError))
    if issue == "unstable":
        observed = storage_export.package_scope(toy.prefix)
        later = storage_export.OperatorScope(observed.roots, ("changed",))
        monkeypatch.setattr(storage_export, "package_scope", Mock(side_effect=[observed, later, observed, later]))
    assert update.cmd_update(SimpleNamespace(package=package)) == 1
    assert main(["storage", "export-back", "--all"]) == 1
    assert not toy.events
    assert all(markers(toy.home / "owners" / k)[0] == "3" for k in toy.before)


def test_config_stat_refuses_untrusted_metadata():
    from agent_py_agent.cli.storage_export import _config_stamp

    me = os.geteuid()
    for mode, links, uid in ((0o100664, 1, me), (0o100646, 1, me), (0o100600, 2, me), (0o100600, 1, me + 1)):
        with pytest.raises(ValueError, match="storage_inventory_unknown"):
            _config_stamp(SimpleNamespace(st_mode=mode, st_nlink=links, st_uid=uid))


@pytest.mark.parametrize("use_environment", [False, True])
def test_standalone_export_requires_bound_config_and_uses_its_home(toy, monkeypatch, use_environment):
    from agent_py_agent.cli.storage_export import package_scope

    finish(toy)
    toy.events.clear()
    path = toy.prefix / "operator.yaml"
    command = ["--config", str(path), "storage", "export-back", "--all"]
    monkeypatch.setattr(install, "_private_release_marker", lambda: None)

    def stop(argv, **options):
        assert argv[-6:] == ["--config", str(path), "gateway", "stop", "--timeout", "10"]
        toy.events.append("fast_stop")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(process_spawn, "spawn_run", stop)
    assert main(command) == 1 and not toy.events
    if use_environment:
        monkeypatch.setenv("MY_AGENT_HOME", str(toy.home))
        path.write_text("# no home setting\n")
    else:
        path.write_text(f'my_agent_home: "{toy.home}"\n')
    assert package_scope(None, path).roots == (toy.home,)
    assert main(command) == 0
    assert toy.events[:3] == ["discover", "fast_stop", "discover"]
    assert all(markers(toy.home / "owners" / name) == old for name, old in toy.before.items())


def test_absence_needs_two_consistent_observations(tmp_path):
    from agent_py_agent.cli.storage_export import _operator_child

    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        parent = os.fstat(fd)
        verify = Mock()
        race = Mock(side_effect=[FileNotFoundError, object()])
        with pytest.raises(ValueError, match="storage_inventory_unknown"):
            _operator_child(fd, "data", parent, verify, race)
        assert race.call_count == 2
        assert all(call.args == ("data",) and call.kwargs == {"dir_fd": fd, "follow_symlinks": False}
                   for call in race.call_args_list)
        stale = SimpleNamespace(st_dev=parent.st_dev, st_ino=parent.st_ino,
                                st_mtime_ns=parent.st_mtime_ns - 1, st_ctime_ns=parent.st_ctime_ns)
        with pytest.raises(ValueError, match="storage_inventory_unknown"):
            _operator_child(fd, "data", stale, verify, Mock(side_effect=FileNotFoundError))
    finally:
        os.close(fd)


@pytest.mark.parametrize("key", ["MY_AGENT_RUNTIME_CONFIG", "MY_AGENT_RUNTIME_CONFIG_LAYERS"])
def test_standalone_export_refuses_unbound_overlay_without_read(toy, monkeypatch, key, capsys):
    from agent_py_agent.agent.common import nofollow_fs
    from agent_py_agent.cli.storage_export import package_scope

    path = toy.prefix / "operator.yaml"
    path.write_text(f'my_agent_home: "{toy.home}"\n')
    monkeypatch.setattr(install, "_private_release_marker", lambda: None)
    monkeypatch.setenv(key, str(toy.prefix / "unbound-layer.yaml"))
    assert package_scope(toy.prefix).roots == (toy.home,)
    read = Mock(side_effect=AssertionError("unbound overlay"))
    monkeypatch.setattr(nofollow_fs, "read_bytes_snapshot_beneath", read)
    command = ["--config", str(path), "storage", "export-back", "--all"]
    assert main([*command, "--dry-run"]) == 0
    assert main(command) == 1
    assert "install_unverified" in capsys.readouterr().out
    read.assert_not_called()
    assert not toy.events


def _mixed_domains(toy, monkeypatch):
    from agent_py_agent.agent.local_storage import LocalStore
    from agent_py_agent.agent.runtime_db.storage_generation import raise_storage_generation
    from agent_py_agent.agent.user_space import local_store_short_body as short
    from agent_py_agent.agent.user_space import storage_control as control

    domains = core.DOMAINS + (state.LOCAL_STORE_SHORT_BODY,)
    monkeypatch.setattr(control, "ENABLED", (control.Entry(domains, None, None, None),))
    monkeypatch.setattr(short, "discover_runtime_processes", lambda *a, **k: toy.result)
    records = {}
    for owner in toy.before:
        root = toy.home / "owners" / owner
        assert raise_storage_generation(root / "runtime.db")
        for domain in core.DOMAINS:
            json_io.write_private_json_file_atomic(root / domain.sources[0].pattern, {"example": owner})
            assert state.activate(root, domain, ready=True).state == "imported"
        (root / "data/runtime.db").touch(mode=0o644)
        for name in ("z", "a"):
            db = root / "workspace/runtime/workspaces" / (name + root.name) / "local_store/local.db"
            store = LocalStore(db)
            result = short.activate_workspace(root, store, layout=None)
            assert result["state"] == "active"
            item = store.upsert_record(source_type="gateway_request", source_id=name, title=name,
                                       content=f"needle {owner} {name}", metadata={"status": "done"})
            assert not store._content_file(item.id).exists()
            records[db] = item
    return records


def test_mixed_domains_freeze_ordered_per_owner_and_resume_all(toy, monkeypatch, capsys):
    from agent_py_agent.agent.local_storage import LocalStore
    from agent_py_agent.agent.user_space import storage_control as control
    from agent_py_agent.agent.user_space import storage_handoff as batch

    records = _mixed_domains(toy, monkeypatch)
    saved, specs = batch.freeze((toy.home,))
    assert len(specs) == 2
    for spec in specs:
        local, = [g for g in spec.grants if g.domain is state.LOCAL_STORE_SHORT_BODY]
        assert local.targets == tuple(sorted(str(db.relative_to(spec.root))
                                             for db in records if db.is_relative_to(spec.root)))
    first, *rest = saved["owners"]
    a, b = first["workspaces"]
    inventory = batch._inventory((toy.home,))
    for invalid in (None, [], [b, a], [a, a], ["unknown.db"]):
        with pytest.raises(state.OwnerStateError, match="OWNER_STATE_EXPORT_INVENTORY_UNCONFIRMED"):
            batch._specs([dict(first, workspaces=invalid), *rest], inventory)
    # 停在全体导出之后、首户恢复之前。续做时见证已换代，不能靠旧见证重开域库。
    with monkeypatch.context() as patch:
        patch.setattr(export, "restore_storage_generation", Mock(side_effect=InterruptedError))
        assert main(["storage", "export-back", "--all"]) == 1
    assert "restore_failed" in capsys.readouterr().out
    assert batch.freeze((toy.home,)) == (saved, specs)
    assert main(["storage", "export-back", "--all"]) == 0
    assert [line.split()[0] for line in capsys.readouterr().out.splitlines()] == STEPS
    assert not control.pending(toy.home)
    for owner, prior in toy.before.items():
        root = toy.home / "owners" / owner
        assert markers(root) == prior and (root / "data/runtime.db").stat().st_size == 0
        for domain in core.DOMAINS:
            assert json.loads((root / domain.sources[0].pattern).read_bytes()) == {"example": owner}
    for db, item in records.items():
        assert LocalStore(db).get_record(item.id).content == item.content


def test_mixed_domains_refuse_unregistered_or_noncanonical_domain(toy, monkeypatch):
    from dataclasses import replace

    from agent_py_agent.agent.user_space import storage_control as control
    from agent_py_agent.agent.user_space import storage_handoff as batch

    _mixed_domains(toy, monkeypatch)
    for domains in (core.DOMAINS, core.DOMAINS + (replace(state.LOCAL_STORE_SHORT_BODY),),
                    core.DOMAINS + (state.LOCAL_STORE_SHORT_BODY, object())):
        monkeypatch.setattr(control, "ENABLED", (control.Entry(domains, None, None, None),))
        with pytest.raises(state.OwnerStateError, match="OWNER_STATE_EXPORT_INVENTORY_UNCONFIRMED"):
            batch.freeze((toy.home,))
        assert not control.pending(toy.home)
        assert all(markers(toy.home / "owners" / key)[0] == "3" for key in toy.before)
