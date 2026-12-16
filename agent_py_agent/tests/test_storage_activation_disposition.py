"""仅模拟业务入口的拒绝码，验证进度账本保留原码并按原户重新评估。"""
import pytest

from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.tests import test_storage_wiring as wiring
from agent_py_agent.tests.test_storage_activation_repass import ctx as ctx


@pytest.mark.parametrize(("code", "immediate"), [
    ("LOCAL_STORE_OWNER_GENERATION_REQUIRED", True),
    ("LOCAL_STORE_MAIN_GENERATION_REQUIRED", True),
    ("LOCAL_STORE_UNMANAGED", False),
    ("LOCAL_STORE_NOT_ACTIVATED", False),
])
def test_registered_disposition_rechecks_only_the_original_synthetic_owner(ctx, monkeypatch, code, immediate):
    # 只模拟现有业务入口的返回码，不签工作票，不打开工作区。
    from dataclasses import replace

    original, = control.ENABLED
    attempts = []

    def run(root, **kwargs):
        if root == ctx.user:
            attempts.append(root)
            if len(attempts) == 1:
                return {d.name: (state.Result(code), None) for d in original.domains}
        return original.activate(root, **kwargs)

    monkeypatch.setattr(control, "ENABLED", (replace(original, activate=run),))
    ctx.runner.tick()
    ctx.runner.tick()
    data = control.status(ctx.home, owner=wiring.USER)
    assert all(d["reason"] == code for d in data["domains"].values())
    assert (code in control.RETRY) is immediate
    assert ctx.runner.idle is not immediate
    if not immediate:
        assert data["counts"]["feishu"]["failed"] == 1
        ctx.now += 3599
        ctx.runner.tick()
        assert attempts == [ctx.user] and ctx.runner.idle
        ctx.now += 1
    wiring.finish(ctx)
    assert attempts == [ctx.user, ctx.user]
    assert control.status(ctx.home)["counts"]["feishu"]["activated"] == 1
