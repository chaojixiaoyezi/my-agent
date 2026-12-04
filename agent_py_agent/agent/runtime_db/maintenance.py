"""运行库 SQLite 维护操作，提交由原调用者负责。"""
from __future__ import annotations

import re
import sqlite3
from contextlib import closing

from ..io.sqlite_scope import _cleanup_preserving_error


def _free_pages(connection, prefix):
    with closing(connection.cursor()) as probe:
        probe.row_factory = None
        return probe.execute(f"PRAGMA {prefix}freelist_count").fetchone()[0]


def execute_runtime_statement(connection, sql, parameters=(), *, cursor=None):
    """执行已通过代际栅栏的语句；只补足本次请求尚未回收的页，不隐式提交。"""
    statement = re.sub(r'\A(?:\s+|;+|--[^\n]*(?:\n|$)|/\*.*?\*/)*', '', sql, flags=re.S)
    match = re.fullmatch(r'PRAGMA\s+(?P<prefix>\w+\.)?incremental_vacuum\s*\(\s*(?P<pages>\d+)\s*\)\s*;?\s*',
                         statement, re.I)
    if match is None or (pages := int(match['pages'])) <= 0:
        return connection.execute(sql, parameters) if cursor is None else cursor.execute(sql, parameters)
    prefix = match['prefix'] or ''
    before = _free_pages(connection, prefix)
    owned = cursor is None
    cursor = connection.cursor() if owned else cursor
    try:
        cursor.execute(sql, parameters).fetchall()
        # Python 3.11 的零列结果可能只推进第一页；按同一事务内的实际页差补足，最多仍为原页预算。
        remaining = min(pages, max(0, _free_pages(connection, prefix) - max(0, before - pages)))
        for _ in range(remaining):
            cursor.execute(f"PRAGMA {prefix}incremental_vacuum(1)").fetchall()
        return cursor
    except BaseException as error:
        if owned:
            _cleanup_preserving_error(cursor.close, error)
        raise


TOOL_OPERATION_CREATED_INDEX = "idx_tool_operations_created_at_id"
TOOL_OPERATION_CREATED_INDEX_SQL = (
    f"CREATE INDEX IF NOT EXISTS {TOOL_OPERATION_CREATED_INDEX} ON tool_operations(created_at, operation_id)"
)


def tool_operation_created_index_present(conn: sqlite3.Connection) -> bool:
    """验证原索引名对应预期的非唯一、非部分、二进制升序键。"""
    entry = next((row for row in conn.execute("PRAGMA index_list('tool_operations')")
                  if row[1] == TOOL_OPERATION_CREATED_INDEX), None)
    if entry is None:
        # SQLite 的索引名整个 schema 共享，另一个表上的同名索引也会屏蔽 IF NOT EXISTS。
        conflict = conn.execute("SELECT 1 FROM sqlite_schema WHERE name=? COLLATE NOCASE",
                                (TOOL_OPERATION_CREATED_INDEX,)).fetchone()
        if conflict is None:
            return False
    elif not entry[2] and not entry[4]:
        keys = tuple((row[2], row[3], row[4]) for row in
                     conn.execute(f"PRAGMA index_xinfo('{TOOL_OPERATION_CREATED_INDEX}')") if row[5])
        if keys == (("created_at", 0, "BINARY"), ("operation_id", 0, "BINARY")):
            return True
    raise ValueError(
        f"{TOOL_OPERATION_CREATED_INDEX} 同名对象与运行库索引合同不符。"
        "未改动现有对象，请在维护窗口检查该对象后再重试。"
    )
