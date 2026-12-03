"""活动与就绪请求共用的本地索引文件及就绪表迁移。"""

import sqlite3
import time
from pathlib import Path


def ready_index_database(inbox: Path) -> Path:
    return inbox.parent.parent / "request-ready.sqlite3"


def has_backoff_extension(db: sqlite3.Connection) -> bool:
    """只读探测增量退避列与索引扩展是否已就绪；保持 user_version=3 以兼容旧版回滚。"""
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ready_schema_ext'"
    ).fetchone() is None:
        return False
    return db.execute(
        "SELECT 1 FROM ready_schema_ext WHERE name='backoff_v2'"
    ).fetchone() is not None


def _install_backoff_extension_unlocked(db: sqlite3.Connection) -> None:
    """在已开启的写事务内幂等补齐增量退避列、rev 校验列与有界局部索引。"""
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
    db.execute("DROP INDEX IF EXISTS requests_backoff_key")
    db.execute("""CREATE INDEX IF NOT EXISTS requests_plain_due
                  ON requests(due, rank, queued, name)
                  WHERE dirty=0 AND (backoff_key='' OR backoff_revision<>revision)""")
    db.execute("""CREATE INDEX IF NOT EXISTS requests_backoff_route_due
                  ON requests(backoff_key, due, rank, queued, name)
                  WHERE dirty=0 AND backoff_key<>'' AND backoff_revision=revision""")
    db.execute("""CREATE INDEX IF NOT EXISTS requests_backoff_key
                  ON requests(backoff_key, retry_deadline, due, name)
                  WHERE dirty=0 AND backoff_key<>'' AND backoff_revision=revision""")
    db.execute("""CREATE INDEX IF NOT EXISTS requests_backoff_deadline
                  ON requests(retry_deadline, due, rank, queued, name)
                  WHERE dirty=0 AND backoff_key<>'' AND backoff_revision=revision AND retry_deadline>0""")
    db.execute("CREATE TABLE IF NOT EXISTS ready_schema_ext(name TEXT PRIMARY KEY)")
    db.execute("INSERT OR IGNORE INTO ready_schema_ext(name) VALUES('backoff_v2')")


def initialize_ready_index(db: sqlite3.Connection) -> None:
    db.execute("PRAGMA journal_size_limit=1048576")
    version, = db.execute("PRAGMA user_version").fetchone()
    if version == 3:
        if has_backoff_extension(db):
            return
        db.execute("BEGIN IMMEDIATE")
        _install_backoff_extension_unlocked(db)
        return
    if version in (1, 2):
        db.execute("BEGIN IMMEDIATE")
        if version == 1:
            db.execute("ALTER TABLE requests ADD pin_thread TEXT NOT NULL DEFAULT ''")
            db.execute("ALTER TABLE requests ADD pin_attempt TEXT NOT NULL DEFAULT ''")
            db.execute("ALTER TABLE requests ADD pin_epoch TEXT NOT NULL DEFAULT '0'")
        db.execute("ALTER TABLE requests ADD history_wait INTEGER")
        db.execute("CREATE INDEX IF NOT EXISTS requests_history_wait ON requests(name) WHERE dirty=0 AND history_wait=1")
        _install_backoff_extension_unlocked(db)
        db.execute("PRAGMA user_version=3")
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
    db.execute("CREATE INDEX IF NOT EXISTS requests_history_wait ON requests(name) WHERE dirty=0 AND history_wait=1")
    _install_backoff_extension_unlocked(db)
    db.execute("PRAGMA user_version=3")
