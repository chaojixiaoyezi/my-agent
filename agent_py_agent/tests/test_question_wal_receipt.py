"""主库没有待缩小的页，仍需结算日志的回填与截短。"""
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.runtime_db import history_retention
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget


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
