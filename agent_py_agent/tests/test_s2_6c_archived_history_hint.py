"""S2-6c（D6）：运行时行已随整棵任务树归档时，读方给出"可能已归档"的类型化提示。

锁定：
- 水位只读 runtime.db metadata 的一行（S2-6b 删树时写下的 history_archived_before:task_trees）；行不存在、
  值读不成有限正数、这一行读不出都按没有水位处理。
- 错误分类声明 RUNTIME_HISTORY_ARCHIVED：状态类、不可重试、恢复提示带 archived_before。
"""
from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from agent_py_agent.agent.runtime_db import task_tree_retention as trees
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository


def _watermark(db_path, value):
    """直接改写已归档水位这一行；value 为 None 时删掉这一行。"""
    with closing(sqlite3.connect(db_path)) as db:
        if value is None:
            db.execute("DELETE FROM metadata WHERE key=?", (trees.TASK_TREES_ARCHIVED_BEFORE_KEY,))
        else:
            db.execute("INSERT INTO metadata(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (trees.TASK_TREES_ARCHIVED_BEFORE_KEY, value))
        db.commit()


# ---- 水位与提示的共用部分 ----

@pytest.mark.parametrize("stored, expected", [
    (None, None), ("garbage", None), ("nan", None), ("inf", None), ("-5.0", None), ("0", None),
    (repr(1234.5), 1234.5)])
def test_watermark_is_one_metadata_row_and_only_a_finite_positive_value_counts(tmp_path, stored, expected):
    path = RuntimeRepository(tmp_path / "runtime.db").db_path
    _watermark(path, stored)
    with RuntimeRepository(path, read_only=True)._runtime_connection() as conn:
        assert trees.task_trees_archived_before(conn) == expected


def test_unreadable_watermark_counts_as_absent():
    # 没有 metadata 表：读这一行抛 sqlite3.Error；提示读不到不能把读方原错误换成库错误。
    with closing(sqlite3.connect(":memory:")) as conn:
        assert trees.task_trees_archived_before(conn) is None




def test_error_taxonomy_declares_the_hint():
    from agent_py_agent.agent.contracts.error_taxonomy import error_contract

    contract = error_contract("RUNTIME_HISTORY_ARCHIVED")
    assert (contract.code, contract.category, contract.retryable, contract.recommended_action) == (
        "RUNTIME_HISTORY_ARCHIVED", "state", False, "change_strategy")
    assert "archived_before" in contract.recovery_hint
