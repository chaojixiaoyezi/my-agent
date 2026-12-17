"""升级、回导、旧版整文件改写后再升级；只用合成户和模拟时钟。"""
import errno
import sqlite3
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.io.projection_read_error import ProjectionReadUnavailableError
from agent_py_agent.agent.user_space import core_state as core
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.agent.user_space import storage_activation as activation
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.tests import test_storage_wiring as wiring


def _seed(ctx, owner):
    wiring.seed(ctx.home, owner, None if owner == wiring.LOCAL else "2")
    root = ctx.home / "owners" / owner
    for domain in core.DOMAINS:
        path = root / domain.sources[0].pattern
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        json_io.write_private_json_file_atomic(path, {"expired": 1, "keep": 2})
    return root


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    entries = control.ENABLED[:1]
    ctx = wiring.setup_toy(tmp_path.resolve(), monkeypatch)
    monkeypatch.setattr(control, "ENABLED", entries)
    ctx.now = 1_800_000_000
    monkeypatch.setattr(activation, "time", SimpleNamespace(time=lambda: ctx.now, monotonic=time.monotonic))
    ctx.local = _seed(ctx, wiring.LOCAL)
    ctx.user = _seed(ctx, wiring.USER)
    return ctx


def _export(ctx):
    wiring.finish(ctx)
    assert control.status(ctx.home)["cursor"]["main_checked"]
    assert wiring.main(["storage", "export-back", "--all"]) == 0
    assert not control.pending(ctx.home)
    ctx.runner = activation.Activation(ctx.home)


def _reason(ctx, domain=core.MAINTENANCE):
    return control.status(ctx.home)["domains"][domain.name]["reason"]


def test_whole_file_replaces_deleted_rows_on_second_upgrade(ctx):
    _export(ctx)
    for root in (ctx.local, ctx.user):
        for domain in core.DOMAINS:
            path = root / domain.sources[0].pattern
            json_io.write_private_json_file_atomic(path, {"keep": 3})
            assert not core.route(path, domain).require_route()
    wiring.finish(ctx)
    for root in (ctx.local, ctx.user):
        for domain in core.DOMAINS:
            path = root / domain.sources[0].pattern
            assert core.route(path, domain).require_route()
            with core.writer(path, domain) as current:
                assert current.snapshot().payload(domain) == {"keep": 3}
                current.publish({"new": 4})
            assert core.route(path, domain).snapshot().payload(domain) == {"new": 4}


@pytest.mark.parametrize("broken", ["missing", "malformed"])
def test_foreground_remains_usable_until_replacement_was_verified(ctx, broken):
    _export(ctx)
    path = ctx.local / core.MAINTENANCE.sources[0].pattern
    if broken == "missing":
        path.unlink()
    else:
        path.write_bytes(b"{")
    ctx.runner.tick()
    code = _reason(ctx)
    assert code in control.REASONS and code not in {"ready", "activation_failed", "idle"}
    assert not core.route(path, core.MAINTENANCE).require_route()
    with core.writer(path, core.MAINTENANCE) as current:
        assert not current.require_route()
        json_io.write_private_json_file_atomic_unlocked(path, {"current": 5})
    ctx.now += 3600
    wiring.finish(ctx)
    assert _reason(ctx) == "ready"
    assert core.route(path, core.MAINTENANCE).snapshot().payload(core.MAINTENANCE) == {"current": 5}
    assert wiring.markers(ctx.user)[0] == "3"


@pytest.mark.parametrize("failure", ["sqlite", "again"])
def test_retire_retries_before_providers(ctx, monkeypatch, failure):
    original = state._retire_one

    def once(*args, **kwargs):
        monkeypatch.setattr(state, "_retire_one", original)
        if failure == "again":
            raise BlockingIOError(errno.EAGAIN, "again")
        busy = sqlite3.OperationalError("busy")
        busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
        raise busy

    monkeypatch.setattr(state, "_retire_one", once)
    ctx.runner.tick()
    assert _reason(ctx) in control.RETRY
    assert wiring.markers(ctx.user)[0] == "2"
    wiring.finish(ctx)
    assert _reason(ctx) == "ready"
    assert wiring.markers(ctx.user)[0] == "3"
    assert "RETIRE_RECHECK_REQUIRED" in control.RETRY


def test_repass_deadline_survives_restart(ctx):
    wiring.finish(ctx)
    extra = _seed(ctx, "providers/feishu/users/ou_synth_0002")
    ctx.now += 86399
    ctx.runner = activation.Activation(ctx.home)
    ctx.runner.tick()
    assert ctx.runner.idle and wiring.markers(extra)[0] == "2"
    ctx.now += 1
    assert not ctx.runner.idle
    wiring.finish(ctx)
    assert wiring.markers(extra)[0] == "3"


def test_failed_owner_retried_after_one_then_two_hours(ctx):
    path = ctx.user / core.MAINTENANCE.sources[0].pattern
    path.write_bytes(b"{")
    wiring.finish(ctx)
    assert control.status(ctx.home)["counts"]["feishu"]["failed"] == 1
    for seconds in (3600, 7200):
        ctx.now += seconds - 1
        ctx.runner = activation.Activation(ctx.home)
        old = control.status(ctx.home)["cursor"]["visited"]
        ctx.runner.tick()
        assert ctx.runner.idle and control.status(ctx.home)["cursor"]["visited"] == old
        if seconds == 7200:
            json_io.write_private_json_file_atomic(path, {"fixed": True})
        ctx.now += 1
        assert not ctx.runner.idle
        wiring.finish(ctx)
        assert control.status(ctx.home)["cursor"]["visited"] == old + 1
    assert control.status(ctx.home)["counts"]["feishu"]["activated"] == 1


def test_status_keeps_transient_read_distinct(ctx, monkeypatch):
    def unavailable(_):
        raise ProjectionReadUnavailableError("busy", retryable=True)

    monkeypatch.setattr(control, "snapshot", unavailable)
    data = control.status(ctx.home)
    assert data["reason"] == "updating" and "更新" in data["message"]
    assert all(item["state"] == "dormant" for item in data["domains"].values())
    assert all(("无需操作" in message) == (code != control.PERMISSION_DENIED)
               for code, message in control.REASONS.items())
