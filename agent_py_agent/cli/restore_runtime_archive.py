"""在已停写的同代离线 owner 上，按审核过的段原位补回旧版可读工具操作。"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import time
from contextlib import closing
from decimal import Decimal, InvalidOperation
from pathlib import Path

from ..agent.common.json_io import locked_json_path
from ..agent.common.nofollow_fs import open_directory_beneath, open_readonly_file_beneath
from ..agent.common.strict_json import decode_strict_json, load_strict_json
from ..agent.contracts.optimization_contracts import StoreSchemaNewerError
from ..agent.io import sqlite_probe
from ..agent.io.readonly_sqlite import readonly_sqlite_connection
from ..agent.io.sqlite_pool import open_budgeted_sqlite
from ..agent.runtime_db.operations import (
    AGENT_RUN_TERMINAL_STATUSES,
    ATTEMPT_STATUS_UNKNOWN,
    attempt_status_is_terminal,
    tool_operation_request_fingerprint,
)
from ..agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred, runtime_db_generation_guard
from ..agent.runtime_db.rollback_tool_results import _probe_wal_shm_unlocked, _verify_owner_home
from ..agent.runtime_db.runtime_archive import (
    _ARCHIVE_PARTS,
    _COLUMNS,
    _MANIFEST_PARTS,
    _MANIFEST_SCHEMA,
    _immutable,
    _pending_rowids,
    runtime_archive_continues,
    runtime_archive_generation,
)
from ..agent.runtime_db.schema import RUNTIME_DB_FILENAME, require_runtime_schema_generation
from ..agent.runtime_db.tool_result_blobs import _FIELDS, TOOL_RESULT_BLOB_SCHEMA, _placeholder


class _Refused(ValueError):
    def __init__(self, code: str, next_action: str):
        self.code = code
        self.next_action = next_action
        super().__init__(code)


def _file_identity(info: os.stat_result) -> tuple[int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _expired(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise _Refused("ARCHIVE_RESTORE_BUDGET_EXHAUSTED", "提高本段预算后重试。")


def _catalog(home, reviewed, max_bytes, max_rows, generation, deadline):
    descriptor = open_readonly_file_beneath(home, _MANIFEST_PARTS)
    with os.fdopen(descriptor, "rb") as handle:
        identity = _file_identity(os.fstat(handle.fileno()))
        if identity[2] >= max_bytes:
            raise _Refused("ARCHIVE_RESTORE_MANIFEST_OVER_BUDGET", "提高清单及封存段合计字节预算后重试。")
        raw = handle.read(identity[2] + 1)
        if _file_identity(os.fstat(handle.fileno())) != identity or len(raw) != identity[2]:
            raise _Refused("ARCHIVE_RESTORE_MANIFEST_CHANGED", "冻结原库与清单写端后重新核验本段。")
    manifest = load_strict_json(raw)
    domains = manifest.get("domains") if isinstance(manifest, dict) else None
    runtime = domains.get("runtime") if isinstance(domains, dict) else None
    if not isinstance(runtime, dict) or manifest.get("schema") != _MANIFEST_SCHEMA:
        raise _Refused("ARCHIVE_RESTORE_MANIFEST_INVALID", "检查原运行库的已发布 v1 清单。")
    published_gen = runtime.get("source_generation")
    if published_gen != generation and not runtime_archive_continues(home, published_gen, generation):
        raise _Refused("ARCHIVE_RESTORE_GENERATION_MISMATCH", "使用封存所属物理代；跨代副本需要原系统验证的连续性证明。")
    catalog = runtime.get("sealed_segments")
    if not isinstance(catalog, list):
        raise _Refused("ARCHIVE_RESTORE_MANIFEST_INVALID", "检查原运行库已发布封存段目录。")
    selected = dict.fromkeys(name for name, _ in reviewed)
    for entry in catalog:
        _expired(deadline)
        name = entry.get("relative_path") if isinstance(entry, dict) else None
        if isinstance(name, str) and name in selected:
            if selected[name] is not None:
                raise _Refused("ARCHIVE_RESTORE_UNREVIEWED_SEGMENT", "清单重复登记所选段，请先核实发布记录。")
            selected[name] = entry
    entries = []
    byte_total, row_total = len(raw), 0
    for relative, digest in reviewed:
        _expired(deadline)
        entry = selected[relative]
        if entry is None or entry.get("sha256") != digest:
            raise _Refused("ARCHIVE_RESTORE_UNREVIEWED_SEGMENT", "用已发布清单重新核对所选段路径和审核 SHA-256。")
        segment_gen = entry.get("source_generation")
        if segment_gen is not None and segment_gen != generation and not runtime_archive_continues(
                home, segment_gen, generation):
            raise _Refused("ARCHIVE_RESTORE_GENERATION_MISMATCH", "选用当前代或有已验证单跳连续性的封存段。")
        first, last, frontier = entry.get("first_offset"), entry.get("end_offset"), runtime.get("source_highwater")
        size, rows = entry.get("bytes"), entry.get("rows")
        snapshot_end = runtime.get("snapshot_end")
        if (not all(type(value) is int for value in (first, last, frontier, snapshot_end, size, rows))
                or not (0 < first <= last <= frontier <= snapshot_end <= sys.maxsize
                        and 0 < rows <= 2 * (last - first + 1) and size > 0)):
            raise _Refused("ARCHIVE_RESTORE_COVERAGE_INVALID", "检查该段的条数、大小和原发布水位，保留源数据。")
        byte_total += size
        row_total += rows
        if byte_total > max_bytes or row_total > max_rows:
            raise _Refused("ARCHIVE_RESTORE_SEGMENT_OVER_BUDGET", "提高全部审核段的合计行数或字节预算后重试。")
        entries.append(entry)
    state = runtime.get("domain_state")
    pending = [] if state is None else _pending_rowids(state)
    if pending is None:
        raise _Refused("ARCHIVE_RESTORE_COVERAGE_INVALID", "核对原清单的待封存记录。")
    return entries, identity, frozenset(pending)


class _JsonFraction(str):
    """保留 JSON 解码器已识别的小数字面量，写回时无需经过浮点数。"""


def _dump_outcome(value: object) -> str:
    encode = json.JSONEncoder(ensure_ascii=False, separators=(",", ":")).encode
    chunks: list[str] = []
    # 保持严格读口允许的嵌套深度，避免在写回时额外消耗 Python 调用栈。
    pending = [(enumerate(((None, value),)), "")]
    while pending:
        members, closing_token = pending[-1]
        for index, (key, item) in members:
            if index:
                chunks.append(",")
            if key is not None:
                chunks.extend((encode(key), ":"))
            if isinstance(item, _JsonFraction):
                chunks.append(item)
            elif isinstance(item, dict):
                chunks.append("{")
                pending.append((enumerate(item.items()), "}"))
                break
            elif isinstance(item, list):
                chunks.append("[")
                pending.append((enumerate((None, child) for child in item), "]"))
                break
            else:
                chunks.append(encode(item))
        else:
            pending.pop()
            chunks.append(closing_token)
    return "".join(chunks)


def _legacy_outcome(operation: dict, record: dict) -> str | None:
    outcome_raw = operation["outcome_json"]
    if not isinstance(outcome_raw, str) or not _immutable(operation["status"], operation["settled_at"], outcome_raw):
        raise _Refused("ARCHIVE_RESTORE_NONTERMINAL", "核对段中操作终态及结算证据。")
    outcome = load_strict_json(outcome_raw)
    if not isinstance(outcome, dict) or outcome.get("retention") == "slimmed":
        raise _Refused("ARCHIVE_RESTORE_OUTCOME_INCOMPLETE", "补齐原工具结果正文后重新审核封存段。")
    result = outcome.get("result")
    if not isinstance(result, dict) or "externalized" not in result:
        if "result_blob" in record:
            raise _Refused("ARCHIVE_RESTORE_BLOB_CONFLICT", "检查正文与其原工具操作回执的绑定。")
        return outcome_raw
    ext, body = result["externalized"], record.get("result_blob")
    if (not isinstance(ext, dict) or ext.get("schema") != TOOL_RESULT_BLOB_SCHEMA
            or not isinstance(body, dict) or ext.get("ref") != body.get("ref") or body.get("missing") is True):
        if (isinstance(ext, dict) and ext.get("schema") == TOOL_RESULT_BLOB_SCHEMA
                and isinstance(ext.get("ref"), str) and re.fullmatch(r"sha256:[0-9a-f]{64}", ext["ref"])
                and body == {"ref": ext["ref"], "missing": True} and body["missing"] is True):
            return None
        raise _Refused("ARCHIVE_RESTORE_BLOB_MISSING", "核对后用 --supplement-segment 和 --supplement-sha256 显式提供完整补封段。")
    if isinstance(body.get("text"), str):
        body_bytes = body["text"].encode("utf-8")
    elif isinstance(body.get("base64"), str):
        body_bytes = base64.b64decode(body["base64"], validate=True)
    else:
        raise _Refused("ARCHIVE_RESTORE_BLOB_MISSING", "查找同一操作的完整补封版本并单独审核其摘要。")
    fields = ext.get("fields")
    payload = load_strict_json(body_bytes)
    if (ext.get("ref") != "sha256:" + hashlib.sha256(body_bytes).hexdigest()
            or type(ext.get("bytes")) is not int or len(body_bytes) != ext["bytes"]
            or not isinstance(fields, list) or not fields or any(field not in _FIELDS for field in fields)
            or not isinstance(payload, dict) or sorted(payload) != sorted(fields)
            or any(result.get(field) != _placeholder(field) for field in fields)):
        raise _Refused("ARCHIVE_RESTORE_BLOB_CONFLICT", "核对原正文长度、摘要、字段及回执身份。")
    # 严格读口已核验兼容性，从原文重新取数值才能保全小数的精度与类型。
    restored = decode_strict_json(outcome_raw, parse_float=_JsonFraction)
    restored["result"].pop("externalized")
    restored["result"].update(decode_strict_json(body_bytes, parse_float=_JsonFraction))
    return _dump_outcome(restored)


def _read_segment(home, entry, pending, deadline):
    from ..agent.user_space.storage_migration import verify_segment

    rows = {}
    operation_ids = set()
    physical_rows = 0

    def consume(raw):
        nonlocal physical_rows
        _expired(deadline)
        record = load_strict_json(raw)
        operation = record.get("payload") if isinstance(record, dict) else None
        offset = record.get("source_offset") if isinstance(record, dict) else None
        if (not isinstance(operation, dict) or set(operation) != set(_COLUMNS)
                or type(offset) is not int or not entry["first_offset"] <= offset <= entry["end_offset"]
                or offset in pending or physical_rows >= entry["rows"]):
            raise _Refused("ARCHIVE_RESTORE_COVERAGE_INVALID", "核对原段行列、源行号和发布水位。")
        keys = ("operation_id", "agent_run_id", "attempt_id", "operation_type")
        if any(not isinstance(operation[key], str) or not operation[key] for key in keys):
            raise _Refused("ARCHIVE_RESTORE_OPERATION_ID_INVALID", "使用具备完整原始运行身份的已审核段。")
        if (not isinstance(operation["canonical_scope"], str)
                or any(type(operation[key]) is not int or not 0 <= operation[key] <= sys.maxsize
                       for key in ("attempt_generation", "tool_operation_generation"))
                or any(type(operation[key]) not in (int, float) or not math.isfinite(operation[key])
                       for key in ("handler_started_at", "settled_at", "created_at", "updated_at"))):
            raise _Refused("ARCHIVE_RESTORE_OPERATION_INVALID", "核对封存段的操作代数、时间或作用域。")
        outcome = _legacy_outcome(operation, record)
        previous = rows.get(offset)
        if previous is not None:
            if previous[0] != operation or previous[1] is not None or outcome is None:
                raise _Refused("ARCHIVE_RESTORE_DUPLICATE_ROWID", "重复源行号只允许同一原回执先缺正文、后补齐。")
        elif operation["operation_id"] in operation_ids:
            raise _Refused("ARCHIVE_RESTORE_DUPLICATE_OPERATION", "核对封存段内重复操作，保留现场。")
        operation_ids.add(operation["operation_id"])
        rows[offset] = (operation, outcome)
        physical_rows += 1

    result = verify_segment(home, entry, on_line=consume, max_bytes=entry["bytes"], deadline=deadline)
    if not result.get("complete", True):
        _expired(deadline)
        raise _Refused("ARCHIVE_RESTORE_BUDGET_EXHAUSTED", "提高本段预算后重试。")
    # 原发布器可以将后来结算的低位行附加到同一打开段；以最小/最大逻辑行号验收。
    if physical_rows != entry["rows"] or min(rows) != entry["first_offset"] or max(rows) != entry["end_offset"]:
        raise _Refused("ARCHIVE_RESTORE_COVERAGE_INVALID", "原段内容和登记行号范围不一致，请检查原清单。")
    return [(offset, *value) for offset, value in rows.items()], tuple(result["file_identity"])


def _use_supplements(primary, supplements, deadline):
    missing = {offset: operation for offset, operation, outcome in primary if outcome is None}
    if not missing:
        raise _Refused("ARCHIVE_RESTORE_SUPPLEMENT_UNUSED", "主段没有需要补封的正文，请只提交主段。")
    complete = {}
    for offset, operation, outcome in supplements:
        _expired(deadline)
        if offset not in missing:
            continue
        if operation != missing[offset]:
            raise _Refused("ARCHIVE_RESTORE_SUPPLEMENT_CONFLICT", "补封行的原编号、行号或完整原回执与主段不同。")
        if outcome is not None:
            complete[offset] = outcome
    if len(complete) != len(missing):
        raise _Refused("ARCHIVE_RESTORE_SUPPLEMENT_INCOMPLETE", "审核的补封段必须覆盖主段内全部缺正文的原行。")
    return [(offset, operation, complete.get(offset, outcome)) for offset, operation, outcome in primary], len(complete)


def _verify_parents(conn, run, parent, task_run, confirmed, cap, deadline):
    seen = set()
    while run not in confirmed:
        _expired(deadline)
        if run in seen:
            raise _Refused("ARCHIVE_RESTORE_PARENT_CYCLE", "核对运行父链，修复后重新审核段。")
        if len(confirmed) + len(seen) >= cap:
            raise _Refused("ARCHIVE_RESTORE_PARENT_OVER_BUDGET", "提高本段行数预算以覆盖父运行链后重试。")
        seen.add(run)
        if not parent:
            break
        run = parent
        entry = conn.execute(
            "SELECT parent_agent_run_id FROM agent_runs WHERE agent_run_id=? AND task_run_id=?",
            (run, task_run),
        ).fetchone()
        if entry is None:
            raise _Refused("ARCHIVE_RESTORE_PARENT_MISSING", "从同代原始关系备份找回父运行，校验闭包后重试。")
        parent = entry[0]
    confirmed.update(seen)


def _same_json_value(left, right) -> bool:
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_same_json_value(value, right[key]) for key, value in left.items())
    if isinstance(left, list):
        return len(left) == len(right) and all(_same_json_value(a, b) for a, b in zip(left, right, strict=True))
    if isinstance(left, Decimal) and left.is_zero():
        return right.is_zero() and left.is_signed() == right.is_signed()
    return left == right


def _same_outcome_json(existing: str, restored: str) -> bool:
    if existing == restored:
        return True
    try:
        # 先沿旧读口核验 UTF-8 和有限数值，再用十进制逐字段比对，保留布尔、整数和小数的类型界线。
        if not isinstance(load_strict_json(existing), dict) or not isinstance(load_strict_json(restored), dict):
            return False
        return _same_json_value(decode_strict_json(existing, parse_float=Decimal),
                                decode_strict_json(restored, parse_float=Decimal))
    except (TypeError, ValueError, RecursionError, InvalidOperation):
        return False


def _candidate(conn, offset, operation, legacy_outcome, confirmed, max_rows, deadline):
    op_id, run, attempt = (operation[key] for key in ("operation_id", "agent_run_id", "attempt_id"))
    chain = conn.execute(
        "SELECT a.status, r.status, r.parent_agent_run_id, r.task_run_id "
        "FROM agent_attempts a JOIN agent_runs r ON r.agent_run_id=a.agent_run_id "
        "JOIN task_runs tr ON tr.task_run_id=r.task_run_id JOIN tasks t ON t.task_id=tr.task_id "
        "WHERE a.attempt_id=? AND a.agent_run_id=? AND a.attempt_generation=? AND t.owner_id<>''",
        (attempt, run, operation["attempt_generation"]),
    ).fetchone()
    if chain is None:
        raise _Refused("ARCHIVE_RESTORE_PARENT_MISSING", "从同代原始关系备份找回任务、运行与尝试，校验闭包后重试。")
    attempt_status, run_status, parent, task_run = chain
    _verify_parents(conn, run, parent, task_run, confirmed, max_rows, deadline)
    existing = conn.execute(
        "SELECT rowid, * FROM tool_operations WHERE operation_id=?", (op_id,),
    ).fetchone()
    restored = {**operation, "outcome_json": legacy_outcome}
    if existing is not None:
        if (existing[0] != offset
                or any(existing[key] != operation[key] for key in _COLUMNS if key != "outcome_json")
                or not (existing["outcome_json"] == operation["outcome_json"]
                        or _same_outcome_json(existing["outcome_json"], legacy_outcome))):
            raise _Refused("ARCHIVE_RESTORE_OPERATION_CONFLICT", "当前库的同编号操作不同，保留新写入并核对原证据。")
        return None
    # 1117 按尝试下的操作行数分配代数；仅补回已结束尝试，不修改仍可能续跑的权威链。
    if (run_status not in AGENT_RUN_TERMINAL_STATUSES or not attempt_status_is_terminal(attempt_status)
            or attempt_status == ATTEMPT_STATUS_UNKNOWN):
        raise _Refused("ARCHIVE_RESTORE_PARENT_ACTIVE", "通过原恢复流程结算运行与尝试，确认后重新审核段。")
    if conn.execute("SELECT 1 FROM tool_operations WHERE rowid=?", (offset,)).fetchone():
        raise _Refused("ARCHIVE_RESTORE_ROWID_CONFLICT", "原行号已被其他操作采用，需另行验证源代与回退闭包。")
    if conn.execute("SELECT 1 FROM tool_operation_result_blobs WHERE operation_id=?", (op_id,)).fetchone():
        raise _Refused("ARCHIVE_RESTORE_BLOB_REFERENCE_CONFLICT", "当前库仍登记同编号正文引用，请先核对其权威。")
    payload = json.loads(operation["outcome_json"])
    fingerprint = tool_operation_request_fingerprint(
        operation["operation_type"], *(str(payload.get(key) or "") for key in (
            "args_hash", "idempotency_scope", "idempotency_namespace", "idempotency_key")),
    )
    if not conn.execute(
        "SELECT 1 FROM tool_operation_tombstones WHERE operation_id=? AND agent_run_id=? "
        "AND attempt_id=? AND tool_operation_generation=? AND status=? AND settled_at=? AND request_fingerprint=?",
        (op_id, run, attempt, operation["tool_operation_generation"], operation["status"],
         operation["settled_at"], fingerprint),
    ).fetchone():
        raise _Refused("ARCHIVE_RESTORE_TOMBSTONE_UNCONFIRMED", "缺少与原段对应的已验证退休记录，保留现场并核对来源。")
    return (offset, *(restored[key] for key in _COLUMNS))


def restore_runtime_archive_segment(owner_home: Path, *, relative_path: str, sha256: str,
                                    max_bytes: int, max_rows: int, max_seconds: float,
                                    apply: bool = False, supplement_relative_path: str | None = None,
                                    supplement_sha256: str | None = None, supplements: tuple[tuple[str, str], ...] = ()) -> dict:
    """验证或原子补回一个已发布段的原始行号，不修改现有操作、墓碑和库代次。"""
    from ..agent.user_space.storage_migration import _RUNNER_LOCK_PARTS, StorageMigrationError

    result = {"scope": "runtime_archive_segment", "state": "refused", "effect_outcome": "not_started"}
    committing = False
    supplement_proof = {}
    try:
        if (type(max_bytes) is not int or not 0 < max_bytes <= sys.maxsize
                or type(max_rows) is not int or not 0 < max_rows <= sys.maxsize
                or type(max_seconds) not in (int, float)
                or not math.isfinite(max_seconds) or max_seconds <= 0 or type(apply) is not bool):
            raise _Refused("ARCHIVE_RESTORE_BUDGET_INVALID", "传入有限的正数字节、行数和秒数预算。")
        deadline = time.monotonic() + max_seconds
        reviewed = [(relative_path, sha256)]
        if supplement_relative_path is not None or supplement_sha256 is not None:
            if (not isinstance(supplement_relative_path, str) or not isinstance(supplement_sha256, str)
                    or supplement_relative_path == relative_path):
                raise _Refused("ARCHIVE_RESTORE_SUPPLEMENT_INVALID", "补封段须同时提供相对路径和摘要，且须与主段不同。")
            reviewed.append((supplement_relative_path, supplement_sha256))
        if not isinstance(supplements, tuple):
            raise _Refused("ARCHIVE_RESTORE_SUPPLEMENT_INVALID", "用路径和审核摘要的配对提供补封段。")
        if len(reviewed) + len(supplements) > max_rows:
            raise _Refused("ARCHIVE_RESTORE_SEGMENT_OVER_BUDGET", "提高全部审核段的合计行数预算后重试。")
        reviewed.extend(supplements)
        names = set()
        for pair in reviewed:
            _expired(deadline)
            if not isinstance(pair, tuple) or len(pair) != 2:
                raise _Refused("ARCHIVE_RESTORE_SUPPLEMENT_INVALID", "每个补封段须提供相对路径和摘要。")
            name, digest = pair
            if not isinstance(name, str) or not isinstance(digest, str):
                raise _Refused("ARCHIVE_RESTORE_SEGMENT_INVALID", "段路径与 SHA-256 必须使用字符串。")
            if name in names:
                raise _Refused("ARCHIVE_RESTORE_SUPPLEMENT_INVALID", "同一段的相对路径只能提供一次。")
            names.add(name)
            relative = Path(name)
            if ("\x00" in name or tuple(relative.parts[:len(_ARCHIVE_PARTS)]) != _ARCHIVE_PARTS
                    or ".." in relative.parts or relative.as_posix() != name
                    or relative.suffix != ".jsonl" or not re.fullmatch(r"[0-9a-f]{64}", digest)):
                raise _Refused("ARCHIVE_RESTORE_SEGMENT_INVALID", "传入原清单中的运行段相对路径与 64 位小写 SHA-256。")
        home = Path(os.path.abspath(owner_home))
        code, hint = _verify_owner_home(home)
        if code:
            raise _Refused(code, hint)
        db = home / RUNTIME_DB_FILENAME
        generation = runtime_archive_generation(home)
        os.close(open_directory_beneath(home, _MANIFEST_PARTS[:-1], require_dir_fd=True))
        manifest_path = home.joinpath(*_MANIFEST_PARTS)
        # 与归档主控一致，先占 owner 迁移门；清单单写门同时拦截独立的清单更新。
        with (locked_json_path(home.joinpath(*_RUNNER_LOCK_PARTS), blocking=False),
              locked_json_path(manifest_path, blocking=False),
              runtime_db_generation_guard(db, exclusive=True, create_intent=False)):
            with sqlite_probe.sqlite_connections_locked_out(db):
                pass
            _probe_wal_shm_unlocked(db)
            _expired(deadline)
            if generation != runtime_archive_generation(home):
                raise _Refused("ARCHIVE_RESTORE_GENERATION_MISMATCH", "原库身份已变化，请重新审阅离线副本。")
            entries, manifest_id, pending = _catalog(home, reviewed, max_bytes, max_rows, generation, deadline)
            rows, segment_id = _read_segment(home, entries[0], pending, deadline)
            segment_ids = [(relative_path, segment_id)]
            if len(entries) > 1:
                def read_supplements():
                    for entry in entries[1:]:
                        supplement, identity = _read_segment(home, entry, pending, deadline)
                        segment_ids.append((entry["relative_path"], identity))
                        yield from supplement

                rows, used = _use_supplements(rows, read_supplements(), deadline)
                digests = [entry["sha256"] for entry in entries[1:]]
                supplement_proof = {"supplement_sha256s": digests, "supplement_rows_used": used,
                                    "supplement_rows_reviewed": sum(entry["rows"] for entry in entries[1:])}
                if len(digests) == 1:
                    supplement_proof["supplement_sha256"] = digests[0]
            elif any(outcome is None for _, _, outcome in rows):
                raise _Refused("ARCHIVE_RESTORE_BLOB_MISSING", "用 --supplement-segment 和 --supplement-sha256 提供补封段。")
            _expired(deadline)
            connection = (closing(open_budgeted_sqlite(db, db.as_uri() + "?mode=rw", uri=True, timeout=0.0))
                          if apply else readonly_sqlite_connection(db, blocking=False, timeout=0.0,
                                                                   require_private_directory=False, deadline=deadline))
            with connection as conn, conn:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys=ON")
                conn.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
                require_runtime_schema_generation(conn)
                insert = []
                confirmed = set()
                for offset, operation, legacy_outcome in rows:
                    _expired(deadline)
                    candidate = _candidate(conn, offset, operation, legacy_outcome, confirmed, max_rows, deadline)
                    if candidate is not None:
                        insert.append(candidate)
                if apply:
                    sql = f"INSERT INTO tool_operations(rowid,{','.join(_COLUMNS)}) VALUES ({','.join('?' for _ in range(len(_COLUMNS) + 1))})"
                    for row in insert:
                        _expired(deadline)
                        conn.execute(sql, row)
                if (generation != runtime_archive_generation(home)
                        or manifest_id != _file_identity(manifest_path.lstat())
                        or any(identity != _file_identity((home / name).lstat()) for name, identity in segment_ids)):
                    raise _Refused("ARCHIVE_RESTORE_SOURCE_CHANGED", "停写原库与归档发布者后，重新审核当前段。")
                _expired(deadline)
                committing = bool(apply and insert)
                conn.commit()
                committing = False
            return {**result, "state": "segment_restored" if apply else "segment_verified",
                    "effect_outcome": "committed" if apply and insert else "not_started",
                    "rows": len(rows), "missing_rows": len(insert), "sha256": sha256,
                    **supplement_proof,
                    "next_action": "继续核对其他段与旧版关系和正文兼容性，本回执范围仅覆盖指定段。"}
    except _Refused as exc:
        return {**result, "error_code": exc.code, "next_action": exc.next_action}
    except (BlockingIOError, RuntimeDatabaseDeferred) as exc:
        return {**result, "error_code": getattr(exc, "error_code", "ACTIVE_WRITER_PRESENT"),
                "detail": getattr(exc, "reason", type(exc).__name__),
                "next_action": "停止此离线副本中的所有数据库和清单写端后重试。"}
    except (sqlite3.Error, OSError, ValueError, OverflowError, RecursionError,
            StoreSchemaNewerError, StorageMigrationError) as exc:
        detail = {"type": type(exc).__name__}
        if isinstance(exc, OSError):
            detail["errno"] = exc.errno
        elif isinstance(exc, json.JSONDecodeError):
            detail.update(line=exc.lineno, column=exc.colno)
        elif isinstance(exc, sqlite3.Error):
            detail["sqlite_errorcode"] = getattr(exc, "sqlite_errorcode", None)
        return {**result, "error_code": getattr(exc, "code", None)
                or getattr(exc, "sqlite_errorname", None) or type(exc).__name__,
                "detail": detail, "effect_outcome": "unconfirmed" if committing else "not_started",
                "next_action": ("提交结果未确认；保持停写，核对原行后先重新预览。"
                                if committing else "核对原始清单、段摘要、库代次与数据库权限，再在停写副本重试。")}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="在同代离线 owner 副本校验或补回一个已审核的运行历史冷段。须先停止所有库与归档写端。"
    )
    parser.add_argument("--owner-home", required=True, type=Path)
    parser.add_argument("--segment", required=True, help="已发布于原清单的运行段相对路径")
    parser.add_argument("--sha256", required=True, help="人工核对过的原段 SHA-256")
    parser.add_argument("--supplement-segment", action="append", help="已发布的补封段相对路径，可重复提供，按顺序与补封摘要配对")
    parser.add_argument("--supplement-sha256", action="append", help="补封段 SHA-256，可重复提供，与补封段顺序相同")
    parser.add_argument("--max-bytes", required=True, type=int, help="清单及归档段的累计读取字节预算")
    parser.add_argument("--max-rows", required=True, type=int, help="主段和所有补封段的合计物理记录条数上限")
    parser.add_argument("--max-seconds", required=True, type=float, help="读取与事务的协作预算（秒），系统 I/O 与提交同步可能超时")
    parser.add_argument("--apply", action="store_true", help="写入尚缺的原行，默认仅校验")
    args = parser.parse_args(argv)
    if len(args.supplement_segment or ()) != len(args.supplement_sha256 or ()):
        result = {"scope": "runtime_archive_segment", "state": "refused", "effect_outcome": "not_started",
                  "error_code": "ARCHIVE_RESTORE_SUPPLEMENT_INVALID",
                  "next_action": "每个补封段都须按顺序提供一个 --supplement-segment 和一个 --supplement-sha256。"}
        print(json.dumps(result, ensure_ascii=False))
        return 2
    result = restore_runtime_archive_segment(args.owner_home, relative_path=args.segment, sha256=args.sha256,
                                             max_bytes=args.max_bytes, max_rows=args.max_rows,
                                             max_seconds=args.max_seconds, apply=args.apply,
                                             supplements=tuple(zip(args.supplement_segment or (), args.supplement_sha256 or (), strict=True)))
    print(json.dumps(result, ensure_ascii=False))
    return 2 if result["state"] == "refused" else 0


if __name__ == "__main__":
    raise SystemExit(main())
