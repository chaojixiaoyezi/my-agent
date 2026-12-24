"""S2-6b：runtime.db 结构表的删除合同（整棵任务树）与工具操作墓碑过期。

锁定：
- 三态判定：每个条件单独卡住一棵树，给出准确原因；未知一律保留；只有全部满足的树被整棵删掉。
- 闭包完整：删掉的树在 runtime.db 里不留任何引用它的行；保留的树逐字节不变。
- 先影子后删除：影子周期只记账；影子报告与随后第一个删除周期的行数、集合摘要一致。
- 表尾行所在的树不删（rowid 不复用）；目录映射只在没有别的 run 再用这个 run_id 时删。
- 删掉后同一稳定 id 重新出现得到一棵新树，attempt 代数从 1 开始。
- 墓碑过期：要求过了窗口、所属 run 已删、不是表尾、且没有按任务的 legal hold。
- 只读迁移完成的库：指纹不是当前代码时整步跳过。
- 全部查询与删除走预期的索引（EXPLAIN QUERY PLAN），不出现 SCAN。
- 接进 runtime_history 通道：窗口 = max(completed_task_days, conversation_days) + trash_days + 2 个维护周期。
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.runtime_db import history_retention as retention
from agent_py_agent.agent.runtime_db import task_tree_retention as trees
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import storage_lanes
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.tests.test_cat3_runtime_history_retention import _request

DAY = 86400.0
NOW = 2000 * DAY
CUTOFF = NOW - 397 * DAY
OLD = CUTOFF - 30 * DAY
_TABLES = ("tasks", "task_runs", "agent_runs", "agent_attempts", "delegations", "id_path_mapping",
           "attempt_tool_generations")


@pytest.fixture
def conn(tmp_path):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    connection = sqlite3.connect(repo.db_path)
    try:
        yield connection
    finally:
        connection.close()


def _tree(conn, name, *, task_run_status="done", closed_at=OLD + 1, run_status="done", attempt_status="done",
          ended_at=OLD + 2, metadata="{}", run_id=None, child=False, owner="local/main", task_created=OLD,
          attempts=1):
    """一棵最小的树：task、TaskRun、run、attempt、目录映射、代数高水位；child=True 时加一个子 run 与委派。"""
    run_id = f"run-{name}" if run_id is None else run_id
    conn.execute("INSERT INTO tasks(task_id,owner_id,conversation_task_id,created_at,updated_at) VALUES(?,?,?,?,?)",
                 (f"task-{name}", owner, f"ct-{name}", task_created, task_created))
    conn.execute("INSERT INTO task_runs(task_run_id,task_id,status,created_at,updated_at,metadata_json,closed_at) "
                 "VALUES(?,?,?,?,?,?,?)", (f"tr-{name}", f"task-{name}", task_run_status, OLD, OLD, metadata,
                                           closed_at))
    conn.execute("INSERT INTO agent_runs(agent_run_id,task_run_id,run_id,status,created_at,updated_at) "
                 "VALUES(?,?,?,?,?,?)", (f"ar-{name}", f"tr-{name}", run_id, run_status, OLD, OLD))
    for generation in range(1, attempts + 1):
        conn.execute("INSERT INTO agent_attempts(attempt_id,agent_run_id,attempt_generation,status,started_at,"
                     "ended_at) VALUES(?,?,?,?,?,?)", (f"at-{name}-{generation}", f"ar-{name}", generation,
                                                        attempt_status, OLD, ended_at))
    conn.execute("INSERT INTO attempt_tool_generations(attempt_id,high_water) VALUES(?,3)", (f"at-{name}-1",))
    conn.execute("INSERT OR IGNORE INTO id_path_mapping(opaque_id,id_kind,directory_id,created_at) "
                 "VALUES(?,'run_id',?,?)", (run_id, run_id, OLD))
    if child:
        conn.execute("INSERT INTO agent_runs(agent_run_id,task_run_id,parent_agent_run_id,run_id,status,created_at,"
                     "updated_at) VALUES(?,?,?,?,'done',?,?)", (f"ar-{name}-child", f"tr-{name}", f"ar-{name}",
                                                                 f"run-{name}-child", OLD, OLD))
        conn.execute("INSERT INTO agent_attempts(attempt_id,agent_run_id,attempt_generation,status,started_at,"
                     "ended_at) VALUES(?,?,1,'done',?,?)", (f"at-{name}-child", f"ar-{name}-child", OLD, OLD + 2))
        conn.execute("INSERT INTO delegations(delegation_id,parent_agent_run_id,child_agent_run_id,child_attempt_id,"
                     "created_at) VALUES(?,?,?,?,?)", (f"dg-{name}", f"ar-{name}", f"ar-{name}-child",
                                                        f"at-{name}-child", OLD))
        conn.execute("INSERT INTO id_path_mapping(opaque_id,id_kind,directory_id,created_at) "
                     "VALUES(?,'run_id',?,?)", (f"run-{name}-child", f"run-{name}-child", OLD))


def _set_mode(conn, keys, mode):
    conn.execute("INSERT INTO metadata(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (keys[0], mode))
    conn.commit()


def _meta(conn, key):
    row = conn.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
    return None if row is None else row[0]


def _drain(step, conn, **kwargs):
    """跑到一轮完整走完，返回累加的回执。"""
    total = {}
    for _ in range(200):
        result = step(conn, **kwargs)
        for key, value in result.items():
            if key not in ("cursor", "complete"):
                total[key] = total.get(key, 0) + value
        if result["complete"]:
            return total
    raise AssertionError("step never completed")


def _tasks(conn):
    return {row[0] for row in conn.execute("SELECT task_id FROM tasks")}


def _dump(conn, task_ids):
    """这些任务树的全部行（按表、按行内容），用来证明保留的树逐字节不变。"""
    rows = {}
    for task_id in sorted(task_ids):
        task_runs = [r[0] for r in conn.execute("SELECT task_run_id FROM task_runs WHERE task_id=?", (task_id,))]
        runs = [r[0] for tr in task_runs
                for r in conn.execute("SELECT agent_run_id FROM agent_runs WHERE task_run_id=?", (tr,))]
        rows[task_id] = (
            conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchall(),
            [conn.execute("SELECT * FROM task_runs WHERE task_run_id=?", (tr,)).fetchall() for tr in task_runs],
            [conn.execute("SELECT * FROM agent_runs WHERE agent_run_id=?", (r,)).fetchall() for r in runs],
            [conn.execute("SELECT * FROM agent_attempts WHERE agent_run_id=? ORDER BY attempt_id", (r,)).fetchall()
             for r in runs])
    return rows


def _matrix(conn, owner_home):
    """每棵树卡在一个条件上；ok-* 是仅有的可删树，最后插入的 tail 树占着各表的表尾。"""
    _tree(conn, "ok-1")
    _tree(conn, "ok-2", child=True)
    _tree(conn, "recent", ended_at=NOW - DAY)
    _tree(conn, "open", closed_at=0, task_run_status="")
    _tree(conn, "running", run_status="created")
    _tree(conn, "unknownattempt", attempt_status="unknown")
    _tree(conn, "pendingattempt", attempt_status="pending")
    _tree(conn, "noend", ended_at=0)
    _tree(conn, "held")
    _tree(conn, "heldref", metadata=json.dumps({"session_task_ref": "session-held"}))
    _tree(conn, "badmeta", metadata="not json")
    _tree(conn, "ops")
    conn.execute("INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,"
                 "tool_operation_generation,operation_type,status,settled_at,outcome_json,created_at,updated_at) "
                 "VALUES('op','ar-ops','at-ops-1',1,1,'write_file','SUCCEEDED',?, '{}',?,?)", (OLD, OLD, OLD))
    for name, column in (("event-run", "agent_run_id"), ("event-taskrun", "task_run_id"),
                         ("event-attempt", "attempt_id")):
        _tree(conn, name)
        refs = {"agent_run_id": "", "task_run_id": "", "attempt_id": ""}
        refs[column] = {"agent_run_id": f"ar-{name}", "task_run_id": f"tr-{name}", "attempt_id": f"at-{name}-1"}[column]
        conn.execute("INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,task_run_id,payload_json,"
                     "created_at) VALUES(?,'sim.event',?,?,?,'{}',?)",
                     ("ev-" + name, refs["attempt_id"], refs["agent_run_id"], refs["task_run_id"], OLD))
    _tree(conn, "lock")
    conn.execute("INSERT INTO resource_locks(lock_id,canonical_scope,holder_instance,attempt_id,attempt_generation,"
                 "workspace_epoch,lease_expires_at,created_at,updated_at) "
                 "VALUES('lk','attempt-exec:ar-lock','h','at-other',1,1,?,?,?)", (OLD, OLD, OLD))
    _tree(conn, "lockattempt")
    conn.execute("INSERT INTO resource_locks(lock_id,canonical_scope,holder_instance,attempt_id,attempt_generation,"
                 "workspace_epoch,lease_expires_at,created_at,updated_at) "
                 "VALUES('lk2','scope://file','h','at-lockattempt-1',1,1,?,?,?)", (OLD, OLD, OLD))
    _tree(conn, "dirty")
    conn.execute("INSERT INTO resource_mutations(mutation_id,canonical_scope,state,attempt_id,updated_at) "
                 "VALUES('m','scope://dirty','DIRTY','at-dirty-1',?)", (OLD,))
    _tree(conn, "outbox")
    conn.execute("INSERT INTO outbox_entries(outbox_id,effect_key,task_run_id,status,created_at,updated_at) "
                 "VALUES('o','effect','tr-outbox','PENDING',?,?)", (OLD, OLD))
    _tree(conn, "waketask")
    conn.execute("INSERT INTO wake_queue(wake_id,root_task_id,next_due_at,status,created_at,updated_at) "
                 "VALUES('w1','ct-waketask',?,'consumed',?,?)", (OLD, OLD, OLD))
    _tree(conn, "wakerun")
    conn.execute("INSERT INTO wake_queue(wake_id,root_task_id,root_run_id,next_due_at,status,created_at,updated_at) "
                 "VALUES('w2','elsewhere','run-wakerun',?,'pending',?,?)", (OLD, OLD, OLD))
    _tree(conn, "binding")
    conn.execute("INSERT INTO workspace_bindings(binding_id,owner_id,agent_run_id,attempt_id,root_path,created_at,"
                 "updated_at) VALUES('b','local/main','ar-binding','at-binding-1','/x',?,?)", (OLD, OLD))
    _tree(conn, "locator")
    (Path(owner_home) / "agents" / "run-locator").mkdir(parents=True)
    _tree(conn, "unsafe", run_id="run/unsafe")
    _tree(conn, "parent")
    _tree(conn, "orphan")
    conn.execute("UPDATE agent_runs SET parent_agent_run_id='ar-parent' WHERE agent_run_id='ar-orphan'")
    _tree(conn, "deleg-a")
    _tree(conn, "deleg-b")
    conn.execute("INSERT INTO delegations(delegation_id,parent_agent_run_id,child_agent_run_id,child_attempt_id,"
                 "created_at) VALUES('dg-cross','ar-deleg-a','ar-deleg-b','at-deleg-b-1',?)", (OLD,))
    _tree(conn, "nowner", owner="")
    conn.execute("INSERT INTO tasks(task_id,owner_id,created_at,updated_at) VALUES('task-bare','local/main',?,?)",
                 (OLD, OLD))
    _tree(conn, "zero", task_created=0)
    _tree(conn, "big", attempts=trees_cap() + 1)
    _tree(conn, "tail")
    conn.commit()


def trees_cap():
    from agent_py_agent.agent.memory_store.retention_scan_budget import RETENTION_SCAN_SLICE_ENTRIES

    return RETENTION_SCAN_SLICE_ENTRIES


_HELD = ("task-held", "session-held")
_EXPECTED = {
    "task-recent": ("keep", "not_due"), "task-open": ("keep", "task_run_open"),
    "task-running": ("keep", "run_not_terminal"), "task-unknownattempt": ("keep", "attempt_unknown"),
    "task-pendingattempt": ("keep", "attempt_unsettled"), "task-noend": ("unknown", "attempt_end_invalid"),
    "task-held": ("keep", "legal_hold_task"), "task-heldref": ("keep", "legal_hold_task"),
    "task-badmeta": ("unknown", "task_run_metadata_unreadable"), "task-ops": ("keep", "operations_present"),
    "task-event-run": ("keep", "events_present"), "task-event-taskrun": ("keep", "events_present"),
    "task-event-attempt": ("keep", "events_present"), "task-lock": ("keep", "lock_present"),
    "task-lockattempt": ("keep", "lock_present"), "task-dirty": ("keep", "mutation_unsettled"),
    "task-outbox": ("keep", "delivery_pending"), "task-waketask": ("keep", "wake_pending"),
    "task-wakerun": ("keep", "wake_pending"), "task-binding": ("unknown", "side_table_unclassified"),
    "task-locator": ("keep", "subagent_locator_present"), "task-unsafe": ("unknown", "run_id_unsafe"),
    "task-parent": ("keep", "cross_tree_child"), "task-orphan": ("unknown", "parent_outside_tree"),
    "task-deleg-a": ("keep", "delegation_cross_tree"), "task-deleg-b": ("keep", "delegation_cross_tree"),
    "task-nowner": ("unknown", "task_incomplete"), "task-bare": ("unknown", "task_incomplete"),
    "task-zero": ("unknown", "timestamp_invalid"), "task-big": ("keep", "tree_exceeds_slice_budget"),
    "task-tail": ("keep", "table_tail"),
}


def _verdicts(conn, owner_home):
    tails = {table: conn.execute(f"SELECT max(rowid) FROM {table}").fetchone()[0] for table in _TABLES}
    with conn:
        return {task_id: trees._judge_tree(conn, task_id, cutoff=CUTOFF, held=_HELD, owner_home=owner_home,
                                           tails=tails, cap=trees_cap())[:2] for task_id in _tasks(conn)}


def test_each_condition_keeps_its_tree_with_the_exact_reason(conn, tmp_path):
    _matrix(conn, tmp_path)
    verdicts = _verdicts(conn, tmp_path)
    assert {task: verdicts[task] for task in _EXPECTED} == _EXPECTED
    assert {task for task, (state, _reason) in verdicts.items() if state == "deletable"} == {"task-ok-1", "task-ok-2"}


def test_shadow_cycle_matches_the_first_enforce_cycle_and_deletes_whole_trees_only(conn, tmp_path):
    _matrix(conn, tmp_path)
    survivors = _tasks(conn) - {"task-ok-1", "task-ok-2"}
    before = _dump(conn, survivors)
    shadow = _drain(trees.retire_terminal_task_trees_step, conn, cutoff=CUTOFF, max_rows=12, held_task_ids=_HELD,
                    now=NOW, owner_home=tmp_path)
    assert shadow["task_tree_candidates"] == 2 and _tasks(conn) == survivors | {"task-ok-1", "task-ok-2"}
    shadow_cycle = json.loads(_meta(conn, trees._TREE_KEYS[2]))
    assert _meta(conn, trees._TREE_KEYS[0]) == "enforce" and _meta(conn, trees.TASK_TREES_ARCHIVED_BEFORE_KEY) is None
    enforce = _drain(trees.retire_terminal_task_trees_step, conn, cutoff=CUTOFF, max_rows=12, held_task_ids=_HELD,
                     now=NOW, owner_home=tmp_path)
    enforce_cycle = json.loads(_meta(conn, trees._TREE_KEYS[2]))
    assert enforce["retired_task_trees"] == 2
    assert (enforce_cycle["mode"], enforce_cycle["rows"], enforce_cycle["digest"]) == (
        "enforce", shadow_cycle["rows"], shadow_cycle["digest"])
    assert shadow_cycle["keep"]["table_tail"] == 1 and shadow_cycle["unknown"]["run_id_unsafe"] == 1
    assert _tasks(conn) == survivors and _dump(conn, survivors) == before
    assert float(_meta(conn, trees.TASK_TREES_ARCHIVED_BEFORE_KEY)) == CUTOFF
    # 闭包完整：删掉的树在库里不留任何引用。
    for name in ("ok-1", "ok-2"):
        for table, column, value in (
                ("task_runs", "task_id", f"task-{name}"), ("agent_runs", "task_run_id", f"tr-{name}"),
                ("agent_attempts", "agent_run_id", f"ar-{name}"), ("attempt_tool_generations", "attempt_id",
                                                                    f"at-{name}-1"),
                ("id_path_mapping", "opaque_id", f"run-{name}"), ("delegations", "parent_agent_run_id", f"ar-{name}")):
            assert conn.execute(f"SELECT 1 FROM {table} WHERE {column}=?", (value,)).fetchone() is None, (table, name)
    assert conn.execute("SELECT 1 FROM agent_runs WHERE agent_run_id='ar-ok-2-child'").fetchone() is None
    assert conn.execute("SELECT 1 FROM id_path_mapping WHERE opaque_id='run-ok-2-child'").fetchone() is None


def test_unblocked_trees_are_deleted_on_a_later_cycle(conn, tmp_path):
    _tree(conn, "locator")
    _tree(conn, "outbox")
    conn.execute("INSERT INTO outbox_entries(outbox_id,effect_key,task_run_id,status,created_at,updated_at) "
                 "VALUES('o','effect','tr-outbox','PENDING',?,?)", (OLD, OLD))
    _tree(conn, "tail")
    locator = tmp_path / "agents" / "run-locator"
    locator.mkdir(parents=True)
    _set_mode(conn, trees._TREE_KEYS, "enforce")
    kwargs = dict(cutoff=CUTOFF, max_rows=60, now=NOW, owner_home=tmp_path)
    _drain(trees.retire_terminal_task_trees_step, conn, **kwargs)
    assert _tasks(conn) == {"task-locator", "task-outbox", "task-tail"}
    locator.rmdir()
    conn.execute("UPDATE outbox_entries SET status='ACKED'")
    conn.commit()
    _drain(trees.retire_terminal_task_trees_step, conn, **kwargs)
    assert _tasks(conn) == {"task-tail"}


def test_mapping_survives_while_another_run_uses_the_run_id(conn, tmp_path):
    _tree(conn, "old", run_id="bg-business-x")
    _tree(conn, "new", run_id="bg-business-x", ended_at=NOW - DAY)
    _tree(conn, "tail")
    _set_mode(conn, trees._TREE_KEYS, "enforce")
    _drain(trees.retire_terminal_task_trees_step, conn, cutoff=CUTOFF, max_rows=60, now=NOW, owner_home=tmp_path)
    assert _tasks(conn) == {"task-new", "task-tail"}
    assert conn.execute("SELECT directory_id FROM id_path_mapping WHERE opaque_id='bg-business-x'").fetchone() == (
        "bg-business-x",)


def test_recreated_stable_ids_start_a_fresh_tree(conn, tmp_path):
    _tree(conn, "stable", run_id="bg-business-y")
    _tree(conn, "tail")
    _set_mode(conn, trees._TREE_KEYS, "enforce")
    _drain(trees.retire_terminal_task_trees_step, conn, cutoff=CUTOFF, max_rows=60, now=NOW, owner_home=tmp_path)
    assert "task-stable" not in _tasks(conn)
    assert conn.execute("SELECT 1 FROM attempt_tool_generations WHERE attempt_id='at-stable-1'").fetchone() is None
    # 同一 task_id / run_id 重新出现：一棵新树，attempt 代数从 1 开始，没有唯一约束冲突，目录映射重新登记为同名。
    _tree(conn, "stable", run_id="bg-business-y")
    conn.commit()
    assert conn.execute("SELECT attempt_generation FROM agent_attempts WHERE agent_run_id='ar-stable'").fetchall() == [
        (1,)]
    assert conn.execute("SELECT directory_id FROM id_path_mapping WHERE opaque_id='bg-business-y'").fetchone() == (
        "bg-business-y",)


def test_schema_not_current_skips_the_step(conn, tmp_path):
    _tree(conn, "ok")
    _tree(conn, "tail")
    from agent_py_agent.agent.io.sqlite_schema import _SQLITE_SCHEMA_FINGERPRINT_KEY

    assert conn.execute("UPDATE metadata SET value='stale' WHERE key=?", (_SQLITE_SCHEMA_FINGERPRINT_KEY,)).rowcount == 1
    conn.commit()
    _set_mode(conn, trees._TREE_KEYS, "enforce")
    result = trees.retire_terminal_task_trees_step(conn, cutoff=CUTOFF, max_rows=60, now=NOW, owner_home=tmp_path)
    assert result == {"cursor": 0, "complete": True, "items": 0, "bytes": 0}
    assert _tasks(conn) == {"task-ok", "task-tail"}


def _tombstone(conn, operation, run, retired_at):
    conn.execute("INSERT INTO tool_operation_tombstones(operation_id,agent_run_id,attempt_id,tool_operation_generation,"
                 "status,request_fingerprint,settled_at,retired_at) VALUES(?,?,?,1,'SUCCEEDED','fp',?,?)",
                 (operation, run, run + "-a1", OLD, retired_at))


def _tombstones(conn):
    return {row[0] for row in conn.execute("SELECT operation_id FROM tool_operation_tombstones")}


def test_tombstones_expire_only_after_their_tree_is_gone(conn):
    _tree(conn, "alive")
    _tombstone(conn, "gone-old", "ar-deleted", OLD)
    _tombstone(conn, "alive-old", "ar-alive", OLD)
    _tombstone(conn, "gone-recent", "ar-deleted", NOW - DAY)
    _tombstone(conn, "gone-tail", "ar-deleted", OLD)
    conn.commit()
    kwargs = dict(cutoff=CUTOFF, max_rows=10, now=NOW)
    shadow = _drain(trees.expire_tool_operation_tombstones_step, conn, **kwargs)
    assert shadow["tombstone_candidates"] == 1 and len(_tombstones(conn)) == 4
    assert _drain(trees.expire_tool_operation_tombstones_step, conn, held_task_ids=("task-x",), **kwargs) == {
        "items": 0, "bytes": 0}
    assert len(_tombstones(conn)) == 4
    enforce = _drain(trees.expire_tool_operation_tombstones_step, conn, **kwargs)
    assert enforce["expired_tombstones"] == 1
    assert _tombstones(conn) == {"alive-old", "gone-recent", "gone-tail"}
    # 删除模式只判定到期行；影子周期逐行判定（近期行记为 not_due）。
    cycle = json.loads(_meta(conn, trees._TOMBSTONE_KEYS[2]))
    assert cycle["mode"] == "enforce" and cycle["keep"] == {"run_present": 1, "table_tail": 1}


def test_tree_and_tombstone_statements_use_the_expected_indexes(conn, tmp_path):
    _matrix(conn, tmp_path)
    _tombstone(conn, "t1", "ar-deleted", OLD)
    _tombstone(conn, "t2", "ar-deleted", OLD)
    conn.commit()
    _set_mode(conn, trees._TREE_KEYS, "enforce")
    _set_mode(conn, trees._TOMBSTONE_KEYS, "enforce")
    statements = []
    conn.set_trace_callback(statements.append)
    _drain(trees.retire_terminal_task_trees_step, conn, cutoff=CUTOFF, max_rows=12, held_task_ids=_HELD, now=NOW,
           owner_home=tmp_path)
    _drain(trees.expire_tool_operation_tombstones_step, conn, cutoff=CUTOFF, max_rows=10, now=NOW)
    conn.set_trace_callback(None)
    assert _tasks(conn) == set(_EXPECTED) and _tombstones(conn) == {"t2"}
    checked = [statement for statement in statements
               if statement.lstrip().upper().startswith(("SELECT", "DELETE")) and "sqlite_master" not in statement]
    plans = {statement: " | ".join(row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + statement))
             for statement in checked}
    for statement, plan in plans.items():
        scans = [part for part in plan.split(" | ") if part.startswith("SCAN ") and "CONSTANT ROW" not in part]
        assert not scans, (statement, plan)
    expected = {
        "DELETE FROM id_path_mapping": "sqlite_autoindex_id_path_mapping_1",
        "FROM agent_attempts WHERE agent_run_id IN": "sqlite_autoindex_agent_attempts_2",
        "FROM agent_runs WHERE task_run_id IN": "idx_agent_runs_task_run",
        "FROM task_runs WHERE task_id=": "idx_task_runs_task",
        "FROM runtime_events WHERE task_run_id IN": "idx_runtime_events_task_run",
        "FROM resource_locks WHERE attempt_id IN": "idx_resource_locks_attempt",
        "FROM wake_queue WHERE root_run_id IN": "idx_wake_queue_current_run",
        "FROM wake_queue WHERE root_task_id IN": "idx_wake_queue_task",
        "FROM delegations WHERE child_agent_run_id IN": "idx_delegations_child",
        "FROM attempt_tool_generations WHERE attempt_id IN": "sqlite_autoindex_attempt_tool_generations_1",
        "DELETE FROM tool_operation_tombstones": "USING INTEGER PRIMARY KEY (rowid=?)",
    }
    for fragment, index in expected.items():
        matching = [plan for statement, plan in plans.items() if fragment in statement]
        assert matching and all(index in plan for plan in matching), (fragment, matching)


def test_completed_cycles_skip_the_write_gate_for_one_interval(conn):
    """整轮走完后一个维护周期内两步不进写门；没跑过、周期未走完、报告读不出、completed_at 在当前之后时照跑。"""
    both = {"task_trees_retire", "tool_operation_tombstones"}
    assert trees.idle_retirement_steps(conn, now=NOW, interval=DAY) == set()
    trees.retire_terminal_task_trees_step(conn, cutoff=CUTOFF, max_rows=60, now=NOW, owner_home=None)
    trees.expire_tool_operation_tombstones_step(conn, cutoff=CUTOFF, max_rows=10, now=NOW)
    assert trees.idle_retirement_steps(conn, now=NOW + DAY - 1, interval=DAY) == both
    assert trees.idle_retirement_steps(conn, now=NOW + DAY, interval=DAY) == set()
    assert trees.idle_retirement_steps(conn, now=NOW - 1, interval=DAY) == set()
    conn.execute("UPDATE metadata SET value=? WHERE key=?", (json.dumps({"mode": "enforce", "rows": 0}),
                                                             trees._TREE_KEYS[1]))
    conn.execute("UPDATE metadata SET value='{' WHERE key=?", (trees._TOMBSTONE_KEYS[2],))
    conn.commit()
    assert trees.idle_retirement_steps(conn, now=NOW + 60, interval=DAY) == set()


@pytest.mark.parametrize("completed,conversation", [(365, 365), (100, 200), (300, 100), (0, 365)])
def test_lane_runs_both_steps_in_the_tree_window(tmp_path, monkeypatch, completed, conversation):
    """通道窗口 = max(completed_task_days, conversation_days) + trash_days + 2 个维护周期。首片影子；整轮走完后一个
    维护周期内两步不进写门，满一个周期再跑才删除；回执带四个计数并通过回执校验；owner 目录传给子 agent 定位检查；
    completed_task_days 为 0 时两步都不进写门。"""
    # 时间片耗尽另有专门用例覆盖；这里只看窗口与步骤编排，不让负载下的页回收续作打乱逐片计数。
    monkeypatch.setattr(storage_lanes, "STORAGE_LANE_SLICE_MS", 60000)
    home = home_paths(tmp_path / "isolated")
    home.owner_home_dir.mkdir(parents=True)
    policy = replace(MemoryRetentionPolicy(), completed_task_days=completed, conversation_days=conversation,
                     trash_days=30, maintenance_interval_seconds=86400)
    home.owner_retention_json.write_text(json.dumps(policy.to_dict()), encoding="utf-8")
    repo = RuntimeRepository(home.owner_home_dir / "runtime.db")
    cutoff = NOW - (max(completed, conversation) + 30 + 2) * DAY
    (home.owner_home_dir / "agents" / "run-located").mkdir(parents=True)
    with closing(sqlite3.connect(repo.db_path)) as db:
        # fresh 的最后活动在窗口内，第三片（晚一天）也仍未到期。
        for name, newest in (("due", cutoff - 60), ("located", cutoff - 60), ("fresh", cutoff + 2 * DAY)):
            _tree(db, name, task_created=cutoff - 120, closed_at=cutoff - 90, ended_at=newest)
        _tombstone(db, "op-due", "ar-due", cutoff - 60)
        _tombstone(db, "op-fresh", "ar-fresh", cutoff - 60)
        db.commit()
        slices, commits = [], []

        def commit(operation):
            commits.append(True)
            return operation()

        for now in (NOW, NOW + 3600, NOW + DAY):
            before = len(commits)
            receipt = retention.maintain_runtime_history_lane(_request(home, now=now, commit=commit))
            storage_lanes.validate_lane_receipt(receipt)
            assert receipt["complete"] and {"task_trees_retire", "tool_operation_tombstones"} <= set(receipt["cursor"])
            slices.append((len(commits) - before, {key: receipt[key] for key in (
                "task_tree_candidates", "retired_task_trees", "tombstone_candidates", "expired_tombstones")}))
        zero = dict.fromkeys(slices[0][1], 0)
        # B2 wave 2（F1）：首片 S2-6 影子周期读完即切删除模式、这一批不算完成，同一次调用的追赶轮再借一次写门跑删除周期。
        if completed == 0:
            assert slices == [(5, zero)] + [(4, zero)] * 2
            assert _tasks(db) == {"task-due", "task-located", "task-fresh"}
            assert _tombstones(db) == {"op-due", "op-fresh"}
            assert _meta(db, trees._TREE_KEYS[0]) is None and _meta(db, trees._TOMBSTONE_KEYS[0]) is None
            return
        assert slices == [(7, {**zero, "task_tree_candidates": 1}), (4, zero),
                          (6, {**zero, "retired_task_trees": 1, "expired_tombstones": 1})]
        assert _tasks(db) == {"task-located", "task-fresh"}
        assert _tombstones(db) == {"op-fresh"}
        assert json.loads(_meta(db, trees._TREE_KEYS[2]))["keep"] == {"not_due": 1, "subagent_locator_present": 1}
