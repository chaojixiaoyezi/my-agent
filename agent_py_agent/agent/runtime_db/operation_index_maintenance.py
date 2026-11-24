"""在明确离线窗口为现存 RuntimeDB 安装工具去重索引。"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

from ..common.nofollow_fs import open_directory_beneath
from ..contracts.optimization_contracts import StoreSchemaNewerError
from .recovery_guard import (
    RuntimeDatabaseDeferred,
    runtime_db_generation_guard,
    runtime_db_recovery_pending,
)
from .schema import (
    RUNTIME_DB_FILENAME,
    TOOL_OPERATION_EQUIVALENT_INDEX_SQL,
    require_runtime_schema_generation,
)

INDEX_NAME = "idx_tool_operations_equiv_unknown"


def install_operation_index(db_path: Path) -> str:
    from ..io.sqlite_pool import open_budgeted_sqlite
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
        with runtime_db_generation_guard(path, exclusive=True, create_intent=False):
            if runtime_db_recovery_pending(path):
                raise RuntimeDatabaseDeferred("recovery_pending")
            if not os.path.samestat(identity, path.lstat()):
                raise RuntimeDatabaseDeferred("database_identity_changed")
            with closing(open_budgeted_sqlite(path, path.as_uri() + "?mode=rw", uri=True, timeout=0)) as conn, conn:
                try:
                    conn.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError as error:
                    if getattr(error, "sqlite_errorcode", 0) & 0xFF in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                        raise RuntimeDatabaseDeferred("sqlite_write_busy") from error
                    raise
                if not os.path.samestat(identity, path.lstat()):
                    raise RuntimeDatabaseDeferred("database_identity_changed")
                require_runtime_schema_generation(conn)
                source = conn.execute(
                    "SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN ('metadata','tool_operations')"
                ).fetchone()[0]
                if source != 2:
                    raise ValueError("文件缺少 RuntimeDB 的 metadata 或 tool_operations 表")
                present = conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='index' AND name=? AND tbl_name='tool_operations'",
                    (INDEX_NAME,),
                ).fetchone()
                expected_sql = TOOL_OPERATION_EQUIVALENT_INDEX_SQL.replace(" IF NOT EXISTS", "", 1)
                if present is not None and present[0] != expected_sql:
                    raise ValueError("同名索引结构不符，请检查原库并明确维护替换")
                conn.execute(TOOL_OPERATION_EQUIVALENT_INDEX_SQL)
            return "already_present" if present else "installed"
    finally:
        os.close(descriptor)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="在停机窗口为一个现存 RuntimeDB 安装工具去重索引。")
    parser.add_argument("--db", type=Path, required=True, help="所有者现存 runtime.db 的规范路径")
    args = parser.parse_args(argv)
    try:
        status = install_operation_index(args.db)
    except (sqlite3.Error, OSError, ValueError, StoreSchemaNewerError) as error:
        busy = isinstance(error, RuntimeDatabaseDeferred)
        next_action = (
            "关闭本库的 Gateway 与其他使用者。若存在恢复意图，先处理原恢复，再以相同 --db 重试。"
            if busy else "核对 --db 是否为现存规范 RuntimeDB，再检查原错误和索引状态。"
        )
        if isinstance(error, StoreSchemaNewerError):
            next_action = "使用支持该数据库代际的版本重新执行维护。"
        print(json.dumps({
            "status": "deferred" if busy else "failed",
            "effect_outcome": "not_started" if busy or isinstance(error, (FileNotFoundError, ValueError, StoreSchemaNewerError))
            else "unconfirmed",
            "error_code": getattr(error, "error_code", None) or getattr(error, "code", None)
            or getattr(error, "sqlite_errorname", None) or type(error).__name__,
            "reason": getattr(error, "reason", str(error)),
            "next_action": next_action,
        }, ensure_ascii=False))
        return 2
    print(json.dumps({"status": status, "index": INDEX_NAME}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
