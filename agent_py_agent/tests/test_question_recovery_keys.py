"""按运行号、本次会话取待办。同户失去归属的旧尝试仍可由自己的运行取回。"""
import sqlite3
from contextlib import closing, nullcontext
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime_mixin import _pending_foreground_recovery_attempts
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.tests.test_hist_question import _finished_runs, _runtime_db


def _pending(db, run="ar-2", thread="long"):
    repo = SimpleNamespace(_runtime_connection=lambda: nullcontext(db))
    params = SimpleNamespace(task_attributes={"conversation_thread_id": thread})
    return _pending_foreground_recovery_attempts(repo, {"agent_run_id": run}, params)


@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/recovery"])
@pytest.mark.parametrize("n", [4500, 45000])
def test_no_unrelated_attempts_in_a_long_thread(tmp_path, owner, n):
    path = tmp_path / owner / "runtime.db"
    with _runtime_db(path) as (_, db):
        _finished_runs(db, n)
        db.execute("UPDATE tasks SET owner_id=?,thread_id=CASE WHEN rowid%2=0 THEN '' ELSE 'long' END", (owner,))
        db.execute("""
            INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,payload_json,created_at)
            SELECT 'event-'||rowid,'attempt_recovered',current_attempt_id,agent_run_id,
                   json_object('operator','foreground-user-turn'),created_at
            FROM agent_runs WHERE rowid%2=0 ORDER BY rowid
        """)
        db.execute("""
            INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,payload_json,created_at)
            VALUES('child','attempt_recovered','at-3','ar-3',
                   json_object('operator','foreground-user-turn','recovery_target','child_agent_run','thread_id','long'),1)
        """)
        db.commit()
        instructions = []
        db.set_progress_handler(lambda: instructions.append(1), 50)
        try:
            assert _pending(db) == ("at-2", "at-3")
            assert _pending(db, "", "empty") == ()
        finally:
            db.set_progress_handler(None, 0)
        print("虚拟机指令", n, len(instructions) * 50)
        assert len(instructions) * 50 < 1000
        assert _pending(db, "ar-3") == ("at-3",)
        assert _pending(db, f"ar-{n}", "") == (f"at-{n}",)
        db.execute("UPDATE tasks SET thread_id='different' WHERE task_id='task-3'")
        assert _pending(db) == ("at-2",)
        db.rollback()
        db.execute("UPDATE runtime_events SET agent_run_id='ar-1' WHERE event_id='event-2'")
        assert _pending(db) == ("at-3",)
        assert _pending(db, "ar-1", "") == ("at-2",)
        db.rollback()
        db.execute("INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,payload_json,created_at) "
                   "SELECT 'repeat',event_type,attempt_id,agent_run_id,payload_json,2 FROM runtime_events WHERE event_id='child'")
        assert _pending(db, "ar-3") == ("at-3", "at-3")
        db.execute("INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,created_at) "
                   "VALUES('delivered','foreground_recovery_notice_delivered','at-3','ar-3',1)")
        assert _pending(db) == ("at-2",)
        db.execute("DELETE FROM runtime_events WHERE event_id='delivered'")
        assert _pending(db) == ("at-2", "at-3", "at-3")
        db.commit()

    # 只剩旧版按尝试号的待办。升级不能要求等后台补好其他索引才能接手。
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TABLE IF EXISTS pending_foreground_targets")
        db.execute("DROP INDEX idx_runtime_events_rare_type")
        db.execute("CREATE INDEX idx_runtime_events_type_identity "
                   "ON runtime_events(event_type, agent_run_id, attempt_id, seq)")
    repo = RuntimeRepository(path)
    with repo._runtime_connection() as db:
        assert _pending(db) == ("at-2", "at-3", "at-3")
        assert _pending(db, f"ar-{n}", "") == (f"at-{n}",)


@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/recovery"])
@pytest.mark.parametrize("n", [4500, 45000])
def test_target_refill_when_either_trigger_is_lost(tmp_path, owner, n):
    path = tmp_path / owner / "runtime.db"
    with _runtime_db(path) as (_, db):
        db.execute("""
            WITH RECURSIVE ids(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM ids WHERE i<?)
            INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,payload_json,created_at)
            SELECT 'ev-'||i,'attempt_recovered','at-'||i,'ar-'||i,
                   json_object('operator','foreground-user-turn'),i FROM ids
        """, (n,))
        db.execute("DROP TRIGGER sync_foreground_target_delete")
        db.execute("INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,created_at) "
                   "VALUES('sent','foreground_recovery_notice_delivered','at-2','ar-2',1)")
        assert db.execute("SELECT count(*) FROM pending_foreground_targets").fetchone()[0] == n

    with RuntimeRepository(path)._runtime_connection() as db:
        assert db.execute("SELECT count(*) FROM pending_foreground_targets").fetchone()[0] == n - 1
        assert _pending(db) == ()
        db.execute("DROP TRIGGER sync_foreground_target_insert")
        db.execute("DELETE FROM runtime_events WHERE event_id='sent'")
        assert _pending(db) == ()
        db.commit()

    with RuntimeRepository(path)._runtime_connection() as db:
        assert _pending(db) == ("at-2",)
        assert db.execute("SELECT count(*) FROM pending_foreground_targets").fetchone()[0] == n
        db.execute("DELETE FROM runtime_events WHERE event_id='ev-2'")
        assert _pending(db) == ()
        db.execute("UPDATE runtime_events SET agent_run_id='ar-2' WHERE event_id='ev-1'")
        assert _pending(db) == ("at-1",)
        db.rollback()
