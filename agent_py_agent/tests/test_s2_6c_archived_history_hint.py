"""S2-6c（D6）：运行时行已随整棵任务树归档时，读方给出"可能已归档"的类型化提示。

锁定：
- 水位只读 runtime.db metadata 的一行（S2-6b 删树时写下的 history_archived_before:task_trees）；行不存在、
  值读不成有限正数、这一行读不出都按没有水位处理。
- 三个读方（原登记产物、执行详情的生命周期、操作回执）未命中运行时行、且条目自己的参考时刻早于水位时，抛
  RUNTIME_HISTORY_ARCHIVED，details 带 archived_before（水位的 UTC 时间）与原未命中原因；对外 404、不可重试。
- 参考时刻不早于水位、没有水位、或行还在时，原错误与原结果逐项不变（标"守卫"的用例在改动前后都应通过）。
- 产物：提示仍是拒绝——宽松授权也拿不到内容、不进入逐记录授权；下载 404 且不读内容；列表页不为提示多读登记簿。
- 夹具都是真实 runtime.db：树由真实 S2-6b 删树步骤删掉，回执墓碑由真实 S2-6 退役步骤写下。
"""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from types import SimpleNamespace

import pytest
from agent_py_agent.tests.test_unassigned_session_registered_artifacts import prepared

from agent_py_agent.agent.conversation.business_access import BusinessError
from agent_py_agent.agent.conversation.session_task_report import observation_request
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.runtime_db import history_retention as retention
from agent_py_agent.agent.runtime_db import task_tree_retention as trees
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.tests.test_s2_6b_task_tree_retirement import (
    CUTOFF,
    DAY,
    NOW,
    OLD,
    _drain,
    _set_mode,
    _tree,
)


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




# ---- 读方一：原登记产物（详情、下载、列表页） ----

def _archive_artifact_tree(w):
    """把 prepared() 的整棵树（主 run、子 run、委派）收尾成可删，再用真实 S2-6b 步骤删掉；返回写下的水位。"""
    cutoff = time.time() + 60
    with closing(sqlite3.connect(w.source.repo.db_path)) as db:
        db.execute("UPDATE task_runs SET status='done', closed_at=?", (cutoff - 30,))
        db.execute("UPDATE agent_runs SET status='done'")
        db.execute("UPDATE agent_attempts SET status='done', ended_at=?", (cutoff - 30,))
        db.execute("DELETE FROM runtime_events")
        _tree(db, "tail", child=True)  # 占住各表表尾，被归档的树不是表尾树
        db.commit()
        _set_mode(db, trees._TREE_KEYS, "enforce")
        receipt = _drain(trees.retire_terminal_task_trees_step, db, cutoff=cutoff, max_rows=60, now=cutoff + 60,
                         owner_home=w.source.home)
        assert receipt["retired_task_trees"] == 1
        assert db.execute("SELECT 1 FROM agent_runs WHERE run_id='child-registered'").fetchone() is None
    return cutoff


def _download_services(w):
    host = SimpleNamespace(conversation_store=w.store,
                           config=SimpleNamespace(workspace_task_path_template=w.source.workspace_task_path_template))
    return SimpleNamespace(owner_home=w.source.home, owner_id=w.source.owner, host=host,
                           observation=SimpleNamespace(runtime=w.source.repo),
                           observation_actor=lambda _context: w.authority[1])














# ---- 读方二、四：执行生命周期与操作回执（同一份真实 runtime.db） ----

def _outcome(name):
    return json.dumps({"args_hash": "h-" + name, "idempotency_scope": "operation", "idempotency_namespace": "ns",
                       "idempotency_key": "k-" + name, "result": {"ok": True}})


@pytest.fixture
def archived(tmp_path):
    """gone 树的回执先由 S2-6 退役（写墓碑），整棵树再由 S2-6b 删掉（水位 = CUTOFF）；tail 树占表尾留下。"""
    path = RuntimeRepository(tmp_path / "runtime.db").db_path
    with closing(sqlite3.connect(path)) as conn:
        _tree(conn, "gone")
        _tree(conn, "tail")
        for name in ("gone", "tail"):
            conn.execute("INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,"
                         "tool_operation_generation,operation_type,status,settled_at,outcome_json,created_at,"
                         "updated_at) VALUES(?,?,?,1,1,'write_file','SUCCEEDED',?,?,?,?)",
                         (f"op-{name}", f"ar-{name}", f"at-{name}-1", OLD, _outcome(name), OLD, OLD))
        conn.commit()
        _set_mode(conn, (retention._RETIRE_MODE_KEY,), "enforce")
        assert _drain(retention.retire_terminal_tool_operations_step, conn, cutoff=CUTOFF, max_rows=60,
                      now=NOW)["retired_tool_operations"] == 1
        _set_mode(conn, trees._TREE_KEYS, "enforce")
        assert _drain(trees.retire_terminal_task_trees_step, conn, cutoff=CUTOFF, max_rows=60, now=NOW,
                      owner_home=tmp_path)["retired_task_trees"] == 1
        assert conn.execute("SELECT agent_run_id FROM tool_operation_tombstones").fetchall() == [("ar-gone",)]
        assert float(conn.execute("SELECT value FROM metadata WHERE key=?",
                                  (trees.TASK_TREES_ARCHIVED_BEFORE_KEY,)).fetchone()[0]) == CUTOFF
    return RuntimeRepository(path, read_only=True)


def _lifecycle_service(repo):
    return SimpleNamespace(runtime=repo, owner_id="local/main", store=None)


















def test_error_taxonomy_declares_the_hint():
    from agent_py_agent.agent.contracts.error_taxonomy import error_contract

    contract = error_contract("RUNTIME_HISTORY_ARCHIVED")
    assert (contract.code, contract.category, contract.retryable, contract.recommended_action) == (
        "RUNTIME_HISTORY_ARCHIVED", "state", False, "change_strategy")
    assert "archived_before" in contract.recovery_hint
