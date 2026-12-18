"""K2a 的原位 DDL；创建与被动核对使用同一份声明，不读取清单或候选行。"""
from __future__ import annotations

import sqlite3

_INVENTORY = "maintenance_short_bodies"
_DUE = "maintenance_short_body_due"
_DUE_AT = "maintenance_short_body_due_at"

INVENTORY_SQL = """CREATE TABLE maintenance_short_bodies(
        rid INTEGER PRIMARY KEY, version BLOB NOT NULL, present TEXT)"""
# The due queue is an epoch-local hint, never a ticket or a positive restore witness.
DUE_SCHEMA = {
    _DUE: "CREATE TABLE maintenance_short_body_due("
        "rid INTEGER PRIMARY KEY, version BLOB NOT NULL, due REAL NOT NULL, reason TEXT NOT NULL)",
    _DUE_AT: "CREATE INDEX maintenance_short_body_due_at ON maintenance_short_body_due(due)",
}

_OBJECTS = ((_INVENTORY, "table", INVENTORY_SQL), (_DUE, "table", DUE_SCHEMA[_DUE]),
            (_DUE_AT, "index", DUE_SCHEMA[_DUE_AT]))
_CATALOG_ARGS = tuple(value for obj in _OBJECTS for value in obj)
# 未激活、旧版已激活、当前版已激活。只认这三套完整形状。
_LAYOUTS = (frozenset(), frozenset({_INVENTORY}), frozenset(name for name, _, _ in _OBJECTS))


def projection_layout(conn: sqlite3.Connection) -> frozenset[str] | None:
    # 查找时包含大小写冲突和附属对象；核对时要求原名、类型、SQL 逐字相同。
    # SQL 比较留在 SQLite；不把自定义声明或业务行装入内存。
    rows = conn.execute("""
        WITH known(name,kind,ddl) AS (VALUES (?,?,?), (?,?,?), (?,?,?))
        SELECT s.name, k.kind=s.type AND k.ddl=s.sql FROM main.sqlite_schema AS s
        LEFT JOIN known AS k ON k.name=s.name
        WHERE s.name COLLATE NOCASE IN (SELECT name FROM known)
           OR s.tbl_name COLLATE NOCASE IN (SELECT name FROM known WHERE kind='table')
        """, _CATALOG_ARGS)
    seen = set()
    for name, matches in rows:
        if not matches or name in seen:
            return None
        seen.add(name)
    return next((layout for layout in _LAYOUTS if layout == seen), None)
