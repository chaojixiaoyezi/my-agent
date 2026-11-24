"""按持久游标小批瘦身或删除 runtime.db 终态历史，不改运行状态、时间戳或表结构。"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from .operations import (
    _ATTEMPT_TERMINAL_STATUSES,
    AGENT_RUN_TERMINAL_STATUSES,
    OP_CANCELLED,
    OP_FAILED,
    OP_SUCCEEDED,
)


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
def _history_scan(conn, *, table: str, key: str, query: str, cutoff: float, max_rows: int, time_column: int):
    if type(max_rows) is not int or max_rows <= 0:
        raise ValueError("历史保留批次条数必须是正整数")
    frontier_key, first_key = "history_retention_frontier:" + table, "history_retention_frontier_first:" + table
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
            conn, table=table, query=query, cutoff=cutoff, max_rows=max_rows - items, time_column=time_column)
        due.extend(old)
        items += read
        if seen is not None and seen > frontier:
            frontier, caught_up = seen, None
    else:
        cursor = _history_cursor(conn, table)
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


def slim_terminal_tool_outcomes_step(conn, *, cutoff, max_rows) -> dict:
    """同事务瘦身到期且所属运行已终态的工具结果；CAS 保留原 status 与 updated_at。"""
    with _history_transaction(conn):
        rows, cursor, complete, items = _history_scan(
            conn, table="tool_operations", key="rowid", cutoff=cutoff, max_rows=max_rows, time_column=4,
            query="SELECT t.rowid,t.operation_id,t.status,t.settled_at,t.created_at,t.updated_at,"
                  "t.agent_run_id,length(t.outcome_json) FROM tool_operations t "
                  "WHERE t.rowid>? ORDER BY t.rowid LIMIT ?")
        states = _run_states(conn, (row[6] for row in rows))
        eligible = {row[1]: row for row in rows
                    if row[2] in (OP_SUCCEEDED, OP_FAILED, OP_CANCELLED)
                    and 0 < row[3] < cutoff and states.get(row[6]) in AGENT_RUN_TERMINAL_STATUSES}
        slimmed, released = 0, 0
        if eligible:
            slots = ",".join("?" for _ in eligible)
            # 原文只批量读取一次，摘要与改写共享同一写事务快照。
            outcomes = conn.execute(
                f"SELECT operation_id,outcome_json FROM tool_operations WHERE operation_id IN ({slots}) "
                "AND json_extract(outcome_json,'$.retention') IS NOT 'slimmed'", tuple(eligible)).fetchall()
            for operation_id, original in outcomes:
                row = eligible[operation_id]
                raw = original.encode("utf-8")
                replacement = json.dumps({"retention": "slimmed", "original_sha256": hashlib.sha256(raw).hexdigest(),
                                          "original_bytes": len(raw)})
                changed = conn.execute(
                    "UPDATE tool_operations SET outcome_json=? WHERE operation_id=? AND status=? AND updated_at=?",
                    (replacement, operation_id, row[2], row[5])).rowcount
                slimmed += changed
                released += changed * max(0, len(raw) - len(replacement.encode("utf-8")))
        _save_history_cursor(conn, "tool_operations", cursor)
        return {"cursor": cursor, "complete": complete, "items": items, "bytes": released, "slimmed": slimmed}


def prune_terminal_runtime_events_step(conn, *, cutoff, max_rows) -> dict:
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
        eligible = [seq for seq, _, agent_id, task_id in rows
                    if (states.get(agent_id) in AGENT_RUN_TERMINAL_STATUSES and agent_id not in unsettled
                        if agent_id else tasks.get(task_id) in AGENT_RUN_TERMINAL_STATUSES)]
        deleted = 0
        if eligible:
            slots = ",".join("?" for _ in eligible)
            deleted = conn.execute(f"DELETE FROM runtime_events WHERE seq IN ({slots})", eligible).rowcount
        _save_history_cursor(conn, "runtime_events", cursor)
        return {"cursor": cursor, "complete": complete, "items": items, "bytes": 0, "deleted_events": deleted}


def prune_llm_call_records_step(conn, *, owner_id, cutoff, max_rows) -> dict:
    """沿 owner 时间索引删除有界终态模型记录；终态取值与原记录写入方一致，不补建表。"""
    if type(max_rows) is not int or max_rows <= 0:
        raise ValueError("历史保留批次条数必须是正整数")
    with _history_transaction(conn):
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='llm_call_records'").fetchone() is None:
            return {"skipped": "table_absent"}
        # gap158_w1_llm_records._status 仅写这三种已结束状态，finished 是输入状态而非存储状态。
        rows = conn.execute(
            "SELECT record_id FROM llm_call_records WHERE owner_id=? AND created_at<? "
            "AND status IN ('completed','failed','cancelled') ORDER BY created_at,record_id LIMIT ?",
            (owner_id, cutoff, max_rows)).fetchall()
        deleted = 0
        if rows:
            identities = [row[0] for row in rows]
            slots = ",".join("?" for _ in identities)
            deleted = conn.execute(f"DELETE FROM llm_call_records WHERE record_id IN ({slots})", identities).rowcount
        complete = len(rows) < max_rows
        return {"cursor": "" if complete else rows[-1][0], "complete": complete, "items": len(rows),
                "bytes": 0, "deleted_llm_records": deleted}


def _runtime_history_vacuum(repo, db_path, request, budget, *, receipt=None) -> int:
    """原写门内推进一片页回收，并将未完成的物理责任留在通道回执中。"""
    from ..io.sqlite_connection import sqlite_error_details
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
        convert = (mode == 0 and not request.coordinator
                   and free * 100 >= LOCAL_STORE_VACUUM_FREE_PERCENT * max(1, pages)
                   and _local_store_conversion_deferral(db_path, state, coordinator=False, allow_convert=True) is None)
        if not incremental and not convert and not _local_store_checkpoint_pending(db_path, state):
            return 0
        if budget.remaining_ms() <= 0:
            defer("budget_exhausted")
            return 0

        def vacuum():
            with repo._runtime_connection() as conn:
                if convert:
                    conn.execute("PRAGMA auto_vacuum=INCREMENTAL").fetchall()
                    conn.commit()
                    conn.execute("VACUUM").fetchall()
                else:
                    if incremental:
                        conn.execute(f"PRAGMA incremental_vacuum({LOCAL_STORE_INCREMENTAL_VACUUM_PAGES_COUNT})").fetchall()
                        # 页回收沿原代际写事务提交，checkpoint 必须在该事务结束后执行。
                        conn.commit()
                    busy, frames, copied = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                    if not busy and frames == copied:
                        # S2-8：等读者的 TRUNCATE 会挡住同库所有写者；零忙等，读者在就留给下一片。
                        timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
                        conn.execute("PRAGMA busy_timeout=0").fetchall()
                        try:
                            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
                        finally:
                            conn.execute(f"PRAGMA busy_timeout={timeout}").fetchall()
                after = _local_store_vacuum_state(conn)
                if ((after[0] == 2 and after[1] >= LOCAL_STORE_INCREMENTAL_VACUUM_PAGES_COUNT)
                        or _local_store_checkpoint_pending(db_path, after)):
                    defer("vacuum_pending")

        request.run_write(vacuum)
        return max(0, before - os.stat(db_path).st_size)
    except sqlite3.OperationalError as exc:
        category = sqlite_error_details(exc).get("category")
        if category in {"busy", "locked"}:
            defer(category)
            return 0
        raise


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


def maintain_runtime_history_lane(request) -> dict:
    """在通道写门内分批改写或删除 owner 终态历史；策略关闭、保全或预算耗尽时不执行。"""
    from ..local_storage.maintenance import LOCAL_STORE_CATCHUP_MAX_STEPS_COUNT
    from ..memory_store.retention_scan import _load_policy
    from ..memory_store.retention_scan_budget import RETENTION_SCAN_SLICE_ENTRIES
    from ..user_space.storage_lanes import (
        STORAGE_LANE_SLICE_BYTES,
        STORAGE_LANE_SLICE_ENTRIES,
        STORAGE_LANE_SLICE_MS,
    )
    from .repository import RuntimeRepository
    from .schema import runtime_db_path

    receipt = {"cursor": {}, "complete": True, "items": 0, "bytes": 0}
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
    receipt.update(slimmed=0, deleted_events=0, deleted_llm_records=0)
    steps = [("tool_operations", policy.tool_output_days_after_terminal, slim_terminal_tool_outcomes_step),
             ("runtime_events", policy.audit_days, prune_terminal_runtime_events_step),
             ("llm_call_records", policy.audit_days, prune_llm_call_records_step)]
    steps = [(table, days, step) for table, days, step in steps if days > 0]
    if not steps:
        return receipt
    # 只打开既有库，避免维护入口隐式补表、补索引或在删除后的 owner 目录重新建库。
    repo = RuntimeRepository(db_path, existing_only=True)
    with repo._runtime_connection() as conn:
        for table in ("tool_operations", "runtime_events"):
            receipt["cursor"][table] = _history_cursor(conn, table)
    receipt["cursor"].setdefault("llm_call_records", "")
    allowance = request.budget.max_items if request.budget.max_items is not None else RETENTION_SCAN_SLICE_ENTRIES
    if allowance > RETENTION_SCAN_SLICE_ENTRIES:
        allowance = max(RETENTION_SCAN_SLICE_ENTRIES, allowance - STORAGE_LANE_SLICE_ENTRIES)
    lane = request.budget.capped(items=allowance, size=STORAGE_LANE_SLICE_BYTES, ms=STORAGE_LANE_SLICE_MS)
    remaining = min(RETENTION_SCAN_SLICE_ENTRIES, allowance)
    pending = []
    for index, (table, days, step) in enumerate(steps):
        if remaining <= 0 or request.budget.remaining_ms() <= 0:
            receipt.update(complete=False, deferred_reason="budget_exhausted")
            break
        # 为后续类别预留条数，整片累计检查量也不能超过请求上限。
        limit = max(1, remaining // (len(steps) - index))

        def execute_step():
            """在现有通道写门中借短事务，仅处理当前类别的终态行。"""
            with repo.transaction() as conn:
                kwargs = {"owner_id": request.home.owner_id} if table == "llm_call_records" else {}
                return step(conn, cutoff=request.now - days * 86400, max_rows=limit, **kwargs)

        result = _run_write_within_budget(request, request.budget, execute_step)
        if result is None:
            receipt.update(complete=False)
            receipt.setdefault("deferred_reason", "busy")
            pending.append((table, days, step))
            break
        receipt["cursor"][table] = result.get("cursor", "")
        if not result.get("complete", True):
            pending.append((table, days, step))
        remaining -= result.get("items", 0)
        for key in ("items", "bytes", "slimmed", "deleted_events", "deleted_llm_records"):
            receipt[key] += result.get(key, 0)
    for _round_index in range(1, LOCAL_STORE_CATCHUP_MAX_STEPS_COUNT):
        if (not pending or receipt.get("deferred_reason") in {"budget_exhausted", "busy"}
                or allowance - receipt["items"] <= 0 or lane.remaining_ms() <= 0):
            break
        next_pending = []
        for index, (table, days, step) in enumerate(pending):
            remaining = allowance - receipt["items"]
            if remaining <= 0 or lane.remaining_ms() <= 0:
                next_pending.extend(pending[index:])
                break
            limit = max(1, min(RETENTION_SCAN_SLICE_ENTRIES, remaining // len(pending)))
            result = _run_write_within_budget(request, lane, execute_step)
            if result is None:
                receipt.update(complete=False)
                receipt.setdefault("deferred_reason", "busy")
                next_pending.extend(pending[index:])
                break
            receipt["cursor"][table] = result.get("cursor", "")
            if not result.get("complete", True):
                next_pending.append((table, days, step))
            for key in ("items", "bytes", "slimmed", "deleted_events", "deleted_llm_records"):
                receipt[key] += result.get(key, 0)
        pending = next_pending
    receipt["complete"] = not pending and receipt.get("deferred_reason") not in {"budget_exhausted", "busy"}
    if receipt.get("deferred_reason") == "busy":
        return receipt
    # 逻辑变更结束后仍可能留下多片空闲页或未回填的 WAL，不能丢掉后续物理回收责任。
    freed = _runtime_history_vacuum(repo, db_path, request, lane, receipt=receipt)
    if freed:
        receipt["freed_bytes"] = freed
    return receipt
