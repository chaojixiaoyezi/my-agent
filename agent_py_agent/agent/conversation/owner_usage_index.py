"""所有者用量账的可丢弃 SQLite 投影。"""

from __future__ import annotations

import sqlite3
import uuid
from contextlib import contextmanager
from pathlib import Path

from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES
from .session_list_index import _projection_ddl_current, _remember_projection_ddl

# 每条用量投影连接的 SQLite 页缓存预算。
OWNER_USAGE_CACHE_BYTES = 2048 * 1024

OWNER_USAGE_DB_NAME = ".owner-usage-index.sqlite3"
_LEGACY_SUFFIX = "-usage.sqlite3"
_TOTAL_TABLES = ("totals", "active_totals", "carried_totals")
_DIAGNOSTIC_TABLES = ("diagnostics", "active_diagnostics", "carried_diagnostics")
THREAD_PROJECTION_TABLES = ("thread_meta", "events", "archives", *_TOTAL_TABLES, *_DIAGNOSTIC_TABLES)


# 函数用途: 将活动账本或用量目录映射到唯一的所有者投影。
def owner_usage_db_path(source_or_dir: Path) -> Path:
    path = Path(source_or_dir)
    directory = path.parent if path.suffix == ".jsonl" else path
    return directory / OWNER_USAGE_DB_NAME


# 函数用途: 解析历史每线程投影的原路径。
def legacy_thread_usage_db_path(source: Path) -> Path:
    return source.parent / f".{source.stem}{_LEGACY_SUFFIX}"


# 函数用途: 在同一个短写事务内提交数字、去重位置及覆盖游标。
@contextmanager
def usage_write_transaction(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


# LLM: 新文件先设置增量回收再建表；只缓存已经提交、inode 和 schema_version 都相符的 DDL。
# 函数用途: 初始化所有者库并设置各连接自己的 SQLite 参数。
def ensure_owner_usage_schema(conn: sqlite3.Connection) -> None:
    path = Path(conn.execute("PRAGMA database_list").fetchone()[2])
    info = path.lstat() if path.name else None
    key = (str(path), info.st_dev, info.st_ino, "owner_usage") if info is not None else None
    version = conn.execute("PRAGMA schema_version").fetchone()[0]
    if not _projection_ddl_current(key, version):
        if version == 0:
            conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        with usage_write_transaction(conn):
            conn.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS thread_meta(thread_id TEXT NOT NULL,key TEXT NOT NULL,"
                         "value TEXT NOT NULL,PRIMARY KEY(thread_id,key))")
            conn.execute("CREATE TABLE IF NOT EXISTS events(thread_id TEXT NOT NULL,id TEXT NOT NULL,offset INTEGER,"
                         "length INTEGER,digest TEXT,file TEXT NOT NULL DEFAULT '',created_at REAL,PRIMARY KEY(thread_id,id))")
            conn.execute("CREATE INDEX IF NOT EXISTS events_thread_source ON events(thread_id,file)")
            conn.execute("CREATE INDEX IF NOT EXISTS events_thread_time ON events(thread_id,created_at,id)")
            conn.execute("CREATE INDEX IF NOT EXISTS events_thread_time_missing ON events(thread_id,id) WHERE created_at IS NULL")
            for table in _TOTAL_TABLES:
                conn.execute(f"CREATE TABLE IF NOT EXISTS {table}(thread_id TEXT NOT NULL,scope TEXT NOT NULL,"
                             "calls TEXT,count INTEGER,known INTEGER,PRIMARY KEY(thread_id,scope))")
            for table in _DIAGNOSTIC_TABLES:
                conn.execute(f"CREATE TABLE IF NOT EXISTS {table}(thread_id TEXT NOT NULL,key TEXT NOT NULL,"
                             "count INTEGER,PRIMARY KEY(thread_id,key))")
            conn.execute("CREATE TABLE IF NOT EXISTS archives(thread_id TEXT NOT NULL,file TEXT NOT NULL,"
                         "offset INTEGER,size INTEGER,complete INTEGER,sha256 TEXT,PRIMARY KEY(thread_id,file))")
            # Q-07：旧库补封存段摘要列；已有映射没有摘要，冷播种时按未核验处理。
            if "sha256" not in {row[1] for row in conn.execute("PRAGMA table_info(archives)")}:
                conn.execute("ALTER TABLE archives ADD COLUMN sha256 TEXT")
            conn.execute("CREATE INDEX IF NOT EXISTS archives_thread_work ON archives(thread_id,complete,file)")
            conn.execute("CREATE TABLE IF NOT EXISTS legacy_retirements(thread_id TEXT PRIMARY KEY,legacy_name TEXT NOT NULL,"
                         "status TEXT NOT NULL,event_count INTEGER NOT NULL,verified_at REAL NOT NULL,files TEXT NOT NULL)")
            conn.execute("INSERT OR IGNORE INTO meta VALUES ('schema_version','owner_usage.v1')")
            conn.execute("INSERT OR IGNORE INTO meta VALUES ('owner_db_id',?)", (uuid.uuid4().hex,))
            version = conn.execute("PRAGMA schema_version").fetchone()[0]
        _remember_projection_ddl(key, version)
    if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
        if conn.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise sqlite3.OperationalError("owner usage projection could not enable WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute(f"PRAGMA journal_size_limit={SQLITE_JOURNAL_SIZE_LIMIT_BYTES}")
    conn.execute(f"PRAGMA cache_size=-{OWNER_USAGE_CACHE_BYTES // 1024}")
