"""旧查询保留原结果。用同一条记录比较带旧索引和退役后的写入。"""
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.runtime_db.history_retention import prune_llm_call_records_step
from agent_py_agent.agent.runtime_db.operation_index_maintenance import (
    install_operation_created_index,
)
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import ensure_model_record_schema


def _write(db, wal, owner):
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    sql = ("INSERT INTO llm_call_records(record_id,call_id,owner_id,task_id,model,status,started_at,created_at) "
           "VALUES('new','call',?,'private','m','completed',0,90000)")
    indexes = sum(row[1] == "IdxInsert" for row in db.execute("EXPLAIN " + sql, (owner,)))
    with db:
        db.execute(sql, (owner,))
    pages = (wal.stat().st_size - 32) // (db.execute("PRAGMA page_size").fetchone()[0] + 24)
    with db:
        db.execute(sql.replace("INSERT", "INSERT OR IGNORE"), (owner,))
        assert db.execute("SELECT count(*) FROM llm_call_records WHERE call_id='call'").fetchone() == (1,)
    return indexes, pages


@pytest.mark.parametrize("n", [4500, 45000])
@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/records"])
def test_retire_unused_call_indexes(tmp_path, owner, n):
    path = tmp_path / owner / "runtime.db"
    wal = Path(f"{path}-wal")
    RuntimeRepository(path)
    # 另一连接删索引后，EXPLAIN 自己可能还在语句缓存里，必须重新编译。
    with closing(sqlite3.connect(path, cached_statements=0)) as db:
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("WITH RECURSIVE h(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM h WHERE i<?) "
                   "INSERT INTO llm_call_records(record_id,call_id,owner_id,task_id,model,status,started_at,created_at) "
                   "SELECT 'r-'||i,'c-'||i,?,'t-'||i,'m','completed',0,i FROM h", (n, owner))
        for field, suffix in (("model", "model"), ("task_id", "task")):
            db.execute(f"CREATE INDEX IF NOT EXISTS idx_llm_records_owner_{suffix} "
                       f"ON llm_call_records(owner_id,{field},created_at DESC)")
        db.commit()
        # 先把可能发生的首次分页做完，两边再插同一个键。
        _write(db, wal, owner)
        with db:
            db.execute("DELETE FROM llm_call_records WHERE record_id='new'")
        old = _write(db, wal, owner)
        with db:
            db.execute("DELETE FROM llm_call_records WHERE record_id='new'")
        assert install_operation_created_index(path, budget_ms=10000) == "installed"
        ensure_model_record_schema(db)
        new = _write(db, wal, owner)
        print("索引写入与日志页数", owner, n, old, new)
        assert (old[0], new[0]) == (5, 3)
        assert new[1] + 2 <= old[1]
        for order in ("created_at,record_id", "created_at DESC,record_id DESC"):
            rows = db.execute("EXPLAIN QUERY PLAN SELECT record_id FROM llm_call_records "
                              f"WHERE owner_id=? ORDER BY {order} LIMIT 1", (owner,)).fetchall()
            assert "idx_llm_records_owner_created" in rows[0][3] and len(rows) == 1
        result = prune_llm_call_records_step(db, owner_id=owner, cutoff=10, max_rows=10, held_task_ids=("t-2",))
        assert result["deleted_llm_records"] == 8
        assert db.execute("SELECT record_id FROM llm_call_records WHERE owner_id=? AND created_at<10",
                          (owner,)).fetchall() == [("r-2",)]
