"""运行树和遥测在同一事务使用刚读过的任务头。"""
from contextlib import closing

import pytest

from agent_py_agent.agent.observability import task_call_retention as pack
from agent_py_agent.agent.runtime_db.run_creation import RunCreation, _task_tree
from agent_py_agent.tests.test_hist_question import _finished_runs, _runtime_db, _sql_work


@pytest.mark.parametrize("n", [4500, 45000])
def test_task_registration_and_telemetry_read_once(tmp_path, n):
    with _runtime_db(tmp_path / "runtime.db") as (_, db):
        _finished_runs(db, n)
        db.execute("INSERT INTO telemetry_task_calls "
                   "SELECT task_id,'s',1,1,'digest','name',1,1,owner_id,'done','manual',1,1,0 FROM tasks")
        db.execute("INSERT INTO telemetry_rounds "
                   "SELECT task_id,'generation',0,1,1,10,'s',1,1,'digest','name',1,1 FROM tasks")
        request = RunCreation("local/main", "run", "main", "running", {}, conversation_task_id="new", thread_id="t")
        statements = []
        db.set_trace_callback(statements.append)
        _task_tree(db, request, 1)
        _task_tree(db, request, 2)
        db.set_trace_callback(None)
        reads = [q for q in statements if q.startswith("SELECT")]
        print("task reads", n, len(reads))
        assert not reads
        assert db.execute("SELECT created_at FROM tasks WHERE task_id='new'").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM task_runs WHERE task_id='new'").fetchone()[0] == 2
        index = pack._RuntimePackIndex(db)
        row = {"task_id": "task-1", "owner_id": "local/main"}
        pointer = ("s", 2, 3, "new", "name", 2, 2)
        statements.clear()
        db.set_trace_callback(statements.append)
        with closing(pack._RuntimeSegmentWrite(tmp_path, db)) as writer:
            pack.append_task_rounds(tmp_path, row, [], writer, period="day", max_bytes=pack.SEGMENT_BYTES)
            writer.flush()
        db.set_trace_callback(None)
        assert sum("AS head_progress" in sql for sql in statements) == 1
        current = pack._indexed_head(index, "task-1")["sha256"]
        pack._index_metadata(index, row, ("s", 0, 1, "old", "name", 1, 1))
        assert pack._indexed_head(index, "task-1")["sha256"] == current != "digest"
        with _sql_work(db) as work:
            pack._index_rounds(index, "task-1", "generation", 10, 2, 2, 5, pointer)
        assert work[0] < 250
        assert pack._incomplete_rounds(index, dict(row, _rounds={"generation": "generation", "stamp": [0, 0, 15]})) is False
