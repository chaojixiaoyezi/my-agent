"""g002 s2 红测试 1（4be6c6cc0）：开启有限配额的 owner 遇到不可列目录时，维护在单一时钟步陷入 0 秒退避无限重扫循环。

出处：
- agent_py_agent/agent/user_space/owner_quota.py:2333-2334, 2466-2467
- agent_py_agent/agent/user_space/owner_maintenance.py:599-607
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from agent_py_agent.agent.user_space import owner_maintenance
from agent_py_agent.tests.test_fr_pack_bundles_facts import _env


def test_finite_quota_unlistable_dir_does_not_spin_maintenance_at_same_timestamp(tmp_path: Path) -> None:
    env = _env(tmp_path, "local")
    Path(env.home.owner_quota_json).write_text(json.dumps({"max_disk_mb": 1024}), encoding="utf-8")
    locked = env.workspace / "locked-quota-dir"
    locked.mkdir(parents=True, exist_ok=True)
    (locked / "inside.bin").write_bytes(b"x" * 4096)
    now = time.time() + 120.0
    locked.chmod(0)
    try:
        ticks_ran = 0
        for _ in range(16):
            result = owner_maintenance.run_owner_retention_if_due(env.home, now=now)
            if not result.ran:
                break
            ticks_ran += 1
        still_due = owner_maintenance.owner_maintenance_due(env.home.owner_home_dir, now=now)
        marker = json.loads((Path(env.home.owner_data_dir) / "maintenance.json").read_text(encoding="utf-8"))
    finally:
        locked.chmod(0o700)

    assert not still_due, (
        f"owner maintenance remained immediately due after {ticks_ran} ticks at identical now={now}; "
        f"epoch={marker.get('maintenance_epoch')} partial={marker.get('maintenance_partial')} "
        f"stalled={marker.get('maintenance_partial_stalled')}"
    )
