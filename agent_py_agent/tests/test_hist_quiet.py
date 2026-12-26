"""合成大历史下，空闲车道只核对仍可能变化的来源。"""
from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from agent_py_agent.agent.memory_store import retention_scan
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.user_space import automatic_storage_upgrade as upgrade
from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget

OWNERS = pytest.mark.parametrize("relative", ["local/main", "providers/feishu/users/person"])


# 函数用途: 每页只读一次本人的策略，片内仍随时礼让前台，下一页立即遵守新的保留要求。
@OWNERS
@pytest.mark.parametrize("finished", [1000, 10000])
def test_backup_policy_once_per_page(tmp_path, relative, finished):
    owners = tmp_path / "owners"
    home = owners / relative
    db = home / "data/local_store/local.db"
    db.parent.mkdir(parents=True)
    policy = home / "retention.json"
    allow = MemoryRetentionPolicy().to_dict()
    policy.write_text(json.dumps(allow))
    for number in range(finished):
        db.with_name(f"local.db.bak-1-{number:032x}").touch()
    worker = upgrade.AutomaticStorageUpgrade(None, owners, None, 60)
    # 只按生产条数切页，排除机器负载造成的提前结束。
    budget = StorageLaneBudget(upgrade.STORAGE_LANE_SLICE_ENTRIES, None, None)
    with (patch.object(retention_scan, "_load_policy", wraps=retention_scan._load_policy) as load,
          patch.object(upgrade, "_local_page_budget", return_value=budget)):
        cursor = worker._advance_backup_expiration(home, db, {}, lambda: True)
        assert cursor and cursor["last_scanned"]
        reads = load.call_count
        visits = 0

        # 函数用途: 在第二片中途打开保护，并让前台随即接管。
        def available():
            nonlocal visits
            visits += 1
            if visits == 3:
                policy.write_text(json.dumps({**allow, "legal_hold": True}))
            return visits < 5

        worker._advance_backup_expiration(home, db, cursor, available)
        with patch("agent_py_agent.agent.local_storage.shadow_rebuild.prune_expired_shadow_backups") as prune:
            assert worker._advance_backup_expiration(home, db, cursor, lambda: True) is None
            policy.write_text("{")
            assert worker._advance_backup_expiration(home, db, cursor, lambda: True) is None
            prune.assert_not_called()
        assert reads == 1
        assert visits == 5 and load.call_count == 4
