"""B2 rtdb：旧版本留下的 runtime.db.corrupt.<秒> 副本在活库健康时按 trash_days 分片过期，其它文件一概不动。"""
from __future__ import annotations

import json
import os
import time

from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.runtime_db import history_retention as retention
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import SALVAGE_REQUEST_SUFFIX
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.storage_lanes import (
    StorageLaneBudget,
    StorageLaneRequest,
    validate_lane_receipt,
)


def _home(tmp_path):
    home = home_paths(tmp_path / "isolated")
    home.owner_home_dir.mkdir(parents=True)
    home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy().to_dict()), encoding="utf-8")
    RuntimeRepository(home.owner_home_dir / "runtime.db")
    return home


def _place(root, name, mtime, size=4096):
    path = root / name
    path.write_bytes(b"x" * size)
    os.utime(path, (mtime, mtime))
    return path


def _lane(home, now):
    receipt = retention.maintain_runtime_history_lane(StorageLaneRequest(
        "runtime_history", home, now, {}, StorageLaneBudget(None, None, None), False, False, None, None))
    validate_lane_receipt(receipt)
    return receipt


def test_lane_expires_one_old_legacy_backup_per_slice_and_keeps_everything_else(tmp_path):
    home = _home(tmp_path)
    root, now = home.owner_home_dir, time.time()
    old = now - (MemoryRetentionPolicy().trash_days + 10) * 86400
    expired = {_place(root, "runtime.db.corrupt.1793989701", old, 8192).name,
               _place(root, "runtime.db.corrupt.1793989701-wal", old).name}
    kept = {_place(root, "runtime.db.corrupt.1800000000", now - 86400).name,
            _place(root, "runtime.db.damaged-" + "a" * 32, old).name,
            _place(root, "runtime.db.corrupt.12.bak", old).name,
            _place(root, "runtime.db.corruptx.12", old).name}
    os.symlink(root / "runtime.db", root / "runtime.db.corrupt.1111")
    os.utime(root / "runtime.db.corrupt.1111", (old, old), follow_symlinks=False)
    before = set(os.listdir(root))
    receipts = [_lane(home, now) for _ in range(3)]
    assert [receipt.get("deleted_items", 0) for receipt in receipts] == [1, 1, 0]
    assert receipts[0]["bytes"] >= 4096
    after = set(os.listdir(root))
    assert before - after == expired
    assert kept | {"runtime.db", "runtime.db.corrupt.1111"} <= after
    assert (root / "runtime.db.corrupt.1111").resolve() == (root / "runtime.db").resolve()


def test_pending_recovery_or_salvage_request_keeps_legacy_backups(tmp_path):
    home = _home(tmp_path)
    root, now = home.owner_home_dir, time.time()
    backup = _place(root, "runtime.db.corrupt.1793989701", now - 400 * 86400)
    db_path = root / "runtime.db"
    for marker in (root / "runtime.db.recovery-intent.json", root / f"runtime.db{SALVAGE_REQUEST_SUFFIX}"):
        marker.write_text("{}", encoding="utf-8")
        assert retention._expire_legacy_corrupt_backup(db_path, cutoff=now) == (0, 0)
        marker.unlink()
    assert backup.exists()
    assert retention._expire_legacy_corrupt_backup(db_path, cutoff=now) == (1, 4096)
    assert not backup.exists()
