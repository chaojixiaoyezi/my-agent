"""Ordinary readable workspace files: swapping out an iterator must not lose measured usage."""
import os

import pytest

from agent_py_agent.agent.user_space import owner_quota as quota


@pytest.mark.parametrize("channel", ["local/main", "providers/feishu/users/reader"])
def test_cold_root_settlement_publishes_the_same_readable_files_as_a_hot_scan(tmp_path, channel):
    root = tmp_path / channel
    folder = root / "documents"
    folder.mkdir(parents=True)
    expected_bytes = 0
    # 1,144 root names exceeded the existing 1,024-item settlement slice in the cold-owner trace.
    for directory, count in ((root, 1144), (folder, 311)):
        for i in range(count):
            data = b"r" * (1 + i % 7)
            (directory / f"page-{i:04}").write_bytes(data)
            expected_bytes += len(data)
    for _ in range(40):
        step = quota.reconcile_owner_quota_slice(root, max_entries=113, max_ms=5000)
        if step["complete"]:
            break
        # Only evict the synthetic owner's iterator; retain the real on-disk cursor.
        scan = quota._QUOTA_SCANS.pop((os.getpid(), str(root.resolve())))
        scan["iterator"].close()
    assert step["complete"]
    assert (step["used_bytes"], step["inode_count"]) == (expected_bytes, 1455)
    ledger = quota._read_quota_ledger(root)
    assert ledger["usage_authoritative"] and ledger["dirty_since"] is None
    assert "drift" not in step["cursor"]


def test_existing_reservation_stays_open_when_a_directory_cannot_be_counted(tmp_path):
    root = tmp_path / "owner"
    root.mkdir()
    quota.reconcile_owner_quota_slice(root, max_entries=1, max_ms=5000)
    ledger = quota._read_quota_ledger(root)
    ledger.update(revision=ledger["revision"] + 1, reservations={"unfinished": {"bytes": 7, "expires_at": 1}},
                  reserved_bytes=7)
    quota._write_quota_ledger(root, ledger)
    root.joinpath(*(["chapter"] * 66)).mkdir(parents=True)
    with pytest.raises(quota.OwnerQuotaUnavailable, match="depth"):
        quota.reconcile_owner_quota_slice(root, max_entries=1024, max_ms=5000)
    assert quota._read_quota_ledger(root) == ledger


@pytest.mark.parametrize("release", ["MY_AGENT_RELEASE_1208_EXPORT", "MY_AGENT_B2_LEGACY_EXPORT"])
def test_old_reader_can_finish_a_fresh_count_after_receiving_an_ordinary_root_checkpoint(tmp_path, release):
    import subprocess
    import sys
    from pathlib import Path

    configured = os.getenv(release)
    if configured is None:
        pytest.skip(f"configure {release} for the real historical reader")
    export = Path(configured).resolve(strict=True)
    root = tmp_path / "reader"
    root.mkdir()
    for index in range(1181):
        (root / f"item-{index:04}").write_bytes(b"abc")
    while True:
        current = quota.reconcile_owner_quota_slice(root, max_entries=123, max_ms=5000)
        if current["cursor"].get("settling_rel") == "":
            break
        assert not current["complete"]
    from agent_py_agent.agent.user_space.owner_maintenance import _compact_quota_maintenance_cursor

    assert "root_settlement" in current["cursor"]
    assert "root_settlement" not in _compact_quota_maintenance_cursor(current["cursor"])
    scan = quota._QUOTA_SCANS.pop((os.getpid(), str(root.resolve())))
    scan["iterator"].close()
    reader = """import os, sys
from pathlib import Path
from agent_py_agent.agent.user_space import owner_quota as q
root=Path(sys.argv[1])
assert Path(q.__file__).resolve().is_relative_to(Path.cwd().resolve())
before=q._read_quota_ledger(root)['reconcile_cursor']
first=q.reconcile_owner_quota_slice(root, max_entries=4096, max_ms=5000)
fresh=q.reconcile_owner_quota_slice(root, max_entries=4096, max_ms=5000)
row=q._read_quota_ledger(root)
print(before['settling'],first['complete'],fresh['complete'],fresh['cursor']['epoch']!=before['epoch'],
      row['used_bytes'],row['inode_count'],row['dirty_since'] is None)
"""
    measured = subprocess.run(
        [sys.executable, "-B", "-X", "gil=0", "-c", reader, str(root)], cwd=export,
        env={**os.environ, "PYTHONPATH": str(export)}, text=True, capture_output=True, check=True,
    )
    assert measured.stdout.strip() == "True True True True 3543 1181 True"


@pytest.mark.parametrize("layout", ["long-nested", "wide-root"])
def test_cold_observation_crosses_name_windows_without_retaining_file_inventory(tmp_path, layout):
    root = tmp_path / "collection"
    root.mkdir()
    if layout == "long-nested":
        folders = [root, root / "notes"]
        folders[1].mkdir()
        per_folder, suffix, batch = 1237, "篇" * 70, 256
    else:
        folders = [root]
        per_folder, suffix, batch = 30_000, "entry", 4096
    for folder in folders:
        for number in range(per_folder):
            (folder / f"{number:05}-{suffix}").write_bytes(b"rd")
    first_epoch = None
    for _ in range(100):
        result = quota.reconcile_owner_quota_slice(root, max_entries=batch, max_ms=1000)
        cursor = result["cursor"]
        if first_epoch is None:
            first_epoch = cursor["epoch"]
        assert cursor["epoch"] == first_epoch
        assert (root / ".owner-quota-ledger.json").stat().st_size < 512 * 1024
        if result["complete"]:
            break
        scan = quota._QUOTA_SCANS.pop((os.getpid(), str(root.resolve())))
        scan["iterator"].close()
    files = per_folder * len(folders)
    assert result["complete"] and result["used_bytes"] == 2 * files and result["inode_count"] == files
    ledger = quota._read_quota_ledger(root)
    assert ledger["usage_authoritative"] and ledger["dirty_since"] is None
