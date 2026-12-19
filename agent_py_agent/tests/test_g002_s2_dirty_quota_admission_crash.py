"""g002 s2 红测试 3（4be6c6cc0）：后台对账因不可列目录置脏后，OwnerQuotaAdmission.check 强行走漏接 OSError 的 _quota_entries，
导致 0 增长删文件及 gateway_terminal 回执封存检查点被裸 PermissionError 击穿。

出处：
- agent_py_agent/agent/user_space/owner_quota.py:388-395, 1114-1118, 2011-2017
"""
from __future__ import annotations

import json
from pathlib import Path

from agent_py_agent.agent.user_space import owner_quota


def test_dirty_quota_from_unlistable_dir_does_not_crash_file_deletion_with_permission_error(tmp_path: Path) -> None:
    owner_root = tmp_path / "owner"
    workspace = owner_root / "workspace"
    workspace.mkdir(parents=True)
    (owner_root / "quota.json").write_text(json.dumps({"max_disk_mb": 64}), encoding="utf-8")
    victim = workspace / "delete_me.bin"
    victim.write_bytes(b"v" * 4096)
    locked = workspace / "locked"
    locked.mkdir()
    (locked / "inside.bin").write_bytes(b"x" * 1024)

    locked.chmod(0)
    try:
        report = owner_quota.reconcile_owner_quota_slice(owner_root, max_entries=1000, max_ms=5000)
        assert report["complete"] is True
        enforcer = owner_quota.owner_quota_enforcer_from_policy(owner_root)
        with enforcer.reserve([owner_quota.OwnerQuotaChange(victim, None)]):
            victim.unlink()
    finally:
        locked.chmod(0o700)

    assert not victim.exists()
