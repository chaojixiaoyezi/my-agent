"""同一步里的用量修订号来自一个确认过版本的读快照，库内外提交均可见。"""
import sqlite3
from contextlib import closing

import pytest

from agent_py_agent.agent.conversation import usage_index as usage
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_hist_usage import _home


def _rows(n):
    offset = 0
    for i in range(n):
        event = usage.ThreadModelUsageEvent(str(i), "thread", "req", "run", "task", "main", {}, n - i)
        raw = usage.serialize_usage_event_line(event)
        yield "space", "thread", offset, str(i), "[]", event.created_at, 0, usage.pack(raw)
        offset += len(raw)


@pytest.mark.parametrize("provider", ["local", "feishu"])
@pytest.mark.parametrize("n", [4500, 45000])
def test_revision(tmp_path, provider, n):
    root = _home(tmp_path / "home", provider).owner_home_dir
    db_path = kept_files.db_path_for_root(root, "user")
    with kept_files.writable_process_scope(), sqlite_connection_scope(True):
        with kept_files.transaction(root, scope="user") as db:
            db.executemany("INSERT INTO model_usage_events VALUES(?,?,?,?,?,?,?,?)", _rows(n))

        def revision():
            return usage.query_thread_revision(root, "space", "thread")

        assert usage.query_thread_revision(root, "space", "empty") == ()
        statements = []
        with kept_files.read_leaf(root, "user") as db:
            db.set_trace_callback(statements.append)
        try:
            before = revision()
            assert before[3] == n * 10**9 and before[2] > before[1] > 0
            assert revision() == before
        finally:
            with kept_files.read_leaf(root, "user") as db:
                db.set_trace_callback(None)
        reads = [s for s in statements if s.startswith("SELECT") and "model_usage_" in s]
        tails = sum(s.count("ORDER BY byte_offset DESC") for s in reads)
        print("usage", n, provider, len(reads), tails)
        assert len(reads) == 4 and tails == 1
        with kept_files.transaction(root, scope="user") as db:
            db.execute("DELETE FROM model_usage_events WHERE event_id=?", (str(n - 1),))
            assert revision()[2] == before[1]
        assert revision()[2] == before[1]
        with closing(sqlite3.connect(db_path)) as other, other:
            other.execute("INSERT INTO model_usage_source_issues VALUES('space','thread','identity_mismatch',2)")
        with pytest.raises(usage.LegacyUsageConflict):
            revision()
        with kept_files.transaction(root, scope="user") as db:
            db.execute("DROP TABLE model_usage_source_issues")
            assert not usage.table_exists(db, "model_usage_source_issues")
        assert revision()[2] == before[1]
