# LLM: P1-01 离线受控回退：在已停写且独占的离线 owner 副本上，按 tool_operation_result_blobs.operation_id 主键分页
#   逐页校验并内联还原 tool_result_blob.v1（同事务 CAS 更新 outcome_json 并删除引用行，保留共享 blob 文件）。
#   仅当独占锁持有、remaining==0、全表流式核对零残留 externalized 信封、零未知代际且 owner=='tool_result_blob.v1'
#   时，才恢复 R1 记录的原 schema_generation 并清理 blob 元数据键。
# 模块用途: 为需要保留 Wave 2 写入并回切旧版本的离线副本提供可中断续跑、可校验的 runtime.db 降级准备。

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
from collections.abc import Mapping
from contextlib import ExitStack, closing
from pathlib import Path
from typing import Any

from ..common.nofollow_fs import NoFollowPathError, open_directory_beneath
from ..common.safe_id import safe_id
from ..common.strict_json import load_strict_json
from ..contracts.optimization_contracts import StoreSchemaNewerError
from ..io import sqlite_probe
from ..io.readonly_sqlite import readonly_sqlite_connection
from ..io.sqlite_pool import open_budgeted_sqlite
from ..settings.defaults import default_config_int
from .recovery_guard import (
    RuntimeDatabaseDeferred,
    runtime_db_generation_guard,
    runtime_db_recovery_pending,
)
from .schema import RUNTIME_DB_FILENAME, SALVAGE_REQUEST_SUFFIX
from .tool_result_blobs import TOOL_RESULT_BLOB_SCHEMA, rehydrate_tool_result

_SCHEMA_GENERATION_KEY = "schema_generation"
_BLOB_OWNER_KEY = "tool_result_blob_generation_owner"
_BLOB_OWNER_VALUE = TOOL_RESULT_BLOB_SCHEMA
_BLOB_PRIOR_KEY = "tool_result_blob_prior_schema_generation"
_OUTCOME_SCHEMA = "managed_operation.v1"
_PRIOR_GENERATIONS = frozenset({"absent", "0", "1"})
_RECEIPT_KEYS = (
    "state",
    "owner",
    "prior_generation",
    "checked",
    "converted",
    "remaining",
    "cursor",
    "error_code",
    "effect_outcome",
    "next_action",
)
_CURSOR_SANITIZE_RE = re.compile(r"[^A-Za-z0-9_.:@-]+")


def _sanitize_owner(owner_home: str | Path) -> str:
    return safe_id(Path(owner_home).name, max_len=64, default="owner")


def _sanitize_cursor(cursor: object) -> str:
    text = str(cursor or "")
    if not text:
        return ""
    return _CURSOR_SANITIZE_RE.sub("_", text)[:96]


def _receipt(
    *,
    state: str,
    owner: str,
    prior_generation: str = "absent",
    checked: int = 0,
    converted: int = 0,
    remaining: int = 0,
    cursor: str = "",
    error_code: str = "",
    effect_outcome: str = "not_started",
    next_action: str = "",
) -> dict[str, Any]:
    return {
        "state": state,
        "owner": owner,
        "prior_generation": prior_generation,
        "checked": int(checked),
        "converted": int(converted),
        "remaining": int(remaining),
        "cursor": _sanitize_cursor(cursor),
        "error_code": str(error_code or ""),
        "effect_outcome": str(effect_outcome or "not_started"),
        "next_action": str(next_action or ""),
    }


def _parse_budget(budget: dict | None) -> dict[str, Any]:
    if budget is None:
        raw: Mapping[str, Any] = {}
    elif isinstance(budget, Mapping):
        raw = budget
    else:
        raise ValueError("budget must be a mapping or None")
    allowed = frozenset({"page_size", "max_pages", "max_bytes", "max_rows", "cursor"})
    unknown = sorted(str(k) for k in raw if k not in allowed)
    if unknown:
        raise ValueError(f"unsupported budget keys: {','.join(unknown)}")

    default_page = max(1, int(default_config_int("retention_scan_slice_entries") or 128))
    page_size = raw.get("page_size", default_page)
    if page_size is None:
        page_size = default_page
    if type(page_size) is not int or page_size < 1:
        raise ValueError("budget.page_size must be a positive integer")

    max_pages = raw.get("max_pages")
    if max_pages is not None and (type(max_pages) is not int or max_pages < 0):
        raise ValueError("budget.max_pages must be a non-negative integer")

    max_bytes = raw.get("max_bytes")
    if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 1):
        raise ValueError("budget.max_bytes must be a positive integer")

    max_rows = raw.get("max_rows")
    if max_rows is not None and (type(max_rows) is not int or max_rows < 0):
        raise ValueError("budget.max_rows must be a non-negative integer")

    cursor = raw.get("cursor", "")
    if cursor is None:
        cursor = ""
    if not isinstance(cursor, str):
        raise ValueError("budget.cursor must be a string")

    return {
        "page_size": page_size,
        "max_pages": max_pages,
        "max_bytes": max_bytes,
        "max_rows": max_rows,
        "cursor": cursor,
    }


def _verify_owner_home(owner_home: Path) -> tuple[str, str]:
    """用宿主 no-follow 原语校验离线 owner 目录、runtime.db 及 blob 目录身份，返回 (error_code, next_action)。"""
    raw_str = str(owner_home)
    if not raw_str or "\x00" in raw_str:
        return "OWNER_HOME_INVALID", "请传入有效的离线 owner 副本目录路径（不能包含空字节或为空）。"
    try:
        home_fd = open_directory_beneath(owner_home, (), require_dir_fd=True)
    except FileNotFoundError:
        return "OWNER_HOME_INVALID", "指定的离线 owner 目录不存在，请确认 --owner-home 指向已复制的 owner 目录。"
    except (NoFollowPathError, NotADirectoryError, PermissionError, ValueError, OSError):
        return "UNSAFE_PATH_SYMLINK", "离线 owner 目录不是安全的真实普通目录（拒绝符号链接或权限异常），请检查路径。"
    try:
        try:
            db_stat = os.stat(RUNTIME_DB_FILENAME, dir_fd=home_fd, follow_symlinks=False)
        except FileNotFoundError:
            return "RUNTIME_DB_MISSING", "指定目录下缺少 runtime.db，请传入具体的离线 owner 副本目录（例如 data/owners/local/main）。"
        except OSError:
            return "UNSAFE_PATH_SYMLINK", "无法安全读取 runtime.db 元数据，请核实离线副本目录权限。"
        if not stat.S_ISREG(db_stat.st_mode) or db_stat.st_nlink != 1:
            return "UNSAFE_PATH_SYMLINK", "runtime.db 必须是单链接普通文件（拒绝符号链接或硬链接）。"
        if os.name != "nt" and hasattr(os, "geteuid") and db_stat.st_uid != os.geteuid():
            return "OWNER_IDENTITY_INVALID", "runtime.db 不属于当前执行账户，请使用同一账户操作离线副本。"
    finally:
        os.close(home_fd)

    db_path = owner_home / RUNTIME_DB_FILENAME
    try:
        sqlite_probe.require_plain_sqlite_files(db_path, beneath=owner_home)
    except (ValueError, OSError):
        return "UNSAFE_PATH_SYMLINK", "runtime.db 或其 WAL/SHM/journal 侧文件包含符号链接或异常硬链接，已拒绝。"

    for subparts in (("data",), ("data", "tool_operation_results")):
        target = owner_home.joinpath(*subparts)
        if os.path.lexists(target):
            try:
                sub_fd = open_directory_beneath(owner_home, subparts, require_dir_fd=True)
                os.close(sub_fd)
            except (NoFollowPathError, NotADirectoryError, PermissionError, ValueError, OSError):
                return "UNSAFE_PATH_SYMLINK", "owner 副本的 data/tool_operation_results 目录含符号链接或非目录组件，已拒绝。"

    if runtime_db_recovery_pending(db_path) or os.path.lexists(f"{db_path}{SALVAGE_REQUEST_SUFFIX}"):
        return "RECOVERY_PENDING", "runtime.db 存在未完成的恢复/抢救标记，请先在原版本完成恢复确认后再执行回退准备。"
    return "", ""


def _probe_wal_shm_unlocked(db_path: Path) -> None:
    """检查 WAL -shm 锁区是否被外部 SQLite 连接占用（不改任何文件内容）。"""
    if os.name == "nt":
        return
    shm_path = Path(f"{db_path}-shm")
    if not os.path.lexists(shm_path):
        return
    if not os.access(shm_path, os.R_OK | os.W_OK):
        return
    import fcntl

    descriptor = os.open(shm_path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
    try:
        fcntl.lockf(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB, 16, 120)
    finally:
        os.close(descriptor)


def _sqlite_is_busy(exc: sqlite3.Error) -> bool:
    code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
    if code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
        return True
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _read_metadata(conn: sqlite3.Connection) -> dict[str, str]:
    rows = conn.execute(
        "SELECT key, value FROM metadata WHERE key IN (?, ?, ?)",
        (_SCHEMA_GENERATION_KEY, _BLOB_OWNER_KEY, _BLOB_PRIOR_KEY),
    ).fetchall()
    return {str(row[0]): str(row[1]) for row in rows}


def _evaluate_metadata(meta: Mapping[str, str]) -> tuple[int | None, str, str, str]:
    """解析并核对 C1/C2 metadata 契约，返回 (current_gen, prior_generation, error_code, next_action)。"""
    raw_gen = meta.get(_SCHEMA_GENERATION_KEY)
    current_gen: int | None = None
    if raw_gen is not None:
        if not raw_gen.isdecimal():
            return None, "unknown", "STORE_SCHEMA_INVALID", "runtime.db 的 schema_generation 非有效整数，请核对副本完整性，不要手工编辑头字段。"
        current_gen = int(raw_gen)
        if current_gen > 2:
            return (
                current_gen,
                str(current_gen),
                "STORE_SCHEMA_NEWER",
                f"runtime.db 的 schema_generation={current_gen} 高于本工具支持上限（2），请保留新版本运行或使用对应新版转换工具。",
            )

    owner_meta = meta.get(_BLOB_OWNER_KEY)
    prior_meta = meta.get(_BLOB_PRIOR_KEY)
    if owner_meta is not None and owner_meta != _BLOB_OWNER_VALUE:
        return (
            current_gen,
            prior_meta if prior_meta in _PRIOR_GENERATIONS else (raw_gen if raw_gen is not None else "absent"),
            "SCHEMA_GENERATION_OWNER_MISMATCH",
            "schema_generation 由其他新特性持有，本工具不会覆盖或恢复其代际头。",
        )
    if current_gen == 2 and owner_meta != _BLOB_OWNER_VALUE:
        return (
            current_gen,
            prior_meta if prior_meta in _PRIOR_GENERATIONS else "unknown",
            "SCHEMA_GENERATION_OWNER_MISMATCH",
            "runtime.db 为代际 2 但缺少匹配的 tool_result_blob.v1 归属标记，已拒绝恢复代际头。",
        )
    if prior_meta is not None and prior_meta not in _PRIOR_GENERATIONS:
        return (
            current_gen,
            "unknown",
            "PRIOR_GENERATION_INVALID",
            "tool_result_blob_prior_schema_generation 记录无效，已保留代际 2 并拒绝回退。",
        )
    if current_gen == 2 and prior_meta is None:
        return (
            current_gen,
            "unknown",
            "PRIOR_GENERATION_INVALID",
            "runtime.db 为代际 2 但缺少原代际记录（tool_result_blob_prior_schema_generation），已拒绝回退。",
        )

    effective_prior = prior_meta if prior_meta is not None else ("absent" if raw_gen is None else raw_gen)
    return current_gen, effective_prior, "", ""


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        ).fetchone()
        is not None
    )


def _parse_outcome_json(raw_outcome: object) -> tuple[dict[str, Any] | None, str]:
    if not isinstance(raw_outcome, str) or not raw_outcome:
        return None, "OPERATION_OUTCOME_INVALID"
    try:
        payload = load_strict_json(raw_outcome)
    except (TypeError, ValueError, RecursionError):
        return None, "OPERATION_OUTCOME_INVALID"
    if not isinstance(payload, dict):
        return None, "OPERATION_OUTCOME_INVALID"
    return payload, ""


def _prepare_row_conversion(
    conn: sqlite3.Connection,
    owner_home: Path,
    operation_id: str,
    reg_blob_ref: str,
    reg_bytes: int,
) -> tuple[tuple[str, str, Any, str, str, str, int] | None, str, str]:
    """校验单条索引引用与原 outcome 一致性并调用 rehydrate_tool_result 还原。"""
    op_row = conn.execute(
        "SELECT operation_id, status, outcome_json, updated_at FROM tool_operations WHERE operation_id = ?",
        (operation_id,),
    ).fetchone()
    if op_row is None:
        return (
            None,
            "OPERATION_MISSING_FOR_BLOB_REF",
            f"引用表中的操作 {_sanitize_cursor(operation_id)} 在 tool_operations 中不存在，已保留代际门并停止。",
        )
    raw_outcome = op_row["outcome_json"]
    payload, parse_err = _parse_outcome_json(raw_outcome)
    if payload is None:
        return None, parse_err, f"操作 {_sanitize_cursor(operation_id)} 的 outcome_json 损坏或格式非法。"
    if payload.get("retention") == "slimmed" or payload.get("schema", _OUTCOME_SCHEMA) != _OUTCOME_SCHEMA:
        return (
            None,
            "BLOB_REF_MISMATCH",
            f"操作 {_sanitize_cursor(operation_id)} 的 outcome_json 状态与外置引用表不一致，已拒绝提交。",
        )
    result = payload.get("result")
    if not isinstance(result, dict):
        return (
            None,
            "BLOB_REF_MISMATCH",
            f"操作 {_sanitize_cursor(operation_id)} 缺少合法的 result 对象，与引用表不一致。",
        )
    receipt = result.get("externalized")
    if not isinstance(receipt, dict):
        return (
            None,
            "BLOB_REF_MISMATCH",
            f"操作 {_sanitize_cursor(operation_id)} 的 result 缺少 externalized 回执，与引用表不一致。",
        )
    if (
        receipt.get("schema") != TOOL_RESULT_BLOB_SCHEMA
        or receipt.get("ref") != reg_blob_ref
        or type(receipt.get("bytes")) is not int
        or receipt.get("bytes") != int(reg_bytes)
    ):
        return (
            None,
            "BLOB_REF_MISMATCH",
            f"操作 {_sanitize_cursor(operation_id)} 的 externalized 回执与引用表记录（ref/bytes/schema）不一致。",
        )

    restored = rehydrate_tool_result(result, owner_home)
    if not isinstance(restored, dict) or "externalized" in restored:
        reason = "unavailable"
        if isinstance(restored, dict):
            env = restored.get("result_envelope")
            if isinstance(env, dict) and isinstance(env.get("externalized_unavailable"), dict):
                reason = str(env["externalized_unavailable"].get("reason") or "unavailable")
        return (
            None,
            "BLOB_REHYDRATE_FAILED",
            f"操作 {_sanitize_cursor(operation_id)} 的外置正文还原失败（{reason}），已保留 externalized 标记与代际门。",
        )

    expected_fields = receipt.get("fields") or ()
    for key in expected_fields:
        if key not in restored:
            return (
                None,
                "BLOB_REHYDRATE_FAILED",
                f"操作 {_sanitize_cursor(operation_id)} 还原后缺少原字段 {key}，已拒绝提交。",
            )
    for invariant in ("schema_version", "tool", "ok", "handler_executed", "effect_outcome", "effect_source_ref"):
        if invariant in result and restored.get(invariant) != result.get(invariant):
            return (
                None,
                "BLOB_REHYDRATE_FAILED",
                f"操作 {_sanitize_cursor(operation_id)} 还原后核心不变字段 {invariant} 发生漂移，已拒绝提交。",
            )

    new_payload = dict(payload)
    new_payload["result"] = restored
    new_outcome_json = json.dumps(new_payload, ensure_ascii=False)
    return (
        (
            operation_id,
            str(op_row["status"]),
            op_row["updated_at"],
            str(raw_outcome),
            new_outcome_json,
            str(reg_blob_ref),
            int(reg_bytes),
        ),
        "",
        "",
    )


def _sweep_tool_operations_clean(conn: sqlite3.Connection, *, page_size: int) -> tuple[int, int, str, str]:
    """流式全表扫描 tool_operations，返回 (scanned_count, orphan_externalized_count, error_code, next_action)。"""
    cursor = ""
    scanned = 0
    orphan_count = 0
    first_orphan = ""
    while True:
        rows = conn.execute(
            "SELECT operation_id, outcome_json FROM tool_operations "
            "WHERE operation_id > ? ORDER BY operation_id ASC LIMIT ?",
            (cursor, page_size),
        ).fetchall()
        if not rows:
            break
        for row in rows:
            scanned += 1
            op_id = str(row["operation_id"])
            cursor = op_id
            payload, parse_err = _parse_outcome_json(row["outcome_json"])
            if payload is None:
                return scanned, orphan_count, parse_err, f"操作 {_sanitize_cursor(op_id)} 的 outcome_json 损坏，无法完成全量终检。"
            result = payload.get("result")
            if isinstance(result, dict) and "externalized" in result:
                orphan_count += 1
                if not first_orphan:
                    first_orphan = op_id
    if orphan_count > 0:
        return (
            scanned,
            orphan_count,
            "ORPHAN_EXTERNALIZED_ENVELOPE",
            f"全表扫描发现 {orphan_count} 条未登记引用或残留的 externalized 信封（首个：{_sanitize_cursor(first_orphan)}），已保留代际门。",
        )
    return scanned, 0, "", ""


def _establish_r1_fence(conn: sqlite3.Connection, *, prior_generation: str) -> None:
    """对未打标的封版快照在写前原子建立 R1 代际门，防止部分转换期间被旧程序误读。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        meta = _read_metadata(conn)
        current_gen, _, err_code, _ = _evaluate_metadata(meta)
        if err_code:
            raise ValueError(err_code)
        if current_gen is None or current_gen < 2:
            conn.execute(
                "INSERT INTO metadata(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO NOTHING",
                (_BLOB_PRIOR_KEY, prior_generation),
            )
            conn.execute(
                "INSERT INTO metadata(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (_BLOB_OWNER_KEY, _BLOB_OWNER_VALUE),
            )
            conn.execute(
                "INSERT INTO metadata(key, value) VALUES (?, '2') "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (_SCHEMA_GENERATION_KEY,),
            )
        conn.commit()
    except BaseException:
        if getattr(conn, "in_transaction", False):
            conn.rollback()
        raise


def _restore_schema_header(
    conn: sqlite3.Connection,
    *,
    prior_generation: str,
    has_blob_table: bool,
    expected_data_version: int,
) -> tuple[bool, str, str]:
    """在最终事务内复核所有前置条件，满足全部 5 项条件后原子恢复原 schema_generation。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        current_dv = int(conn.execute("PRAGMA data_version").fetchone()[0])
        if current_dv != expected_data_version:
            conn.rollback()
            return False, "ACTIVE_WRITER_PRESENT", "最终核对期间检测到外部写入变化，已保留代际 2 并中止恢复头字段。"
        meta = _read_metadata(conn)
        current_gen, effective_prior, err_code, err_msg = _evaluate_metadata(meta)
        if err_code:
            conn.rollback()
            return False, err_code, err_msg
        if current_gen != 2:
            conn.rollback()
            return False, "", ""
        if meta.get(_BLOB_OWNER_KEY) != _BLOB_OWNER_VALUE or effective_prior not in _PRIOR_GENERATIONS:
            conn.rollback()
            return False, "SCHEMA_GENERATION_OWNER_MISMATCH", "代际 2 归属或原代际记录校验未通过，已保留代际门。"
        if has_blob_table:
            rem = int(conn.execute("SELECT COUNT(*) FROM tool_operation_result_blobs").fetchone()[0])
            if rem > 0:
                conn.rollback()
                return False, "REMAINING_BLOBS_PRESENT", f"仍有 {rem} 条未转换的外置引用，禁止恢复原代际头。"

        if prior_generation == "absent":
            conn.execute("DELETE FROM metadata WHERE key = ?", (_SCHEMA_GENERATION_KEY,))
        else:
            conn.execute(
                "INSERT INTO metadata(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (_SCHEMA_GENERATION_KEY, prior_generation),
            )
        conn.execute(
            "DELETE FROM metadata WHERE key IN (?, ?)",
            (_BLOB_OWNER_KEY, _BLOB_PRIOR_KEY),
        )
        conn.commit()
        return True, "", ""
    except BaseException:
        if getattr(conn, "in_transaction", False):
            conn.rollback()
        raise


def prepare_runtime_db_rollback(
    owner_home: Path,
    *,
    budget: dict | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    """预览或按主键分页执行离线 owner 副本的 tool_result_blob.v1 降级还原。"""
    home = Path(owner_home)
    owner = _sanitize_owner(home)
    try:
        parsed_budget = _parse_budget(budget)
    except ValueError as exc:
        return _receipt(
            state="refused",
            owner=owner,
            error_code="INVALID_BUDGET",
            effect_outcome="not_started",
            next_action=f"budget 参数无效（{exc}），请修正后重试。",
        )

    err_code, next_action = _verify_owner_home(home)
    if err_code:
        return _receipt(
            state="refused",
            owner=owner,
            error_code=err_code,
            effect_outcome="not_started",
            next_action=next_action,
        )

    db_path = home / RUNTIME_DB_FILENAME
    page_size: int = parsed_budget["page_size"]
    max_pages: int | None = parsed_budget["max_pages"]
    max_bytes: int | None = parsed_budget["max_bytes"]
    max_rows: int | None = parsed_budget["max_rows"]
    cursor: str = parsed_budget["cursor"]

    mutated_any = False
    prior_generation = "absent"
    checked = 0
    converted = 0
    total_indexed = 0
    remaining_estimate = 0
    last_committed_cursor = ""

    try:
        with ExitStack() as locks:
            use_readonly_guard = (
                not apply
                and not os.access(home, os.W_OK)
                and not os.path.lexists(db_path.with_name(db_path.name + ".generation.lock"))
            )
            if not use_readonly_guard:
                try:
                    locks.enter_context(
                        runtime_db_generation_guard(db_path, exclusive=True, create_intent=False)
                    )
                except (RuntimeDatabaseDeferred, BlockingIOError) as exc:
                    reason = getattr(exc, "reason", "")
                    if reason == "recovery_pending":
                        return _receipt(
                            state="refused",
                            owner=owner,
                            error_code="RECOVERY_PENDING",
                            effect_outcome="not_started",
                            next_action="runtime.db 存在恢复意图，请先处理原恢复后再执行回退准备。",
                        )
                    return _receipt(
                        state="refused",
                        owner=owner,
                        error_code="ACTIVE_WRITER_PRESENT",
                        effect_outcome="not_started",
                        next_action="检测到活跃的 Gateway 或 runtime.db 连接，请先停止所有写端并在离线副本上执行。",
                    )

            try:
                with sqlite_probe.sqlite_connections_locked_out(db_path):
                    pass
                _probe_wal_shm_unlocked(db_path)
            except BlockingIOError:
                return _receipt(
                    state="refused",
                    owner=owner,
                    error_code="ACTIVE_WRITER_PRESENT",
                    effect_outcome="not_started",
                    next_action="检测到本进程或外部进程仍持有 runtime.db 文件锁，请先停写并关闭连接后再重试。",
                )

            if apply:
                conn_ctx = closing(
                    open_budgeted_sqlite(
                        db_path,
                        db_path.as_uri() + "?mode=rw",
                        uri=True,
                        timeout=0.0,
                        isolation_level=None,
                    )
                )
            elif os.access(db_path, os.W_OK):
                conn_ctx = readonly_sqlite_connection(db_path, timeout=0.0, require_private_directory=False)
            else:
                conn_ctx = readonly_sqlite_connection(db_path, timeout=0.0, require_private_directory=False)

            with conn_ctx as conn:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA busy_timeout=0")
                if apply:
                    conn.execute("PRAGMA foreign_keys=ON")
                    # 立即探针取写锁，拦截外部 WAL 模式并发写事务。
                    conn.execute("BEGIN IMMEDIATE")
                    conn.rollback()

                if not _table_exists(conn, "metadata") or not _table_exists(conn, "tool_operations"):
                    return _receipt(
                        state="refused",
                        owner=owner,
                        error_code="RUNTIME_DB_SCHEMA_MISSING",
                        effect_outcome="not_started",
                        next_action="runtime.db 缺少 metadata 或 tool_operations 表，无法确认是否为有效 RuntimeDB。",
                    )

                meta = _read_metadata(conn)
                current_gen, prior_generation, err_code, next_action = _evaluate_metadata(meta)
                if err_code:
                    return _receipt(
                        state="refused",
                        owner=owner,
                        prior_generation=prior_generation,
                        error_code=err_code,
                        effect_outcome="not_started",
                        next_action=next_action,
                    )

                has_blob_table = _table_exists(conn, "tool_operation_result_blobs")
                total_indexed = (
                    int(conn.execute("SELECT COUNT(*) FROM tool_operation_result_blobs").fetchone()[0])
                    if has_blob_table
                    else 0
                )
                remaining_estimate = total_indexed

                if not apply:
                    if total_indexed > 0:
                        scan_cursor = cursor
                        pages_done = 0
                        scanned_bytes = 0
                        last_checked_op = scan_cursor
                        while True:
                            if max_pages is not None and pages_done >= max_pages:
                                break
                            if max_rows is not None and checked >= max_rows:
                                break
                            if max_bytes is not None and scanned_bytes >= max_bytes:
                                break
                            limit = page_size
                            if max_rows is not None:
                                limit = min(limit, max_rows - checked)
                            rows = conn.execute(
                                "SELECT operation_id, blob_ref, bytes FROM tool_operation_result_blobs "
                                "WHERE operation_id > ? ORDER BY operation_id ASC LIMIT ?",
                                (scan_cursor, limit),
                            ).fetchall()
                            if not rows:
                                break
                            page_checked = 0
                            for row in rows:
                                op_id = str(row["operation_id"])
                                reg_bytes = int(row["bytes"])
                                if (
                                    max_bytes is not None
                                    and page_checked > 0
                                    and scanned_bytes + reg_bytes > max_bytes
                                ):
                                    break
                                checked += 1
                                page_checked += 1
                                scanned_bytes += reg_bytes
                                last_checked_op = op_id
                                scan_cursor = op_id
                                prepared, row_err, row_msg = _prepare_row_conversion(
                                    conn, home, op_id, str(row["blob_ref"]), reg_bytes
                                )
                                if prepared is None:
                                    return _receipt(
                                        state="refused",
                                        owner=owner,
                                        prior_generation=prior_generation,
                                        checked=checked,
                                        converted=0,
                                        remaining=total_indexed,
                                        cursor=last_checked_op,
                                        error_code=row_err,
                                        effect_outcome="not_started",
                                        next_action=row_msg,
                                    )
                            if page_checked == 0:
                                break
                            pages_done += 1
                        has_more_after = (
                            conn.execute(
                                "SELECT 1 FROM tool_operation_result_blobs WHERE operation_id > ? LIMIT 1",
                                (scan_cursor,),
                            ).fetchone()
                            is not None
                        )
                        return _receipt(
                            state="preview",
                            owner=owner,
                            prior_generation=prior_generation,
                            checked=checked,
                            converted=0,
                            remaining=total_indexed,
                            cursor=last_checked_op if has_more_after else "",
                            effect_outcome="not_started",
                            next_action=f"预览通过：待转换外置记录 {total_indexed} 条。确认已停写且为离线副本后，传 --apply 执行还原。",
                        )

                    swept, orphan_count, sweep_err, sweep_msg = _sweep_tool_operations_clean(
                        conn, page_size=page_size
                    )
                    checked += swept
                    if sweep_err:
                        return _receipt(
                            state="refused",
                            owner=owner,
                            prior_generation=prior_generation,
                            checked=checked,
                            converted=0,
                            remaining=orphan_count,
                            error_code=sweep_err,
                            effect_outcome="not_started",
                            next_action=sweep_msg,
                        )
                    if current_gen == 2:
                        return _receipt(
                            state="preview",
                            owner=owner,
                            prior_generation=prior_generation,
                            checked=checked,
                            converted=0,
                            remaining=0,
                            effect_outcome="not_started",
                            next_action="引用表为空且全表核对无残留，传 --apply 即可将 schema_generation 恢复至原记录值。",
                        )
                    return _receipt(
                        state="ready",
                        owner=owner,
                        prior_generation=prior_generation,
                        checked=checked,
                        converted=0,
                        remaining=0,
                        effect_outcome="not_started",
                        next_action="副本已处于旧版可读就绪状态，无待转换外置结果。",
                    )

                # --apply 模式：先对未打标的封版快照建立 R1 代际保护，再分页转换。
                if total_indexed > 0 and current_gen in (None, 0, 1):
                    _establish_r1_fence(conn, prior_generation=prior_generation)
                    current_gen = 2
                    mutated_any = True

                scan_cursor = cursor
                pages_done = 0
                converted_bytes = 0
                if has_blob_table and total_indexed > 0:
                    while True:
                        if max_pages is not None and pages_done >= max_pages:
                            break
                        if max_rows is not None and converted >= max_rows:
                            break
                        if max_bytes is not None and converted_bytes >= max_bytes:
                            break
                        limit = page_size
                        if max_rows is not None:
                            limit = min(limit, max_rows - converted)
                        rows = conn.execute(
                            "SELECT operation_id, blob_ref, bytes FROM tool_operation_result_blobs "
                            "WHERE operation_id > ? ORDER BY operation_id ASC LIMIT ?",
                            (scan_cursor, limit),
                        ).fetchall()
                        if not rows:
                            break
                        prepared_page: list[tuple[str, str, Any, str, str, str, int]] = []
                        page_bytes = 0
                        for row in rows:
                            op_id = str(row["operation_id"])
                            reg_bytes = int(row["bytes"])
                            if (
                                max_bytes is not None
                                and prepared_page
                                and converted_bytes + page_bytes + reg_bytes > max_bytes
                            ):
                                break
                            checked += 1
                            prepared, row_err, row_msg = _prepare_row_conversion(
                                conn, home, op_id, str(row["blob_ref"]), reg_bytes
                            )
                            if prepared is None:
                                rem_now = int(
                                    conn.execute("SELECT COUNT(*) FROM tool_operation_result_blobs").fetchone()[0]
                                )
                                return _receipt(
                                    state="refused",
                                    owner=owner,
                                    prior_generation=prior_generation,
                                    checked=checked,
                                    converted=converted,
                                    remaining=rem_now,
                                    cursor=last_committed_cursor,
                                    error_code=row_err,
                                    effect_outcome="partial" if mutated_any else "not_started",
                                    next_action=row_msg,
                                )
                            prepared_page.append(prepared)
                            page_bytes += reg_bytes
                            scan_cursor = op_id

                        if not prepared_page:
                            break

                        conn.execute("BEGIN IMMEDIATE")
                        try:
                            for (
                                op_id,
                                orig_status,
                                orig_updated_at,
                                orig_outcome_json,
                                new_outcome_json,
                                reg_blob_ref,
                                reg_bytes,
                            ) in prepared_page:
                                updated_rows = conn.execute(
                                    "UPDATE tool_operations SET outcome_json = ? "
                                    "WHERE operation_id = ? AND status = ? AND updated_at = ? AND outcome_json = ?",
                                    (new_outcome_json, op_id, orig_status, orig_updated_at, orig_outcome_json),
                                ).rowcount
                                if updated_rows != 1:
                                    raise ValueError("ROW_CAS_CONFLICT")
                                deleted_rows = conn.execute(
                                    "DELETE FROM tool_operation_result_blobs "
                                    "WHERE operation_id = ? AND blob_ref = ? AND bytes = ?",
                                    (op_id, reg_blob_ref, reg_bytes),
                                ).rowcount
                                if deleted_rows != 1:
                                    raise ValueError("ROW_CAS_CONFLICT")
                            conn.commit()
                        except ValueError as cas_err:
                            if getattr(conn, "in_transaction", False):
                                conn.rollback()
                            rem_now = int(
                                conn.execute("SELECT COUNT(*) FROM tool_operation_result_blobs").fetchone()[0]
                            )
                            return _receipt(
                                state="refused",
                                owner=owner,
                                prior_generation=prior_generation,
                                checked=checked,
                                converted=converted,
                                remaining=rem_now,
                                cursor=last_committed_cursor,
                                error_code=str(cas_err),
                                effect_outcome="partial" if mutated_any else "not_started",
                                next_action="分页提交 CAS 校验冲突，已回滚当前页并保留代际门。",
                            )
                        except BaseException:
                            if getattr(conn, "in_transaction", False):
                                conn.rollback()
                            raise

                        converted += len(prepared_page)
                        remaining_estimate = max(0, remaining_estimate - len(prepared_page))
                        converted_bytes += page_bytes
                        mutated_any = True
                        pages_done += 1
                        last_committed_cursor = prepared_page[-1][0]

                remaining_indexed = (
                    int(conn.execute("SELECT COUNT(*) FROM tool_operation_result_blobs").fetchone()[0])
                    if has_blob_table
                    else 0
                )
                if remaining_indexed > 0:
                    return _receipt(
                        state="partial",
                        owner=owner,
                        prior_generation=prior_generation,
                        checked=checked,
                        converted=converted,
                        remaining=remaining_indexed,
                        cursor=last_committed_cursor or cursor,
                        effect_outcome="partial" if mutated_any else "not_started",
                        next_action=f"已完成本批 {converted} 条转换，仍余 {remaining_indexed} 条；保持代际门保护，请再次运行 --apply 续传。",
                    )

                # 全量流式最终核对 tool_operations，确认零残留 externalized 信封与有效 JSON。
                sweep_dv = int(conn.execute("PRAGMA data_version").fetchone()[0])
                swept, orphan_count, sweep_err, sweep_msg = _sweep_tool_operations_clean(
                    conn, page_size=page_size
                )
                checked = max(checked, swept)
                if sweep_err:
                    if current_gen in (None, 0, 1):
                        _establish_r1_fence(conn, prior_generation=prior_generation)
                        mutated_any = True
                    return _receipt(
                        state="refused",
                        owner=owner,
                        prior_generation=prior_generation,
                        checked=checked,
                        converted=converted,
                        remaining=orphan_count,
                        cursor="",
                        error_code=sweep_err,
                        effect_outcome="partial" if mutated_any else "not_started",
                        next_action=sweep_msg,
                    )

                if current_gen == 2:
                    restored_header, hdr_err, hdr_msg = _restore_schema_header(
                        conn,
                        prior_generation=prior_generation,
                        has_blob_table=has_blob_table,
                        expected_data_version=sweep_dv,
                    )
                    if hdr_err:
                        return _receipt(
                            state="refused",
                            owner=owner,
                            prior_generation=prior_generation,
                            checked=checked,
                            converted=converted,
                            remaining=0,
                            error_code=hdr_err,
                            effect_outcome="partial" if mutated_any else "not_started",
                            next_action=hdr_msg,
                        )
                    if restored_header:
                        mutated_any = True

                try:
                    journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
                    if journal_mode == "wal":
                        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
                except sqlite3.OperationalError:
                    pass

                return _receipt(
                    state="ready",
                    owner=owner,
                    prior_generation=prior_generation,
                    checked=checked,
                    converted=converted,
                    remaining=0,
                    cursor="",
                    effect_outcome="committed" if mutated_any else "not_started",
                    next_action="离线副本已完成全部校验与还原，可使用旧程序执行只读重放与历史操作核验。",
                )
    except StoreSchemaNewerError:
        return _receipt(
            state="refused",
            owner=owner,
            prior_generation=prior_generation,
            checked=checked,
            converted=converted,
            remaining=remaining_estimate,
            cursor=last_committed_cursor,
            error_code="STORE_SCHEMA_NEWER",
            effect_outcome="partial" if mutated_any else "not_started",
            next_action="runtime.db 代际高于本工具支持上限，已拒绝且未修改原数据。",
        )
    except sqlite3.Error as exc:
        if _sqlite_is_busy(exc):
            return _receipt(
                state="refused",
                owner=owner,
                prior_generation=prior_generation,
                checked=checked,
                converted=converted,
                remaining=remaining_estimate,
                cursor=last_committed_cursor,
                error_code="ACTIVE_WRITER_PRESENT",
                effect_outcome="partial" if mutated_any else "not_started",
                next_action="SQLite 写锁繁忙，请先停止所有 Gateway、adapter 及外部连接后重试。",
            )
        return _receipt(
            state="refused",
            owner=owner,
            prior_generation=prior_generation,
            checked=checked,
            converted=converted,
            remaining=remaining_estimate,
            cursor=last_committed_cursor,
            error_code="SQLITE_ERROR",
            effect_outcome="partial" if mutated_any else "not_started",
            next_action=f"SQLite 操作失败（{getattr(exc, 'sqlite_errorname', None) or type(exc).__name__}），请先检查副本与磁盘状态后重试。",
        )
    except OSError as exc:
        return _receipt(
            state="refused",
            owner=owner,
            prior_generation=prior_generation,
            checked=checked,
            converted=converted,
            remaining=remaining_estimate,
            cursor=last_committed_cursor,
            error_code="IO_ERROR",
            effect_outcome="partial" if mutated_any else "not_started",
            next_action=f"文件系统操作失败（{type(exc).__name__}，errno={getattr(exc, 'errno', None)}），请检查磁盘空间与权限后重试。",
        )


__all__ = ["prepare_runtime_db_rollback"]
