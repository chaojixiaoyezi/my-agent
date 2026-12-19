"""配额分片与受控写交错时，普通 TUI 和飞书使用相同的计量和工具回执。"""
from __future__ import annotations

import stat
from pathlib import Path

import pytest

from agent_py_agent.agent.tooling._filesystem_read import FileSystemAccessOptions
from agent_py_agent.agent.tooling._filesystem_write import WriteFileTool, WriteFileToolOptions
from agent_py_agent.agent.user_space import owner_quota as quota
from agent_py_agent.tests.test_g020_quota_r5_review import (
    _advance_into_root_settlement,
    _prepare_wide_root_owner,
)


@pytest.fixture(params=["local/main", "providers/feishu/users/u_synthetic"])
def owner(tmp_path, request):
    return tmp_path / "owners" / request.param


def test_create_rewrite_delete_between_paused_root_slices(owner: Path):
    root = _prepare_wide_root_owner(owner.parent, owner.name, count=3380)
    gate = quota.owner_quota_enforcer_from_policy(root)
    step = _advance_into_root_settlement(root)
    epoch = step["cursor"]["epoch"]
    for name, data in (("created", b"abc"), ("page-0000", b"changed"), ("page-0001", None)):
        assert step["cursor"]["settling_rel"] == "" and "root_settlement" in step["cursor"]
        path = root / name
        with gate.reserve([quota.OwnerQuotaChange(path, None if data is None else len(data))]):
            if data is None:
                path.unlink()
            else:
                path.write_bytes(data)
        step = quota.reconcile_owner_quota_slice(root, max_entries=128, max_ms=5000)
        assert step["cursor"]["epoch"] == epoch and step["scanned_entries"] == 0
        assert step["settled_entries"] <= 1024
    for _ in range(8):
        if step["complete"]:
            break
        step = quota.reconcile_owner_quota_slice(root, max_entries=128, max_ms=5000)
        assert step["cursor"]["epoch"] == epoch
    assert step["complete"] and step["usage_authoritative"] and "drift" not in step["cursor"]
    assert step["used_bytes"] == quota.owner_logical_usage_bytes(root, exact=True)
    assert step["inode_count"] == 3381  # 根文件一增一删，另有 quota.json。
    assert not quota.owner_quota_reconcile_pending(root)


def _baseline(root: Path, count: int):
    locked = root / "workspace" / "z_locked"
    locked.mkdir(parents=True)
    (locked / "unseen").write_bytes(b"x" * 8192)
    (root / "quota.json").write_text('{"max_disk_mb": 1}')
    for index in range(count):
        (locked.parent / f"page-{index:04d}").write_bytes(b"entry")
    clean = quota.reconcile_owner_quota_slice(root, max_entries=4096, max_ms=5000)
    assert clean["complete"] and clean["usage_authoritative"]
    return locked, clean["used_bytes"]


def test_unreadable_tool_result_and_automatic_recovery(owner: Path):
    locked, baseline = _baseline(owner, 1024)
    access = FileSystemAccessOptions(owner_scope_root=str(owner), owner_quota_max_bytes=1024**2)
    tool = WriteFileTool(locked.parent, [locked.parent], WriteFileToolOptions(access_options=access))
    request = {"path": "output.txt", "content": "after"}
    (locked / "unseen").write_bytes(b"x" * 16384)
    locked.chmod(0)
    try:
        report = quota.reconcile_owner_quota_slice(owner, max_entries=4096, max_ms=5000)
        assert report["complete"] and not report["usage_authoritative"] and report["used_bytes"] == baseline
        result = tool.execute(request)
        assert not result.ok and result.error_code == "OWNER_QUOTA_UNAVAILABLE"
        assert result.effect_outcome == "not_started" and not (locked.parent / "output.txt").exists()
        assert "workspace/z_locked" in result.output and str(owner) not in result.output
        assert "可读" in result.output and "自动恢复" in result.output
        assert result.result_envelope["owner_quota"]["reason_code"] == "quota_unlistable:EACCES"
        # 永久资产有待对账余量，也不能把不可读的子树算成零。
        with quota.owner_quota_enforcer_from_policy(owner).admission() as admission:
            with pytest.raises(quota.OwnerQuotaUnavailable) as denied:
                admission.check([quota.OwnerQuotaChange(owner / "USER.md", 1)])
        assert denied.value.reason_code == "quota_unlistable:EACCES"
        assert stat.S_IMODE(locked.stat().st_mode) == 0
    finally:
        locked.chmod(0o700)
    clean = quota.reconcile_owner_quota_slice(owner, max_entries=4096, max_ms=5000)
    assert clean["complete"] and clean["usage_authoritative"]
    assert clean["used_bytes"] == baseline + 8192 == quota.owner_logical_usage_bytes(owner, exact=True)
    assert tool.execute(request).ok
    assert (locked.parent / "output.txt").read_text() == "after"


@pytest.mark.parametrize("count", [0, 1024], ids=["foreground", "between-passes"])
def test_unreadable_system_writes_keep_existing_limits(owner: Path, count: int):
    locked, baseline = _baseline(owner, count)
    target = owner / "control"
    gate = quota.OwnerQuotaEnforcer(owner, max_bytes=baseline + 64)
    locked.chmod(0)
    try:
        if count:
            dirty = quota.reconcile_owner_quota_slice(owner, max_entries=4096, max_ms=5000)
            assert dirty["complete"] and not dirty["usage_authoritative"]
            # 新一轮还没走到不可列目录时，系统写与用户写也必须遵守前一轮的结论。
            early = quota.reconcile_owner_quota_slice(owner, max_entries=32, max_ms=5000)
            assert not early["complete"] and not early["usage_authoritative"]
        with gate.admission() as admission:
            with pytest.raises(quota.OwnerQuotaUnavailable) as denied:
                admission.check([quota.OwnerQuotaChange(target, 65)], bounded_control_growth_bytes=64)
            assert denied.value.reason_code == "quota_unlistable:EACCES"
        with gate.admission() as admission, pytest.raises(quota.RetainedCopyHeadroom):
            admission.check([quota.OwnerQuotaChange(target, 1)], retained_copy=True, staging_bytes=64)
        with gate.admission() as admission:
            proposal = admission.check([quota.OwnerQuotaChange(target, 64)], bounded_control_growth_bytes=64)
            assert proposal.used_bytes == baseline
            assert quota._read_quota_ledger(owner)["reserved_bytes"] == 64
            target.write_bytes(b"c" * 64)
        ledger = quota._read_quota_ledger(owner)
        assert ledger["used_bytes"] == baseline + 64 and not ledger["reservations"]
        assert not ledger["usage_authoritative"] and ledger["dirty_since"] is not None
        with gate.admission() as admission, pytest.raises(quota.OwnerQuotaExceeded):
            admission.check([quota.OwnerQuotaChange(target, 65)], bounded_control_growth_bytes=64)
    finally:
        locked.chmod(0o700)
    clean = quota.reconcile_owner_quota_slice(owner, max_entries=4096, max_ms=5000)
    assert clean["complete"] and clean["usage_authoritative"]
    assert clean["used_bytes"] == baseline + 64 == quota.owner_logical_usage_bytes(owner, exact=True)
