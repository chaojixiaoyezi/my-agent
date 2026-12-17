"""导回的服务恢复边界。仅临时安装、合成两户和进程内服务替身。"""
from __future__ import annotations

import json
import sys
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import build_identity, process_spawn
from agent_py_agent.agent.common import installation_maintenance as install
from agent_py_agent.agent.gateway_parts import daemon_control
from agent_py_agent.agent.settings import load_config
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.agent.user_space import storage_activation as activation
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.agent.user_space import storage_export as export
from agent_py_agent.agent.user_space import storage_handoff as batch
from agent_py_agent.cli import storage_export as cli
from agent_py_agent.cli import supervisor, update
from agent_py_agent.tests import test_storage_retire_resume as resume
from agent_py_agent.tests import test_storage_wiring as wiring

_STOP = ("gateway", "stop", "--timeout", "10")
_START = ("gateway", "start", "--ready-timeout", "60")
_PAUSE = [("gateway", "supervisor-stop"), ("adapter", "stop"), _STOP]
_RESUME = [_START, ("adapter", "start", "--daemon", "--channel", "feishu"), ("gateway", "supervisor-start")]
_UNIT = "example-supervisor.service"
_EARLY = ("discover", "wal", "freeze")
_LATE = ("published", "export", "restore", "handoff")


def _write(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


def _adapter_state(ctx, value):
    _write(ctx.adapter, {**ctx.records["adapter"], "kind": "my-agent-adapter", **value})


@pytest.fixture
def app(tmp_path, monkeypatch):
    # 不让版本横幅的 Git 查询混进本例被记录的服务命令。
    monkeypatch.setattr(build_identity, "get_build_identity", lambda: {"version": "synthetic"})
    ctx = wiring.setup_toy(tmp_path.resolve(), monkeypatch)
    wiring.seed(ctx.home, wiring.LOCAL, None)
    wiring.seed(ctx.home, wiring.USER, "2")
    wiring.finish(ctx)
    ctx.config = ctx.home / "config/agent_config.yaml"
    ctx.config.parent.mkdir(exist_ok=True)
    ctx.service = ctx.prefix / "synthetic-service"
    ctx.service.mkdir(mode=0o700)
    ctx.config.write_text(f'my_agent_home: "{ctx.home}"\ngateway_workspace: "{ctx.service}"\n')
    ctx.package = ctx.prefix / "inert.run"
    ctx.package.write_bytes(b"inert")
    ctx.adapter = ctx.service / "adapter_state.json"
    own, = ctx.result.targets
    ctx.records = {}
    for index, name in enumerate(("gateway", "adapter", "supervisor"), 1):
        kind = "my-agent-supervisor" if name == "supervisor" else "my-agent-gateway"
        ctx.records[name] = {"pid": own.pid + index, "host_id": "synthetic",
                             "start_time": own.start_ns + index, "kind": kind}
        _write(ctx.service / f"{name}.pid", ctx.records[name])
    _adapter_state(ctx, {"channels": [{"name": "feishu"}], "requested_channel": "feishu"})
    ctx.live = set(ctx.records)
    ctx.launcher = [str(ctx.prefix / "bin/my-agent")]
    ctx.calls = []
    ctx.failure = None
    ctx.timeout = None
    ctx.unknown = None
    ctx.unit = "inactive"
    ctx.query = supervisor._user_systemctl_output

    # 进程、时钟和盘点共用一份合成状态；部分停服时，幸存服务不得从后续盘点消失。
    by_pid = {record["pid"]: name for name, record in ctx.records.items()}

    class Clock:
        def start_ns(self, pid):
            return own.start_ns if pid == own.pid else ctx.records[by_pid[pid]]["start_time"]

    def check(record):
        name = by_pid[record["pid"]]
        assert record == ctx.records[name]
        if name == ctx.unknown:
            return daemon_control.RunningPidReport(None, {"reason": "synthetic"})
        if name not in ctx.live:
            return daemon_control.RunningPidReport(None)
        return daemon_control.RunningPidReport(record["pid"], process_identity=record)

    def observe(path, *, cleanup_stale):
        assert not cleanup_stale and path.parent == ctx.service
        assert path.name in {"gateway.pid", "adapter.pid", "supervisor.pid"}
        return check(ctx.records[path.stem])

    discover = wiring.fence.discover_runtime_processes

    def inventory(layout, *, inventory_factory):
        assert inventory_factory is Clock
        result = discover(layout, inventory_factory=inventory_factory)
        running = tuple(replace(own, pid=rec["pid"], start_ns=rec["start_time"])
                        for name, rec in ctx.records.items() if name in ctx.live)
        return replace(result, targets=result.targets + running)

    def run(command, **kwargs):
        if command[:len(ctx.launcher)] != ctx.launcher:
            pytest.fail("unexpected launcher")
        action = tuple(command[len(ctx.launcher):])
        if action not in [*_PAUSE, *_RESUME, (*_RESUME[1][:-1], "all")]:
            pytest.fail("unexpected service action")
        ctx.calls.append(action)
        if action == ctx.timeout:
            raise TimeoutError
        if action == ctx.failure:
            return SimpleNamespace(returncode=2)
        service = "supervisor" if action[1].startswith("supervisor-") else action[0]
        if action[1].endswith("stop"):
            ctx.live.discard(service)
        else:
            ctx.live.add(service)
        return SimpleNamespace(returncode=0)

    def query(action, **kwargs):
        assert action == ["is-active", _UNIT]
        return ctx.unit

    def unit(actions):
        for action in actions:
            assert action in (["stop", _UNIT], ["start", _UNIT])
            ctx.calls.append(tuple(action))
            ctx.unit = "inactive" if action[0] == "stop" else "active"
        return True, []

    monkeypatch.setattr(wiring.fence, "HostInventory", Clock)
    monkeypatch.setattr(wiring.fence, "discover_runtime_processes", inventory)
    monkeypatch.setattr(daemon_control, "check_running_pid_record", check)
    monkeypatch.setattr(daemon_control, "get_running_pid_report", observe)
    monkeypatch.setattr(process_spawn, "spawn_run", run)
    monkeypatch.setattr(supervisor, "_user_systemctl_output", query)
    monkeypatch.setattr(supervisor, "_run_user_systemctl", unit)
    return ctx


def _interrupt(patch, point, before=None):
    module, method = {
        "discover": (activation, "discover"), "wal": (batch, "recover_stopped_wal"),
        "freeze": (batch, "freeze"), "published": (batch, "freeze"),
        "export": (export, "_prepare"), "restore": (export, "restore_storage_generation"),
        "handoff": (batch, "handoff"), "delivered": (batch, "handoff"),
    }[point]
    original = getattr(module, method)

    def interrupt(*args, **kwargs):
        if point in ("published", "delivered"):
            original(*args, **kwargs)
        if before is not None:
            before()
        raise InterruptedError("synthetic private detail")

    if point == "discover":
        # 原故障点在停服后第一次盘点，不能打在新增的只读预检上。
        stop = cli._Services.stop

        def after_stop(*args, **kwargs):
            stop(*args, **kwargs)
            patch.setattr(module, method, interrupt)

        patch.setattr(cli._Services, "stop", after_stop)
    else:
        patch.setattr(module, method, interrupt)


def _error(capsys, *prefix, reason=None):
    assert wiring.main([*prefix, "storage", "export-back", "--all", "--json"]) == 1
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    row = rows[-1]
    assert row["reason"] == (reason or row["step"] + "_failed"), row["message"]
    assert row["code"] in row["message"] and "synthetic private detail" not in row["message"]
    return row


@pytest.mark.parametrize("point", [*_EARLY, *_LATE, "delivered"])
@pytest.mark.parametrize("package", [False, True])
def test_restore_only_before_the_first_freeze(app, monkeypatch, capsys, point, package):
    _interrupt(monkeypatch, point)
    early = point in _EARLY
    frozen = point in _LATE
    if package:
        # 用真实 prepare 和代际复核；setup_toy 使任何 exec 都成为测试失败。
        assert update.cmd_update(SimpleNamespace(package=app.package)) == 1
        lines = capsys.readouterr().out.splitlines()
        assert "未安装" in lines[-1] and "InterruptedError" in lines[-1]
        text = lines[-1]
    else:
        row = _error(capsys)
        assert row["code"] == "InterruptedError"
        assert row["pending"] is frozen
        assert row["gateway"] == ("running" if early else "stopped")
        text = row["message"]
    assert control.pending(app.home) is frozen
    assert app.calls == _PAUSE + (_RESUME if early else [])
    if early:
        assert "当前版本" in text and "未导回" in text and "恢复" in text
        assert all(label in text for label in ("网关", "适配器", "监护"))
    else:
        assert "网关已停服" in text
        if frozen:
            assert "有已冻结" in text


@pytest.mark.parametrize("running", [True, False])
def test_no_unrequested_starts(app, monkeypatch, capsys, running):
    app.live = {"gateway"} if running else set()
    _interrupt(monkeypatch, "discover")
    row = _error(capsys)
    assert app.calls == ([_STOP, _START] if running else [_STOP])
    assert row["gateway"] == ("running" if running else "stopped")


@pytest.mark.parametrize("channel", [None, "all"])
def test_adapter_alone_uses_the_observed_channel(app, monkeypatch, capsys, channel):
    app.live = {"adapter"}
    _adapter_state(app, {"channels": [{"name": "feishu"}], "requested_channel": channel})
    _interrupt(monkeypatch, "freeze")
    assert _error(capsys)["gateway"] == "stopped"
    assert app.calls == [_PAUSE[1], _STOP, (*_RESUME[1][:-1], channel or "feishu")]


@pytest.mark.parametrize("other_services", [False, True])
def test_source_checkout_controls_only_its_bound_gateway(app, monkeypatch, capsys, other_services):
    monkeypatch.setattr(install, "_private_release_marker", lambda: None)
    args = ["--config", str(app.config)]
    app.launcher = [sys.executable, "-m", "agent_py_agent", *args]
    if not other_services:
        app.live = {"gateway"}
    _interrupt(monkeypatch, "discover")
    row = _error(capsys, *args)
    if other_services:
        assert row["reason"] == "discover_failed" and row["gateway"] == "unchanged"
        assert row["pending"] is False and not app.calls
        return
    assert row["gateway"] == "running"
    assert app.calls == [_STOP, _START]


@pytest.mark.parametrize("activity", ["active", "activating", "reloading", "inactive"])
def test_registered_unit_only_restores_if_active(app, monkeypatch, capsys, activity):
    app.unit = activity
    app.live = {"gateway"}
    _write(app.service / "supervisor_service.json", {"unit_name": _UNIT})
    _interrupt(monkeypatch, "discover")
    assert _error(capsys)["gateway"] == "running"
    expected = [_STOP, _START]
    if activity != "inactive":
        expected = [("stop", _UNIT), *expected, ("start", _UNIT)]
    assert app.calls == expected


@pytest.mark.parametrize(("failed", "label"), list(zip(_RESUME, ("网关", "适配器", "监护"), strict=True)))
def test_failed_restart_never_erases_the_cause_or_other_obligations(app, monkeypatch, capsys, failed, label):
    app.failure = failed
    _interrupt(monkeypatch, "wal")
    row = _error(capsys)
    assert app.calls == _PAUSE + _RESUME
    assert row["gateway"] == ("stopped" if failed == _START else "running")
    assert row["pending"] is False and row["code"] == "InterruptedError"
    assert label in row["message"] and "未恢复" in row["message"]
    assert "当前版本已恢复服务" not in row["message"]
    assert "已启动：" in row["message"].split("未恢复")[0]


@pytest.mark.parametrize("reason", ["inflight", "prior", "unknown", "prior_unknown", "scope", "layout", "marker"])
def test_uncertainty_or_prior_pending_never_grants_restart(app, monkeypatch, capsys, reason):
    if reason in ("inflight", "prior"):
        with control.ledger(app.home) as db, db:
            control.write(db, "pending", {"roots": [str(app.home)], "owners": []})
    original = control.pending
    after_stop = False

    def pending(home):
        if reason == ("unknown" if after_stop else "prior_unknown"):
            raise OSError
        return original(home)

    def change():
        nonlocal after_stop
        after_stop = True
        if reason == "prior":
            with control.ledger(app.home) as db, db:
                db.execute("DELETE FROM control WHERE key='pending'")
        elif reason == "scope":
            with app.config.open("a") as f:
                f.write("# next configuration\n")
        elif reason == "layout":
            (app.prefix / "runtime-toy/my-agent-release.json").unlink()
        elif reason == "marker":
            monkeypatch.setattr(install, "_private_release_marker", lambda: (app.prefix, False))

    monkeypatch.setattr(control, "pending", pending)
    _interrupt(monkeypatch, "discover", change)
    row = _error(capsys)
    if reason == "prior_unknown":
        assert row["code"] == "OWNER_STATE_EXPORT_FENCE_UNCERTAIN" and row["gateway"] == "unchanged"
        assert row["pending"] is None and not app.calls and not after_stop
        return
    assert row["code"] == "InterruptedError" and row["gateway"] == "stopped"
    if reason in ("unknown", "scope", "marker"):
        assert row["pending"] is None
    if reason == "inflight":
        assert row["pending"] is True
    assert app.calls == _PAUSE


@pytest.mark.parametrize(("which", "code", "check"), [
    ("adapter", "adapter_record_unusable", "adapter_state.json"),
    ("mixed", "adapter_record_unusable", "adapter_state.json"),
    ("starting", "adapter_start_incomplete", "稍后"),
    ("unit", "supervisor_unit_record_unusable", "supervisor_service.json"),
    ("pid", "gateway_record_unusable", "gateway.pid"),
    ("config", "service_config_unusable", "gateway_workspace"),
])
def test_unconfirmed_intent_refuses_before_stop(app, capsys, which, code, check):
    if which == "pid":
        app.unknown = "gateway"
    elif which == "unit":
        _write(app.service / "supervisor_service.json", {"unit_name": 7})
    elif which == "config":
        app.config.write_text(f'my_agent_home: "{app.home}"\ngateway_workspace: "{app.package}"\n')
    elif which == "starting":
        _adapter_state(app, {"state": "starting"})
    else:
        names = ["unknown"] if which == "adapter" else ["feishu", "other"]
        _adapter_state(app, {"channels": [{"name": name} for name in names]})
    row = _error(capsys, reason="service_record_unusable")
    assert row["step"] == "fast_stop" and not app.calls
    assert row["code"] == code and row["pending"] is False and row["gateway"] == "unchanged"
    assert all(word in row["message"] for word in (check, "未停止", "当前版本"))
    assert "快速停服未获确认" not in row["message"]


def test_timed_out_start_is_not_confirmation(app, monkeypatch, capsys):
    app.live = {"gateway"}
    app.timeout = _START
    _interrupt(monkeypatch, "discover")
    row = _error(capsys)
    assert row["gateway"] == "unconfirmed" and row["code"] == "InterruptedError"
    assert app.calls == [_STOP, _START]


def test_partial_stop_reports_only_the_missing_component_without_restarting(app, capsys):
    services = cli._record_services(app.prefix, cli.package_scope(app.prefix))
    assert [action for _, _, action in services.restore_plan()] == _RESUME
    app.failure = _PAUSE[1]
    row = _error(capsys)
    assert row["step"] == "fast_stop" and row["gateway"] == "running"
    assert app.calls == _PAUSE[:2] and app.live == {"gateway", "adapter"}
    assert row["pending"] is False and "未恢复或启动未确认：监护。" in row["message"]


def test_success_does_not_race_the_installer(app):
    assert wiring.main(["storage", "export-back", "--all"]) == 0
    assert app.calls == _PAUSE and not control.pending(app.home)


@pytest.mark.parametrize("phase", ["first", "interrupted", "wal"])
@pytest.mark.parametrize("problem", ["concurrent", "unknown"])
def test_unsafe_observation_stays_refused(app, monkeypatch, capsys, phase, problem):
    # 第一次不确定、下一次又正常，不能重试到合意为止。
    original = wiring.fence.discover_runtime_processes
    calls = []
    refuse_now = phase != "wal"

    def conflict():
        nonlocal refuse_now
        refuse_now = True

    def observe(layout, *, inventory_factory):
        result = original(layout, inventory_factory=inventory_factory)
        if not app.calls or not refuse_now:
            return result
        calls.append(1)
        if len(calls) != 1:
            return result
        if problem == "unknown":
            return wiring.fence.FenceResult("visibility_unknown")
        own = result.targets[0]
        other = wiring.fence.RuntimeProcess(own.pid + 1, 456, own.runtime_path, "target", "exec_path")
        return wiring.fence.FenceResult("ready", targets=(own, other))

    monkeypatch.setattr(wiring.fence, "discover_runtime_processes", observe)
    if phase != "first":
        _interrupt(monkeypatch, "wal" if phase == "wal" else "discover", conflict)
    row = _error(capsys)
    assert row["gateway"] == "stopped" and row["pending"] is False
    assert app.calls == _PAUSE and len(calls) == 1


def test_changed_exporter_cannot_start_services(app, monkeypatch, capsys):
    def change():
        own = app.result.targets[0]
        changed = wiring.fence.RuntimeProcess(own.pid, own.start_ns + 1, own.runtime_path, "target", "exec_path")
        app.result = wiring.fence.FenceResult("ready", targets=(changed,))

    _interrupt(monkeypatch, "wal", change)
    row = _error(capsys)
    assert row["gateway"] == "stopped" and row["code"] == "InterruptedError"
    assert app.calls == _PAUSE


@pytest.mark.parametrize("which", ["gateway", "adapter", "unit"])
def test_freeze_during_slow_probe_prevents_the_next_start(app, monkeypatch, capsys, which):
    original = daemon_control.get_running_pid_report
    query = supervisor._user_systemctl_output
    calls = _PAUSE + ([_START] if which == "adapter" else [])
    if which == "unit":
        app.live = {"gateway"}
        app.unit = "active"
        _write(app.service / "supervisor_service.json", {"unit_name": _UNIT})
        calls = [("stop", _UNIT), _STOP, _START]

    def freeze():
        if app.calls == calls:
            with control.ledger(app.home) as db, db:
                control.write(db, "pending", {"roots": [str(app.home)], "owners": []})

    def pid(path, **kwargs):
        result = original(path, **kwargs)
        if path.stem == which:
            freeze()
        return result

    def unit(action, **kwargs):
        result = query(action, **kwargs)
        freeze()
        return result

    monkeypatch.setattr(daemon_control, "get_running_pid_report", pid)
    monkeypatch.setattr(supervisor, "_user_systemctl_output", unit)
    _interrupt(monkeypatch, "discover")
    row = _error(capsys)
    assert app.calls == calls and row["pending"] is True
    assert row["gateway"] == ("stopped" if which == "gateway" else "running")
    assert "有已冻结" in row["message"] and "当前版本已恢复服务" not in row["message"]


@pytest.mark.parametrize(("result", "active"), [
    (None, False), (("", 1), False), (("", 0), True), (("deactivating", 3), True), (("failed", 3), False),
])
def test_registered_unit_uses_installer_query(app, capsys, monkeypatch, result, active):
    app.live = {"gateway"}
    _write(app.service / "supervisor_service.json", {"unit_name": _UNIT})
    monkeypatch.setattr(supervisor, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(supervisor, "shutil", SimpleNamespace(which=lambda _: "fake-unit" if result else None))

    def query(argv, **kwargs):
        assert argv == ["fake-unit", "--user", "is-active", _UNIT] and result
        output, rc = ("inactive", 3) if app.calls else result
        return SimpleNamespace(stdout=output, returncode=rc)

    monkeypatch.setattr(supervisor, "spawn_run", query)
    monkeypatch.setattr(supervisor, "_user_systemctl_output", app.query)
    assert app.query(["is-active", _UNIT]) == (result[0] if result else "")
    _interrupt(monkeypatch, "discover")
    assert _error(capsys)["gateway"] == "running"
    expected = [_STOP, _START]
    if active:
        expected = [("stop", _UNIT), *expected, ("start", _UNIT)]
    assert app.calls == expected


@pytest.mark.parametrize("channel", ["feishu", "all"])
def test_starting_adapter_can_resume(app, monkeypatch, capsys, channel):
    _adapter_state(app, {"state": "starting", "requested_channel": channel})
    _interrupt(monkeypatch, "wal")
    assert _error(capsys)["gateway"] == "running"
    assert app.calls == [*_PAUSE, _START, (*_RESUME[1][:-1], channel), _RESUME[2]]


@pytest.mark.parametrize("owner", ["10001", '"10001"'])
def test_paths_agree_with_loaded_config(app, owner):
    from agent_py_agent.agent.user_space.home_layout import home_paths
    from agent_py_agent.agent.user_space.owner_resolver import (
        home_paths_with_owner,
        owner_identity_from_config,
        resolve_owner_home,
    )
    from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent

    app.config.write_text(f'my_agent_home: "{app.home}"\nmy_agent_owner_provider: feishu\n'
                          f'my_agent_owner_kind: user\nmy_agent_owner_id: {owner}\ngateway_workspace:\n')
    config = load_config(app.config)
    base = home_paths(app.home)
    user = resolve_owner_home(base.root, owner_identity_from_config(config))
    expected = runtime_paths_for_agent(config, user.home_dir, home_paths_with_owner(base, user))
    assert cli._service_paths(cli.package_scope(app.prefix)).root == expected["gateway_workspace"]


@pytest.mark.parametrize("value", ["", " []"])
def test_empty_home_uses_same_installation_default_as_load_config(app, capsys, value):
    from agent_py_agent.agent.common.configured_home import configured_home_root

    app.config.write_text(f'my_agent_home:{value}\ngateway_workspace: "{app.service}"\n')
    config = load_config(app.config)
    expected = configured_home_root(config, env={"MY_AGENT_HOME": str(app.prefix / "data")})
    assert expected == str(app.home)
    rc = wiring.main(["storage", "export-back", "--all", "--json"])
    assert rc == 0, capsys.readouterr().out
    assert cli.package_scope(app.prefix).roots == (app.home,)
    assert app.calls == _PAUSE


@pytest.mark.parametrize("value", ["false", "0", "{}", '["example"]'])
def test_other_non_string_homes_still_refuse_before_stop(app, capsys, value):
    app.config.write_text(f'my_agent_home: {value}\ngateway_workspace: "{app.service}"\n')
    row = _error(capsys, reason="install_unverified")
    assert row["gateway"] == "unchanged" and not app.calls


def _maintenance(app, delta):
    path = app.service / "maintenance_lock.json"
    now = time.time()
    _write(path, {"schema": "my-agent.maintenance-lock.v1", "actor": "installer", "reason": "offline_update",
                  "created_at": now + delta - 1800, "expires_at": now + delta, "pid": 900})
    return path


def test_unusable_service_still_reports_prior_freeze(app, capsys):
    _adapter_state(app, {"channels": [{"name": "unknown"}]})
    with control.ledger(app.home) as db, db:
        control.write(db, "pending", {"roots": [str(app.home)], "owners": []})
    row = _error(capsys, reason="service_record_unusable")
    assert row["pending"] is True and "有已冻结" in row["message"] and not app.calls


@pytest.mark.parametrize("invalid", [None, "{}", "{", '{"expires_at":true}', '{"expires_at":NaN}'])
def test_maintenance_refuses_before_any_stop(app, capsys, invalid):
    path = _maintenance(app, 600)
    if invalid:
        path.write_text(invalid)
    before = path.read_bytes()
    row = _error(capsys, reason="service_record_unusable")
    assert row["code"] == ("maintenance_lock_unreadable" if invalid else "maintenance_lock_active")
    assert row["pending"] is False and row["gateway"] == "unchanged"
    assert "安装或更新" in row["message"] and "未停止" in row["message"]
    assert not app.calls and path.read_bytes() == before


def test_expired_maintenance_does_not_block_or_get_removed(app):
    path = _maintenance(app, -600)
    before = path.read_bytes()
    assert wiring.main(["storage", "export-back", "--all"]) == 0
    assert app.calls == _PAUSE and path.read_bytes() == before


@pytest.mark.parametrize("which", ["gateway", "adapter", "supervisor", "unit", "unreadable"])
def test_lock_appears_while_probing_each_start(app, monkeypatch, capsys, which):
    probe = daemon_control.get_running_pid_report
    query = supervisor._user_systemctl_output
    previous = {"gateway": 0, "adapter": 1, "supervisor": 2, "unit": 2, "unreadable": 0}[which]
    expected = _PAUSE + _RESUME[:previous]
    if which == "unit":
        app.unit = "active"
        _write(app.service / "supervisor_service.json", {"unit_name": _UNIT})
        expected = [("stop", _UNIT), *expected]

    def lock():
        if app.calls == expected:
            path = _maintenance(app, 600)
            if which == "unreadable":
                path.write_text("{")

    def pid(path, **kwargs):
        observed = probe(path, **kwargs)
        if path.stem == ("gateway" if which == "unreadable" else which):
            lock()
        return observed

    def unit(action, **kwargs):
        result = query(action, **kwargs)
        lock()
        return result

    monkeypatch.setattr(daemon_control, "get_running_pid_report", pid)
    monkeypatch.setattr(supervisor, "_user_systemctl_output", unit)
    _interrupt(monkeypatch, "discover")
    row = _error(capsys)
    assert "安装或更新" in row["message"] and "未启动" in row["message"], row["message"]
    assert row["code"] == "InterruptedError" and row["gateway"] == ("running" if previous else "stopped")
    assert app.calls == expected


def test_observed_stopped_gateway_survives_restart_refusal(app, monkeypatch, capsys):
    run = process_spawn.spawn_run

    def stop(command, **kwargs):
        result = run(command, **kwargs)
        if app.calls == [_PAUSE[0]]:
            app.live.discard("gateway")
            app.result = wiring.fence.FenceResult("visibility_unknown")
        return result

    monkeypatch.setattr(process_spawn, "spawn_run", stop)
    app.failure = _PAUSE[1]
    row = _error(capsys)
    assert row["gateway"] == "stopped" and app.calls == _PAUSE[:2]
    assert "网关已停服" in row["message"]


@pytest.mark.parametrize(("reason", "kind"), [
    ("RETIRE_ASIDE_UNVERIFIED", "held"), ("RETIRE_ASIDE_FOREIGN", "held"),
    ("RETIRE_ASIDE_UNVERSIONED", "held"), ("RETIRE_ASIDE_INVALID", "held"),
    ("RETIRE_PROOF_MISSING", "stop"), ("RETIRE_PROOF_CHANGED", "stop"),
    ("RETIRE_SOURCE_MISSING", "stop"), ("RETIRE_SIDECAR_CHANGED", "stop"),
    ("RETIRE_BUDGET_EXHAUSTED", "retry"), ("RETIRE_LOCK_BUSY", "retry"),
    ("RETIRE_RECHECK_REQUIRED", "retry"), ("OWNER_STATE_READ_BUSY", "retry"),
    ("fenced", "retry"), ("retiring", "retry"), ("verified", "retry"),
])
def test_retire_decision_reaches_cli(tmp_path, monkeypatch, capsys, reason, kind):
    monkeypatch.setattr(build_identity, "get_build_identity", lambda: {"version": "synthetic"})
    monkeypatch.setattr(daemon_control, "get_running_pid_report",
                        lambda *a, **kw: daemon_control.RunningPidReport(None))
    ctx = resume._pending(tmp_path, monkeypatch, "renamed")
    root = ctx.roots[1]
    source = ctx.selected[root].sources[0].pattern
    owner = root.relative_to(ctx.home / "owners").as_posix()
    kept, = root.glob(source + ".retiring-*")
    relative = kept.relative_to(root).as_posix()

    if reason.startswith("RETIRE_PROOF"):
        def refuse(*a):
            raise state.OwnerStateError(reason)

        monkeypatch.setattr(export, "_retire_proof", refuse)
    else:
        monkeypatch.setattr(state, "retire_source", lambda *a, **kw: state.RetireResult(reason))
    capsys.readouterr()
    row = _error(capsys)
    message = row["message"]
    assert row["code"] == "OWNER_STATE_EXPORT_RETIRE_IN_PROGRESS"
    assert row["gateway"] == "stopped" and row["pending"] is True
    assert row.get("owner") == owner and row.get("retire_reason") == reason, message
    assert owner in message and reason in message and str(tmp_path) not in json.dumps(row)
    assert "该用户" not in message and "重试同一命令" not in message, message
    assert ("从这里继续" in message) is (kind == "retry"), message
    if kind == "held":
        assert row["kept_aside"] == relative and relative in message
        assert all(word in message for word in (
            "已保留暂存文件", "尚未导入", "无法判断", "重跑", "无法解决", "不要删除或移动",
            "核对", "保持停服", "已冻结", "管理员", "维护人员",
        )), message
    else:
        assert "kept_aside" not in row
        if kind == "stop":
            assert all(word in message for word in ("无法继续", "保留现状", "管理员", "维护人员")), message
    assert wiring.main(["storage", "export-back", "--all"]) == 1
    assert message in capsys.readouterr().out
