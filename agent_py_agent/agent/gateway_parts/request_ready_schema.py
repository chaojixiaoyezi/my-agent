"""活动与就绪请求共用的本地索引文件及就绪表迁移。"""

import sqlite3
import time
from pathlib import Path
from typing import Literal

# 以原 requests 主键作迁移边界，每次写锁最多拷贝这一页。新写入由同库触发器同步。
_BACKOFF_MIGRATION_PAGE_ROWS = 256
_BACKOFF_PROJECTION_COLUMNS = (
    "name", "stamp", "due", "rank", "queued", "dirty", "backoff_key", "retry_deadline",
    "backoff_revision", "revision",
)
ReadyBackoffSource = Literal["requests", "ready_backoff_rows"]
ReadyBackoffState = Literal["legacy", "building", "requests", "ready_backoff_rows"]
READY_INDEX_FILENAME = "request-ready.sqlite3"


def ready_index_database(inbox: Path) -> Path:
    return inbox.parent.parent / READY_INDEX_FILENAME


def ready_backoff_state(db: sqlite3.Connection) -> ReadyBackoffState:
    """标记与索引一同生效，未覆盖的旧库继续按原 v3 路径读取。"""
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ready_schema_ext'"
    ).fetchone() is None:
        return "legacy"
    markers = {name for name, in db.execute(
        "SELECT name FROM ready_schema_ext WHERE name IN ('backoff_v2','backoff_v3','backoff_v3_building')"
    )}
    if "backoff_v3" in markers:
        return "ready_backoff_rows"
    if "backoff_v2" in markers:
        return "requests"
    return "building" if "backoff_v3_building" in markers else "legacy"


def has_backoff_extension(db: sqlite3.Connection) -> bool:
    return ready_backoff_state(db) in ("requests", "ready_backoff_rows")


def _ensure_backoff_columns(db: sqlite3.Connection) -> None:
    existing = {row[1] for row in db.execute("PRAGMA table_info(requests)")}
    columns = (
        ("backoff_key", "TEXT NOT NULL DEFAULT ''"),
        ("backoff_generation", "INTEGER NOT NULL DEFAULT 0"),
        ("backoff_deferred", "INTEGER NOT NULL DEFAULT 0"),
        ("retry_deadline", "REAL NOT NULL DEFAULT 0"),
        ("backoff_revision", "TEXT NOT NULL DEFAULT ''"),
    )
    for col_name, col_def in columns:
        if col_name not in existing:
            db.execute(f"ALTER TABLE requests ADD {col_name} {col_def}")


def _create_backoff_indexes(db: sqlite3.Connection, table: ReadyBackoffSource) -> None:
    db.execute(f"""CREATE INDEX IF NOT EXISTS {table}_plain_due
                  ON {table}(due, rank, queued, name)
                  WHERE dirty=0 AND (backoff_key='' OR backoff_revision<>revision)""")
    db.execute(f"""CREATE INDEX IF NOT EXISTS {table}_backoff_route_due
                  ON {table}(backoff_key, due, rank, queued, name)
                  WHERE dirty=0 AND backoff_key<>'' AND backoff_revision=revision""")
    db.execute(f"""CREATE INDEX IF NOT EXISTS {table}_backoff_key
                  ON {table}(backoff_key, retry_deadline, due, name)
                  WHERE dirty=0 AND backoff_key<>'' AND backoff_revision=revision""")
    db.execute(f"""CREATE INDEX IF NOT EXISTS {table}_backoff_deadline
                  ON {table}(retry_deadline, due, rank, queued, name)
                  WHERE dirty=0 AND backoff_key<>'' AND backoff_revision=revision AND retry_deadline>0""")


def _start_backoff_migration(db: sqlite3.Connection) -> None:
    # 先在空表建索引。触发器覆盖游标两侧的新旧版本写入，回填只读同一事务中的当前版本。
    _ensure_backoff_columns(db)
    db.execute("""CREATE TABLE ready_backoff_rows(
        name TEXT PRIMARY KEY, stamp TEXT, due REAL NOT NULL, rank INTEGER NOT NULL,
        queued REAL NOT NULL, dirty INTEGER NOT NULL, backoff_key TEXT NOT NULL,
        retry_deadline REAL NOT NULL, backoff_revision TEXT NOT NULL, revision TEXT NOT NULL
    ) WITHOUT ROWID""")
    _create_backoff_indexes(db, "ready_backoff_rows")
    columns = ", ".join(_BACKOFF_PROJECTION_COLUMNS)
    values = ", ".join(f"new.{column}" for column in _BACKOFF_PROJECTION_COLUMNS)
    updates = ", ".join(f"{column}=excluded.{column}" for column in _BACKOFF_PROJECTION_COLUMNS[1:])
    mirror = f"""INSERT INTO ready_backoff_rows({columns}) VALUES({values})
                 ON CONFLICT(name) DO UPDATE SET {updates};"""
    db.execute(f"CREATE TRIGGER ready_backoff_insert AFTER INSERT ON requests BEGIN {mirror} END")
    db.execute(f"""CREATE TRIGGER ready_backoff_update AFTER UPDATE OF {columns} ON requests BEGIN
        DELETE FROM ready_backoff_rows WHERE name=old.name AND old.name<>new.name;
        {mirror}
    END""")
    db.execute("""CREATE TRIGGER ready_backoff_delete AFTER DELETE ON requests BEGIN
        DELETE FROM ready_backoff_rows WHERE name=old.name;
    END""")
    db.execute("CREATE TABLE ready_backoff_migration(id INTEGER PRIMARY KEY CHECK(id=1), after_name TEXT NOT NULL)")
    db.execute("INSERT INTO ready_backoff_migration VALUES(1, '')")
    db.execute("CREATE TABLE IF NOT EXISTS ready_schema_ext(name TEXT PRIMARY KEY)")
    db.execute("INSERT INTO ready_schema_ext VALUES('backoff_v3_building')")


def advance_backoff_migration(db: sqlite3.Connection) -> bool:
    """推进一页，游标和复制数据同事务提交；返回是否还有下一页。"""
    if ready_backoff_state(db) != "building":
        return False
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    if ready_backoff_state(db) != "building":
        return False
    after_name, = db.execute("SELECT after_name FROM ready_backoff_migration WHERE id=1").fetchone()
    names = db.execute("SELECT name FROM requests WHERE name>? ORDER BY name LIMIT ?",
                       (after_name, _BACKOFF_MIGRATION_PAGE_ROWS)).fetchall()
    if names:
        through_name = names[-1][0]
        columns = ", ".join(_BACKOFF_PROJECTION_COLUMNS)
        db.execute(f"""INSERT OR IGNORE INTO ready_backoff_rows({columns})
                       SELECT {columns} FROM requests WHERE name>? AND name<=?""", (after_name, through_name))
        db.execute("UPDATE ready_backoff_migration SET after_name=? WHERE id=1", (through_name,))
    if len(names) == _BACKOFF_MIGRATION_PAGE_ROWS:
        return True
    db.execute("UPDATE ready_schema_ext SET name='backoff_v3' WHERE name='backoff_v3_building'")
    db.execute("DROP TABLE ready_backoff_migration")
    return False


def _initialize_managed_coverage(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS ready_managed_coverage(
        id INTEGER PRIMARY KEY CHECK(id=1), stamp TEXT NOT NULL, expires_at REAL NOT NULL)""")


def initialize_ready_index(db: sqlite3.Connection) -> None:
    db.execute("PRAGMA journal_size_limit=1048576")
    version, = db.execute("PRAGMA user_version").fetchone()
    if version == 3:
        _initialize_managed_coverage(db)
        if ready_backoff_state(db) != "legacy":
            return
        db.execute("BEGIN IMMEDIATE")
        if ready_backoff_state(db) == "legacy":
            _start_backoff_migration(db)
        return
    if version in (1, 2):
        db.execute("BEGIN IMMEDIATE")
        if version == 1:
            db.execute("ALTER TABLE requests ADD pin_thread TEXT NOT NULL DEFAULT ''")
            db.execute("ALTER TABLE requests ADD pin_attempt TEXT NOT NULL DEFAULT ''")
            db.execute("ALTER TABLE requests ADD pin_epoch TEXT NOT NULL DEFAULT '0'")
        db.execute("ALTER TABLE requests ADD history_wait INTEGER")
        db.execute("CREATE INDEX IF NOT EXISTS requests_history_wait ON requests(name) WHERE dirty=0 AND history_wait=1")
        _start_backoff_migration(db)
        db.execute("PRAGMA user_version=3")
        _initialize_managed_coverage(db)
        return
    if version != 0:
        raise ValueError(f"unsupported Gateway ready schema version {version}")
    db.execute("PRAGMA auto_vacuum=INCREMENTAL")
    # Python 的 SQLite 在首条 DML 前不会自动开启事务；首次建表和版本发布需要一起提交。
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    db.execute("""CREATE TABLE IF NOT EXISTS requests(
        name TEXT PRIMARY KEY, stamp TEXT, due REAL NOT NULL DEFAULT 0,
        rank INTEGER NOT NULL DEFAULT 1, queued REAL NOT NULL DEFAULT 0,
        conversation TEXT NOT NULL DEFAULT '', pin INTEGER NOT NULL DEFAULT 0,
        pin_thread TEXT NOT NULL DEFAULT '', pin_attempt TEXT NOT NULL DEFAULT '',
        pin_epoch TEXT NOT NULL DEFAULT '0',
        owner TEXT NOT NULL DEFAULT '',
        revision TEXT NOT NULL, dirty INTEGER NOT NULL DEFAULT 1, history_wait INTEGER,
        backoff_key TEXT NOT NULL DEFAULT '', backoff_generation INTEGER NOT NULL DEFAULT 0,
        backoff_deferred INTEGER NOT NULL DEFAULT 0, retry_deadline REAL NOT NULL DEFAULT 0,
        backoff_revision TEXT NOT NULL DEFAULT '')""")
    db.execute("CREATE INDEX IF NOT EXISTS requests_due ON requests(due, rank, queued, name) WHERE dirty=0")
    db.execute("""CREATE INDEX IF NOT EXISTS requests_conversation_pin
                  ON requests(conversation, rank, queued, name) WHERE dirty=0 AND pin=1""")
    db.execute("CREATE INDEX IF NOT EXISTS requests_dirty ON requests(name) WHERE dirty=1")
    db.execute("""CREATE INDEX IF NOT EXISTS requests_owner_due
                  ON requests(owner, rank, due, queued, name) WHERE dirty=0""")
    db.execute("""CREATE TABLE IF NOT EXISTS owner_heads(
        owner TEXT NOT NULL, rank INTEGER NOT NULL, name TEXT NOT NULL,
        due REAL NOT NULL, queued REAL NOT NULL, PRIMARY KEY(owner, rank))""")
    db.execute("""CREATE INDEX IF NOT EXISTS owner_heads_due
                  ON owner_heads(due, rank, queued, name)""")
    db.execute("""CREATE INDEX IF NOT EXISTS owner_heads_priority
                  ON owner_heads(rank, due, queued, name)""")
    db.execute("""CREATE TABLE IF NOT EXISTS sweep(
        id INTEGER PRIMARY KEY CHECK(id=1), stamp TEXT NOT NULL, cookie TEXT NOT NULL, complete INTEGER NOT NULL)""")
    db.execute("INSERT OR IGNORE INTO sweep VALUES(1, '', '', 0)")
    db.execute("""CREATE TABLE IF NOT EXISTS audit(
        id INTEGER PRIMARY KEY CHECK(id=1), name TEXT NOT NULL, next_at REAL NOT NULL,
        dirty_after TEXT NOT NULL)""")
    db.execute("INSERT OR IGNORE INTO audit VALUES(1, '', ?, '')", (time.time() + 30,))
    _initialize_managed_coverage(db)
    db.execute("CREATE INDEX IF NOT EXISTS requests_history_wait ON requests(name) WHERE dirty=0 AND history_wait=1")
    _ensure_backoff_columns(db)
    _create_backoff_indexes(db, "requests")
    db.execute("CREATE TABLE IF NOT EXISTS ready_schema_ext(name TEXT PRIMARY KEY)")
    db.execute("INSERT OR IGNORE INTO ready_schema_ext(name) VALUES('backoff_v2')")
    db.execute("PRAGMA user_version=3")
