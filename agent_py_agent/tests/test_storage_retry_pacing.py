"""只模拟激活入口返回码；不用故障库或真实阻塞。按分钟观察整条调度路径。"""
from __future__ import annotations

from unittest.mock import Mock

import pytest

from agent_py_agent.agent.user_space import storage_activation as activation
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.tests import test_storage_wiring as wiring
from agent_py_agent.tests.test_storage_activation_repass import ctx as ctx


def _outcomes(ctx, monkeypatch, owner, codes):
    activate = activation._activate
    attempts = []

    def attempt(root, *args):
        if root == owner:
            attempts.append(ctx.now)
            if codes:
                return codes.pop(0)
        return activate(root, *args)

    monkeypatch.setattr(activation, "_activate", attempt)
    return attempts


@pytest.mark.parametrize("code", ["activation_interrupted", "OWNER_STATE_EXPORT_PENDING", "busy"])
@pytest.mark.parametrize("main", [False, True])
def test_dormant_retry_writes_and_discovers_only_on_due_beats(ctx, monkeypatch, code, main):
    owner = wiring.LOCAL if main else wiring.USER
    blocked = [code] * 60
    attempts = _outcomes(ctx, monkeypatch, ctx.local if main else ctx.user, blocked)
    if not main:
        ctx.runner.tick()
    opened = Mock(wraps=control.ledger)
    write = Mock(wraps=control.write)
    monkeypatch.setattr(control, "ledger", opened)
    monkeypatch.setattr(control, "write", write)
    ctx.events.clear()
    start = ctx.now
    for _ in range(60):
        ctx.runner.tick()
        ctx.now += 60
    expected = [0, 1, 2, 3, 4, 6, 10, 18, 34]
    assert [(n - start) // 60 for n in attempts] == expected
    assert ctx.events.count("discover") == opened.call_count == len(expected)
    assert sum(args[1] == "progress" for args, _ in write.call_args_list) == len(expected)
    assert ctx.runner.idle
    report = control.status(ctx.home, owner=owner)
    assert all(row["state"] == "dormant" and row["reason"] == code for row in report["domains"].values())
    if main:
        assert not report["cursor"]["main_checked"] and wiring.markers(ctx.user)[0] == "2"
    blocked.clear()
    ctx.now = start + 66 * 60 - 1
    ctx.runner = activation.Activation(ctx.home)
    ctx.runner.tick()
    assert ctx.runner.idle and len(attempts) == len(expected)
    ctx.now += 1
    wiring.finish(ctx)
    assert attempts[-1] == ctx.now and len(attempts) == len(expected) + 1
    assert wiring.markers(ctx.user)[0] == "3"


@pytest.mark.parametrize("progress", ["more", "yielded", "RETIRE_BUDGET_EXHAUSTED"])
def test_progress_resets_consecutive_delays_across_restarts(ctx, monkeypatch, progress):
    attempts = _outcomes(ctx, monkeypatch, ctx.user,
                         ["busy", "OWNER_STATE_READ_BUSY", "activation_interrupted", progress] + ["busy"] * 4)
    ctx.runner.tick()
    for count in range(1, 9):
        ctx.runner = activation.Activation(ctx.home)
        ctx.runner.tick()
        assert len(attempts) == count and ctx.runner.idle == (count == 8)
    ctx.now += 60
    wiring.finish(ctx)
    assert len(attempts) == 9


def test_dormant_and_failed_backoffs_are_separate_and_bounded(ctx, monkeypatch):
    codes = ["busy"] * 12 + ["source_invalid"] * 2 + ["busy"] * 4
    attempts = _outcomes(ctx, monkeypatch, ctx.user, codes)
    ctx.runner.tick()
    for wait in (60, 120, 240, 480, 960, 1920, 3600, 3600, 3600, 3600, 7200, 60):
        wiring.finish(ctx)
        ctx.now += wait - 1
        assert ctx.runner.idle
        ctx.now += 1
        assert not ctx.runner.idle
    wiring.finish(ctx)
    assert len(attempts) == 19 and wiring.markers(ctx.user)[0] == "3"
