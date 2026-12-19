"""020 审查红测试（9c7cf9865）：根目录清点分片暂停（root_settlement）期间发生正常受控写时，
_apply_quota_pass_changes 更新了 dir_stamps['']、root_membership 与 ledger.revision，
却未清理或同步 cursor['root_settlement']；下一片因 revision 推进强制冷续 root_settlement，
用写前的旧累积和与写后的新基线比对，误报 quota_drift:root_observations_differ 并把账本置脏、
阻塞后续正常写入（local/main 与飞书用户均受影响）。

出处：
- agent_py_agent/agent/user_space/owner_quota.py:1940-1989 (_apply_quota_pass_changes)
- agent_py_agent/agent/user_space/owner_quota.py:2158-2166, 2205-2213, 2376-2377 (_rescan_quota_dir / reconcile_owner_quota_slice)
- agent_py_agent/agent/user_space/owner_quota.py:459-473, 2422-2426 (OwnerQuotaAdmission.check / dirty publish)
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_py_agent.agent.user_space import owner_quota as quota


def _prepare_wide_root_owner(tmp_path: Path, channel: str, *, count: int = 1150) -> Path:
    root = tmp_path / channel
    root.mkdir(parents=True)
    (root / "quota.json").write_text(json.dumps({"max_disk_mb": 100}), encoding="utf-8")
    for idx in range(count):
        (root / f"page-{idx:04d}").write_bytes(b"ab")
    # 先跑完一轮干净基线对账，确保账本处于权威状态。
    for _ in range(32):
        step = quota.reconcile_owner_quota_slice(root, max_entries=256, max_ms=5000)
        if step["complete"]:
            break
    else:
        pytest.fail("baseline quota pass did not complete")
    assert step["usage_authoritative"] is True
    return root


def _advance_into_root_settlement(root: Path) -> dict:
    for _ in range(64):
        step = quota.reconcile_owner_quota_slice(root, max_entries=128, max_ms=5000)
        if step["cursor"].get("settling_rel") == "":
            assert "root_settlement" in step["cursor"]
            return step
        assert step["complete"] is False
    pytest.fail("reconciliation never paused inside root_settlement")


@pytest.mark.parametrize("channel", ["local/main", "providers/feishu/users/u_g020"])
def test_controlled_write_creating_root_file_during_root_settlement_must_not_trigger_false_drift_and_block_writes(
    tmp_path: Path,
    channel: str,
) -> None:
    """根清点跨片暂停期间经 OwnerQuotaEnforcer 正常新建根文件（如 SOUL.md），续扫后不应误报漂移或拒写。"""
    root = _prepare_wide_root_owner(tmp_path, channel)
    _advance_into_root_settlement(root)

    enforcer = quota.owner_quota_enforcer_from_policy(root)
    soul = root / "SOUL.md"
    with enforcer.reserve([quota.OwnerQuotaChange(soul, 64)]):
        soul.write_bytes(b"s" * 64)

    for _ in range(16):
        step = quota.reconcile_owner_quota_slice(root, max_entries=128, max_ms=5000)
        if step["complete"]:
            break
    else:
        pytest.fail("root_settlement pass did not complete after controlled root creation")

    expected_bytes = quota.owner_logical_usage_bytes(root, exact=True)
    assert "drift" not in step["cursor"], step["cursor"].get("drift")
    assert step["usage_authoritative"] is True
    assert step["used_bytes"] == expected_bytes

    # 后续正常的受控写入不得被虚假漂移阻塞。
    user_doc = root / "USER.md"
    with enforcer.reserve([quota.OwnerQuotaChange(user_doc, 32)]):
        user_doc.write_bytes(b"u" * 32)
    assert user_doc.read_bytes() == b"u" * 32


@pytest.mark.parametrize("channel", ["local/main", "providers/feishu/users/u_g020"])
def test_controlled_write_updating_root_file_during_root_settlement_must_not_trigger_false_drift_and_block_writes(
    tmp_path: Path,
    channel: str,
) -> None:
    """根清点跨片暂停期间经 OwnerQuotaEnforcer 正常改写已有根文件，续扫后不应误报漂移或拒写。"""
    root = _prepare_wide_root_owner(tmp_path, channel)
    _advance_into_root_settlement(root)

    enforcer = quota.owner_quota_enforcer_from_policy(root)
    target = root / "page-0000"
    with enforcer.reserve([quota.OwnerQuotaChange(target, 100)]):
        target.write_bytes(b"x" * 100)

    for _ in range(16):
        step = quota.reconcile_owner_quota_slice(root, max_entries=128, max_ms=5000)
        if step["complete"]:
            break
    else:
        pytest.fail("root_settlement pass did not complete after controlled root update")

    expected_bytes = quota.owner_logical_usage_bytes(root, exact=True)
    assert "drift" not in step["cursor"], step["cursor"].get("drift")
    assert step["usage_authoritative"] is True
    assert step["used_bytes"] == expected_bytes

    followup = root / "AGENTS.md"
    with enforcer.reserve([quota.OwnerQuotaChange(followup, 48)]):
        followup.write_bytes(b"a" * 48)
    assert followup.read_bytes() == b"a" * 48
