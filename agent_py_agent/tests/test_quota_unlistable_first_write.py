"""大目录仍有干净账时，前台轮转核验可能先于后台第一次遇到不可读目录。"""
from __future__ import annotations

from pathlib import Path

import pytest

from agent_py_agent.agent.user_space import owner_quota as quota
from agent_py_agent.tests.test_quota_interleaved_writes import _baseline


@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/u_synthetic"])
@pytest.mark.parametrize("first", ["user", "control"])
def test_first_verification_keeps_the_reason_and_last_measured_usage(tmp_path: Path, owner: str, first: str):
    root = tmp_path / "owners" / owner
    locked, measured = _baseline(root, 1024)
    gate = quota.owner_quota_enforcer_from_policy(root)
    target = locked.parent / "output"
    control = root / "control"

    def user_growth():
        with pytest.raises(quota.OwnerQuotaUnavailable) as refused, gate.reserve([quota.OwnerQuotaChange(target, 1)]):
            pytest.fail("用量未知时不能写入普通文件")
        assert refused.value.reason_code == "quota_unlistable:EACCES"
        assert "workspace/z_locked" in str(refused.value)

    def control_growth():
        with gate.admission() as admission:
            admission.check([quota.OwnerQuotaChange(control, 8, append=True)], bounded_control_growth_bytes=8)
            with control.open("ab") as out:
                out.write(b"12345678")

    locked.chmod(0)
    try:
        if first == "user":
            user_growth()
            control_growth()
        else:
            control_growth()
            user_growth()
        for index in (1, 2):
            step = quota.reconcile_owner_quota_slice(root, max_entries=4096, max_ms=5000)
            assert step["complete"] and not step["usage_authoritative"]
            assert step["used_bytes"] == measured + index * 8
            control_growth()
        assert not target.exists() and control.stat().st_size == 24
    finally:
        locked.chmod(0o700)
    clean = quota.reconcile_owner_quota_slice(root, max_entries=4096, max_ms=5000)
    assert clean["complete"] and clean["usage_authoritative"]
    assert clean["used_bytes"] == measured + 24 == quota.owner_logical_usage_bytes(root, exact=True)
