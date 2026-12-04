"""工具操作时间索引的 SQLite 声明及形状核验。"""

import sqlite3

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
