"""确认旧库的外置正文代次，只需查表名和第一条引用。"""
import pytest

from agent_py_agent.agent.runtime_db.schema import has_live_tool_result_blobs
from agent_py_agent.agent.runtime_db.tool_result_blobs import _ref_table_present
from agent_py_agent.tests.test_hist_question import _runtime_db, _sql_work


@pytest.mark.parametrize("n", [4500, 45000])
def test_blob_references(tmp_path, n):
    with _runtime_db(tmp_path / "runtime.db") as (_, db):
        db.execute("""WITH RECURSIVE seq(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM seq WHERE i<?)
                      INSERT INTO tool_operation_result_blobs SELECT 'op-'||i,printf('%064x',i),i FROM seq""", (n,))
        with _sql_work(db) as work:
            assert has_live_tool_result_blobs(db)
            assert _ref_table_present(db)
        print("blob checks", n, work[0])
        assert work[0] < 150
        db.execute("DELETE FROM tool_operation_result_blobs")
        assert _ref_table_present(db) and not has_live_tool_result_blobs(db)
        db.execute("DROP TABLE tool_operation_result_blobs")
        db.execute("CREATE TEMP TABLE tool_operation_result_blobs(operation_id)")
        db.execute("INSERT INTO temp.tool_operation_result_blobs VALUES('other')")
        assert not _ref_table_present(db) and not has_live_tool_result_blobs(db)
        db.execute("CREATE VIEW main.tool_operation_result_blobs AS SELECT 1")
        assert not _ref_table_present(db)
