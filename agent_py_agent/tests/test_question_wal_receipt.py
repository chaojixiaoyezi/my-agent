"""主库没有待缩小的页，仍需结算日志的回填与截短。"""
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.runtime_db import history_retention, task_tree_retention
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget, StorageLaneRequest


@pytest.mark.parametrize("count", (4500, 45000))
@pytest.mark.parametrize("tail", (True, False))
def test_growing_log_needs_a_real_checkpoint_receipt(tmp_path, count, tail):
    path = tmp_path / "runtime.db"
    repo = RuntimeRepository(path)
    request = SimpleNamespace(run_write=lambda operation: operation(), commit=None)
    budget = StorageLaneBudget(None, None, time.monotonic() + 60)
    wal = Path(f"{path}-wal")
    with closing(sqlite3.connect(path, isolation_level=None, timeout=0)) as writer, closing(
        sqlite3.connect(path, isolation_level=None)
    ) as reader:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE history(id INTEGER PRIMARY KEY, body BLOB)")
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        writer.execute(
            "WITH RECURSIVE h(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM h WHERE i<?) "
            "INSERT INTO history SELECT i,zeroblob(?) FROM h", (count, 36000000 // count),
        )
        reader.execute("BEGIN")
        assert reader.execute("SELECT count(*) FROM history").fetchone() == (count,)
        if tail:
            writer.execute("UPDATE history SET body=x'' WHERE id=1")
        assert sqlite_pool.wal_checkpoint_due(path)
        receipt = {"complete": True}
        history_retention._runtime_history_vacuum(repo, path, request, budget, receipt=receipt)
        assert receipt["complete"] is False
        assert receipt["deferred_reason"] == ("wal_checkpoint_pending" if tail else "wal_truncate_busy")
        _, frames, copied = writer.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
        result = sqlite_pool.checkpoint_wal(writer)
        assert (result.frames, result.copied) == (frames, copied)
        assert result.frames > 0 and (result.copied < result.frames) == tail
        assert not result.truncated and result.busy == (not tail)
        assert wal.stat().st_size > 0
        assert reader.execute("SELECT length(body) FROM history WHERE id=1").fetchone() == (36000000 // count,)
        reader.execute("COMMIT")
        receipt = {"complete": True}
        history_retention._runtime_history_vacuum(repo, path, request, budget, receipt=receipt)
        assert receipt == {"complete": True}
        assert wal.stat().st_size == 0
        result = sqlite_pool.checkpoint_wal(writer)
        assert result.truncated and not result.busy and result.frames == result.copied == 0
        writer.execute("UPDATE history SET body=x'' WHERE id=2")
        result = sqlite_pool.checkpoint_wal(writer)
        assert result.truncated and not result.busy and result.frames == result.copied > 0


@pytest.mark.parametrize("count", (4500, 45000))
@pytest.mark.parametrize("owner", (OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_history")),
                         ids=("main", "feishu"))
@pytest.mark.parametrize("idle_tree", (False, True), ids=("permanent", "cycle_done"))
def test_idle_retention_reports_unfinished_wal(tmp_path, count, owner, idle_tree):
    root = tmp_path / "home"
    home = home_paths_with_owner(home_paths(root), resolve_owner_home(root, owner))
    home.owner_home_dir.mkdir(parents=True)
    policy = MemoryRetentionPolicy(audit_days=0, tool_output_days_after_terminal=0,
                                   completed_task_days=365 if idle_tree else 0)
    encoded = json.dumps(policy.to_dict()).encode()
    home.owner_retention_json.write_bytes(encoded)
    path = home.owner_home_dir / "runtime.db"
    RuntimeRepository(path)
    now = time.time()

    def unexpected_write(operation):
        pytest.fail("全部类别永久保留或刚完成，本拍不得启动逻辑删除和页回收")

    request = StorageLaneRequest("runtime_history", home, now, {}, StorageLaneBudget(None, None, None),
                                 False, False, None, unexpected_write)
    with closing(sqlite3.connect(path, isolation_level=None)) as writer, closing(sqlite3.connect(path)) as reader:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE history(id INTEGER PRIMARY KEY, body BLOB)")
        if idle_tree:
            for keys in (task_tree_retention._TREE_KEYS, task_tree_retention._TOMBSTONE_KEYS):
                history_retention._save_history_meta(writer, keys[2], json.dumps({"completed_at": now}))
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        reader.execute("BEGIN")
        assert reader.execute("SELECT count(*) FROM history").fetchone() == (0,)
        writer.execute(
            "WITH RECURSIVE h(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM h WHERE i<?) "
            "INSERT INTO history SELECT i,zeroblob(?) FROM h", (count, 36000000 // count),
        )
        assert sqlite_pool.wal_checkpoint_due(path)
        pending = history_retention.maintain_runtime_history_lane(request)
        assert not pending["complete"] and pending["deferred_reason"] == "wal_checkpoint_pending"
        assert pending["items"] == 0 and pending["bytes"] == 0
        assert ("task_trees_retire" in pending["cursor"]) == idle_tree
        assert reader.execute("SELECT count(*) FROM history").fetchone() == (0,)
        reader.rollback()
        assert sqlite_pool.checkpoint_wal(writer).truncated
        done = history_retention.maintain_runtime_history_lane(request)
        assert done["complete"] and "deferred_reason" not in done
        assert done["cursor"] == pending["cursor"]
        assert home.owner_retention_json.read_bytes() == encoded
        assert writer.execute("SELECT count(*) FROM history").fetchone() == (count,)
