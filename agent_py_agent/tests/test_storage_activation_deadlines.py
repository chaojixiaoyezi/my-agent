"""已发布旧文件但尚未交接、复查时钟、短暂读取失败的整体验证。"""
import sqlite3

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.user_space import core_state as core
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.agent.user_space import storage_activation as activation
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.agent.user_space import storage_export as export
from agent_py_agent.tests import test_storage_wiring as wiring
from agent_py_agent.tests.test_storage_activation_repass import _export, _reason
from agent_py_agent.tests.test_storage_activation_repass import ctx as ctx


def test_during_real_export_before_token_consumption_no_domain_uses_files(ctx, monkeypatch):
    seen = []
    restore = export.restore_storage_generation

    def observe(path, **options):
        for domain in core.DOMAINS:
            with pytest.raises(state.OwnerStateError, match="OWNER_STATE_EXPORT_PENDING"):
                state.domain_moved_exact(path.parent, domain)
        seen.append(path.parent)
        return restore(path, **options)

    monkeypatch.setattr(export, "restore_storage_generation", observe)
    _export(ctx)
    assert set(seen) == {ctx.local, ctx.user}
    assert all(not state.domain_moved_exact(root, domain) for root in seen for domain in core.DOMAINS)


def test_main_backoff_caps_and_heals_without_restarting_service(ctx):
    path = ctx.local / core.CURSOR.sources[0].pattern
    path.write_bytes(b"{")
    wiring.finish(ctx)
    for hours in (1, 2, 4, 8, 16, 24, 24):
        assert _reason(ctx, core.CURSOR) == "source_invalid"
        with control.snapshot(ctx.home) as db:
            due, = db.execute("SELECT due FROM owner_rechecks WHERE owner=?", (wiring.LOCAL,)).fetchone()
            repass = control.read(db, "progress")["repass_at"]
        assert due == ctx.now + hours * 3600
        ctx.now += hours * 3600 - 1
        # 其他户的每日重扫可以先到，不能因此让主户提前复查。
        if ctx.now >= repass:
            wiring.finish(ctx)
            with control.snapshot(ctx.home) as db:
                assert db.execute("SELECT due FROM owner_rechecks WHERE owner=?", (wiring.LOCAL,)).fetchone() == (due,)
        assert ctx.runner.idle
        ctx.now += 1
        assert not ctx.runner.idle
        wiring.finish(ctx)
    assert wiring.markers(ctx.user)[0] == "3"
    json_io.write_private_json_file_atomic(path, {"resume": 1})
    ctx.now += 86400
    wiring.finish(ctx)
    assert _reason(ctx, core.CURSOR) == "ready"
    assert wiring.markers(ctx.user)[0] == "3"


def test_clock_rollback_reanchors_deadline_without_renewing_it_on_restart(ctx):
    path = ctx.local / core.MAINTENANCE.sources[0].pattern
    path.write_bytes(b"{")
    wiring.finish(ctx)
    ctx.now -= 7 * 86400
    assert not ctx.runner.idle
    wiring.finish(ctx)
    json_io.write_private_json_file_atomic(path, {"resume": 1})
    ctx.now += 3599
    ctx.runner = activation.Activation(ctx.home)
    ctx.runner.tick()
    assert ctx.runner.idle and _reason(ctx) == "source_invalid"
    ctx.now += 1
    wiring.finish(ctx)
    assert _reason(ctx) == "ready"


@pytest.mark.parametrize("point", ["ledger", "generation", "read"])
def test_busy_or_interrupted_does_not_drop_first_pass(ctx, monkeypatch, point):
    def once(*args, **kwargs):
        if point == "generation":
            raise InterruptedError
        busy = sqlite3.OperationalError("busy")
        busy.sqlite_errorcode = sqlite3.SQLITE_BUSY
        raise busy

    with monkeypatch.context() as patch:
        if point == "read":
            patch.setattr(control, "snapshot", once)
            assert control.status(ctx.home)["reason"] == "updating"
            return
        if point == "ledger":
            patch.setattr(control, "ledger", once)
        else:
            patch.setattr(activation, "raise_storage_generation", once)
        ctx.runner.tick()
        assert not ctx.runner.idle
    if point == "generation":
        assert _reason(ctx) in control.RETRY
    wiring.finish(ctx)
    assert _reason(ctx) == "ready"
    assert wiring.markers(ctx.user)[0] == "3"


def test_handoff_removes_old_retry_schedule(ctx):
    wiring.finish(ctx)
    with control.ledger(ctx.home) as db, db:
        activation._record(db, wiring.USER, "source_invalid", {core.CURSOR.name: "source_invalid"}, {})
        assert db.execute("SELECT count(*) FROM owner_rechecks").fetchone() == (1,)
    _export(ctx)
    with control.snapshot(ctx.home) as db:
        assert db.execute("SELECT count(*) FROM owner_rechecks").fetchone() == (0,)
