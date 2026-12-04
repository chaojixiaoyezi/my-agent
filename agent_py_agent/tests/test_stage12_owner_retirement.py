from test_hotfix_20261203_w2_retire import _tick, _world

from agent_py_agent.agent import owner_wake_discovery
from agent_py_agent.agent.gateway_parts import owner_retention


def test_regular_kept_owner_rechecks_after_shared_cooldown(tmp_path, monkeypatch):
    supervisor, pool, managed, _, _, clock = _world(tmp_path, monkeypatch, ordinary=1, managed=1)
    checked = []
    monkeypatch.setattr(owner_wake_discovery, "_owner_has_hard_facts",
                        lambda home: checked.append(home.name) or True)
    try:
        clock.now = 200
        _tick(supervisor)
        maintenance = supervisor._owner_retire_maintenance
        maintenance.future.result(timeout=5)
        _tick(supervisor)
        maintenance.future.result(timeout=5)
        _tick(supervisor)

        clock.now += owner_retention._OWNER_RETIRE_PERIOD_SECONDS
        _tick(supervisor)
        assert maintenance.future is None
        assert checked == ["ordinary-0", "managed-0"]

        clock.now = 200 + owner_retention.OWNER_MEMORY_PRESSURE_RECHECK_SECONDS
        _tick(supervisor)
        maintenance.future.result(timeout=5)
        assert checked == ["ordinary-0", "managed-0", "ordinary-0", "managed-0"]
        assert pool.active_count() == managed.gauges()["cached"] == 1
    finally:
        owner_retention.shutdown_owner_retirement(supervisor)
