"""按持久游标小批瘦身或删除 runtime.db 终态历史，不改运行状态、时间戳或表结构。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import replace
from functools import partial
from pathlib import Path

from ..common.memory_headroom import foreground_memory_headroom_low
from .operations import (
    _ATTEMPT_TERMINAL_STATUSES,
    AGENT_RUN_TERMINAL_STATUSES,
    ATTEMPT_STATUS_UNKNOWN,
    OP_CANCELLED,
    OP_FAILED,
    OP_SUCCEEDED,
    tool_operation_request_fingerprint,
)
from .tool_result_blobs import (
    forget_tool_result_blobs,
    sweep_tool_result_blobs,
    tool_result_blob_root,
)

# S2-6：结算后仍待人工核对的失败操作（结果 effect_outcome=unknown），与
#   operation_reconciliation_authority._PENDING_OPERATION_SQL 的 FAILED 分支同一口径。
#   用 IS 而不是 =：取不到字段时得到假而不是 NULL，取反（瘦身的排除条件）时不会把普通失败行一并排除。
_PENDING_VERIFICATION_SQL = ("(status='FAILED' AND CASE WHEN json_valid(outcome_json) "
                             "THEN json_extract(outcome_json,'$.result.effect_outcome') END IS 'unknown')")
# S2-6：run 下还有未结、未知或待核对的操作即有待恢复的工作。
_RECOVERY_PENDING_SQL = f"(status IN ('CLAIMED','EXECUTING','UNKNOWN') OR {_PENDING_VERIFICATION_SQL})"
# unknown 虽算 attempt 终态，却要人工 recovered 才能放行，属待恢复，不可删。
_RETIRE_SETTLED_ATTEMPTS = tuple(sorted(_ATTEMPT_TERMINAL_STATUSES - {ATTEMPT_STATUS_UNKNOWN}))
_RETIRE_MODE_KEY = "history_retire_mode:tool_operations"
_RETIRE_CYCLE_KEY = "history_retire_cycle:tool_operations"
_RETIRE_LAST_CYCLE_KEY = "history_retire_last_cycle:tool_operations"
_RETIRE_SHADOW_CURSOR = "tool_operations_retire_shadow"
# 旧版本把损坏的 runtime.db（及其 WAL/SHM）整份改名为 runtime.db.corrupt.<秒> 留下；当前恢复链路用 .damaged-/.salvage-
#   命名并由 salvage 状态引用，不在此列。
_LEGACY_CORRUPT_BACKUP = re.compile(r"runtime\.db\.corrupt\.\d+(?:-wal|-shm|-journal)?")


@contextmanager
def _history_transaction(conn):
    """读状态前取得写事务；独立调用负责提交或回滚，已有事务由调用方收尾。"""
    owns_transaction = not conn.in_transaction
    if owns_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        if owns_transaction:
            conn.rollback()
        raise
    else:
        if owns_transaction:
            conn.commit()


def _history_cursor(conn, table: str) -> int:
    """只读 metadata 中唯一的行号续点，不以通道投影覆盖数据库游标。"""
    row = conn.execute("SELECT value FROM metadata WHERE key=?",
                       ("history_retention_cursor:" + table,)).fetchone()
    return max(0, int(row[0])) if row is not None else 0


def _save_history_cursor(conn, table: str, cursor: int) -> None:
    """在同批事务中保存续点，回滚时不会越过未处理历史。"""
    conn.execute("INSERT INTO metadata(key,value) VALUES(?,?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 ("history_retention_cursor:" + table, str(cursor)))


def _history_window(conn, *, table: str, query: str, cutoff: float, max_rows: int, time_column: int):
    """读取有界窗口，近期行或物理尾部均结束本轮并归零，以复访暂受保护的旧行。

    第五个返回值是本窗读到的最后一个键（含停下处的近期行），供 S2-4 的前沿游标抬升。
    """
    if type(max_rows) is not int or max_rows <= 0:
        raise ValueError("历史保留批次条数必须是正整数")
    cursor = _history_cursor(conn, table)
    rows = conn.execute(query, (cursor, max_rows)).fetchall()
    old = []
    for row in rows:
        if row[time_column] >= cutoff:
            return old, 0, True, len(old) + 1, row[0]
        old.append(row)
        cursor = row[0]
    complete = len(rows) < max_rows
    return old, 0 if complete else cursor, complete, len(rows), rows[-1][0] if rows else None


def _history_meta(conn, key: str) -> str | None:
    row = conn.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
    return None if row is None else str(row[0])


def _save_history_meta(conn, key: str, value: str) -> None:
    conn.execute("INSERT INTO metadata(key,value) VALUES(?,?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


# LLM: S2-4：老化游标（上面的窗口）遇到第一条近期行就停并归零，便宜地复访暂受保护的旧行，但排在近期行之后的
#   乱序旧行要等它过期才会被看到。前沿游标沿同一单调键（rowid/seq）只前进、从不归零，时间只决定某行此刻
#   是否到期，不决定覆盖：每行至少被判定一次，到期且合格的乱序旧行首次被看到时就处理。老化扫过的键已判定，
#   前沿直接抬到那里；前沿只用老化剩下的预算。老化整轮用尽预算、前沿仍落后时记一笔，下一拍先推进前沿。
#   已有库首次运行时前沿从 0 开始，即一次性回扫，按每拍预算分批续做，未追平前通道回执保持未完成。
#   资格判定（终态、settled、行动中 attempt 等）完全不变，变的只是哪些行会被判定。
# 函数用途: 合并老化窗口与前沿窗口，返回 (按键去重的到期行, 老化续点, 是否整轮完成, 本拍读取行数)。
def _history_scan(conn, *, table: str, key: str, query: str, cutoff: float, max_rows: int, time_column: int,
                  name: str = ""):
    if type(max_rows) is not int or max_rows <= 0:
        raise ValueError("历史保留批次条数必须是正整数")
    # 同一张表上的不同步骤（瘦身、S2-6 删除）各用自己的游标名，互不推进对方的续点。
    label = name or table
    frontier_key, first_key = "history_retention_frontier:" + label, "history_retention_frontier_first:" + label
    stored, first = _history_meta(conn, frontier_key), _history_meta(conn, first_key)
    frontier = max(0, int(stored)) if stored is not None else 0
    due, items = [], 0

    def advance(budget):
        nonlocal frontier, items
        rows = conn.execute(query, (frontier, budget)).fetchall()
        if rows:
            frontier = rows[-1][0]
        items += len(rows)
        due.extend(row for row in rows if row[time_column] < cutoff)
        return len(rows) < budget

    caught_up = None
    if first == "1":
        caught_up = advance(max(1, max_rows // 2))
    aging_ran = items < max_rows
    if aging_ran:
        old, cursor, aging_complete, read, seen = _history_window(
            conn, table=label, query=query, cutoff=cutoff, max_rows=max_rows - items, time_column=time_column)
        due.extend(old)
        items += read
        if seen is not None and seen > frontier:
            frontier, caught_up = seen, None
    else:
        cursor = _history_cursor(conn, label)
        aging_complete = cursor == 0
    if items < max_rows:
        caught_up = advance(max_rows - items)
    elif not caught_up:
        caught_up = conn.execute(f"SELECT 1 FROM {table} WHERE {key}>? LIMIT 1", (frontier,)).fetchone() is None
    # 只在值变化时写 metadata，不给每拍的写事务再加无效行改写。
    if str(frontier) != stored:
        _save_history_meta(conn, frontier_key, str(frontier))
    starved = "1" if aging_ran and aging_complete and not caught_up else "0"
    if starved != (first or "0"):
        _save_history_meta(conn, first_key, starved)
    unique = list({row[0]: row for row in due}.values())
    return unique, cursor, aging_complete and caught_up, items


def _run_states(conn, identities) -> dict[str, str]:
    """一次批量读取本片 AgentRun 状态，不在候选循环中查询数据库。"""
    identities = sorted(set(identities) - {""})
    if not identities:
        return {}
    slots = ",".join("?" for _ in identities)
    return dict(conn.execute(f"SELECT agent_run_id,status FROM agent_runs WHERE agent_run_id IN ({slots})",
                             identities).fetchall())


# S2-6：按任务 legal hold 的行级排除。任务身份取 tasks 的 task_id、conversation_task_id 与 TaskRun 记下的
#   session_task_ref（子代理并入父 TaskRun，所以根任务的 hold 覆盖整棵树）；身份链缺失或元数据读不出时
#   无法证明不在 hold 内，同样保留。没有按任务的 hold 时不查库。
def _held_task_runs(conn, task_run_ids, held) -> set[str]:
    identities = sorted(set(task_run_ids) - {""})
    if not held or not identities:
        return set()
    slots = ",".join("?" for _ in identities)
    rows = {row[0]: row[1:] for row in conn.execute(
        "SELECT tr.task_run_id,t.task_id,t.conversation_task_id,tr.metadata_json FROM task_runs tr "
        f"LEFT JOIN tasks t ON t.task_id=tr.task_id WHERE tr.task_run_id IN ({slots})", identities).fetchall()}
    blocked = set()
    for identity in identities:
        row = rows.get(identity)
        if row is None or row[0] is None:
            blocked.add(identity)
            continue
        try:
            metadata = json.loads(row[2] or "{}")
        except ValueError:
            metadata = None
        if not isinstance(metadata, dict):
            blocked.add(identity)
            continue
        names = {str(row[0] or ""), str(row[1] or ""), str(metadata.get("session_task_ref") or "")} - {""}
        if names & set(held):
            blocked.add(identity)
    return blocked


def _held_agent_runs(conn, agent_run_ids, held) -> set[str]:
    identities = sorted(set(agent_run_ids) - {""})
    if not held or not identities:
        return set()
    slots = ",".join("?" for _ in identities)
    owners = dict(conn.execute(f"SELECT agent_run_id,task_run_id FROM agent_runs WHERE agent_run_id IN ({slots})",
                               identities).fetchall())
    blocked_task_runs = _held_task_runs(conn, owners.values(), held)
    return {identity for identity in identities
            if identity not in owners or owners[identity] in blocked_task_runs or not owners[identity]}


# LLM: 双轨审查 D-P1-2：领取比对（_record_from_row）与墓碑指纹（_retire_fingerprints）都读这四个身份字段。瘦身只去掉
#   结果正文，身份字段原样留下；否则默认 30 天瘦身、90 天删除时，同一请求在瘦身后的活行与墓碑上都被误判为身份冲突。
# 函数用途: 从原结果 JSON 取出非空的请求身份字段；读不出时为空。
def _slim_identity(original) -> dict:
    try:
        payload = json.loads(original)
    except (TypeError, ValueError, RecursionError):
        return {}
    if not isinstance(payload, dict):
        return {}
    return {key: payload[key] for key in ("args_hash", "idempotency_scope", "idempotency_namespace", "idempotency_key")
            if isinstance(payload.get(key), str) and payload[key]}


def slim_terminal_tool_outcomes_step(conn, *, cutoff, max_rows, held_task_ids=()) -> dict:
    """同事务瘦身到期且所属运行已终态的工具结果；CAS 保留原 status 与 updated_at。"""
    with _history_transaction(conn):
        rows, cursor, complete, items = _history_scan(
            conn, table="tool_operations", key="rowid", cutoff=cutoff, max_rows=max_rows, time_column=4,
            query="SELECT t.rowid,t.operation_id,t.status,t.settled_at,t.created_at,t.updated_at,"
                  "t.agent_run_id,length(t.outcome_json) FROM tool_operations t "
                  "WHERE t.rowid>? ORDER BY t.rowid LIMIT ?")
        states = _run_states(conn, (row[6] for row in rows))
        held = _held_agent_runs(conn, (row[6] for row in rows), held_task_ids)
        eligible = {row[1]: row for row in rows
                    if row[2] in (OP_SUCCEEDED, OP_FAILED, OP_CANCELLED) and row[6] not in held
                    and 0 < row[3] < cutoff and states.get(row[6]) in AGENT_RUN_TERMINAL_STATUSES}
        slimmed, released, slimmed_ids = 0, 0, []
        if eligible:
            slots = ",".join("?" for _ in eligible)
            # 原文只批量读取一次，摘要与改写共享同一写事务快照。
            # S2-6：待人工核对的失败操作（effect_outcome=unknown）不瘦身，否则 /recover 再也找不到它。
            outcomes = conn.execute(
                f"SELECT operation_id,outcome_json FROM tool_operations WHERE operation_id IN ({slots}) "
                f"AND json_extract(outcome_json,'$.retention') IS NOT 'slimmed' AND NOT {_PENDING_VERIFICATION_SQL}",
                tuple(eligible)).fetchall()
            for operation_id, original in outcomes:
                row = eligible[operation_id]
                raw = original.encode("utf-8")
                replacement = json.dumps({"retention": "slimmed", "original_sha256": hashlib.sha256(raw).hexdigest(),
                                          "original_bytes": len(raw), **_slim_identity(original)})
                changed = conn.execute(
                    "UPDATE tool_operations SET outcome_json=? WHERE operation_id=? AND status=? AND updated_at=?",
                    (replacement, operation_id, row[2], row[5])).rowcount
                slimmed += changed
                released += changed * max(0, len(raw) - len(replacement.encode("utf-8")))
                if changed:
                    slimmed_ids.append(operation_id)
        # S2-5：瘦身后结果不在了，外置正文的引用同事务删除，blob 留给清扫按宽限期回收。
        forget_tool_result_blobs(conn, slimmed_ids)
        _save_history_cursor(conn, "tool_operations", cursor)
        return {"cursor": cursor, "complete": complete, "items": items, "bytes": released, "slimmed": slimmed}


def prune_terminal_runtime_events_step(conn, *, cutoff, max_rows, held_task_ids=()) -> dict:
    """同事务删除终态运行的到期事件；活动 attempt、未知身份和近期事件始终保留。"""
    with _history_transaction(conn):
        rows, cursor, complete, items = _history_scan(
            conn, table="runtime_events", key="seq", cutoff=cutoff, max_rows=max_rows, time_column=1,
            query="SELECT seq,created_at,agent_run_id,task_run_id FROM runtime_events "
                  "WHERE seq>? ORDER BY seq LIMIT ?")
        states = _run_states(conn, (row[2] for row in rows))
        unsettled = set()
        if states:
            terminal = sorted(_ATTEMPT_TERMINAL_STATUSES)
            slots = ",".join("?" for _ in states)
            terminal_slots = ",".join("?" for _ in terminal)
            unsettled = {row[0] for row in conn.execute(
                f"SELECT DISTINCT agent_run_id FROM agent_attempts WHERE agent_run_id IN ({slots}) "
                f"AND status NOT IN ({terminal_slots})", (*states, *terminal)).fetchall()}
        task_ids = sorted({row[3] for row in rows if not row[2] and row[3]})
        tasks = {}
        if task_ids:
            slots = ",".join("?" for _ in task_ids)
            tasks = dict(conn.execute(f"SELECT task_run_id,status FROM task_runs WHERE task_run_id IN ({slots})",
                                      task_ids).fetchall())
        held_runs = _held_agent_runs(conn, (row[2] for row in rows), held_task_ids)
        held_task_runs = _held_task_runs(conn, (row[3] for row in rows if not row[2]), held_task_ids)
        eligible = [seq for seq, _, agent_id, task_id in rows
                    if (states.get(agent_id) in AGENT_RUN_TERMINAL_STATUSES and agent_id not in unsettled
                        and agent_id not in held_runs
                        if agent_id else tasks.get(task_id) in AGENT_RUN_TERMINAL_STATUSES
                        and task_id not in held_task_runs)]
        deleted = 0
        if eligible:
            slots = ",".join("?" for _ in eligible)
            deleted = conn.execute(f"DELETE FROM runtime_events WHERE seq IN ({slots})", eligible).rowcount
        _save_history_cursor(conn, "runtime_events", cursor)
        return {"cursor": cursor, "complete": complete, "items": items, "bytes": 0, "deleted_events": deleted}


def prune_llm_call_records_step(conn, *, owner_id, cutoff, max_rows, held_task_ids=()) -> dict:
    """沿 owner 时间索引删除有界终态模型记录；终态取值与原记录写入方一致，不补建表。"""
    if type(max_rows) is not int or max_rows <= 0:
        raise ValueError("历史保留批次条数必须是正整数")
    with _history_transaction(conn):
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='llm_call_records'").fetchone() is None:
            return {"skipped": "table_absent"}
        # gap158_w1_llm_records._status 仅写这三种已结束状态，finished 是输入状态而非存储状态。
        held = sorted(set(held_task_ids))
        # S2-6：按任务 legal hold 的记录留在原处；不在 hold 内的照常按时间索引前进。
        exclude = f"AND task_id NOT IN ({','.join('?' for _ in held)}) " if held else ""
        rows = conn.execute(
            "SELECT record_id FROM llm_call_records WHERE owner_id=? AND created_at<? "
            f"AND status IN ('completed','failed','cancelled') {exclude}ORDER BY created_at,record_id LIMIT ?",
            (owner_id, cutoff, *held, max_rows)).fetchall()
        deleted = 0
        if rows:
            identities = [row[0] for row in rows]
            slots = ",".join("?" for _ in identities)
            deleted = conn.execute(f"DELETE FROM llm_call_records WHERE record_id IN ({slots})", identities).rowcount
        complete = len(rows) < max_rows
        return {"cursor": "" if complete else rows[-1][0], "complete": complete, "items": len(rows),
                "bytes": 0, "deleted_llm_records": deleted}


# LLM: S2-6 删除合同的三态判定：可删（deletable）、不可删（keep）、未知（unknown，一律保留）。只有同时满足下列全部
#   条件的行才可删：终态且已结算、结算早于保留窗口；所属 run 终态，同一 TaskRun 下再无活动 run；run 的 attempt
#   全部已结算（unknown 待人工恢复不算）；run 下没有未结、未知或待核对的操作；attempt 的资源变更都已 STABLE；
#   TaskRun 没有未投递的 outbox；任务不在按任务的 legal hold 内。表尾行（最大 rowid）永远保留，防止 rowid 复用。
#   run 或任务身份链缺失、任务元数据读不出判为未知。各项按批 IN 查询、走既有索引（EXPLAIN QUERY PLAN 由测试锁定）。
# 函数用途: 对一批 tool_operations 行给出三态判定与原因，不写库。
def _retire_verdicts(conn, rows, *, cutoff, held, archived_through=None,
                     unarchived=frozenset(), archive_confirm=None) -> dict[str, tuple[str, str]]:
    verdicts, candidates = {}, []
    tail = conn.execute("SELECT max(rowid) FROM tool_operations").fetchone()[0]
    for row in rows:
        rowid, operation_id, status, settled_at = row[:4]
        if status not in (OP_SUCCEEDED, OP_FAILED, OP_CANCELLED) or not 0 < settled_at < cutoff:
            verdicts[operation_id] = ("keep", "not_due")
        elif archived_through is not None and (rowid > archived_through or rowid in unarchived):
            # B2 rtdb（A02）：无损迁移开启时，只删已校验封存（续点之下、且不在待补封存表里）的行。
            verdicts[operation_id] = ("keep", "not_archived")
        elif rowid == tail:
            verdicts[operation_id] = ("keep", "table_tail")
        else:
            candidates.append(row)
    runs = sorted({row[4] for row in candidates})
    chains, reasons = {}, {}
    if runs:
        slots = ",".join("?" for _ in runs)
        for agent_run_id, status, task_run_id, task_id in conn.execute(
                "SELECT ar.agent_run_id,ar.status,ar.task_run_id,t.task_id FROM agent_runs ar "
                "LEFT JOIN task_runs tr ON tr.task_run_id=ar.task_run_id LEFT JOIN tasks t ON t.task_id=tr.task_id "
                f"WHERE ar.agent_run_id IN ({slots})", runs).fetchall():
            chains[agent_run_id] = (status, task_run_id)
            if task_id is None:
                reasons[agent_run_id] = ("unknown", "task_missing")
            elif status not in AGENT_RUN_TERMINAL_STATUSES:
                reasons[agent_run_id] = ("keep", "run_active")
        for agent_run_id in runs:
            if agent_run_id not in chains:
                reasons[agent_run_id] = ("unknown", "run_missing")
    live = [identity for identity in runs if identity not in reasons]
    task_runs = sorted({chains[identity][1] for identity in live})
    if live:
        slots = ",".join("?" for _ in live)
        settled = ",".join("?" for _ in _RETIRE_SETTLED_ATTEMPTS)
        checks = (
            ("attempt_active", "SELECT DISTINCT agent_run_id FROM agent_attempts "
                               f"WHERE agent_run_id IN ({slots}) AND status NOT IN ({settled})",
             (*live, *_RETIRE_SETTLED_ATTEMPTS)),
            ("recovery_pending", "SELECT DISTINCT agent_run_id FROM tool_operations "
                                 f"WHERE agent_run_id IN ({slots}) AND {_RECOVERY_PENDING_SQL}", tuple(live)),
            ("mutation_unsettled", "SELECT DISTINCT a.agent_run_id FROM agent_attempts a "
                                   "JOIN resource_mutations m ON m.attempt_id=a.attempt_id "
                                   f"WHERE a.agent_run_id IN ({slots}) AND m.state!='STABLE'", tuple(live)),
        )
        for reason, query, params in checks:
            for (identity,) in conn.execute(query, params).fetchall():
                reasons.setdefault(identity, ("keep", reason))
    if task_runs:
        slots = ",".join("?" for _ in task_runs)
        terminal = ",".join("?" for _ in AGENT_RUN_TERMINAL_STATUSES)
        blocked = {}
        for reason, query, params in (
                ("task_run_active", "SELECT DISTINCT task_run_id FROM agent_runs "
                                    f"WHERE task_run_id IN ({slots}) AND status NOT IN ({terminal})",
                 (*task_runs, *sorted(AGENT_RUN_TERMINAL_STATUSES))),
                ("delivery_pending", "SELECT DISTINCT task_run_id FROM outbox_entries "
                                     f"WHERE task_run_id IN ({slots}) AND status NOT IN ('ACKED','DEAD_LETTER')",
                 tuple(task_runs))):
            for (identity,) in conn.execute(query, params).fetchall():
                blocked.setdefault(identity, ("keep", reason))
        for identity in _held_task_runs(conn, task_runs, held):
            blocked.setdefault(identity, ("keep", "legal_hold_task"))
        for identity in live:
            if chains[identity][1] in blocked:
                reasons.setdefault(identity, blocked[chains[identity][1]])
    for row in candidates:
        rowid, operation_id, _status, settled_at, agent_run_id = row[:5]
        verdict = reasons.get(agent_run_id, ("deletable", ""))
        if verdict[0] == "deletable" and archive_confirm is not None:
            ok, reason = archive_confirm(rowid, operation_id, settled_at)
            if not ok:
                verdict = ("keep", reason)
        verdicts[operation_id] = verdict
    return verdicts


def _retire_fingerprints(conn, operation_ids) -> dict[str, str | None]:
    """为可删行算请求指纹；结果 JSON 读不出则为 None（判为未知，保留）。字段取法与 _record_from_row 一致。"""
    fingerprints = {}
    if not operation_ids:
        return fingerprints
    slots = ",".join("?" for _ in operation_ids)
    for operation_id, operation_type, outcome in conn.execute(
            f"SELECT operation_id,operation_type,outcome_json FROM tool_operations WHERE operation_id IN ({slots})",
            tuple(operation_ids)).fetchall():
        try:
            payload = json.loads(outcome)
        except (TypeError, ValueError, RecursionError):
            payload = None
        if not isinstance(payload, dict):
            fingerprints[operation_id] = None
            continue
        fingerprints[operation_id] = tool_operation_request_fingerprint(
            str(operation_type or ""), *(str(payload.get(key) or "") for key in (
                "args_hash", "idempotency_scope", "idempotency_namespace", "idempotency_key")))
    return fingerprints


def _retire_digest(operation_ids) -> int:
    """与顺序无关的集合摘要：影子周期与删除周期在同一份数据上应得到同一个值。"""
    return sum(int(hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16], 16)
               for identity in operation_ids) % (1 << 64)


# LLM: 影子/删除周期的记账（S2-6 起，S2-6b 的任务树与墓碑步骤共用）：周期报告记模式、行数、与顺序无关的集合摘要和
#   保留/未知的原因计数；一轮完整走完时写成"上一周期"报告并清空进行中的周期，影子周期走完即切到删除模式。
# 函数用途: 把本片的判定结果累加进 metadata 里的周期报告。keys 依次是模式、进行中周期、上一周期三个 metadata 键。
def _advance_retire_cycle(conn, *, keys, mode, retired, verdicts, complete, now) -> None:
    mode_key, cycle_key, last_cycle_key = keys
    try:
        cycle = json.loads(_history_meta(conn, cycle_key) or "{}")
    except ValueError:
        cycle = {}
    if not isinstance(cycle, dict) or cycle.get("mode") != mode:
        cycle = {"mode": mode, "started_at": now, "rows": 0, "digest": 0, "keep": {}, "unknown": {}}
    cycle["rows"] += len(retired)
    cycle["digest"] = (int(cycle["digest"]) + _retire_digest(retired)) % (1 << 64)
    for state, reason in verdicts:
        if state != "deletable":
            cycle[state][reason] = cycle[state].get(reason, 0) + 1
    if complete:
        cycle["completed_at"] = now
        _save_history_meta(conn, last_cycle_key, json.dumps(cycle, sort_keys=True))
        _save_history_meta(conn, cycle_key, "{}")
        if mode != "enforce":
            _save_history_meta(conn, mode_key, "enforce")
    else:
        _save_history_meta(conn, cycle_key, json.dumps(cycle, sort_keys=True))


# 函数用途: 在写锁外预读本批待删除核验的候选行 (rowid, operation_id, settled_at) 及其扫描位置。
def _preview_retire_candidates(conn, *, cutoff: float, max_rows: int, archived_through: int,
                               unarchived: frozenset[int]) -> tuple[list[tuple[int, str, float, int]], bool]:
    present = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name IN ('tool_operation_tombstones','attempt_tool_generations')").fetchall()}
    if len(present) != 2:
        return [], False
    mode = _history_meta(conn, _RETIRE_MODE_KEY) or "shadow"
    tail = conn.execute("SELECT max(rowid) FROM tool_operations").fetchone()[0]
    raw_rows: list[tuple[int, str, str, float, int]] = []
    used_first_frontier = False
    if mode == "enforce":
        label = "tool_operations_retire"
        stored = _history_meta(conn, "history_retention_frontier:" + label)
        first = _history_meta(conn, "history_retention_frontier_first:" + label)
        frontier = max(0, int(stored)) if stored is not None else 0
        # 只读 outcome_json 之前的列（rowid, operation_id, status, settled_at），避免写锁外预读走 73KB 溢出页链。
        query = ("SELECT rowid,operation_id,status,settled_at FROM tool_operations "
                 "WHERE rowid>? ORDER BY rowid LIMIT ?")
        items = 0
        seen_ids: set[int] = set()
        if first == "1":
            used_first_frontier = True
            f_rows = conn.execute(query, (frontier, max(1, max_rows // 2))).fetchall()
            if f_rows:
                frontier = f_rows[-1][0]
            items += len(f_rows)
            for r in f_rows:
                if r[0] not in seen_ids:
                    seen_ids.add(r[0])
                    raw_rows.append((*r, items))
        if items < max_rows:
            cursor = _history_cursor(conn, label)
            a_rows = conn.execute(query, (cursor, max_rows - items)).fetchall()
            seen = None
            for r in a_rows:
                items += 1
                seen = r[0]
                if r[0] not in seen_ids:
                    seen_ids.add(r[0])
                    raw_rows.append((*r, items))
            if seen is not None and seen > frontier:
                frontier = seen
        if items < max_rows:
            t_rows = conn.execute(query, (frontier, max_rows - items)).fetchall()
            for r in t_rows:
                items += 1
                if r[0] not in seen_ids:
                    seen_ids.add(r[0])
                    raw_rows.append((*r, items))
    else:
        start = _history_cursor(conn, _RETIRE_SHADOW_CURSOR)
        s_rows = conn.execute(
            "SELECT rowid,operation_id,status,settled_at FROM tool_operations WHERE rowid>? ORDER BY rowid LIMIT ?",
            (start, max_rows),
        ).fetchall()
        for pos, r in enumerate(s_rows, start=1):
            raw_rows.append((*r, pos))
    candidates = [
        (rowid, operation_id, settled_at, scan_pos)
        for rowid, operation_id, status, settled_at, scan_pos in raw_rows
        if status in (OP_SUCCEEDED, OP_FAILED, OP_CANCELLED)
        and 0 < settled_at < cutoff
        and rowid <= archived_through and rowid not in unarchived
        and rowid != tail
    ]
    return candidates, used_first_frontier


# 函数用途: 批量查询候选操作当前登记在热库里的外置正文引用 (rowid -> blob_ref)，供冷档核验正文绑定。
def _preview_expected_blob_refs(conn, preview: list[tuple[int, str, float, int]]) -> dict[int, str]:
    if not preview:
        return {}
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='tool_operation_result_blobs'").fetchone() is None:
        return {}
    op_to_rowid = {op: rowid for rowid, op, _, _ in preview}
    refs: dict[int, str] = {}
    ops = tuple(op_to_rowid)
    for start in range(0, len(ops), 500):
        chunk = ops[start:start + 500]
        slots = ",".join("?" for _ in chunk)
        for op_id, blob_ref in conn.execute(
            f"SELECT operation_id, blob_ref FROM tool_operation_result_blobs WHERE operation_id IN ({slots})",
            chunk,
        ).fetchall():
            if isinstance(blob_ref, str) and blob_ref:
                refs[op_to_rowid[op_id]] = blob_ref
    return refs


# LLM: S2-6：先跑一遍影子周期（只沿 rowid 单调前沿判定一次、只记账不删），完整跑完后才切到删除模式。
#   影子周期与随后的第一个删除周期在静止数据上给出同一组行（数量与集合摘要都记在 metadata 的周期报告里）。
#   删除模式沿瘦身同款的老化窗口加单调前沿扫描，近期或暂受保护的行在之后的轮次复判；删除时同一事务写墓碑
#   （operation_id、请求指纹、终态、代数）、把该 attempt 的代数高水位抬到不低于被删行，再按原 status 与
#   settled_at 做 CAS 删除。墓碑表或高水位表不在（维护入口只开既有库，不补表）时整步跳过。
# 函数用途: 推进一片 tool_operations 删除合同，返回通道回执片段。
def retire_terminal_tool_operations_step(conn, *, cutoff, max_rows, held_task_ids=(), now=None,
                                         archived_through=None, unarchived=frozenset(),
                                         owner_home: Path | None = None, audit_cutoff: float | None = None,
                                         archive_guard=None, step_diagnostics: dict | None = None) -> dict:
    if type(max_rows) is not int or max_rows <= 0:
        raise ValueError("历史保留批次条数必须是正整数")
    now = time.time() if now is None else now
    if archive_guard is None and archived_through is not None and owner_home is not None and not conn.in_transaction:
        from .runtime_archive import load_runtime_archive_view, prepare_runtime_archive_batch

        view = load_runtime_archive_view(Path(owner_home))
        if view is not None:
            archived_through = view.highwater
            unarchived = view.unarchived
            preview, used_first = _preview_retire_candidates(
                conn, cutoff=cutoff, max_rows=max_rows, archived_through=archived_through, unarchived=unarchived)
            archive_guard = prepare_runtime_archive_batch(
                Path(owner_home), view, [(r, op, st) for r, op, st, _ in preview],
                audit_cutoff=audit_cutoff, expected_blob_refs=_preview_expected_blob_refs(conn, preview),
            )
            if archive_guard.budget_stop_index is not None and archive_guard.budget_stop_index > 0 and not used_first:
                max_rows = max(1, preview[archive_guard.budget_stop_index][3] - 1)
    with _history_transaction(conn):
        present = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name IN ('tool_operation_tombstones','attempt_tool_generations')").fetchall()}
        if len(present) != 2:
            return {"cursor": 0, "complete": True, "items": 0, "bytes": 0}
        mode = _history_meta(conn, _RETIRE_MODE_KEY) or "shadow"
        # 双轨审查 D-P1-3：老化窗口遇到第一条近期行就停，时间列必须随 rowid 单调。settled_at 会在结算（含 /recover
        #   人工核对）时改写，一条迟结算的旧行会挡住其后全部到期行一个 audit_days；改用插入即定的 created_at（与瘦身步
        #   相同）。是否到期仍由 _retire_verdicts 按 0 < settled_at < cutoff 逐行判定。
        columns = "rowid,operation_id,status,settled_at,agent_run_id,attempt_id,tool_operation_generation"
        if mode == "enforce":
            rows, cursor, complete, items = _history_scan(
                conn, table="tool_operations", name="tool_operations_retire", key="rowid",
                query=f"SELECT {columns},created_at FROM tool_operations WHERE rowid>? ORDER BY rowid LIMIT ?",
                cutoff=cutoff, max_rows=max_rows, time_column=7)
        else:
            start = _history_cursor(conn, _RETIRE_SHADOW_CURSOR)
            # B2 wave 2：影子周期不用 created_at（它排在 outcome_json 之后，大结果行读它要走完溢出页链）；占位 0 保持行形状，
            #   判定与删除周期完全相同，可删行的结果正文仍由指纹步骤读取。
            rows = conn.execute(f"SELECT {columns},0 FROM tool_operations WHERE rowid>? ORDER BY rowid LIMIT ?",
                                (start, max_rows)).fetchall()
            # 恰好读满一批时探一下表尾，免得多跑一片才发现已经到头。
            complete = len(rows) < max_rows or conn.execute(
                "SELECT 1 FROM tool_operations WHERE rowid>? LIMIT 1", (rows[-1][0],)).fetchone() is None
            items, cursor = len(rows), 0 if complete else rows[-1][0]
        precommit_state: dict = {}
        precommit_errors: list[tuple[dict, int, str]] = []
        protected_ids: set[str] = set()

        def confirm_archive(rowid: int, operation_id: str, settled_at: float) -> tuple[bool, str]:
            if archive_guard is None:
                return True, ""
            ok, reason, err = archive_guard.confirm_row(
                rowid, operation_id, settled_at, audit_cutoff=audit_cutoff,
                precommit_state=precommit_state, read_only_shadow=(mode != "enforce"))
            if not ok:
                protected_ids.add(operation_id)
                if err is not None:
                    precommit_errors.append((err, rowid, operation_id))
            return ok, reason

        verdicts = _retire_verdicts(
            conn, rows, cutoff=cutoff, held=held_task_ids, archived_through=archived_through,
            unarchived=unarchived, archive_confirm=confirm_archive if archive_guard is not None else None)
        if step_diagnostics is not None:
            step_diagnostics["protected_ids"] = protected_ids
            step_diagnostics["precommit_errors"] = precommit_errors
            step_diagnostics["manifest_changed"] = any(
                v[1] == "archive_manifest_changed" for v in verdicts.values() if v[0] != "deletable")
        deletable = [row for row in rows if verdicts[row[1]][0] == "deletable"]
        fingerprints = _retire_fingerprints(conn, [row[1] for row in deletable])
        for row in deletable:
            if fingerprints.get(row[1]) is None:
                verdicts[row[1]] = ("unknown", "outcome_unreadable")
        deletable = [row for row in deletable if verdicts[row[1]][0] == "deletable"]
        retired = []
        if mode == "enforce":
            for rowid, operation_id, status, settled_at, agent_run_id, attempt_id, generation, _created in deletable:
                conn.execute(
                    "INSERT INTO attempt_tool_generations(attempt_id,high_water) VALUES(?,?) "
                    "ON CONFLICT(attempt_id) DO UPDATE SET high_water=MAX(high_water,excluded.high_water)",
                    (attempt_id, int(generation)))
                conn.execute(
                    "INSERT INTO tool_operation_tombstones(operation_id,agent_run_id,attempt_id,"
                    "tool_operation_generation,status,request_fingerprint,settled_at,retired_at) "
                    "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(operation_id) DO NOTHING",
                    (operation_id, agent_run_id, attempt_id, int(generation), status,
                     fingerprints[operation_id], settled_at, now))
                if conn.execute("DELETE FROM tool_operations WHERE operation_id=? AND rowid=? AND status=? "
                                "AND settled_at=?", (operation_id, rowid, status, settled_at)).rowcount:
                    retired.append(operation_id)
            forget_tool_result_blobs(conn, retired)
            _save_history_cursor(conn, "tool_operations_retire", cursor)
        else:
            retired = [row[1] for row in deletable]
            _save_history_cursor(conn, _RETIRE_SHADOW_CURSOR, cursor)
        _advance_retire_cycle(conn, keys=(_RETIRE_MODE_KEY, _RETIRE_CYCLE_KEY, _RETIRE_LAST_CYCLE_KEY), mode=mode,
                              retired=retired, verdicts=verdicts.values(), complete=complete, now=now)
        # B2 wave 2（F1）：影子周期走完只是切到删除模式，删除周期随即待办；本片报未完成，通道与 owner 维护保持续作，
        #   不等一个维护周期。只有删除周期走完才算完成。
        result = {"cursor": cursor, "complete": complete and mode == "enforce", "items": items, "bytes": 0}
        result["retired_tool_operations" if mode == "enforce" else "retire_candidates"] = len(retired)
        return result


# LLM: B2 rtdb：旧版本留下的 runtime.db.corrupt.<秒> 副本（生产 936 MB）当前代码既不生成也不读取，一直占盘。只在活库健康时
#   清理：本轮已按代际打开活库并跑完逻辑步骤（调用方保证），且没有恢复意图、没有 salvage 请求标记。保留期复用 trash_days
#   （删掉的东西还能找回多久）。只按精确名称匹配 owner home 根下的普通文件（lstat 不跟随链接；换成链接时 unlink 只删链接），
#   活库族文件（runtime.db、-wal、-shm、意图与标记）不可能匹配；每片至多删一个，单次列根目录、不递归。
# 函数用途: 删除一个超过保留期的旧版损坏库副本，返回 (删除个数, 释放字节)。
def _expire_legacy_corrupt_backup(db_path: Path, *, cutoff: float) -> tuple[int, int]:
    from .recovery_guard import runtime_db_recovery_pending
    from .schema import SALVAGE_REQUEST_SUFFIX

    if runtime_db_recovery_pending(db_path) or os.path.lexists(f"{db_path}{SALVAGE_REQUEST_SUFFIX}"):
        return 0, 0
    try:
        with os.scandir(db_path.parent) as entries:
            names = sorted(entry.name for entry in entries if _LEGACY_CORRUPT_BACKUP.fullmatch(entry.name))
    except FileNotFoundError:
        return 0, 0
    for name in names:
        path = db_path.with_name(name)
        try:
            info = os.lstat(path)
            if not stat.S_ISREG(info.st_mode) or info.st_mtime >= cutoff:
                continue
            os.unlink(path)
        except FileNotFoundError:
            continue
        return 1, info.st_size
    return 0, 0


# 函数用途: 汇合宿主前台内存信号和本次调用的可选探针，不改变全局闸门。
def _foreground_headroom_constrained(request) -> bool:
    probe = getattr(request, "foreground_headroom_low", None)
    return foreground_memory_headroom_low() or (callable(probe) and bool(probe()))


# 函数用途: 保留已提交的游标并记录因前台内存吃紧而延期。
def _defer_for_headroom(receipt: dict) -> None:
    receipt.update(complete=False, deferred_reason="foreground_headroom_low")
    if "catchup_rounds" in receipt:
        receipt["paused_for_headroom"] = True


# LLM: B2 wave 2（F3）：超过原地转换上限的旧 NONE 库只在本通道空闲（本拍无待办、无前台、前台余量足、无恢复意图或抢救标记）
#   时重建；其余情况只把事实记进通道游标的 legacy_rebuild（随维护状态落盘、可见）：模式、文件字节、页数、空闲页、原因与
#   最近一次尝试时刻。它是事实不是待办，不改变通道是否完成；通道有待办时沿用已有记录，不每拍改写。
# 函数用途: 评估并在空闲窗口内执行旧 NONE 库的重建，把结果事实写进回执游标并返回。
def _legacy_rebuild_receipt(db_path: Path, request, state, receipt: dict) -> dict:
    from ..local_storage.maintenance import LOCAL_STORE_VACUUM_CONVERT_MAX_BYTES
    from .legacy_rebuild import legacy_rebuild_facts, rebuild_legacy_runtime_db

    previous = receipt["cursor"].get("legacy_rebuild")
    if max(os.stat(db_path).st_size, state[2] * state[3]) <= LOCAL_STORE_VACUUM_CONVERT_MAX_BYTES:
        return previous if isinstance(previous, dict) else {}
    if not receipt.get("complete"):
        if isinstance(previous, dict):
            return previous
        facts = {**legacy_rebuild_facts(db_path, state), "reason": "lane_pending", "last_attempt_at": request.now}
    elif (reason := _legacy_rebuild_deferral(db_path, request)) is not None:
        facts = {**legacy_rebuild_facts(db_path, state), "reason": reason, "last_attempt_at": request.now}
    else:
        # 复制期间空闲条件可能失效：同一判定再交给重建，在围栏内换名前复核（Astra-1 P1）。
        facts = rebuild_legacy_runtime_db(db_path, now=request.now,
                                          deferral=lambda: _legacy_rebuild_deferral(db_path, request))
    receipt["cursor"]["legacy_rebuild"] = facts
    return facts


# LLM: 旧库重建的空闲判定：前台活动或前台内存余量吃紧让路为 foreground_active；库路径上有恢复意图或抢救请求让路为
#   recovery_pending。复制前判定一次，复制后与换名前（围栏内）各复核一次，三处用同一份判定。只读进程内状态与文件存在，
#   不开数据库连接，可在围栏内调用。
# 函数用途: 返回旧库重建此刻需要让路的原因，空闲时返回 None。
def _legacy_rebuild_deferral(db_path: Path, request) -> str | None:
    from ..user_space.storage_migration import foreground_active
    from .recovery_guard import runtime_db_recovery_pending
    from .schema import SALVAGE_REQUEST_SUFFIX

    if foreground_active() or _foreground_headroom_constrained(request):
        return "foreground_active"
    if runtime_db_recovery_pending(db_path) or os.path.lexists(f"{db_path}{SALVAGE_REQUEST_SUFFIX}"):
        return "recovery_pending"
    return None


def _idle_history_receipt(db_path: Path, receipt: dict) -> dict:
    # 没有逻辑清理任务也要说明尚待回填的日志，不为此启动删除、页回收或旧库转换。
    from ..io.sqlite_pool import wal_checkpoint_due

    if wal_checkpoint_due(db_path):
        receipt.update(complete=False, deferred_reason="wal_checkpoint_pending")
    return receipt


def _runtime_history_vacuum(repo, db_path, request, budget, *, receipt=None) -> int:
    """原写门内推进一片页回收，并将未完成的物理责任留在通道回执中。"""
    from ..io.sqlite_connection import sqlite_error_details
    from ..io.sqlite_pool import checkpoint_wal, wal_checkpoint_due
    from ..local_storage.maintenance import (
        LOCAL_STORE_INCREMENTAL_VACUUM_PAGES_COUNT,
        LOCAL_STORE_VACUUM_FREE_PERCENT,
        _local_store_checkpoint_pending,
        _local_store_conversion_deferral,
        _local_store_vacuum_state,
    )

    def defer(reason):
        if receipt is not None:
            receipt["complete"] = False
            receipt.setdefault("deferred_reason", reason)

    if budget.remaining_ms() <= 0:
        defer("budget_exhausted")
        return 0
    try:
        with repo._runtime_connection() as conn:
            state = _local_store_vacuum_state(conn)
        mode, free, pages, _ = state
        before = os.stat(db_path).st_size
        incremental = mode == 2 and free >= LOCAL_STORE_INCREMENTAL_VACUUM_PAGES_COUNT
        # 管理员的在线 GC 只做有界维护；旧库的整库转换留给常规维护。
        convert = (mode == 0 and request.commit is None
                   and free * 100 >= LOCAL_STORE_VACUUM_FREE_PERCENT * max(1, pages)
                   and _local_store_conversion_deferral(db_path, state, allow_convert=True) is None)
        if mode == 0 and not convert and receipt is not None and request.commit is None:
            if _legacy_rebuild_receipt(db_path, request, state, receipt).get("reason") == "converted":
                return max(0, before - os.stat(db_path).st_size)
        if (not incremental and not convert and not _local_store_checkpoint_pending(db_path, state)
                and not wal_checkpoint_due(db_path)):
            return 0
        if budget.remaining_ms() <= 0:
            defer("budget_exhausted")
            return 0

        # 空闲时不报欠账；需要物理回收时才在进入写门前读取前台余量。
        if _foreground_headroom_constrained(request):
            if receipt is not None:
                _defer_for_headroom(receipt)
            return 0

        def vacuum():
            with repo._runtime_connection() as conn:
                if convert:
                    conn.execute("PRAGMA auto_vacuum=INCREMENTAL").fetchall()
                    conn.commit()
                    conn.execute("VACUUM").fetchall()
                elif incremental:
                    conn.execute(f"PRAGMA incremental_vacuum({LOCAL_STORE_INCREMENTAL_VACUUM_PAGES_COUNT})").fetchall()
                    # 页回收沿原代际写事务提交，checkpoint 必须在该事务结束后执行。
                    conn.commit()
                timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
                conn.execute("PRAGMA busy_timeout=0").fetchall()
                try:
                    result = checkpoint_wal(conn)
                finally:
                    conn.execute(f"PRAGMA busy_timeout={timeout}").fetchall()
                after = _local_store_vacuum_state(conn)
                if ((after[0] == 2 and after[1] >= LOCAL_STORE_INCREMENTAL_VACUUM_PAGES_COUNT)
                        or _local_store_checkpoint_pending(db_path, after)):
                    defer("vacuum_pending")
                elif not result.truncated:
                    if result.busy and result.frames == result.copied and result.frames >= 0:
                        defer("wal_truncate_busy")
                    else:
                        defer("wal_checkpoint_busy" if result.busy else "wal_checkpoint_pending")
                elif wal_checkpoint_due(db_path):
                    # 交还写权后另一连接可能已写出下一本大日志。
                    defer("wal_checkpoint_pending")

        request.run_write(vacuum)
        return max(0, before - os.stat(db_path).st_size)
    except sqlite3.OperationalError as exc:
        category = sqlite_error_details(exc).get("category")
        if category in {"busy", "locked"}:
            defer(category)
            return 0
        raise


def _read_blob_unlink_grace_seconds(config) -> float:
    from ..settings.defaults import DEFAULT_LEGACY_SEGMENT_UNLINK_GRACE_DAYS
    from ..settings.live_switches import (
        read_refreshed_live_config,
        refresh_live_switches,
        register_live_config,
    )

    key = "legacy_segment_unlink_grace_days"
    if getattr(config, "config_path", None):
        register_live_config(config)
        snapshot = read_refreshed_live_config(config, (key,))
        if snapshot is None:
            # 已发布的文件读取失败沿原入口抛出，保留真实异常类型。
            refresh_live_switches(config)
            raise ValueError("无法验证已绑定部署配置")
        days = snapshot.values[key]
    else:
        days = getattr(config, key, DEFAULT_LEGACY_SEGMENT_UNLINK_GRACE_DAYS)
    if type(days) is not int or days < 0:
        raise ValueError("legacy_segment_unlink_grace_days 须为非负整数")
    return float(days * 86400)


# LLM: S2-5：候选扫描与文件删除放在 BEGIN IMMEDIATE 写锁外执行，由 tool_result_blobs 的分片跨进程锁与复用路径互斥；
#   仅在游标推进时开短写事务保存游标。独立调用沿用 blob 层原有宽限期。
# 函数用途: 在写锁外完成目录扫描与过期 blob 删除，仅用短写事务持久化游标与孤儿队列变更。
def sweep_tool_result_blobs_step(
    conn, *, cutoff, max_rows, held_task_ids=(), now=None, owner_home=None, unlink_grace_seconds=None, unlink_guard=None,
) -> dict:
    initial_cursor = _history_cursor(conn, "tool_result_blobs")
    options = {} if unlink_grace_seconds is None else {"unlink_grace_seconds": unlink_grace_seconds}
    if unlink_guard is not None:
        options["unlink_guard"] = unlink_guard
    cursor, complete, items, deleted, released = sweep_tool_result_blobs(
        conn, owner_home, cursor=initial_cursor, max_files=max_rows,
        now=time.time() if now is None else float(now), **options)
    if cursor != initial_cursor:
        with _history_transaction(conn):
            _save_history_cursor(conn, "tool_result_blobs", cursor)
    return {"cursor": cursor, "complete": complete, "items": items, "bytes": released, "deleted_result_blobs": deleted}


# 重试必须在 run_write 外：失败先归还原写门和事务，再等待，不能让其它通道陪同持锁退避。
def _run_write_within_budget(request, budget, operation: Callable[[], dict]) -> dict | None:
    """锁忙时在剩余预算内重试；耗尽或同连接冲突返回 None，结构性错误原样传播。"""
    from ..io.sqlite_connection import sqlite_error_details

    if budget.deadline is None:
        # 手工入口可不设截止时间；争用时仍沿既有通道时间片延期，不把无穷传给 sleep。
        from ..user_space.storage_lanes import STORAGE_LANE_SLICE_MS

        budget = replace(budget, deadline=time.monotonic() + STORAGE_LANE_SLICE_MS / 1000)
    while budget.remaining_ms() > 0:
        try:
            return request.run_write(operation)
        except sqlite3.OperationalError as exc:
            category = sqlite_error_details(exc).get("category")
            if category == "locked":
                return None
            if category != "busy":
                raise
            remaining = budget.remaining_ms()
            if remaining <= 0:
                return None
            time.sleep(min(remaining, max(1.0, remaining / 4)) / 1000)
    return None


# LLM: B2 wave 2（F3）：通道游标里的 legacy_rebuild 记录（本拍新写或从上一拍沿用）在每条返回路径上都原样抄到回执顶层，
#   owner 维护据此发布旧库重建事实；没有记录才不带这个键，免得已发布的事实时有时无。顶层这份是副本，与游标里的相等。
# 函数用途: 运行终态历史通道，并把旧库重建事实同步到回执顶层。
def maintain_runtime_history_lane(request, *, report_pacing: bool = False) -> dict:
    """在通道写门内分批改写或删除 owner 终态历史；策略关闭、保全或预算耗尽时不执行。"""
    receipt = _maintain_runtime_history_lane(request, report_pacing=report_pacing)
    record = receipt["cursor"].get("legacy_rebuild")
    if isinstance(record, dict):
        receipt["legacy_rebuild"] = dict(record)
    return receipt


# 函数用途: 每棵可退役任务树都必须有早于界线的关闭行，沿关闭时间索引首项排除整批未到龄的树。
def _tree_window_clear(conn, cutoff, now):
    from .task_tree_retention import _TREE_KEYS, _TREE_SHADOW_CURSOR, _finite, _schema_current

    if not _schema_current(conn) or _history_meta(conn, _TREE_KEYS[1]) not in (None, "", "{}"):
        return False
    if _history_cursor(conn, _TREE_SHADOW_CURSOR) or _history_cursor(conn, "task_trees_retire"):
        return False
    first = conn.execute("SELECT closed_at FROM task_runs WHERE closed_at>0 ORDER BY closed_at LIMIT 1").fetchone()
    if first is None or not _finite(first[0]) or first[0] < cutoff:
        return False
    # 在原写门和同一事务中完成空候选周期，仍先跑影子周期，不把读到的时间当作删除凭据。
    mode = _history_meta(conn, _TREE_KEYS[0]) or "shadow"
    _advance_retire_cycle(conn, keys=_TREE_KEYS, mode=mode, retired=(), verdicts=(), complete=True, now=now)
    return True


# LLM: 共享通道回执的固定字段保持兼容；owner 维护可另外取得本拍追赶诊断。
# 函数用途: 预算内推进终态历史，前台内存吃紧时保留已提交续点并让出追赶及回收。
def _maintain_runtime_history_lane(request, *, report_pacing: bool) -> dict:
    from ..local_storage.maintenance import (
        LOCAL_STORE_CATCHUP_MAX_STEPS_COUNT,
        _local_store_vacuum_state,
    )
    from ..memory_store.retention_scan import _load_policy
    from ..memory_store.retention_scan_budget import RETENTION_SCAN_SLICE_ENTRIES
    from ..user_space.storage_lanes import (
        STORAGE_LANE_RECEIPT_MAX_ERRORS_COUNT,
        STORAGE_LANE_SLICE_BYTES,
        STORAGE_LANE_SLICE_ENTRIES,
        STORAGE_LANE_SLICE_MS,
    )
    from ..user_space.storage_migration import legacy_segment_unlink_guard
    from .repository import RuntimeRepository
    from .runtime_archive import load_runtime_archive_view, prepare_runtime_archive_batch
    from .schema import runtime_db_path
    from .task_tree_retention import (
        expire_tool_operation_tombstones_step,
        idle_retirement_steps,
        retire_terminal_task_trees_step,
    )

    receipt = {"cursor": {}, "complete": True, "items": 0, "bytes": 0}
    if report_pacing:
        receipt.update(catchup_rounds=0, paused_for_headroom=False)
    db_path = runtime_db_path(Path(request.home.owner_home_dir))
    if not db_path.exists():
        return receipt
    receipt["cursor"] = dict(request.cursor)
    if request.legal_hold:
        receipt["deferred_reason"] = "legal_hold"
        return receipt
    # 复用严格策略加载，不自行解析 retention.json，也不以旧 tool_output_days 覆盖 v2 正式字段。
    policy, error = _load_policy(Path(request.home.owner_retention_json))
    if error is not None:
        receipt.update(complete=False, deferred_reason="retention_not_safe")
        return receipt
    if policy.legal_hold or not policy.maintenance_enabled:
        receipt["deferred_reason"] = "legal_hold" if policy.legal_hold else "maintenance_disabled"
        return receipt
    receipt.update(slimmed=0, deleted_events=0, deleted_llm_records=0, retired_tool_operations=0, retire_candidates=0,
                   retired_task_trees=0, task_tree_candidates=0, expired_tombstones=0, tombstone_candidates=0)
    # S2-6b：任务树窗口排在所有回读运行时事实的文件侧清理之后（任务、会话、回收站、两个维护周期）；
    #   completed_task_days 为 0（永久保留任务）时不删树，墓碑过期沿用同一窗口。
    tree_days = (max(policy.completed_task_days, policy.conversation_days) + policy.trash_days
                 + 2 * policy.maintenance_interval_seconds / 86400) if policy.completed_task_days > 0 else 0
    # S2-6：终态工具操作的删除合同排在事件之后（事件 → 工具操作），窗口复用 audit_days；S2-6b 的任务树随后
    #   （要求树下的事件与工具操作已删完），墓碑过期最后。
    # B2 rtdb（A02）：owner 开启无损迁移（主控清单存在）时，原地瘦身会让同一操作的冷热两份内容不一致，整步停用；到期行改为
    #   在已校验封存之后由删除合同移出热库（续点之下、不在待补封存表里才可删），窗口取瘦身与审计窗口中较早的一个。
    #   未开启时保留原行为。
    owner_root = Path(request.home.owner_home_dir)
    archive_view = load_runtime_archive_view(owner_root)
    archived = (archive_view.highwater, archive_view.unarchived) if archive_view is not None else None
    if archived is None and int(getattr(request.config, "storage_migration_cpu_budget_percent", 0) or 0) > 0:
        # 无损迁移已开启但主控还没轮到本 owner 建清单：封存之前一行也不瘦身、不删除（覆盖按 0 计），
        #   免得迁移开始前旧行先被按原 TTL 改写或删掉。
        archived = (0, frozenset())
    audit_cutoff = request.now - policy.audit_days * 86400 if policy.audit_days > 0 else None
    retire_days = policy.audit_days
    if archived is not None:
        windows = [days for days in (policy.tool_output_days_after_terminal, policy.audit_days) if days > 0]
        retire_days = min(windows) if windows else 0
    steps = [("tool_operations", policy.tool_output_days_after_terminal if archived is None else 0,
              slim_terminal_tool_outcomes_step),
             ("runtime_events", policy.audit_days, prune_terminal_runtime_events_step),
             ("tool_operations_retire", retire_days, retire_terminal_tool_operations_step),
             ("llm_call_records", policy.audit_days, prune_llm_call_records_step),
             ("task_trees_retire", tree_days, retire_terminal_task_trees_step),
             ("tool_operation_tombstones", tree_days, expire_tool_operation_tombstones_step)]
    # S2-5：外置过结果的 owner 才有 blob 目录；清扫排在最后，跟随结果瘦身或删除的窗口启用。
    sweeping = tool_result_blob_root(request.home.owner_home_dir).is_dir()
    blob_unlink_options = {}
    blob_grace_error = None
    sweep_days = max(policy.tool_output_days_after_terminal, policy.audit_days)
    if sweeping:
        receipt["deleted_result_blobs"] = 0
        if sweep_days > 0:
            # 本拍快照只筛候选。每个旧原件删除前还须核对最新冷静期和 owner 留存资格。
            try:
                grace = _read_blob_unlink_grace_seconds(request.config)
            except (OSError, TypeError, ValueError, OverflowError) as exc:
                blob_grace_error = {
                    "code": "LEGACY_BLOB_UNLINK_GRACE_UNAVAILABLE",
                    "error_type": type(exc).__name__,
                    "reason": "无法核实部署配置的旧工具结果删除宽限期",
                    "effect_outcome": "not_started",
                    "next_action": "核对部署配置可读且 legacy_segment_unlink_grace_days 为非负整数后等待下次维护",
                }
                receipt.update(complete=False, deferred_reason="blob_unlink_grace_unavailable",
                               errors=[blob_grace_error])
            else:
                if request.config is not None:
                    blob_unlink_options["unlink_grace_seconds"] = grace
                blob_unlink_options["unlink_guard"] = partial(
                    legacy_segment_unlink_guard, request.config, owner_root, now=request.now,
                )
        if blob_grace_error is None:
            steps.append(("tool_result_blobs", sweep_days, sweep_tool_result_blobs_step))
    steps = [(table, days, step) for table, days, step in steps if days > 0]
    if not steps:
        return _idle_history_receipt(db_path, receipt)
    # 只打开既有库，避免维护入口隐式补表、补索引或在删除后的 owner 目录重新建库。
    repo = RuntimeRepository(db_path, existing_only=True)
    with repo._runtime_connection() as conn:
        for table in ("tool_operations", "runtime_events", "tool_operations_retire", "task_trees_retire",
                      "tool_operation_tombstones", *(("tool_result_blobs",) if sweeping else ())):
            receipt["cursor"][table] = _history_cursor(conn, table)
        idle = idle_retirement_steps(conn, now=request.now, interval=policy.maintenance_interval_seconds)
        receipt["cursor"].setdefault("llm_call_records", "")
        # 按任务的 legal hold 由各步骤逐行排除（S2-6）；整体 hold 已在上面整片拒绝。
        held = tuple(policy.legal_hold_task_ids)
        # S2-6b：任务树与墓碑过期整轮走完后一个维护周期内不进写门；有按任务的 hold 时墓碑过期整步不动，也不进。
        if held:
            idle.add("tool_operation_tombstones")
        steps = [(table, days, step) for table, days, step in steps if table not in idle]
        if not steps:
            return _idle_history_receipt(db_path, receipt)
        allowance = request.budget.max_items if request.budget.max_items is not None else RETENTION_SCAN_SLICE_ENTRIES
        if allowance > RETENTION_SCAN_SLICE_ENTRIES:
            allowance = max(RETENTION_SCAN_SLICE_ENTRIES, allowance - STORAGE_LANE_SLICE_ENTRIES)
        lane = request.budget.capped(items=allowance, size=STORAGE_LANE_SLICE_BYTES, ms=STORAGE_LANE_SLICE_MS)
        # B2 wave 2（F2）：条数额度是每一批（一个短事务）的行数上限，不是整次调用的总量；一次调用沿各步骤连续跑有界批次，
        #   直到通道时间片（lane 已按 STORAGE_LANE_SLICE_MS 封顶）、字节上限或前台余量叫停。首轮仍按类别均分一批的额度。
        batch = min(RETENTION_SCAN_SLICE_ENTRIES, allowance)
        remaining = batch
        pending = []
        verified_segment_cache: dict = {}
        archive_budget_state = {"bytes": 0}
        archive_errors_by_key: dict[tuple[str, str], dict] = {}
        archive_error_ops: dict[tuple[str, str], set[str]] = {}
        all_protected_ids: set[str] = set()
        archive_budget_deferred = False
        manifest_reload_needed = False
        current_archive_guard = None
        current_step_diagnostics: dict | None = None

        def merge_archive_error(err: dict, op_ids: tuple[str, ...], *, first_offset: int | None = None,
                                end_offset: int | None = None) -> None:
            key = (err["code"], err["path"])
            ops = archive_error_ops.setdefault(key, set())
            ops.update(op_ids)
            entry = archive_errors_by_key.get(key)
            if entry is None:
                entry = {k: v for k, v in err.items() if k != "affected_operation_ids_sample"}
                entry["affected_rows"] = len(ops) if ops else int(err.get("affected_rows") or 0)
                if first_offset is not None:
                    entry["first_offset"] = first_offset
                if end_offset is not None:
                    entry["end_offset"] = end_offset
                entry["affected_operation_ids_sample"] = sorted(ops)[:5] if ops else list(
                    err.get("affected_operation_ids_sample") or ())[:5]
                archive_errors_by_key[key] = entry
                return
            if ops:
                entry["affected_rows"] = len(ops)
                entry["affected_operation_ids_sample"] = sorted(ops)[:5]
            if first_offset is not None:
                entry["first_offset"] = min(entry["first_offset"], first_offset) if "first_offset" in entry else first_offset
            if end_offset is not None:
                entry["end_offset"] = max(entry["end_offset"], end_offset) if "end_offset" in entry else end_offset

        if archive_view is not None and archive_view.manifest_error is not None:
            merge_archive_error(archive_view.manifest_error, ())

        def prepare_step(step_table: str, step_days: int, step_limit: int, step_budget) -> tuple[int, bool]:
            nonlocal archive_view, archived, current_archive_guard, current_step_diagnostics
            nonlocal archive_budget_deferred, manifest_reload_needed
            current_archive_guard = None
            current_step_diagnostics = None
            if step_table != "tool_operations_retire" or archive_view is None:
                return step_limit, False
            if manifest_reload_needed:
                reloaded = load_runtime_archive_view(owner_root)
                if reloaded is not None:
                    archive_view = reloaded
                    archived = (reloaded.highwater, reloaded.unarchived)
                    if reloaded.manifest_error is not None:
                        merge_archive_error(reloaded.manifest_error, ())
                manifest_reload_needed = False
            preview, used_first = _preview_retire_candidates(
                conn, cutoff=request.now - step_days * 86400, max_rows=step_limit,
                archived_through=archived[0], unarchived=archived[1])
            current_archive_guard = prepare_runtime_archive_batch(
                owner_root, archive_view, [(r, op, st) for r, op, st, _ in preview],
                audit_cutoff=audit_cutoff, max_bytes=step_budget.max_bytes, deadline=step_budget.deadline,
                verified_cache=verified_segment_cache, budget_state=archive_budget_state,
                expected_blob_refs=_preview_expected_blob_refs(conn, preview),
            )
            for err in current_archive_guard.errors_by_key.values():
                protected_in_err = tuple(
                    op for r, op, _, _ in preview
                    if current_archive_guard.row_verdicts.get(r, ("", "", None))[0] == "keep"
                    and current_archive_guard.row_verdicts[r][2] is not None
                    and (current_archive_guard.row_verdicts[r][2].get("code"),
                         current_archive_guard.row_verdicts[r][2].get("path")) == (err["code"], err["path"])
                )
                all_protected_ids.update(protected_in_err)
                merge_archive_error(err, protected_in_err, first_offset=err.get("first_offset"),
                                    end_offset=err.get("end_offset"))
            current_step_diagnostics = {}
            if current_archive_guard.budget_stop_index is not None:
                archive_budget_deferred = True
                if current_archive_guard.budget_stop_index == 0:
                    return 0, True
                if not used_first:
                    return max(1, preview[current_archive_guard.budget_stop_index][3] - 1), False
            return step_limit, False

        def record_step_diagnostics(step_table: str) -> None:
            nonlocal manifest_reload_needed
            if step_table != "tool_operations_retire" or not current_step_diagnostics:
                return
            all_protected_ids.update(current_step_diagnostics.get("protected_ids") or ())
            for err, rowid, op_id in current_step_diagnostics.get("precommit_errors") or ():
                merge_archive_error(err, (op_id,), first_offset=rowid, end_offset=rowid)
            if current_step_diagnostics.get("manifest_changed"):
                manifest_reload_needed = True

        def run_step(table, days, step, limit, step_budget, next_pending) -> dict | None:
            def execute_step():
                """在现有通道写门中借短事务，仅处理当前类别的终态行。"""
                # B2 wave 2：一次调用的各批共用本次借出的连接；每批仍由步骤自己开 BEGIN IMMEDIATE 短事务并提交，
                #   写栅栏在每个写事务里重核代际。逐批新开/关闭连接（含侧车锁与代际核验）曾是每批的主要固定开销。
                kwargs = {"held_task_ids": held}
                if table == "llm_call_records":
                    kwargs["owner_id"] = request.home.owner_id
                elif table in ("tool_operations_retire", "tool_operation_tombstones"):
                    kwargs["now"] = request.now
                    if table == "tool_operations_retire" and archived is not None:
                        kwargs.update(archived_through=archived[0], unarchived=archived[1])
                        if current_archive_guard is not None:
                            kwargs.update(audit_cutoff=audit_cutoff, archive_guard=current_archive_guard,
                                          step_diagnostics=current_step_diagnostics)
                elif table in ("task_trees_retire", "tool_result_blobs"):
                    kwargs.update(now=request.now, owner_home=owner_root)
                    if table == "task_trees_retire":
                        with _history_transaction(conn):
                            if _tree_window_clear(conn, request.now - days * 86400, request.now):
                                return {"cursor": 0, "complete": True, "items": 1, "bytes": 0}
                            return step(conn, cutoff=request.now - days * 86400, max_rows=limit, **kwargs)
                    if table == "tool_result_blobs":
                        kwargs.update(blob_unlink_options)
                return step(conn, cutoff=request.now - days * 86400, max_rows=limit, **kwargs)

            result = _run_write_within_budget(request, step_budget, execute_step)
            if result is None:
                receipt.update(complete=False)
                receipt.setdefault("deferred_reason", "busy")
                return None
            record_step_diagnostics(table)
            receipt["cursor"][table] = result.get("cursor", "")
            deferred_retire = table == "tool_operations_retire" and archive_budget_deferred
            if deferred_retire or not result.get("complete", True):
                next_pending.append((table, days, step))
            if deferred_retire:
                receipt.update(complete=False)
                receipt.setdefault("deferred_reason", "budget_exhausted")
            for key in ("items", "bytes", "slimmed", "deleted_events", "deleted_llm_records",
                        "retired_tool_operations", "retire_candidates", "deleted_result_blobs", "retired_task_trees",
                        "task_tree_candidates", "expired_tombstones", "tombstone_candidates"):
                if key in receipt:
                    receipt[key] += result.get(key, 0)
            return result

        for index, (table, days, step) in enumerate(steps):
            if batch <= 0 or request.budget.remaining_ms() <= 0:
                receipt.update(complete=False, deferred_reason="budget_exhausted")
                break
            if remaining <= 0:
                # 首轮均分的一批已用完：其余类别排进下一轮，各自拿整批额度，不因此结束本次调用。
                pending.extend(steps[index:])
                break
            # 首轮为后续类别预留条数：一批额度按剩余类别均分。
            limit = max(1, remaining // (len(steps) - index))
            limit, skip_for_budget = prepare_step(table, days, limit, request.budget)
            if skip_for_budget:
                receipt.update(complete=False, deferred_reason="budget_exhausted")
                pending.extend(steps[index:])
                break
            result = run_step(table, days, step, limit, request.budget, pending)
            if result is None:
                pending.append((table, days, step))
                break
            remaining -= result.get("items", 0)
        stop_reasons = {"budget_exhausted", "busy", "foreground_headroom_low"}
        for _round_index in range(1, LOCAL_STORE_CATCHUP_MAX_STEPS_COUNT):
            if not pending or receipt.get("deferred_reason") in stop_reasons:
                break
            # 第一片是保守步；在进入追赶及其每一轮前，重新读取前台内存余量。
            if _foreground_headroom_constrained(request):
                _defer_for_headroom(receipt)
                break
            if lane.exhausted(size=receipt["bytes"]):
                break
            next_pending = []
            for index, (table, days, step) in enumerate(pending):
                if lane.exhausted(size=receipt["bytes"]):
                    next_pending.extend(pending[index:])
                    break
                limit = batch
                limit, skip_for_budget = prepare_step(table, days, limit, lane)
                if skip_for_budget:
                    receipt.update(complete=False, deferred_reason="budget_exhausted")
                    next_pending.extend(pending[index:])
                    break
                if index == 0 and report_pacing:
                    receipt["catchup_rounds"] += 1
                if run_step(table, days, step, limit, lane, next_pending) is None:
                    next_pending.extend(pending[index:])
                    break
                if archive_budget_deferred:
                    next_pending.extend(pending[index + 1:])
                    break
            pending = next_pending
        receipt["complete"] = (not pending and blob_grace_error is None
                               and receipt.get("deferred_reason") not in stop_reasons)
        if all_protected_ids:
            receipt["protected"] = {"archive_unverified": len(all_protected_ids)}
        if archive_errors_by_key:
            receipt["errors"] = [*receipt.get("errors", ()), *archive_errors_by_key.values()][
                :STORAGE_LANE_RECEIPT_MAX_ERRORS_COUNT]
            receipt["complete"] = False
            receipt.setdefault("deferred_reason", "archive_coverage_unavailable")
        # B2 wave 2（F3）：有待办（含时间片用尽）的一拍不进页回收片；旧 NONE 大库在这里就留下 lane_pending 事实。
        if not receipt["complete"] and request.commit is None:
            state = _local_store_vacuum_state(conn)
            if state[0] == 0:
                _legacy_rebuild_receipt(db_path, request, state, receipt)
    if receipt.get("deferred_reason") in {"busy", "foreground_headroom_low"}:
        return receipt
    if policy.trash_days > 0:
        deleted, released = _expire_legacy_corrupt_backup(db_path, cutoff=request.now - policy.trash_days * 86400)
        if deleted:
            receipt.update(deleted_items=deleted, bytes=receipt["bytes"] + released)
    # 逻辑变更结束后仍可能留下多片空闲页或未回填的 WAL，不能丢掉后续物理回收责任。
    freed = _runtime_history_vacuum(repo, db_path, request, lane, receipt=receipt)
    if freed:
        receipt["freed_bytes"] = freed
    return receipt
