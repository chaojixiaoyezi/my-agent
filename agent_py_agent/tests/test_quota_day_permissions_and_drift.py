"""Ordinary owner maintenance errors: real POSIX permissions and typed settlement outcomes."""
from pathlib import Path

import pytest

from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space import owner_quota as quota
from agent_py_agent.tests.test_fr_pack_bundles_facts import CHANNELS, _env, _turn


@pytest.mark.parametrize("channel", CHANNELS)
def test_real_unreadable_bundle_day_is_reached_by_quota_then_heals(tmp_path, channel):
    env = _env(tmp_path, channel)
    with kept_files.writable_process_scope(False):
        bundle, _, _ = _turn(env, 0)
    day = bundle.parent
    original = bundle.read_bytes()
    rel = day.relative_to(env.root).as_posix()
    # On both synthetic owners the default first tick missed the day; the existing 2,048-entry slice reached it.
    day.chmod(0)
    try:
        # An elevated test runner cannot produce a real DAC read denial.
        try:
            next(day.iterdir())
        except PermissionError:
            report = quota.reconcile_owner_quota_slice(env.root, max_entries=2048, max_ms=5000)
        else:
            pytest.skip("this runner can read a mode-000 fixture")
    finally:
        day.chmod(0o700)
    assert report["complete"] and not report["usage_authoritative"]
    assert report["cursor"]["unlistable"] == [{"path": rel, "reason": "quota_unlistable:EACCES"}]
    clean = quota.reconcile_owner_quota_slice(env.root, max_entries=2048, max_ms=5000)
    assert clean["complete"] and clean["usage_authoritative"]
    assert bundle.read_bytes() == original


@pytest.mark.parametrize("channel", ["local/main", "providers/feishu/users/synthetic"])
def test_new_subtree_exceeding_walk_depth_publishes_typed_drift_not_clean_usage(tmp_path, channel, monkeypatch):
    root = tmp_path / channel
    root.mkdir(parents=True)
    (root / "note").write_bytes(b"kept")
    previous = quota.reconcile_owner_quota_slice(root, max_entries=1000, max_ms=5000)
    assert previous["complete"] and quota._read_quota_ledger(root)["usage_authoritative"]
    # A normal directory arrives between enumeration and settlement. The supported walk is 64 levels.
    rel = Path(*(["d"] * 65))
    deep = root / rel
    since_enumeration = tmp_path / "incoming"
    since_enumeration.joinpath(*rel.parts[1:]).mkdir(parents=True)
    settle = quota._settle_quota_pass_drift

    def arrival(owner, scan):
        since_enumeration.rename(owner / "d")
        yield from settle(owner, scan)

    with monkeypatch.context() as scope:
        scope.setattr(quota, "_settle_quota_pass_drift", arrival)
        observed = quota.reconcile_owner_quota_slice(root, max_entries=1000, max_ms=5000)
    assert observed["complete"] and not quota._read_quota_ledger(root)["usage_authoritative"]
    assert observed["cursor"]["drift"] == {"path": rel.as_posix(), "reason": "quota_drift:traversal_depth_exceeded"}
    assert quota._read_quota_ledger(root)["dirty_since"] is not None
    assert deep.is_dir() and (root / "note").read_bytes() == b"kept"
    # A direct subsequent pass sees the same tree; neither pass certifies the incomplete count.
    still_deep = quota.reconcile_owner_quota_slice(root, max_entries=1000, max_ms=5000)
    assert still_deep["complete"] and not quota._read_quota_ledger(root)["usage_authoritative"]
    assert still_deep["cursor"]["drift"] == observed["cursor"]["drift"]
    (root / "d").rename(tmp_path / "restored")
    recovered = quota.reconcile_owner_quota_slice(root, max_entries=1000, max_ms=5000)
    assert recovered["complete"] and quota._read_quota_ledger(root)["usage_authoritative"]
    assert recovered["used_bytes"] == previous["used_bytes"]
