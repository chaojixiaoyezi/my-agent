"""主轮和子轮第一次写入就有准确指针；提交失败不得留下任何一半。"""
import json
from contextlib import contextmanager

import pytest

from agent_py_agent.agent.runtime_db.repository import request_stage_timing_scope
from agent_py_agent.tests.test_hist_question import _finished_runs, _runtime_db


@pytest.mark.parametrize("n", (4500, 45000))
@pytest.mark.parametrize("owner", ("local/main", "providers/feishu/users/tree"))
def test_insert_once_and_all_or_none(tmp_path, monkeypatch, n, owner):
    with _runtime_db(tmp_path / owner / "runtime.db") as (repo, db):
        _finished_runs(db, n)
        db.execute("UPDATE tasks SET owner_id=?", (owner,))
        db.commit()
        sql = []
        open_db = repo._runtime_connection

        @contextmanager
        def traced():
            with open_db() as conn:
                conn.set_trace_callback(sql.append)
                try:
                    yield conn
                finally:
                    conn.set_trace_callback(None)

        @contextmanager
        def interrupted():
            raise InterruptedError("发布之前中断")
            yield

        monkeypatch.setattr(repo, "_runtime_connection", traced)
        with request_stage_timing_scope({"accepted_at": 12}):
            root = repo.record_run_creation(owner_id=owner, run_id="first", thread_id="private",
                                            conversation_task_id="own")
            child = repo.record_run_creation(owner_id=owner, run_id="next", parent_run_id="first",
                                             delegation_scope={"allow": ["read"]}, attempt_status="pending",
                                             planning_origin={"source": "test"})
        updates = [q for q in sql if q.lstrip().startswith(("UPDATE agent_runs", "UPDATE agent_attempts",
                                                           "UPDATE delegations", "SELECT metadata_json FROM agent_attempts"))]
        print("重复读取或更新", owner, n, len(updates))
        assert not updates
        assert sql.count("COMMIT") == 2
        for record in (root, child):
            row = repo.get_agent_run(record["agent_run_id"])
            assert row["current_attempt_id"] == record["attempt_id"] and row["current_attempt_generation"] == 1
            assert row["delegation_id"] == record["delegation_id"]
        assert not root["delegation_id"] and child["delegation_id"]
        grant = db.execute("SELECT * FROM delegations WHERE delegation_id=?", (child["delegation_id"],)).fetchone()
        assert grant["child_attempt_id"] == child["attempt_id"]
        assert json.loads(grant["granted_scope_json"]) == {"allow": ["read"]}
        meta = json.loads(repo.get_attempt(root["attempt_id"])["metadata_json"])
        assert meta["request_stage_timing"]["attempt_id"] == root["attempt_id"]
        assert meta["request_stage_timing"]["accepted_at"] == 12
        pending = json.loads(repo.get_attempt(child["attempt_id"])["metadata_json"])
        assert "request_stage_timing" not in pending
        assert pending["planning_origin"]["parent_attempt_id"] == root["attempt_id"]
        with pytest.raises(ValueError, match="parent owner mismatch"):
            repo.record_run_creation(owner_id="other", run_id="rejected", parent_run_id="first")
        with pytest.raises(InterruptedError):
            repo.record_run_creation(owner_id=owner, run_id="lost", parent_run_id="first", publish=interrupted)
        assert db.execute("SELECT count(*) FROM delegations").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM agent_runs").fetchone()[0] == n + 2
        assert db.execute("SELECT count(*) FROM agent_attempts").fetchone()[0] == n + 2
        assert db.execute("SELECT count(*) FROM runtime_events").fetchone()[0] == 4
