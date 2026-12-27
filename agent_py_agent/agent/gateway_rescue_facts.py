"""共享库正文以外的持久事实。只从本版定义中取表和列，不执行坏件提供的 SQL。"""
from __future__ import annotations

import json
import math
import re
from contextlib import closing

from .io.sqlite_salvage import primary_batches, read_batch, rowid_batches, selected_columns
from .runtime_errors import DataCorruptionError
from .user_space import kept_files


def _id(value):
    return isinstance(value, str) and value not in ("", ".", "..") and not any(c in value for c in ("/", "\\", "\x00"))


def _time(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _body(root, family, key):
    pair = family, key
    entry = kept_files.read_batch(root, [pair]).get(pair)
    return entry[0] if entry is not None else None


def _request(root, family, rid):
    value = _body(root, family, rid + ".json")
    if value is None:
        return None
    payload = json.loads(value)
    if not isinstance(payload, dict):
        raise ValueError("请求正文不是对象")
    return payload


def _closeout(root, row):
    from .gateway_parts.terminal_closeout_intent import validate_closeout_record

    rid, attempt, body, mtime = row
    if not (_id(rid) and _id(attempt) and isinstance(body, bytes) and type(mtime) is int and mtime >= 0):
        return False
    request = _request(root, "gateway_request_processing", rid)
    validate_closeout_record(json.loads(body), rid, attempt, request)
    return True


def _history(root, row):
    seq, rid = row
    if type(seq) is not int or seq <= 0 or not _id(rid):
        return False
    terminal = _request(root, "gateway_request_terminal", rid)
    if terminal is None:
        return True  # 终态也可能已入段，原历史入口会再读规范答复。
    answer = terminal.get("terminal_response")
    return (terminal.get("id") == rid and isinstance(answer, dict)
            and answer.get("id", answer.get("request_id")) == rid)


def _reservation(root, row):
    from .gateway_parts.inbox_fairness import GATEWAY_INTAKE_MAX_BYTES, _matches_reservation

    rid, owner, source, created, size = row
    if not (_id(rid) and isinstance(owner, str) and source in ("request", "receipt") and _time(created)
            and type(size) is int and 0 <= size <= GATEWAY_INTAKE_MAX_BYTES):
        return False
    parts = json.loads(owner)
    if not (isinstance(parts, list) and len(parts) == 3 and all(isinstance(s, str) and s for s in parts)):
        return False
    request = _request(root, "gateway_request_pending", rid)
    if request is None and source == "receipt":
        receipt = _request(root, "gateway_input_receipt", rid)
        if receipt is not None:
            request = receipt.get("prepared_request")
    # 原件可能已经转移，不能把“没查到”当作已归还配额。仍由原准入账的到期复核清退。
    return request is None or isinstance(request, dict) and _matches_reservation(request, rid, owner)


def _orphan_meta(_root, row):
    return row[0] == 1 and type(row[1]) is int and 0 <= row[1] < 2**63 - 1


def _orphan_change(_root, row):
    ref, seq = row
    if not isinstance(ref, str) or type(seq) is not int or not 0 < seq < 2**63 - 1:
        return False
    parts = ref.split("/")
    return all(map(_id, parts)) and (
        len(parts) == 2 and parts[0] == "local" or
        len(parts) == 4 and parts[0] == "providers" and parts[2] in ("users", "groups"))


def _activity(_root, row):
    return all(map(_id, row[:3])) and all(value is None or _time(value) for value in row[3:])


def _revision(_root, row):
    from .owner_activity_index import _DEADLINES

    return all(map(_id, row[:3])) and row[3] in _DEADLINES and type(row[4]) is int and 0 <= row[4] < 2**63 - 1


def _cohort(_root, row):
    from .gateway_parts.runtime_file_retention import is_gateway_terminal_segment_key

    # 终态还在段里的由原队列重建。原件已收走、只剩流待处理的阶段不能从终态推导。
    name, completed, stream_only = row
    if stream_only == 0:
        return None
    return stream_only == 1 and _time(completed) and is_gateway_terminal_segment_key("requests/terminal", name)


def _delivery_meta(root, row):
    key, value = row
    if not isinstance(key, str) or not isinstance(value, str):
        return False
    if key == "host_settle_cursor":
        from .adapter.host_delivery_settlement import _decode_kept_shared_cursor

        return _decode_kept_shared_cursor(value)[0] is not None
    if key.startswith("retained_pending:") and value == "receipt_key_present":
        stem = key.removeprefix("retained_pending:")
        return _id(stem) and _body(root, "gateway_channel_delivery_pending", stem + ".json") is not None
    if key.startswith(("indexed_pending", "unreadable_pending:")):
        return None
    return False


def _ingress_meta(_root, row):
    key, value = row
    if not isinstance(key, str) or not isinstance(value, str):
        return False
    if key == "auth_expiry_cursor":
        pair = json.loads(value)
        return (isinstance(pair, list) and len(pair) == 2 and _time(pair[0]) and isinstance(pair[1], str)
                and re.fullmatch(r"[0-9a-f]{64}", pair[1]) is not None)
    if key == "auth_coverage" or key.startswith(("unindexed:", "indexed_changes")):
        return None
    return key.startswith("auth_cursor:") and bool(key.removeprefix("auth_cursor:"))


def _reserved_auth(root, row):
    from .adapter.ingress import GatewayIngressStore

    key, channel, uid, created = row
    if not (_id(key) and _id(channel) and isinstance(uid, str) and uid and _time(created)):
        return False
    raw = _body(root, "gateway_channel_ingress_record", key + ".json")
    # 和旧库接管一致，只有原件存在但暂时解不出的名额须保留。其余由入站记录重新计算。
    if raw is None:
        return False
    return True if isinstance(GatewayIngressStore._stored_record(raw, key), str) else None


def _quarantine(root, row):
    name, expiry = row
    return (_id(name) and _time(expiry)
            and _body(root, "gateway_channel_ingress_quarantine", name) is not None)


# 列次序对应建表顺序，主键、唯一约束和派生用量由目标库负责。
_FACTS = {
    "gateway_closeout_intents": ("request_id,attempt_id,body,mtime_ns", _closeout),
    "gateway_history_waiting": ("seq,request_id", _history),
    "gateway_inbox_reservations": ("request_id,owner_key,source,created_at,bytes", _reservation),
    "gw_orphan_meta": ("id,seq", _orphan_meta),
    "gw_orphan_changes": ("owner_ref,seq", _orphan_change),
    "gw_owner_activity": ("provider,owner_kind,owner_id,next_wake_at,next_job_due_at,next_maintenance_at,last_activity_at", _activity),
    "gw_deadline_revisions": ("provider,owner_kind,owner_id,kind,revision", _revision),
    "gw_seg_cohort": ("name,completed_at,stream_only", _cohort),
    "ch_delivery_meta": ("key,value", _delivery_meta),
    "gw_ingress_meta": ("key,value", _ingress_meta),
    "gw_ingress_auth": ("ingress_id,channel,user_id,created_at", _reserved_auth),
    "gw_ingress_quarantine": ("name,expires_at", _quarantine),
}


def _install(target, table):
    # 只为有存量的可选模块安装其原有结构，绝不搬用旧覆盖戳或宣称索引已经完整。
    if table in ("gw_owner_activity", "gw_deadline_revisions"):
        from .owner_activity_index import _create_activity_schema

        _create_activity_schema(target, "gw_owner_activity", "gw_deadline_revisions", "gw_owner_activity")
        return
    if table.startswith("gw_orphan_"):
        from .owner_activity_index import _GW_ORPHAN_JOURNAL_SCHEMA as ddl
    elif table.startswith("gw_ingress_"):
        from .adapter.ingress_index import _GW_INGRESS_DDL as ddl
    elif table == "ch_delivery_meta":
        from .runtime_db.schema import CH_DELIVERY_SQL as ddl
    elif table == "gw_seg_cohort":
        from .gateway_parts.runtime_file_retention import _GW_SEG_SCHEMA as ddl
    else:
        return
    for statement in ddl:
        target.execute(statement)


def fact_rows(src, batch_rows, counts):
    for table in _FACTS:
        info, damage = read_batch(src, "SELECT ncol,wr FROM pragma_table_list WHERE schema='main' AND name=? AND type='table'",
                                  (table,))
        if damage:
            counts.unreadable(table, damage)
        if not info:
            continue
        width, without = info[0]
        columns, _ = _FACTS[table]
        positions = ((0, 1, 2, 3, 4, 5, 10) if table == "gw_owner_activity"
                     else tuple(range(len(columns.split(",")))))
        if without:
            names = selected_columns(range(width))
            source = f"WITH records({names}) AS (SELECT * FROM main.{table} NOT INDEXED)"
            batches = primary_batches(src, source, ("c0",), batch_rows, {}, columns=selected_columns(positions))
        else:
            batches = rowid_batches(src, "main", table, batch_rows, positions=positions)
        with closing(batches):
            for batch, damage in batches:
                if damage:
                    counts.unreadable(table, damage)
                for row in batch:
                    counts.seen += 1
                    yield table, row if without else row[1:]


def restore_facts(root, target, table, rows, counts):
    columns, check = _FACTS[table]
    _install(target, table)
    width = len(columns.split(","))
    insert = f"INSERT OR IGNORE INTO {table}({columns}) VALUES({','.join('?' * width)})"
    history = table == "gateway_history_waiting"
    if history:
        # 新库已有的请求只占请求号。旧项按原序进入临时表，同一请求只保留最早一项。
        target.execute("CREATE TEMP TABLE rescue_history(seq INTEGER,request_id TEXT PRIMARY KEY) WITHOUT ROWID")
        target.execute("INSERT OR IGNORE INTO rescue_history(request_id) SELECT request_id FROM gateway_history_waiting")
        insert = "INSERT OR IGNORE INTO rescue_history(seq,request_id) VALUES(?,?)"
    added = 0
    for row in rows:
        try:
            valid = len(row) == width and check(root, row)
        # keep: 不能证明归属或内容的行留在原件，计入此表拒收数，不能据此交付。
        except (ValueError, TypeError, DataCorruptionError, RecursionError, OverflowError):
            valid = False
        if valid and table == "gw_deadline_revisions":
            valid = target.execute("SELECT 1 FROM gw_owner_activity WHERE provider=? AND owner_kind=? AND owner_id=?",
                                   row[:3]).fetchone() is not None
        if valid is None:  # 旧覆盖戳和可重建的定位行不参与导入，也不是坏记录。
            counts.derived += 1
        elif not valid:
            counts.refused[f"{table}.invalid_record"] += 1
        elif target.execute(insert, row).rowcount:
            added += 1
        else:
            counts.refused[f"{table}.key_present"] += 1
    if history:
        # 先占回所有空位，再让撞号的请求按旧序在队尾自动取号，不能抢走后续旧项的空位。
        counts.history_kept = target.execute(
            f"INSERT OR IGNORE INTO {table}({columns}) SELECT {columns} FROM rescue_history WHERE seq IS NOT NULL"
        ).rowcount
        counts.history_renumbered = target.execute(
            "INSERT INTO gateway_history_waiting(request_id) SELECT h.request_id FROM rescue_history h "
            "JOIN gateway_history_waiting q ON q.seq=h.seq WHERE q.request_id<>h.request_id ORDER BY h.seq"
        ).rowcount
        target.execute("DROP TABLE temp.rescue_history")
    if table == "gw_orphan_changes" and added:
        target.execute("INSERT INTO gw_orphan_meta SELECT 1,max(seq) FROM gw_orphan_changes WHERE 1 "
                       "ON CONFLICT(id) DO UPDATE SET seq=max(seq,excluded.seq)")
    counts.back += added


# 正文和凭据全部入库后只重排本次接回的已结终答。旧库的展示版本不一定仍适用于新库。
def settle_rescued_terminals(target, counts):
    from .gateway_parts.recovery import _kept_terminal_matches, _kept_terminal_proof

    # 缺件和失配只登记展示待核，实际补齐仍走原恢复页。
    def needs_review(key, raw, body, ctime, crev, dsize, dtime, drev, fsize, ftime, frev, rsize, rtime, rrev):
        try:
            marker = json.loads(raw) if raw is not None else None
        except (ValueError, TypeError, RecursionError):  # keep: 目标库已有的凭据可能损坏，按无效凭据计数并交回复核
            marker = None
        proof = _kept_terminal_proof(key, marker)
        if proof is None:
            reason = "missing_marker" if raw is None else "invalid_marker"
        elif marker["capability_closeout_pending"]:
            reason = "capability_pending"
        elif rrev is None:
            reason = "missing_response"
        else:
            folder, expected = proof
            size, stamp, rev = (dsize, dtime, drev) if folder == "done" else (fsize, ftime, frev)
            if rev is None:
                reason = "missing_projection"
            elif _kept_terminal_matches((body, ctime, size, stamp, rsize, rtime, crev, rev, rrev), expected):
                return 0
            else:
                reason = "stamp_mismatch"
        counts.terminal_review[reason] += 1
        return 1

    families = kept_files.FAMILIES
    target.create_function("needs_terminal_review", 14, needs_review)
    try:
        target.execute(f"""UPDATE kept_files SET pending=1 WHERE rowid IN (
            SELECT c.rowid FROM kept_files c
            LEFT JOIN kept_files m ON m.key=c.key AND m.family='gateway_terminal_complete'
            LEFT JOIN kept_files d ON d.key=c.key AND d.family='gateway_request_done'
            LEFT JOIN kept_files f ON f.key=c.key AND f.family='gateway_request_failed'
            LEFT JOIN kept_files r ON r.key=c.key AND r.family='gateway_response'
            WHERE c.family='gateway_request_terminal' AND c.pending=0 AND c.rowid NOT IN rescue_settled
            AND needs_terminal_review(c.key,m.body,c.body,c.mtime_ns,c.revision,
                {families["gateway_request_done"].size_sql("d.body")},d.mtime_ns,d.revision,
                {families["gateway_request_failed"].size_sql("f.body")},f.mtime_ns,f.revision,
                {families["gateway_response"].size_sql("r.body")},r.mtime_ns,r.revision))""")
    finally:
        target.create_function("needs_terminal_review", 14, None)
