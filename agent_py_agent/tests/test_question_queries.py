"""在同户其他线程待办和已结历史各放大十倍，普通问答读取的仍是同一批事实。"""
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime_mixin import _pending_foreground_recovery_attempts
from agent_py_agent.tests.test_hist_question import _finished_runs, _runtime_db, _sql_work


@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/reader"])
@pytest.mark.parametrize("n", [4500, 45000])
def test_pending_other_threads_and_long_history(tmp_path, owner, n):
    with _runtime_db(tmp_path / owner / "runtime.db") as (_, db):
        _finished_runs(db, n)
        db.execute("UPDATE tasks SET owner_id=?", (owner,))
        db.execute("""
            INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,payload_json,created_at)
            SELECT 'event-'||rowid,'attempt_recovered',current_attempt_id,agent_run_id,
                   json_object('operator','foreground-user-turn','recovery_target','child_agent_run',
                               'thread_id',CASE WHEN rowid=4 THEN 'thread-3' ELSE 'thread-'||rowid END),created_at
            FROM agent_runs ORDER BY -rowid
        """)
        db.commit()
        repo = SimpleNamespace(_runtime_connection=lambda: nullcontext(db))
        known = {"agent_run_id": "ar-2"}
        params = SimpleNamespace(task_attributes={"conversation_thread_id": "thread-3"})
        empty = SimpleNamespace(task_attributes={"conversation_thread_id": "new"})
        with _sql_work(db) as work:
            assert _pending_foreground_recovery_attempts(repo, None, empty) == ()
            assert _pending_foreground_recovery_attempts(repo, known, params) == ("at-3", "at-2")
        print("pending", owner, n, work[0])
        assert work[0] < 1000
        db.execute("INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,created_at) "
                   "VALUES('confirm','foreground_recovery_notice_delivered','at-3','ar-3',1)")
        assert _pending_foreground_recovery_attempts(repo, known, params) == ("at-2",)
        db.execute("UPDATE tasks SET thread_id='thread-3'")
        db.execute("INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,created_at) "
                   "SELECT 'confirm-'||rowid,'foreground_recovery_notice_delivered',current_attempt_id,agent_run_id,1 "
                   "FROM agent_runs WHERE rowid>4")
        db.commit()
        with _sql_work(db) as work:
            assert _pending_foreground_recovery_attempts(repo, known, params) == ("at-4", "at-2")
        assert work[0] < 1000
