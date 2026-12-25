"""S2-6b：runtime.db 结构表的删除合同。

删除单位是整棵任务树：tasks 行、它的全部 TaskRun、其下全部 agent_run（子代理与父共用 TaskRun）、这些 run 的
attempt、委派、attempt 的代数高水位，以及没有别的 run 再用的目录映射。一棵树在同一个写事务里要么整棵删掉，要么
原样保留；判定三态（可删 / 保留 / 未知），未知一律保留。事件与工具操作不在树里：它们必须先按各自的 S2-6 合同删完，
这里只把"还有剩余"当作保留条件。工具操作墓碑另由过期步骤按窗口删除。两个步骤都沿用 S2-6 的影子周期（先只记账、
完整走完一轮再切到删除）与 S2-4 的老化加单调前沿扫描。
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import time
from pathlib import Path

from .current_obligations import has_parent
from .history_retention import (
    _RETIRE_SETTLED_ATTEMPTS,
    _advance_retire_cycle,
    _history_cursor,
    _history_meta,
    _history_scan,
    _history_transaction,
    _save_history_cursor,
    _save_history_meta,
)
from .operations import AGENT_RUN_TERMINAL_STATUSES, ATTEMPT_STATUS_UNKNOWN, EXEC_LOCK_SCOPE_PREFIX

_TREE_KEYS = ("history_retire_mode:task_trees", "history_retire_cycle:task_trees",
              "history_retire_last_cycle:task_trees")
_TREE_SHADOW_CURSOR = "task_trees_retire_shadow"
_TOMBSTONE_KEYS = ("history_retire_mode:tool_operation_tombstones", "history_retire_cycle:tool_operation_tombstones",
                   "history_retire_last_cycle:tool_operation_tombstones")
_TOMBSTONE_SHADOW_CURSOR = "tool_operation_tombstones_shadow"
# 读方的"已归档"提示：删过任务树的删除批次里最大的 cutoff（单调不减）。早于它的悬挂引用可能已被归档。
TASK_TREES_ARCHIVED_BEFORE_KEY = "history_archived_before:task_trees"
# 树里会被删除、且各自有 rowid 续点读者的表；删掉某表 MAX(rowid) 那一行会让新行复用它的 rowid。
_TREE_TABLES = ("tasks", "task_runs", "agent_runs", "agent_attempts", "delegations", "id_path_mapping",
                "attempt_tool_generations")
# 一棵树的典型行数（tasks 1 + TaskRun 1 + run 1–2 + attempt 1–2 + 代数 1）：每片按它把条数预算折成驱动行数。
_TREE_ESTIMATED_ROWS = 6
# 结构判定依赖迁移补建的索引（runtime_events.task_run_id、resource_locks.attempt_id、wake_queue 当前 run 的
#   部分索引）；指纹不是当前代码的库在下一次正常打开完成迁移前整步跳过。
_SCHEMA_NOT_CURRENT = {"cursor": 0, "complete": True, "items": 0, "bytes": 0}


def _slots(values) -> str:
    return ",".join("?" for _ in values)


def _schema_current(conn) -> bool:
    from ..io.sqlite_schema import schema_fingerprint, schema_is_current
    from .schema import _BASE_RUNTIME_SQL, _RUNTIME_MIGRATION_SQL, _RUNTIME_MIGRATIONS

    return schema_is_current(conn, schema_fingerprint((_BASE_RUNTIME_SQL, _RUNTIME_MIGRATIONS,
                                                       _RUNTIME_MIGRATION_SQL)))


def _finite(value) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


# LLM: 两个步骤的窗口以年计，每片都进写门只增开销：六步通道每片多两次写事务，负载下 25ms 时片放不下，
#   runtime_history 迟迟完成不了。整轮走完（周期报告记下 completed_at）后一个维护周期内不再进写门；
#   周期未走完（周期记录非空）时每片照跑；completed_at 读不出、在当前之后（时钟回拨）或已满一个周期时照跑。
# 函数用途: 返回本片可以跳过的通道步骤名；只读 metadata，在通道读游标的同一只读连接里调用。
def idle_retirement_steps(conn, *, now, interval) -> set[str]:
    idle = set()
    for name, keys in (("task_trees_retire", _TREE_KEYS), ("tool_operation_tombstones", _TOMBSTONE_KEYS)):
        if _history_meta(conn, keys[1]) not in (None, "", "{}"):
            continue
        try:
            last = json.loads(_history_meta(conn, keys[2]) or "{}")
        except ValueError:
            continue
        completed = last.get("completed_at") if isinstance(last, dict) else None
        if _finite(completed) and 0 <= now - completed < interval:
            idle.add(name)
    return idle


# LLM: S2-6c（D6）：读方未命中运行时行时只读这一行，作"可能已归档"提示的水位；用读方手上的连接，不开事务、不写。
#   行不存在、值读不成有限正数、这一行读不出（SQLite 错误）都按没有水位处理：提示读不到时读方照旧返回原错误，
#   不能因为多读了一行把原错误换成库错误。
# 函数用途: 返回任务树已归档水位（删过树的删除批次里最大的 cutoff），没有或读不出时返回 None。
def task_trees_archived_before(conn) -> float | None:
    try:
        value = _history_meta(conn, TASK_TREES_ARCHIVED_BEFORE_KEY)
        value = float(value) if value is not None else None
    except (sqlite3.Error, ValueError):
        return None
    return value if _finite(value) and value > 0 else None


# 函数用途: 子代理状态目录名只能是单个安全路径段；否则无法判断它在不在，判为未知。
def _safe_segment(name: str) -> bool:
    return bool(name) and name not in (".", "..") and not any(ch in name for ch in ("/", "\\", "\x00"))


# LLM: 被用户停止的子代理凭 owner_home/agents/<run_id> 的状态文件可以续跑，树删掉后它会在没有运行时登记的情况下复活
#   （lifecycle_runner_attempts 查不到 run 就退回无登记的 attempt）；状态目录还在就保留整棵树。读不了目录（权限等）
#   不能当作不存在。
# 函数用途: 返回 None（无定位文件）或保留/未知的 (状态, 原因)。
def _subagent_locator_verdict(owner_home, run_ids):
    if any(not _safe_segment(run_id) for run_id in run_ids):
        return "unknown", "run_id_unsafe"
    if not run_ids:
        return None
    if owner_home is None:
        return "unknown", "subagent_locator_unverifiable"
    agents = Path(owner_home) / "agents"
    for run_id in sorted(run_ids):
        try:
            os.lstat(agents / run_id)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            return "unknown", "subagent_locator_unreadable"
        return "keep", "subagent_locator_present"
    return None


def _first(conn, query, params) -> bool:
    return conn.execute(query, tuple(params)).fetchone() is not None


# 类用途: 一棵可删任务树的全部待删行（按表），以及判定时读到的总行数。
class _Tree:
    __slots__ = ("task_id", "task_runs", "runs", "attempts", "delegations", "mappings", "generations", "read")

    def __init__(self, task_id):
        self.task_id = task_id
        self.task_runs, self.runs, self.attempts, self.delegations = [], [], [], []
        self.mappings, self.generations = [], []
        self.read = 0

    def size(self) -> int:
        return 1 + sum(len(rows) for rows in (self.task_runs, self.runs, self.attempts, self.delegations,
                                              self.mappings, self.generations))


# LLM: 一次只判一棵树，每层读取带 cap+1 上限，超过上限的树不再往下读、直接保留（大树留给 v2 的 attempt 级瘦身）。
#   全部条件见 S2-6b 设计 §3.2（T1–T20）；任何一项读到异常值都判为未知。返回 (状态, 原因, 可删时的 _Tree, 读取行数)。
# 函数用途: 在调用方的写事务内判定一棵任务树能否整棵删除。
def _judge_tree(conn, task_id, *, cutoff, held, owner_home, tails, cap):
    tree = _Tree(task_id)

    def verdict(state, reason):
        return state, reason, None, tree.read

    task = conn.execute("SELECT rowid,task_id,owner_id,conversation_task_id,created_at FROM tasks WHERE task_id=?",
                        (task_id,)).fetchone()
    tree.read += 1
    if task is None or not task[2]:
        return verdict("unknown", "task_incomplete")
    task_rowid, _task_id, _owner, conversation_task_id, task_created = task
    task_runs = conn.execute(
        "SELECT rowid,task_run_id,status,created_at,updated_at,closed_at,metadata_json FROM task_runs "
        "WHERE task_id=? LIMIT ?", (task_id, cap + 1)).fetchall()
    tree.read += len(task_runs)
    if not task_runs:
        return verdict("unknown", "task_incomplete")
    if len(task_runs) > cap:
        return verdict("keep", "tree_exceeds_slice_budget")
    # 任务身份集同 S2-6（task_id、conversation_task_id、各 TaskRun 记下的 session_task_ref）：既是 legal hold 的
    #   比对对象，也是唤醒队列的根任务；TaskRun 元数据读不出就不知道它，判为未知。
    session_refs = set()
    for row in task_runs:
        try:
            metadata = json.loads(row[6] or "{}")
        except (TypeError, ValueError, RecursionError):
            metadata = None
        if not isinstance(metadata, dict):
            return verdict("unknown", "task_run_metadata_unreadable")
        session_refs.add(str(metadata.get("session_task_ref") or ""))
    root_task_ids = sorted(({task_id, str(conversation_task_id or "")} | session_refs) - {""})
    # T1：按任务的 legal hold。
    if set(root_task_ids) & set(held):
        return verdict("keep", "legal_hold_task")
    # T3：Task 本身没有终态，只有全部 TaskRun 都已关闭才可能删。
    if any(not (_finite(row[5]) and row[5] > 0) or row[2] not in AGENT_RUN_TERMINAL_STATUSES for row in task_runs):
        return verdict("keep", "task_run_open")
    task_run_ids = [row[1] for row in task_runs]
    runs = conn.execute(
        "SELECT rowid,agent_run_id,task_run_id,parent_agent_run_id,run_id,status,created_at,updated_at FROM agent_runs "
        f"WHERE task_run_id IN ({_slots(task_run_ids)}) LIMIT ?", (*task_run_ids, cap + 1)).fetchall()
    tree.read += len(runs)
    if len(task_runs) + len(runs) > cap:
        return verdict("keep", "tree_exceeds_slice_budget")
    run_ids = {row[1] for row in runs}
    # T4：run 都已终态（''/created 也是未结束）；父 run 必须在同一棵树里。
    if any(row[5] not in AGENT_RUN_TERMINAL_STATUSES for row in runs):
        return verdict("keep", "run_not_terminal")
    if any(row[3] and row[3] not in run_ids for row in runs):
        return verdict("unknown", "parent_outside_tree")
    agent_run_ids = sorted(run_ids)
    if agent_run_ids:
        # T5：子 run 都在本树（子代理共用父 TaskRun）。
        children = conn.execute(
            f"SELECT agent_run_id FROM agent_runs WHERE parent_agent_run_id IN ({_slots(agent_run_ids)}) AND {has_parent()} LIMIT ?",
            (*agent_run_ids, cap + 1)).fetchall()
        tree.read += len(children)
        if any(row[0] not in run_ids for row in children):
            return verdict("keep", "cross_tree_child")
    attempts = conn.execute(
        "SELECT rowid,attempt_id,agent_run_id,status,started_at,ended_at FROM agent_attempts "
        f"WHERE agent_run_id IN ({_slots(agent_run_ids)}) LIMIT ?", (*agent_run_ids, cap + 1)).fetchall() \
        if agent_run_ids else []
    tree.read += len(attempts)
    if len(task_runs) + len(runs) + len(attempts) > cap:
        return verdict("keep", "tree_exceeds_slice_budget")
    # T6：attempt 都已结算；unknown 等人工 /recover，pending/created/running 仍是工作。
    for row in attempts:
        if row[3] == ATTEMPT_STATUS_UNKNOWN:
            return verdict("keep", "attempt_unknown")
        if row[3] not in _RETIRE_SETTLED_ATTEMPTS:
            return verdict("keep", "attempt_unsettled")
        if not (_finite(row[4]) and row[4] > 0 and _finite(row[5]) and row[5] > 0):
            return verdict("unknown", "attempt_end_invalid")
    attempt_ids = [row[1] for row in attempts]
    delegations = {}
    if agent_run_ids:
        for column in ("parent_agent_run_id", "child_agent_run_id"):
            for row in conn.execute(
                    "SELECT rowid,delegation_id,parent_agent_run_id,child_agent_run_id,created_at FROM delegations "
                    f"WHERE {column} IN ({_slots(agent_run_ids)}) LIMIT ?", (*agent_run_ids, cap + 1)).fetchall():
                delegations[row[1]] = row
                tree.read += 1
    # T7：委派两端都在本树。
    if any(row[2] not in run_ids or row[3] not in run_ids for row in delegations.values()):
        return verdict("keep", "delegation_cross_tree")
    # T8–T14：树外还有引用（事件、工具操作、锁、未稳定的变更、未投递的出站、待处理的唤醒、无写者的旁表）。
    checks = []
    if agent_run_ids:
        run_slots = _slots(agent_run_ids)
        checks += [
            ("operations_present", f"SELECT 1 FROM tool_operations WHERE agent_run_id IN ({run_slots}) LIMIT 1",
             agent_run_ids),
            ("events_present", f"SELECT 1 FROM runtime_events WHERE agent_run_id IN ({run_slots}) LIMIT 1",
             agent_run_ids),
            ("lock_present", f"SELECT 1 FROM resource_locks WHERE canonical_scope IN ({run_slots}) LIMIT 1",
             [EXEC_LOCK_SCOPE_PREFIX + identity for identity in agent_run_ids]),
            ("side_table_unclassified",
             f"SELECT 1 FROM workspace_bindings WHERE agent_run_id IN ({run_slots}) LIMIT 1", agent_run_ids),
        ]
    if attempt_ids:
        attempt_slots = _slots(attempt_ids)
        checks += [
            ("operations_present", f"SELECT 1 FROM tool_operations WHERE attempt_id IN ({attempt_slots}) LIMIT 1",
             attempt_ids),
            ("events_present", f"SELECT 1 FROM runtime_events WHERE attempt_id IN ({attempt_slots}) LIMIT 1",
             attempt_ids),
            ("lock_present", f"SELECT 1 FROM resource_locks WHERE attempt_id IN ({attempt_slots}) LIMIT 1",
             attempt_ids),
            ("mutation_unsettled", "SELECT 1 FROM resource_mutations "
                                   f"WHERE attempt_id IN ({attempt_slots}) AND state!='STABLE' LIMIT 1", attempt_ids),
            ("side_table_unclassified",
             f"SELECT 1 FROM publish_operations WHERE attempt_id IN ({attempt_slots}) LIMIT 1", attempt_ids),
            ("side_table_unclassified",
             f"SELECT 1 FROM artifact_records WHERE attempt_id IN ({attempt_slots}) LIMIT 1", attempt_ids),
        ]
    task_run_slots = _slots(task_run_ids)
    checks += [
        ("events_present", f"SELECT 1 FROM runtime_events WHERE task_run_id IN ({task_run_slots}) LIMIT 1",
         task_run_ids),
        ("delivery_pending", f"SELECT 1 FROM outbox_entries WHERE task_run_id IN ({task_run_slots}) "
                             "AND status NOT IN ('ACKED','DEAD_LETTER') LIMIT 1", task_run_ids),
    ]
    checks.append(("wake_pending", f"SELECT 1 FROM wake_queue WHERE root_task_id IN ({_slots(root_task_ids)}) LIMIT 1",
                   root_task_ids))
    named_runs = sorted({row[4] for row in runs} - {""})
    if named_runs:
        checks.append(("wake_pending", "SELECT 1 FROM wake_queue "
                                       f"WHERE root_run_id IN ({_slots(named_runs)}) AND status IS NOT 'consumed' "
                                       "AND status IS NOT 'cancelled' AND status IS NOT 'done' LIMIT 1", named_runs))
    for reason, query, params in checks:
        if _first(conn, query, params):
            return verdict("unknown" if reason == "side_table_unclassified" else "keep", reason)
    # T15：子代理状态目录仍在。
    locator = _subagent_locator_verdict(owner_home, named_runs)
    if locator is not None:
        return verdict(*locator)
    # T16：窗口锚定在整棵树的最后活动时刻（tasks.updated_at 从不更新，不能用）。
    required = [task_created, *(row[3] for row in task_runs), *(row[5] for row in task_runs),
                *(row[6] for row in runs), *(row[4] for row in attempts), *(row[5] for row in attempts)]
    optional = [*(row[4] for row in task_runs), *(row[7] for row in runs), *(row[4] for row in delegations.values())]
    if not all(_finite(value) and value > 0 for value in required) or not all(_finite(value) for value in optional):
        return verdict("unknown", "timestamp_invalid")
    if max(required + optional) >= cutoff:
        return verdict("keep", "not_due")
    # T19：只删 opaque_id 就是本树 run_id、目录名等于它、且树删掉后没有别的 run 再用这个 run_id 的映射行。
    mappings, survivors = [], set()
    if named_runs:
        slots = _slots(named_runs)
        survivors = {row[0] for row in conn.execute(
            f"SELECT run_id,agent_run_id FROM agent_runs WHERE run_id IN ({slots})", named_runs).fetchall()
            if row[1] not in run_ids}
        mappings = [row for row in conn.execute(
            f"SELECT rowid,opaque_id,id_kind,directory_id FROM id_path_mapping WHERE opaque_id IN ({slots})",
            named_runs).fetchall() if row[2] == "run_id" and row[3] == row[1] and row[1] not in survivors]
        tree.read += len(mappings)
    # T20：attempt 的代数高水位随树删除（attempt id 不复用，代数不会重复）。
    generations = conn.execute(
        f"SELECT rowid,attempt_id FROM attempt_tool_generations WHERE attempt_id IN ({_slots(attempt_ids)})",
        attempt_ids).fetchall() if attempt_ids else []
    tree.read += len(generations)
    tree.task_runs, tree.runs, tree.attempts = task_runs, runs, attempts
    tree.delegations, tree.mappings, tree.generations = list(delegations.values()), mappings, generations
    if tree.size() > cap:
        return verdict("keep", "tree_exceeds_slice_budget")
    # T17：表尾行不删，免得 rowid 被复用、按 rowid 续读的读者跳过新行。
    owned = {"tasks": [task_rowid], "task_runs": [row[0] for row in task_runs], "agent_runs": [row[0] for row in runs],
             "agent_attempts": [row[0] for row in attempts], "delegations": [row[0] for row in delegations.values()],
             "id_path_mapping": [row[0] for row in mappings], "attempt_tool_generations": [row[0] for row in generations]}
    if any(tails.get(table) in rowids for table, rowids in owned.items() if rowids):
        return verdict("keep", "table_tail")
    return "deletable", "", tree, tree.read


# 类用途: 删除时行数与判定时读到的不一致（不应发生：判定与删除在同一个写事务里），整棵树回滚。
class _TreeChanged(Exception):
    pass


# LLM: 每棵树一个 SAVEPOINT，按 F1-4 的顺序删：委派 → 代数 → attempt → run → 映射 → TaskRun → task；每条 DELETE 都按
#   主键、行数必须等于判定时读到的行数，否则回滚这棵树并判为未知。
# 函数用途: 在调用方的写事务内整棵删除一棵已判定可删的任务树，返回是否删除。
def _delete_tree(conn, tree: _Tree) -> bool:
    plan = (("delegations", "delegation_id", [row[1] for row in tree.delegations]),
            ("attempt_tool_generations", "attempt_id", [row[1] for row in tree.generations]),
            ("agent_attempts", "attempt_id", [row[1] for row in tree.attempts]),
            ("agent_runs", "agent_run_id", [row[1] for row in tree.runs]))
    conn.execute("SAVEPOINT task_tree")
    try:
        for table, key, identities in plan:
            if identities and conn.execute(f"DELETE FROM {table} WHERE {key} IN ({_slots(identities)})",
                                           identities).rowcount != len(identities):
                raise _TreeChanged(table)
        names = [row[1] for row in tree.mappings]
        # +id_kind 关掉 id_kind 索引：全部映射行都是 run_id，走那条索引等于整表遍历。
        if names and conn.execute(
                f"DELETE FROM id_path_mapping WHERE opaque_id IN ({_slots(names)}) AND +id_kind='run_id' "
                "AND directory_id=opaque_id", names).rowcount != len(names):
            raise _TreeChanged("id_path_mapping")
        task_run_ids = [row[1] for row in tree.task_runs]
        if conn.execute(f"DELETE FROM task_runs WHERE task_run_id IN ({_slots(task_run_ids)})",
                        task_run_ids).rowcount != len(task_run_ids):
            raise _TreeChanged("task_runs")
        if conn.execute("DELETE FROM tasks WHERE task_id=?", (tree.task_id,)).rowcount != 1:
            raise _TreeChanged("tasks")
    except _TreeChanged:
        conn.execute("ROLLBACK TO task_tree")
        conn.execute("RELEASE task_tree")
        return False
    conn.execute("RELEASE task_tree")
    return True


# LLM: S2-6b：先跑一遍影子周期（沿 rowid 从头判定每个 task 一次、只记账不删），完整跑完才切到删除模式；删除模式沿
#   S2-4 的老化窗口加单调前沿扫描 tasks（created_at 早于 cutoff 才判定；树的最后活动时刻另在 T16 判）。每片先按
#   条数预算折算驱动行数，再逐棵判定；一棵树最多 RETENTION_SCAN_SLICE_ENTRIES 行，超过的保留并计数。删过树的批次
#   把 cutoff 记进已归档水位。指纹不是当前代码的库整步跳过（依赖迁移补建的索引）。
# 函数用途: 推进一片任务树删除合同，返回通道回执片段。
def retire_terminal_task_trees_step(conn, *, cutoff, max_rows, held_task_ids=(), now=None, owner_home=None) -> dict:
    from ..memory_store.retention_scan_budget import RETENTION_SCAN_SLICE_ENTRIES

    if type(max_rows) is not int or max_rows <= 0:
        raise ValueError("历史保留批次条数必须是正整数")
    now = time.time() if now is None else now
    drivers = max(1, max_rows // _TREE_ESTIMATED_ROWS)
    with _history_transaction(conn):
        if not _schema_current(conn):
            return dict(_SCHEMA_NOT_CURRENT)
        mode = _history_meta(conn, _TREE_KEYS[0]) or "shadow"
        query = "SELECT rowid,task_id,created_at FROM tasks WHERE rowid>? ORDER BY rowid LIMIT ?"
        if mode == "enforce":
            rows, cursor, complete, items = _history_scan(
                conn, table="tasks", name="task_trees_retire", key="rowid", query=query, cutoff=cutoff,
                max_rows=drivers, time_column=2)
        else:
            start = _history_cursor(conn, _TREE_SHADOW_CURSOR)
            rows = conn.execute(query, (start, drivers)).fetchall()
            complete = len(rows) < drivers or conn.execute(
                "SELECT 1 FROM tasks WHERE rowid>? LIMIT 1", (rows[-1][0],)).fetchone() is None
            items, cursor = len(rows), 0 if complete else rows[-1][0]
        tails = {table: conn.execute(f"SELECT max(rowid) FROM {table}").fetchone()[0] for table in _TREE_TABLES}
        verdicts, retired = {}, []
        for _rowid, task_id, created_at in rows:
            if not (_finite(created_at) and created_at < cutoff):
                verdicts[task_id] = ("keep", "not_due")
                continue
            state, reason, tree, read = _judge_tree(conn, task_id, cutoff=cutoff, held=tuple(held_task_ids),
                                                    owner_home=owner_home, tails=tails,
                                                    cap=RETENTION_SCAN_SLICE_ENTRIES)
            items += read
            if tree is not None and mode == "enforce" and not _delete_tree(conn, tree):
                state, reason = "unknown", "changed_during_delete"
            verdicts[task_id] = (state, reason)
            if state == "deletable":
                retired.append(task_id)
        if mode == "enforce":
            _save_history_cursor(conn, "task_trees_retire", cursor)
            if retired:
                previous = _history_meta(conn, TASK_TREES_ARCHIVED_BEFORE_KEY)
                try:
                    floor = float(previous) if previous is not None else 0.0
                except ValueError:
                    floor = 0.0
                if not (math.isfinite(floor) and floor >= cutoff):
                    _save_history_meta(conn, TASK_TREES_ARCHIVED_BEFORE_KEY, repr(float(cutoff)))
        else:
            _save_history_cursor(conn, _TREE_SHADOW_CURSOR, cursor)
        _advance_retire_cycle(conn, keys=_TREE_KEYS, mode=mode, retired=retired, verdicts=verdicts.values(),
                              complete=complete, now=now)
        result = {"cursor": cursor, "complete": complete, "items": items, "bytes": 0}
        result["retired_task_trees" if mode == "enforce" else "task_tree_candidates"] = len(retired)
        return result


# LLM: S2-6b：工具操作墓碑按 W_tomb 过期：retired_at 早于 cutoff、所属 agent_run 已随整棵树删掉、不是表尾、且没有任何
#   按任务的 legal hold（树已删掉的墓碑无法再映射回任务，有 hold 时一律保留）。按主键加 retired_at 逐行 CAS 删除。
#   同样先影子后删除。墓碑表不在（S2-6 之前的库）时整步跳过。
# 函数用途: 推进一片工具操作墓碑过期，返回通道回执片段。
def expire_tool_operation_tombstones_step(conn, *, cutoff, max_rows, held_task_ids=(), now=None) -> dict:
    if type(max_rows) is not int or max_rows <= 0:
        raise ValueError("历史保留批次条数必须是正整数")
    now = time.time() if now is None else now
    with _history_transaction(conn):
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tool_operation_tombstones'"
                        ).fetchone() is None:
            return {"cursor": 0, "complete": True, "items": 0, "bytes": 0}
        if held_task_ids:
            return {"cursor": _history_cursor(conn, "tool_operation_tombstones"), "complete": True, "items": 0,
                    "bytes": 0}
        mode = _history_meta(conn, _TOMBSTONE_KEYS[0]) or "shadow"
        query = ("SELECT rowid,operation_id,agent_run_id,retired_at FROM tool_operation_tombstones "
                 "WHERE rowid>? ORDER BY rowid LIMIT ?")
        if mode == "enforce":
            rows, cursor, complete, items = _history_scan(
                conn, table="tool_operation_tombstones", name="tool_operation_tombstones", key="rowid", query=query,
                cutoff=cutoff, max_rows=max_rows, time_column=3)
        else:
            start = _history_cursor(conn, _TOMBSTONE_SHADOW_CURSOR)
            rows = conn.execute(query, (start, max_rows)).fetchall()
            complete = len(rows) < max_rows or conn.execute(
                "SELECT 1 FROM tool_operation_tombstones WHERE rowid>? LIMIT 1", (rows[-1][0],)).fetchone() is None
            items, cursor = len(rows), 0 if complete else rows[-1][0]
        tail = conn.execute("SELECT max(rowid) FROM tool_operation_tombstones").fetchone()[0]
        runs = sorted({row[2] for row in rows} - {""})
        alive = {row[0] for row in conn.execute(
            f"SELECT agent_run_id FROM agent_runs WHERE agent_run_id IN ({_slots(runs)})", runs).fetchall()} \
            if runs else set()
        verdicts, retired = {}, []
        for rowid, operation_id, agent_run_id, retired_at in rows:
            if not (_finite(retired_at) and 0 < retired_at < cutoff):
                verdicts[operation_id] = ("keep", "not_due")
            elif not agent_run_id:
                verdicts[operation_id] = ("unknown", "run_unknown")
            elif agent_run_id in alive:
                verdicts[operation_id] = ("keep", "run_present")
            elif rowid == tail:
                verdicts[operation_id] = ("keep", "table_tail")
            elif mode != "enforce" or conn.execute(
                    "DELETE FROM tool_operation_tombstones WHERE operation_id=? AND rowid=? AND retired_at=?",
                    (operation_id, rowid, retired_at)).rowcount:
                verdicts[operation_id] = ("deletable", "")
                retired.append(operation_id)
            else:
                verdicts[operation_id] = ("unknown", "changed_during_delete")
        _save_history_cursor(conn, "tool_operation_tombstones" if mode == "enforce" else _TOMBSTONE_SHADOW_CURSOR,
                             cursor)
        _advance_retire_cycle(conn, keys=_TOMBSTONE_KEYS, mode=mode, retired=retired, verdicts=verdicts.values(),
                              complete=complete, now=now)
        result = {"cursor": cursor, "complete": complete, "items": items, "bytes": 0}
        result["expired_tombstones" if mode == "enforce" else "tombstone_candidates"] = len(retired)
        return result
