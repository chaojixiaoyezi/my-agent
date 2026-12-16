"""导回的服务恢复边界。仅临时安装、合成两户和进程内服务替身。"""
from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import build_identity, process_spawn
from agent_py_agent.agent.common import installation_maintenance as install
from agent_py_agent.agent.gateway_parts import daemon_control
from agent_py_agent.agent.user_space import storage_activation as activation
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.agent.user_space import storage_export as export
from agent_py_agent.agent.user_space import storage_handoff as batch
from agent_py_agent.cli import supervisor, update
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
    _write(ctx.adapter, {"channels": [{"name": "feishu"}], "requested_channel": "feishu"})
    ctx.live = {"gateway", "adapter", "supervisor"}
    ctx.launcher = [str(ctx.prefix / "bin/my-agent")]
    ctx.calls = []
    ctx.failure = None
    ctx.timeout = None
    ctx.unknown = None
    ctx.unit = "inactive"

    def observe(path, *, cleanup_stale):
        assert not cleanup_stale and path.parent == ctx.service
        assert path.name in {"gateway.pid", "adapter.pid", "supervisor.pid"}
        if path.stem == ctx.unknown:
            return daemon_control.RunningPidReport(None, {"reason": "synthetic"})
        return daemon_control.RunningPidReport(777 if path.stem in ctx.live else None)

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

    def query(action):
        assert action == ["is-active", _UNIT]
        return ctx.unit

    def unit(actions):
        for action in actions:
            assert action in (["stop", _UNIT], ["start", _UNIT])
            ctx.calls.append(tuple(action))
            ctx.unit = "inactive" if action[0] == "stop" else "active"
        return True, []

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

    patch.setattr(module, method, interrupt)


def _error(capsys, *prefix):
    assert wiring.main([*prefix, "storage", "export-back", "--all", "--json"]) == 1
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    row = rows[-1]
    assert row["reason"] == row["step"] + "_failed"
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
    _write(app.adapter, {"channels": [{"name": "feishu"}], "requested_channel": channel})
    _interrupt(monkeypatch, "freeze")
    assert _error(capsys)["gateway"] == "stopped"
    assert app.calls == [_PAUSE[1], _STOP, (*_RESUME[1][:-1], channel or "feishu")]


def test_source_checkout_controls_only_its_bound_gateway(app, monkeypatch, capsys):
    monkeypatch.setattr(install, "_private_release_marker", lambda: None)
    args = ["--config", str(app.config)]
    app.launcher = [sys.executable, "-m", "agent_py_agent", *args]
    _interrupt(monkeypatch, "discover")
    assert _error(capsys, *args)["gateway"] == "running"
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
    assert row["code"] == "InterruptedError" and row["gateway"] == "stopped"
    if reason in ("unknown", "scope", "marker"):
        assert row["pending"] is None
    if reason == "inflight":
        assert row["pending"] is True
    assert app.calls == _PAUSE


@pytest.mark.parametrize("which", ["adapter", "pid"])
def test_unconfirmed_intent_refuses_before_stop(app, capsys, which):
    if which == "adapter":
        _write(app.adapter, {"channels": [{"name": "unknown"}]})
    else:
        app.unknown = "gateway"
    row = _error(capsys)
    assert row["step"] == "fast_stop" and not app.calls


def test_timed_out_start_is_not_confirmation(app, monkeypatch, capsys):
    app.live = {"gateway"}
    app.timeout = _START
    _interrupt(monkeypatch, "discover")
    row = _error(capsys)
    assert row["gateway"] == "unconfirmed" and row["code"] == "InterruptedError"
    assert app.calls == [_STOP, _START]


def test_partial_stop_restores_only_the_missing_component(app, capsys):
    app.failure = _PAUSE[1]
    row = _error(capsys)
    assert row["step"] == "fast_stop" and row["gateway"] == "running"
    assert app.calls == [_PAUSE[0], _PAUSE[1], _RESUME[2]]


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
        if not refuse_now:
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

    def unit(action):
        result = query(action)
        freeze()
        return result

    monkeypatch.setattr(daemon_control, "get_running_pid_report", pid)
    monkeypatch.setattr(supervisor, "_user_systemctl_output", unit)
    _interrupt(monkeypatch, "discover")
    row = _error(capsys)
    assert app.calls == calls and row["pending"] is True
    assert row["gateway"] == ("stopped" if which == "gateway" else "running")
    assert "有已冻结" in row["message"] and "当前版本已恢复服务" not in row["message"]


def test_unknown_registered_unit_refuses_before_stop(app, capsys):
    _write(app.service / "supervisor_service.json", {"unit_name": _UNIT})
    app.unit = ""
    assert _error(capsys)["step"] == "fast_stop"
    assert not app.calls
