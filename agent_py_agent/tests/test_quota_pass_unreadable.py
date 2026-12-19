"""普通 I/O 故障只影响计量；两种 owner 的数据均保留。"""
import errno
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent_py_agent.agent.user_space import owner_quota as quota


@pytest.fixture(params=["local/main", "providers/feishu/users/synthetic"])
def owner(tmp_path, request):
    root = tmp_path / request.param
    hidden = root / "workspace" / "day"
    hidden.mkdir(parents=True)
    (hidden / "sample").write_bytes(b"ordinary fixture")
    (root / "quota.json").write_text('{"max_disk_mb":1}')
    return root


def _deny_day(monkeypatch):
    real = quota.open_directory_beneath

    def unavailable(root, parts, **opts):
        if parts == ("workspace", "day"):
            raise PermissionError(errno.EACCES, "synthetic directory read failure", "day")
        return real(root, parts, **opts)

    monkeypatch.setattr(quota, "open_directory_beneath", unavailable)


def _finish(root, budget=512, *, cold=False):
    reports = []
    for _ in range(80):
        step = quota.reconcile_owner_quota_slice(root, max_entries=budget, max_ms=5000)
        reports.append(step)
        if step["complete"]:
            return reports
        if cold:
            scan = quota._QUOTA_SCANS.pop((os.getpid(), str(root.resolve())))
            scan["iterator"].close()
    pytest.fail("small fixture did not finish")


def test_completed_unreadable_scan_preserves_baseline_and_files(owner, monkeypatch):
    original = _finish(owner)[-1]["used_bytes"]
    with monkeypatch.context() as patch:
        _deny_day(patch)
        for i in range(6):
            (owner / "workspace" / f"later-{i}").touch()
        reports = _finish(owner, 1, cold=True)
        expected = [{"path": "workspace/day", "reason": "quota_unlistable:EACCES"}]
        seen = [report["cursor"]["unlistable"] for report in reports if report["cursor"].get("unlistable")]
        assert len(seen) >= 2
        assert all(items == expected for items in seen)
        assert reports[-1]["usage_authoritative"] is False
        ledger = quota._read_quota_ledger(owner)
        assert ledger["dirty_since"] is not None and ledger["usage_authoritative"] is False
        assert ledger["used_bytes"] == original
    assert (owner / "workspace/day/sample").read_bytes() == b"ordinary fixture"
    assert _finish(owner)[-1]["used_bytes"] == original
    healed = quota._read_quota_ledger(owner)
    assert healed["dirty_since"] is None and healed["usage_authoritative"] is True


def test_foreground_returns_actionable_error_then_heals(owner, monkeypatch):
    enforcer = quota.owner_quota_enforcer_from_policy(owner)
    target = owner / "workspace" / "note"
    with monkeypatch.context() as patch:
        _deny_day(patch)
        with pytest.raises(quota.OwnerQuotaUnavailable) as result, enforcer.admission() as admission:
            admission.check([quota.OwnerQuotaChange(target, 2)])
        assert result.value.reason_code == "quota_unlistable:EACCES"
        assert str(result.value) == (
            "无法核实 workspace/day 的用量（quota_unlistable:EACCES）。"
            "本次新增空间未获准；后续维护会自动重新核对。"
        )
    _finish(owner)
    with enforcer.reserve([quota.OwnerQuotaChange(target, 2)]):
        target.write_text("ok")
    assert target.read_text() == "ok"


@pytest.mark.parametrize("release", ["MY_AGENT_RELEASE_1208_EXPORT", "MY_AGENT_B2_LEGACY_EXPORT"])
def test_previous_releases_read_accounting_state_without_writes(owner, monkeypatch, release):
    configured = os.getenv(release)
    if configured is None:
        pytest.skip(f"set {release} to run the offline release interoperability test")
    export = Path(configured).resolve(strict=True)
    observed = _finish(owner)[-1]
    _deny_day(monkeypatch)
    _finish(owner)
    probe = """import json, sys
from pathlib import Path
from agent_py_agent.agent.user_space import owner_quota as quota
root = Path(sys.argv[1])
row = quota._read_quota_ledger(root)
print(json.dumps([row['schema_generation'], row['dirty_since'] is not None,
                  quota.owner_quota_reconcile_pending(root), row['used_bytes'], row['inode_count']]))
"""
    result = subprocess.run(
        [sys.executable, "-B", "-X", "gil=0", "-c", probe, str(owner)], cwd=export,
        env={**os.environ, "PYTHONPATH": str(export)}, capture_output=True, text=True, check=True,
    )
    assert json.loads(result.stdout) == [1, True, True, observed["used_bytes"], observed["inode_count"]]


def test_drift_receipt_preserves_specific_path_and_io_error(owner, monkeypatch):
    baseline = _finish(owner)[-1]["used_bytes"]
    original = quota._quota_stamp_unchanged

    def read_stamp(fd, rel, row):
        if rel == "workspace/day":
            raise OSError(errno.EIO, "synthetic metadata read failure")
        return original(fd, rel, row)

    with monkeypatch.context() as patch:
        patch.setattr(quota, "_quota_stamp_unchanged", read_stamp)
        report = _finish(owner)[-1]
        assert report["cursor"]["drift"] == {"path": "workspace/day", "reason": "quota_drift:EIO"}
        assert report["used_bytes"] == baseline
        assert not quota._read_quota_ledger(owner)["usage_authoritative"]
    assert not _finish(owner)[-1]["cursor"].get("drift")


def test_known_non_growing_change_is_applied_to_the_last_proven_usage(owner, monkeypatch):
    removable = owner / "workspace" / "cut"
    removable.write_bytes(b"known")
    measured = _finish(owner)[-1]["used_bytes"]
    with monkeypatch.context() as patch:
        _deny_day(patch)
        _finish(owner)
        enforcer = quota.owner_quota_enforcer_from_policy(owner)
        with enforcer.reserve([quota.OwnerQuotaChange(removable, None)]):
            removable.unlink()
        ledger = quota._read_quota_ledger(owner)
        assert ledger["used_bytes"] == measured - len(b"known")
        assert ledger["usage_authoritative"] is False and ledger["dirty_since"] is not None
    healed = _finish(owner)[-1]
    assert healed["usage_authoritative"] and healed["used_bytes"] == measured - len(b"known")


def test_cancellation_during_settlement_is_not_reported_as_completed_usage(owner, monkeypatch):
    _finish(owner)
    original = quota._quota_stamp_unchanged

    def cancelled(fd, rel, row):
        if rel == "workspace/day":
            raise quota.ToolCancelled("synthetic cancellation")
        return original(fd, rel, row)

    monkeypatch.setattr(quota, "_quota_stamp_unchanged", cancelled)
    with pytest.raises(quota.ToolCancelled, match="synthetic cancellation"):
        _finish(owner)
