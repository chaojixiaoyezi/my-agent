"""Whole local and Feishu owner ticks, using ordinary unreadable synthetic directories."""
import errno
import json
import time
from pathlib import Path

import pytest

from agent_py_agent.agent.user_space import kept_files, owner_maintenance, owner_quota
from agent_py_agent.agent.user_space.context_bundle_artifacts import _read_bundle_report
from agent_py_agent.tests.test_fr_pack_bundles_facts import CHANNELS, GRACE, _env, _turn


@pytest.fixture(autouse=True)
def _legacy_loose_turn_pack_fixture():
    with kept_files.writable_process_scope(False):
        yield


@pytest.mark.parametrize("channel", CHANNELS)
def test_unreadable_bundle_day_is_reported_when_quota_reaches_it(tmp_path, channel, monkeypatch):
    env = _env(tmp_path, channel)
    bundle, _, _ = _turn(env, 0)
    expected = _read_bundle_report(bundle).payload
    assert expected
    rel = bundle.parent.relative_to(env.root).parts
    original = owner_quota.open_directory_beneath
    attempted = []

    def open_dir(root, parts, **options):
        if tuple(parts) == rel:
            attempted.append(True)
            raise PermissionError(errno.EACCES, "synthetic day is unreadable")
        return original(root, parts, **options)

    monkeypatch.setattr(owner_quota, "open_directory_beneath", open_dir)
    owner_maintenance.run_owner_retention_if_due(env.home, now=time.time() + GRACE + 60)
    marker = json.loads((Path(env.home.owner_data_dir) / "maintenance.json").read_bytes())
    print("default tick: day opens =", len(attempted), "marker written =", bool(marker))
    for _ in range(8):
        report = owner_quota.reconcile_owner_quota_slice(env.root, max_entries=2048, max_ms=5000)
        if report["complete"] and attempted:
            break
    assert report["cursor"]["unlistable"] == [{"path": "/".join(rel), "reason": "quota_unlistable:EACCES"}]
    # The separate packer may archive the file; verify the actual reader still returns all of it.
    assert _read_bundle_report(bundle).payload == expected
    assert marker["maintenance_epoch"] > 0


@pytest.mark.parametrize("channel", CHANNELS)
def test_next_due_tick_can_heal_a_previously_unreadable_workspace(tmp_path, channel):
    env = _env(tmp_path, channel)
    Path(env.home.owner_quota_json).write_text('{"max_disk_mb":1024}')
    directory = env.workspace / "day"
    directory.mkdir()
    witness = directory / "kept"
    witness.write_text("example")
    current = time.time() + 120
    directory.chmod(0)
    try:
        for _ in range(16):
            if not owner_maintenance.run_owner_retention_if_due(env.home, now=current).ran:
                break
        due = owner_maintenance.owner_retention_maintenance_at(env.root, now=current)
        assert due > current
        state = owner_quota._read_quota_ledger(env.root)
        assert state["dirty_since"] is not None and state["usage_authoritative"] is False
    finally:
        directory.chmod(0o700)
    for _ in range(16):
        owner_maintenance.run_owner_retention_if_due(env.home, now=due)
        ledger = owner_quota._read_quota_ledger(env.root)
        if ledger.get("usage_authoritative") is True and ledger["dirty_since"] is None:
            break
        due = owner_maintenance.owner_retention_maintenance_at(env.root, now=due)
    assert ledger["usage_authoritative"] is True and ledger["dirty_since"] is None
    assert witness.read_text() == "example"


@pytest.mark.parametrize("deferred", [False, True])
def test_only_the_active_quota_lane_can_park_new_debt(tmp_path, deferred):
    root = tmp_path / "owner"
    root.mkdir()
    (root / "retention.json").write_text('{"maintenance_interval_seconds":600}')
    (root / "quota.json").write_text('{"max_disk_mb":1}')
    # An ordinary, incomplete first slice represents work that can advance immediately.
    owner_quota.reconcile_owner_quota_slice(root, max_entries=1, max_ms=5000)
    now = time.time()
    old_lane = {"complete": True, "quota_retry_at": now + 300}
    current_lane = {"complete": False}
    storage = {
        "cursors": {"cache_tmp_trash": old_lane if deferred else current_lane},
        "quota_reconciliation": current_lane if deferred else old_lane,
    }
    if deferred:
        storage["deferred_reason"] = "retention_not_safe"
    marker = {"last_attempt_at": now, "last_daily_cleanup_at": now, "storage_maintenance": storage}
    assert owner_maintenance.owner_retention_maintenance_at(root, now=now, marker=marker) == now
