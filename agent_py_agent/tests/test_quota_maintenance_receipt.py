"""延期清理切回普通存储维护时，同一次配额观察应只有当前进度。"""
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.user_space import owner_maintenance, owner_quota
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)


@pytest.mark.parametrize("channel", ["local/main", "feishu"])
def test_normal_observation_retires_the_deferred_quota_receipt(tmp_path, channel):
    home = ensure_my_agent_home(tmp_path / "home")
    if channel == "feishu":
        home = home_paths_with_owner(home, ensure_owner_home(
            home.root, OwnerIdentity.provider_user("feishu", "u_synthetic")))
    deferred = SimpleNamespace(applied=False, load_errors=[], legal_hold=False)
    normal = SimpleNamespace(applied=True, load_errors=[], legal_hold=False)
    with locked_json_path(home.owner_data_dir / "maintenance.json"):
        partial = owner_maintenance.run_owner_storage_maintenance_slice(
            home, {}, deferred, now=2_000_000, quota_max_entries=1, quota_max_ms=5000, state_locked=True)
        assert partial["deferred_reason"] == "retention_not_safe"
        assert partial["quota_reconciliation"]["complete"] is False
        receipt = owner_maintenance.run_owner_storage_maintenance_slice(
            home, {"storage_maintenance": partial}, normal, now=2_000_001,
            quota_max_entries=4096, quota_max_ms=5000, state_locked=True)
    assert "deferred_reason" not in receipt
    assert "cache_tmp_trash" not in receipt["pending_kinds"]
    assert receipt["cursors"]["cache_tmp_trash"]["complete"] is True
    ledger = owner_quota._read_quota_ledger(home.owner_home_dir)
    assert ledger["reconcile_cursor"]["complete"] and ledger["usage_authoritative"]
    assert "quota_reconciliation" not in receipt
