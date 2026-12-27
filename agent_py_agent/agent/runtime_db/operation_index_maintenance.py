"""在受控维护窗口为现存 RuntimeDB 增补工具操作索引。"""
from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import stat
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from ..common.nofollow_fs import open_directory_beneath
from ..contracts.optimization_contracts import StoreSchemaNewerError
from .operation_index_contract import (
    TOOL_OPERATION_CREATED_INDEX,
    TOOL_OPERATION_CREATED_INDEX_SQL,
    tool_operation_created_index_present,
)
from .recovery_guard import (
    RuntimeDatabaseDeferred,
    runtime_db_generation_guard,
    runtime_db_recovery_pending,
    suppress_close_checkpoint,
)
from .schema import (
    RUNTIME_DB_FILENAME,
    TOOL_OPERATION_EQUIVALENT_INDEX_SQL,
    index_replacements,
    require_runtime_schema_generation,
    runtime_db_path,
)

INDEX_NAME = "idx_tool_operations_equiv_unknown"


class _IndexIdleProbeError(RuntimeError):
    pass


def install_operation_index(db_path: Path) -> str:
    return _install_index(db_path, deadline=None)


def install_operation_created_index(db_path: Path, *, budget_ms: float,
                                    is_idle: Callable[[], bool] | None = None) -> str:
    """WAL 下读者可继续；写锁零等待且建索引超预算时原子回退。"""
    if not math.isfinite(budget_ms) or budget_ms <= 0:
        raise ValueError("budget_ms 必须为有限正数")
    return _install_index(db_path, deadline=time.monotonic() + budget_ms / 1000, is_idle=is_idle)


def advance_owner_operation_created_index(owner_root: Path, config, *, is_idle: Callable[[], bool]) -> dict:
    """执行 READY 后由宿主选择的一次尝试；状态供调用方安排下一空闲窗。"""
    from ..settings.defaults import config_value_or_default

    budget = config_value_or_default(config, "runtime_db_operation_index_budget_ms")
    receipt = {"index": TOOL_OPERATION_CREATED_INDEX, "effect_outcome": "not_started"}
    if budget == 0:
        return {**receipt, "status": "disabled", "reason": "index_budget_disabled"}
    path = runtime_db_path(owner_root)
    deadline = time.monotonic() + budget / 1000
    try:
        try:
            identity = path.lstat()
        except FileNotFoundError:
            _require_index_window(deadline, is_idle)
            raise
        # SQLite RW 首读可能自动处置热回滚日志。空闲索引车道不接管旧恢复责任。
        if os.path.lexists(path.with_name(path.name + "-journal")):
            _require_index_window(deadline, is_idle)
            raise RuntimeDatabaseDeferred("index_wal_sidecars_present", effect_outcome="not_started")
        try:
            status = _install_index(path, deadline=deadline, is_idle=is_idle, expected_identity=identity)
        except RuntimeDatabaseDeferred as error:
            if error.reason != "index_requires_wal":
                raise
            if _prepare_runtime_wal(path, identity, deadline, is_idle):
                receipt.update(wal_prepared=True, effect_outcome="partial")
            status = _install_index(path, deadline=deadline, is_idle=is_idle, expected_identity=identity)
    except FileNotFoundError:
        return {**receipt, "status": "missing", "reason": "runtime_database_missing"}
    except RuntimeDatabaseDeferred as exc:
        return {**receipt, "status": "deferred", "reason": exc.reason,
                "effect_outcome": "partial" if receipt.get("wal_prepared") else exc.effect_outcome,
                "error_code": exc.error_code}
    except BlockingIOError as exc:
        return {**receipt, "status": "deferred", "reason": "index_connection_busy", "error_code": type(exc).__name__}
    except _IndexIdleProbeError as exc:
        return {**receipt, "status": "deferred", "reason": "index_idle_probe_failed",
                "error_code": str(exc), "next_action": "等待宿主恢复前台活动探测，再择空闲窗重试。"}
    except (OSError, sqlite3.Error, ValueError, StoreSchemaNewerError) as exc:
        return {**receipt, "status": "failed", "reason": "index_installation_failed",
                "effect_outcome": "partial" if receipt.get("wal_prepared") else "unconfirmed",
                "error_code": getattr(exc, "code", None) or getattr(exc, "sqlite_errorname", None) or type(exc).__name__}
    return {**receipt, "status": status,
            "effect_outcome": "committed" if status == "installed" or receipt.get("wal_prepared") else "not_started"}


def _index_stop_reason(deadline: float, is_idle: Callable[[], bool] | None) -> str:
    if is_idle is not None:
        try:
            idle = is_idle()
        except Exception as exc:
            raise _IndexIdleProbeError(type(exc).__name__) from exc
        if idle is not True:
            return "index_foreground_active"
    if time.monotonic() >= deadline:
        return "index_budget_exhausted"
    return ""


def _require_index_window(deadline: float, is_idle: Callable[[], bool] | None, outcome: str = "not_started") -> None:
    reason = _index_stop_reason(deadline, is_idle)
    if reason:
        raise RuntimeDatabaseDeferred(reason, effect_outcome=outcome)


def _prepare_runtime_wal(path, identity, deadline, is_idle) -> bool:
    """仅为已受管的无侧车冷库做短代次转换，昂贵的建索引不会持有 EX。"""
    from ..io.sqlite_pool import open_budgeted_sqlite
    from ..io.sqlite_probe import require_plain_sqlite_files

    _require_index_window(deadline, is_idle)
    root = Path(path.anchor)
    descriptor = open_directory_beneath(root, path.parent.relative_to(root).parts, require_dir_fd=True)
    try:
        with runtime_db_generation_guard(path, exclusive=True, blocking=False, create_intent=False):
            _require_index_window(deadline, is_idle)
            if runtime_db_recovery_pending(path):
                raise RuntimeDatabaseDeferred("recovery_pending")
            if not os.path.samestat(identity, path.lstat()):
                raise RuntimeDatabaseDeferred("database_identity_changed", effect_outcome="not_started")
            require_plain_sqlite_files(path, beneath=path.parent)
            if any(os.path.lexists(path.with_name(path.name + suffix)) for suffix in ("-journal", "-wal", "-shm")):
                raise RuntimeDatabaseDeferred("index_wal_sidecars_present", effect_outcome="not_started")
            with closing(open_budgeted_sqlite(path, path.as_uri() + "?mode=rw", uri=True, timeout=0)) as conn:
                suppress_close_checkpoint(conn)
                conn.execute("PRAGMA busy_timeout=0")
                require_runtime_schema_generation(conn)
                mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
                if mode == "wal":
                    return False
                if mode != "delete":
                    raise RuntimeDatabaseDeferred("index_wal_legacy_mode_unsupported", effect_outcome="not_started")
                if conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='tool_operations'").fetchone() is None:
                    raise ValueError("文件缺少 RuntimeDB 的 tool_operations 表")
                if not os.path.samestat(identity, path.lstat()):
                    raise RuntimeDatabaseDeferred("database_identity_changed", effect_outcome="not_started")
                _require_index_window(deadline, is_idle)
                try:
                    mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
                except sqlite3.OperationalError as error:
                    if getattr(error, "sqlite_errorcode", 0) & 0xFF in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                        raise RuntimeDatabaseDeferred("sqlite_write_busy", effect_outcome="not_started") from error
                    raise
                if mode != "wal":
                    raise RuntimeDatabaseDeferred("index_requires_wal", effect_outcome="not_started")
                return True
    finally:
        os.close(descriptor)


def _install_index(db_path: Path, *, deadline: float | None, is_idle: Callable[[], bool] | None = None,
                   expected_identity: os.stat_result | None = None) -> str:
    from ..io.sqlite_pool import open_budgeted_sqlite

    if deadline is not None:
        _require_index_window(deadline, is_idle)
    path = Path(os.path.abspath(db_path))
    if path.name != RUNTIME_DB_FILENAME:
        raise ValueError(f"数据库文件名必须为 {RUNTIME_DB_FILENAME}")
    root = Path(path.anchor)
    descriptor = open_directory_beneath(root, path.parent.relative_to(root).parts, require_dir_fd=True)
    try:
        # 不额外打开数据库 FD；POSIX 关掉同 inode 的旁观 FD 可能释放本进程原 SQLite 锁。
        identity = os.stat(path.name, dir_fd=descriptor, follow_symlinks=False)
        if not stat.S_ISREG(identity.st_mode) or identity.st_nlink != 1:
            raise ValueError("数据库必须为唯一链接的普通文件")
        if expected_identity is not None and not os.path.samestat(expected_identity, identity):
            raise RuntimeDatabaseDeferred("database_identity_changed", effect_outcome="not_started")
        with runtime_db_generation_guard(path, exclusive=deadline is None, create_intent=False):
            if runtime_db_recovery_pending(path):
                raise RuntimeDatabaseDeferred("recovery_pending")
            if not os.path.samestat(identity, path.lstat()):
                raise RuntimeDatabaseDeferred("database_identity_changed")
            with closing(open_budgeted_sqlite(path, path.as_uri() + "?mode=rw", uri=True, timeout=0)) as conn, conn:
                try:
                    if deadline is not None:
                        suppress_close_checkpoint(conn)
                        _require_index_window(deadline, is_idle)
                        require_runtime_schema_generation(conn)
                        if tool_operation_created_index_present(conn) and not index_replacements(conn):
                            return "already_present"
                        if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                            raise RuntimeDatabaseDeferred("index_requires_wal", effect_outcome="not_started")
                        # 本连接不在发布 schema 时顺带执行可能很慢的 checkpoint。
                        conn.execute("PRAGMA wal_autocheckpoint=0")
                        _require_index_window(deadline, is_idle)
                    conn.execute("BEGIN IMMEDIATE")
                    if not os.path.samestat(identity, path.lstat()):
                        raise RuntimeDatabaseDeferred("database_identity_changed")
                    require_runtime_schema_generation(conn)
                    source = conn.execute(
                        "SELECT count(*) FROM sqlite_schema WHERE type='table' "
                        "AND name IN ('metadata','tool_operations')"
                    ).fetchone()[0]
                    if source != 2:
                        raise ValueError("文件缺少 RuntimeDB 的 metadata 或 tool_operations 表")
                    if deadline is None:
                        present = _install_equivalent_index(conn)
                    else:
                        present = _install_created_index(conn, deadline, is_idle)
                        if not os.path.samestat(identity, path.lstat()):
                            raise RuntimeDatabaseDeferred("database_identity_changed", effect_outcome="not_started")
                        _require_index_window(deadline, is_idle)
                    conn.commit()
                    if deadline is not None and _replace_indexes(conn, deadline, is_idle):
                        present = False
                except RuntimeDatabaseDeferred:
                    raise
                except sqlite3.OperationalError as error:
                    code = getattr(error, "sqlite_errorcode", 0) & 0xFF
                    if code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                        raise RuntimeDatabaseDeferred("sqlite_write_busy", effect_outcome="not_started") from error
                    raise
            return "already_present" if present else "installed"
    finally:
        os.close(descriptor)


def _install_equivalent_index(conn: sqlite3.Connection) -> bool:
    present = conn.execute(
        "SELECT sql FROM sqlite_schema WHERE type='index' AND name=? AND tbl_name='tool_operations'",
        (INDEX_NAME,),
    ).fetchone()
    expected_sql = TOOL_OPERATION_EQUIVALENT_INDEX_SQL.replace(" IF NOT EXISTS", "", 1)
    if present is not None and present[0] != expected_sql:
        raise ValueError("同名索引结构不符，请检查原库并明确维护替换")
    conn.execute(TOOL_OPERATION_EQUIVALENT_INDEX_SQL)
    return present is not None


def _install_created_index(conn: sqlite3.Connection, deadline: float,
                           is_idle: Callable[[], bool] | None) -> bool:
    if tool_operation_created_index_present(conn):
        return True
    _require_index_window(deadline, is_idle)
    _execute_while_idle(conn, TOOL_OPERATION_CREATED_INDEX_SQL, deadline, is_idle, "not_started")
    return False


# LLM: 一条一个事务：有人开口就停在两条之间，已经换好的不用重来。删一条最多几秒，这几秒里停不下来，所以每条之前都先问一遍。
#   写日志留在这里收：不收的话，这个人下一句的提交要替它把上百兆搬回库里。
# 函数用途: 把退役的索引换掉：先建“少见事件”那条，再逐条删旧的；返回这次有没有换过。
def _replace_indexes(conn: sqlite3.Connection, deadline: float, is_idle: Callable[[], bool] | None) -> bool:
    statements = index_replacements(conn)
    for done, statement in enumerate(statements):
        outcome = "partial" if done else "not_started"
        _require_index_window(deadline, is_idle, outcome)
        conn.execute("BEGIN IMMEDIATE")
        _execute_while_idle(conn, statement, deadline, is_idle, outcome)
        conn.commit()
    if statements:
        conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()
    return bool(statements)


# 函数用途: 执行一句建或删索引。有人开口或时限到了就中断，由调用方回滚；outcome 说明中断时前面有没有已经提交的。
def _execute_while_idle(conn: sqlite3.Connection, statement: str, deadline: float,
                        is_idle: Callable[[], bool] | None, outcome: str) -> None:
    # SQLite 无法分段提交建索引。前台进入或预算届满时取消并回滚，下个空闲窗重新扫描。
    stop_reason = ""
    callback_error = None

    def should_interrupt():
        nonlocal stop_reason, callback_error
        try:
            stop_reason = _index_stop_reason(deadline, is_idle)
        except _IndexIdleProbeError as exc:
            callback_error = exc
            return True
        return bool(stop_reason)

    conn.set_progress_handler(should_interrupt, 1000)
    try:
        conn.execute(statement)
    except sqlite3.OperationalError as error:
        if getattr(error, "sqlite_errorcode", 0) == sqlite3.SQLITE_INTERRUPT:
            if callback_error is not None:
                raise callback_error from error
            if stop_reason:
                raise RuntimeDatabaseDeferred(stop_reason, effect_outcome=outcome) from error
        raise
    finally:
        conn.set_progress_handler(None, 0)


def _read_created_page(args: argparse.Namespace) -> dict:
    from ..settings.defaults import default_config_int
    from .repository import RuntimeRepository

    path = Path(os.path.abspath(args.db))
    if path.name != RUNTIME_DB_FILENAME:
        raise ValueError(f"数据库文件名必须为 {RUNTIME_DB_FILENAME}")
    max_rows = default_config_int("retention_scan_slice_entries")
    limit = max_rows if args.limit is None else args.limit
    if not 1 <= limit <= max_rows:
        raise ValueError(f"--limit={limit}，必须为 1 至 {max_rows} 的正整数")
    start, end = args.created_at_window
    after = (float(args.after[0]), args.after[1]) if args.after is not None else None
    repo = RuntimeRepository(path, read_only=True, existing_only=True)
    rows = repo.operations_created_page(start=start, end=end, after=after, limit=limit + 1)
    items = [dict(row) for row in rows[:limit]]
    next_cursor = [items[-1]["created_at"], items[-1]["operation_id"]] if len(rows) > limit else None
    return {"status": "ok", "window": [start, end], "items": items, "next_cursor": next_cursor}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="维护一个现存 RuntimeDB 的工具操作索引，或按创建时间查询。")
    parser.add_argument("--db", type=Path, required=True, help="所有者现存 runtime.db 的规范路径")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--created-at-budget-ms", type=float,
                       help="在 WAL 上加装工具时间窗索引，指定本次扫描预算（毫秒）。")
    modes.add_argument("--created-at-window", type=float, nargs=2, metavar=("START", "END"),
                       help="按 UTC Unix 秒只读查询 [START, END) 内的工具操作 ID。默认模式为离线安装去重索引。")
    parser.add_argument("--limit", type=int, help="时间窗单页最多返回条数，默认取保留扫描单片条数。")
    parser.add_argument("--after", nargs=2, metavar=("CREATED_AT", "OPERATION_ID"),
                        help="按上一页 next_cursor 的时间及操作 ID 继续查询。")
    args = parser.parse_args(argv)
    query = args.created_at_window is not None
    online = args.created_at_budget_ms is not None
    if not query and (args.limit is not None or args.after is not None):
        parser.error("--limit 和 --after 只允许用于 --created-at-window")
    try:
        if query:
            result = _read_created_page(args)
        else:
            if online:
                status = install_operation_created_index(args.db, budget_ms=args.created_at_budget_ms)
            else:
                status = install_operation_index(args.db)
            result = {"status": status, "index": TOOL_OPERATION_CREATED_INDEX if online else INDEX_NAME}
    except (sqlite3.Error, OSError, ValueError, StoreSchemaNewerError) as error:
        busy = isinstance(error, RuntimeDatabaseDeferred)
        next_action = (
            "关闭本库的 Gateway 与其他使用者。若存在恢复意图，先处理原恢复，再以相同 --db 重试。"
            if busy else "核对 --db 是否为现存规范 RuntimeDB，再检查原错误和索引状态。"
        )
        if online and busy:
            next_action = {
                "index_budget_exhausted": "在写入低峰增大 --created-at-budget-ms，并再次运行相同命令。",
                "index_requires_wal": "先在正常 Gateway 打开该库时确认 WAL 已启用，再重试。",
            }.get(error.reason, "等待写入事务提交。若存在恢复意图，先完成原库恢复，再重试。")
        if query:
            next_action = "检查数据库路径或查询参数后重试。"
            if busy and error.reason == "tool_operation_created_index_missing":
                next_action = ("等待 Gateway 就绪后在空闲窗自动安装，若持续延期请核对 "
                               "runtime_db_operation_index_budget_ms。隔离诊断可用 --created-at-budget-ms。")
        if isinstance(error, StoreSchemaNewerError):
            next_action = "使用支持该数据库代际的版本重新执行维护。"
        print(json.dumps({
            "status": "deferred" if busy else "failed",
            "effect_outcome": "not_started" if query or busy or isinstance(error, (FileNotFoundError, ValueError, StoreSchemaNewerError))
            else "unconfirmed",
            "error_code": getattr(error, "error_code", None) or getattr(error, "code", None)
            or getattr(error, "sqlite_errorname", None) or type(error).__name__,
            "reason": getattr(error, "reason", str(error)),
            "next_action": next_action,
        }, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
