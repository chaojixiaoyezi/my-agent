"""存储后端抽象(Tier 0.1 企业规模化):SQLAlchemy Core,同一仓储代码跑 SQLite(本地/开发
默认)或 PostgreSQL(10k–100k 并发规模),零代码改。

借库取舍(用户原则"能自建就自建、不能的才借库" + "稳定性第一"):多 dialect 差异(自增/参数
风格/UPSERT/事务行为)难以自建得稳,SQLAlchemy Core 自动处理、且 参考实现 已生产验证 → 正当借库,
设为可选 `scale` extra(不装则用现有 raw-sqlite3 local_storage,本模块不影响现状)。

存储层并发和连接生命周期约束：
- SQLite 写事务发 ``BEGIN IMMEDIATE``:起步即拿写锁,避免 WAL 下"先读后写"升级写锁时快照陈旧
  → SQLite 不等 busy_timeout 直接 "database is locked" 崩。
- ``busy_timeout`` **最先**设:WAL 切换要排他锁,若另一连接持锁而 timeout 还是 0 → connect 钩子里直接崩、实例起不来。
- WAL 切换对并发首启的瞬时锁竞争做小退避重试。

约束:仓储代码须用 SQLAlchemy Core 构造,**不写 dialect 专有 SQL 串**,才能两端通跑。
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cache, partial
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection, Engine

# SQLAlchemy 只在构造 StorageBackend(PostgreSQL/规模路径)时才导入：默认 Gateway/TUI/子进程只用 ensure_sqlite_wal，
# 不应为此常驻约 10 MB 的 SQLAlchemy 模块对象。不装 SQLAlchemy 也能 import 本模块(构造时才报错)。
_HAS_SQLALCHEMY = find_spec("sqlalchemy") is not None


def sqlite_url(path: str | Path) -> str:
    return f"sqlite+pysqlite:///{path}"


def _require_sqlalchemy() -> None:
    if not _HAS_SQLALCHEMY:
        raise RuntimeError(
            "存储后端抽象(PostgreSQL/规模路径)需 SQLAlchemy:pip install 'my-agent[scale]'"
            "(stdlib 无 dialect 抽象、不能自建得稳)"
        )


# 单个数据库允许借出的普通 PostgreSQL 连接数。
POSTGRES_CONNECTIONS_PER_DB_COUNT = 30
# 进程内普通 PostgreSQL 连接可借出的总数量。
POSTGRES_CONNECTIONS_PER_PROCESS_COUNT = 96
# 为单个 PostgreSQL 数据库的保留车道预留的连接数。
POSTGRES_RESERVED_CONNECTIONS_PER_DB_COUNT = 2
# 进程级 PostgreSQL 保留车道连接总额度。
POSTGRES_RESERVED_CONNECTIONS_PER_PROCESS_COUNT = 8
# 向 PostgreSQL 连接池请求容量使用的等待时间。
POSTGRES_POOL_TIMEOUT_SECONDS = 0


@cache
def _capacity_queue_pool():
    from sqlalchemy.exc import TimeoutError
    from sqlalchemy.pool import QueuePool
    from sqlalchemy.util.queue import Empty

    from .runtime_db.recovery_guard import RuntimeDatabaseDeferred

    class CapacityQueuePool(QueuePool):
        def _do_get(self):
            try:
                return super()._do_get()
            except TimeoutError as error:
                backend = "postgres" if self._dialect.name == "postgresql" else "sqlite"
                raise RuntimeDatabaseDeferred(backend + "_pool_capacity") from error

        def retire_idle_candidate(self, expired, closed, deadline):
            # 返回未到期记录时仍持 QueuePool 队列锁，避免并发填满空位而触发意外关闭。
            queue = self._pool
            if not queue.mutex.acquire(blocking=False):
                return 0
            try:
                if time.monotonic() >= deadline:
                    return 0
                try:
                    owner = queue.get(False)
                except Empty:
                    return 0
                connection = owner.dbapi_connection
                if connection is not None and not expired(connection):
                    queue.put(owner, False)
                    return 0
            finally:
                queue.mutex.release()
            try:
                owner.close()
            finally:
                self._dec_overflow()
            return int(connection is not None and closed(connection))

        def retire_idle_records(self, expired, closed):
            retired = 0
            # 原 QueuePool 队列取出即归本轮独占，不能关闭 checked-out record。
            for _ in range(self.checkedin()):
                try:
                    owner = self._pool.get(False)
                except Empty:
                    break
                connection = owner.dbapi_connection
                if connection is not None and not expired(connection):
                    self._return_conn(owner)
                    continue
                try:
                    owner.close()
                finally:
                    self._dec_overflow()
                if connection is not None and closed(connection):
                    retired += 1
            return retired

    return CapacityQueuePool


@dataclass
class _PhysicalConnection:
    connection: Any
    capacity: Any
    owner: Any = None
    idle_since: float | None = None
    closing: bool = False


def _postgres_database(url):
    # Pool accounting names the configured server/database; credentials and driver aliases don't split it.
    host = url.query.get("host", url.host or "")
    if isinstance(host, str):
        host = os.path.realpath(host) if host.startswith("/") else host.lower()
    port = str(url.query.get("port", url.port or 5432))
    return host, port, url.database or url.username or ""


class _SqlAlchemyCapacity:
    """在 DBAPI 创建和关闭处计量，inspect/create_all 也走同一 engine。"""

    def __init__(self, engine, ordinary_limit):
        from .io.sqlite_pool import register_connection_pool

        self.engine = weakref.ref(engine)
        self.pid = os.getpid()
        self.backend = "postgres" if engine.dialect.name == "postgresql" else "sqlite"
        self.memory = self.backend == "sqlite" and engine.url.database in (None, "", ":memory:")
        self.database = (_postgres_database(engine.url) if self.backend == "postgres"
                         else Path(engine.url.database).absolute() if not self.memory else Path(f":memory:{id(engine)}"))
        self.name = hashlib.sha256(repr(self.database).encode()).hexdigest()[:16]
        self.ordinary_limit = ordinary_limit
        self.lock = threading.RLock()
        self.records = {}
        self._idle_count = 0
        self.close = engine.dialect.do_close
        self.terminate = engine.dialect.do_terminate
        engine.dialect.do_close = self._close
        engine.dialect.do_terminate = self._terminate
        register_connection_pool(self)

    def _reserve(self):
        from .io.sqlite_pool import (
            capacity_class,
            reserve_connection,
            reserve_sqlite_connection,
            sqlite_capacity_class,
        )

        if self.memory:
            with sqlite_capacity_class("ordinary"):
                return reserve_sqlite_connection(self.database, fds=0)
        if self.backend == "sqlite":
            return reserve_sqlite_connection(self.database)
        ordinary = capacity_class() == "ordinary"
        return reserve_connection(
            "postgres", self.database, fds=1, source=self,
            db_limit=POSTGRES_CONNECTIONS_PER_DB_COUNT if ordinary else POSTGRES_RESERVED_CONNECTIONS_PER_DB_COUNT,
            process_limit=(POSTGRES_CONNECTIONS_PER_PROCESS_COUNT if ordinary
                           else POSTGRES_RESERVED_CONNECTIONS_PER_PROCESS_COUNT),
            source_limit=self.ordinary_limit if ordinary else POSTGRES_RESERVED_CONNECTIONS_PER_DB_COUNT,
        )

    def open(self, dialect, owner, args, kwargs):
        from .io.sqlite_pool import defer_collected_release, retain_connection_pool

        if self.pid != os.getpid():
            from .runtime_db.recovery_guard import RuntimeDatabaseDeferred

            raise RuntimeDatabaseDeferred("inherited_storage_engine")
        capacity = self._reserve()
        try:
            connection = dialect.connect(*args, **kwargs)
        except BaseException:
            capacity.release()
            raise
        capacity.opened()
        identity = id(connection)
        record = _PhysicalConnection(connection, capacity)
        # S3 复审 D-P1-1：属主被回收时的回调可能落在正持账本锁的线程里；只排队，由下一次预约在锁外关闭并归还额度。
        record.owner = weakref.ref(owner, lambda _ref: defer_collected_release(partial(self._close_unowned, identity)))
        with self.lock:
            self.records[identity] = record
            retain_connection_pool(self, active=True)
            self._publish_budget_locked()
        return connection

    def checkout(self, connection, _owner, _proxy):
        from sqlalchemy.exc import DisconnectionError

        if self.pid != os.getpid():
            raise DisconnectionError("inherited storage engine requires a new backend")
        with self.lock:
            record = self.records.get(id(connection))
            if record is not None and record.idle_since is not None:
                record.idle_since = None
                self._idle_count -= 1
                self._publish_budget_locked()

    def checkin(self, connection, owner):
        from .io.sqlite_pool import (
            SQLITE_POOL_IDLE_TIMEOUT_SECONDS,
            schedule_external_pool_retirement,
        )

        if self.pid != os.getpid():
            return
        with self.lock:
            record = self.records.get(id(connection))
            if record is None:
                return
            close_reserved = record.capacity.lane != "ordinary" and not self.memory
            if not close_reserved:
                if record.idle_since is None:
                    self._idle_count += 1
                record.idle_since = time.monotonic()
                self._publish_budget_locked()
        if close_reserved:
            # 预留连接不留给普通 checkout 复用。
            owner.invalidate()
        elif not self.memory:
            schedule_external_pool_retirement(record.idle_since + SQLITE_POOL_IDLE_TIMEOUT_SECONDS)

    def detach(self, connection, _owner):
        if self.pid != os.getpid():
            return
        with self.lock:
            record = self.records.get(id(connection))
            if record is not None:
                record.owner = None

    def _close_unowned(self, identity):
        if self.pid != os.getpid():
            return
        with self.lock:
            record = self.records.get(identity)
        if record is not None:
            self._close(record.connection)

    def _end(self, connection, action):
        from .io.sqlite_pool import retain_connection_pool

        if self.pid != os.getpid():
            return  # 子进程不得经继承的 PG 句柄发 CLOSE/终止父 socket。
        identity = id(connection)
        with self.lock:
            record = self.records.get(identity)
            nested = record is not None and record.closing
            if record is not None:
                record.closing = True
        if nested:
            return action(connection)  # Dialect.do_terminate 可能委托原 do_close。
        try:
            action(connection)
        except BaseException:
            if record is not None:
                with self.lock:
                    record.closing = False
            raise
        if record is not None:
            with self.lock:
                if self.records.pop(identity, None) is record:
                    if record.idle_since is not None:
                        self._idle_count -= 1
                    self._publish_budget_locked()
                    record.capacity.release()
                    retain_connection_pool(self, active=bool(self.records))

    def _close(self, connection):
        self._end(connection, self.close)

    def _terminate(self, connection):
        self._end(connection, self.terminate)

    def _publish_budget_locked(self):
        from .io.sqlite_pool import note_engine_budget

        note_engine_budget(self, self.budget_snapshot() if self.records else None)

    def budget_snapshot(self):
        with self.lock:
            idle = self._idle_count
            return {"backend": self.backend, "database": self.name, "in_use": len(self.records) - idle,
                    "idle": idle, "ordinary_limit": self.ordinary_limit}

    def next_idle_deadline(self):
        from .io.sqlite_pool import SQLITE_POOL_IDLE_TIMEOUT_SECONDS

        if self.memory:
            return None
        with self.lock:
            oldest = min((item.idle_since for item in self.records.values() if item.idle_since is not None), default=None)
        return None if oldest is None else oldest + SQLITE_POOL_IDLE_TIMEOUT_SECONDS

    def retire_idle_candidate(self, now, deadline):
        from .io.sqlite_pool import SQLITE_POOL_IDLE_TIMEOUT_SECONDS

        engine = self.engine()
        if self.memory or engine is None:
            return 0

        def expired(connection):
            if not self.lock.acquire(blocking=False):
                return False
            try:
                record = self.records.get(id(connection))
                return (record is not None and not record.closing and record.idle_since is not None
                        and now - record.idle_since >= SQLITE_POOL_IDLE_TIMEOUT_SECONDS)
            finally:
                self.lock.release()

        def closed(connection):
            with self.lock:
                return id(connection) not in self.records

        return engine.pool.retire_idle_candidate(expired, closed, deadline)

    def retire_idle(self, now):
        deadline = self.next_idle_deadline()
        engine = self.engine()
        if engine is None or deadline is None or deadline > now:
            return 0

        def expired(connection):
            from .io.sqlite_pool import SQLITE_POOL_IDLE_TIMEOUT_SECONDS

            with self.lock:
                record = self.records.get(id(connection))
                return bool(record is not None and record.idle_since is not None
                            and now - record.idle_since >= SQLITE_POOL_IDLE_TIMEOUT_SECONDS)

        def closed(connection):
            with self.lock:
                return id(connection) not in self.records

        return engine.pool.retire_idle_records(expired, closed)

class StorageBackend:
    """一个 SQLAlchemy engine + 连接/事务助手。SQLite=本地默认,PostgreSQL=规模(同代码)。

    用法::

        db = StorageBackend.for_path(home / "store.db")      # SQLite
        db = StorageBackend("postgresql+psycopg://host/db")   # PostgreSQL(规模)
        with db.begin() as conn:    # 写事务(SQLite 自动 BEGIN IMMEDIATE)
            conn.execute(text("INSERT ..."), {...})
        with db.connect() as conn:  # 只读(SQLite WAL 快照不被写者阻塞)
            conn.execute(text("SELECT ..."))
    """

    def __init__(self, url: str, *, echo: bool = False, pool_size: int = 10, max_overflow: int = 20) -> None:
        _require_sqlalchemy()
        from sqlalchemy import create_engine, event

        self.url = url
        kwargs: dict[str, Any] = {"echo": echo, "connect_args": {}}
        ordinary_limit = max(1, pool_size + max(0, max_overflow))
        if url.startswith("sqlite"):
            # Gateway 多线程(web/IM worker)共享;sqlite3 默认拒绝跨线程,故关掉该检查 + 给等待窗。
            kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
            if ":memory:" in url:
                # :memory: 默认每连接一个独立空 db(多线程各看各的)→ 用 StaticPool 单连接共享,
                # 一个逻辑库跨线程/连接持久(否则 ASGI handler 线程看不到建好的表)。
                from sqlalchemy.pool import StaticPool

                kwargs["poolclass"] = StaticPool
            else:
                kwargs["poolclass"] = _capacity_queue_pool()
        else:
            # PG 连接池调优(研究发现 参考实现 `db.py` 零调优、默认仅 5+10,撑不住 10k-100k):每实例池 +
            # 溢出 + pre_ping 预检活连接(防 PgBouncer/PG 掐死的陈连接复用直接报错)。前面再放 PgBouncer。
            ordinary_limit = min(ordinary_limit, POSTGRES_CONNECTIONS_PER_DB_COUNT)
            retained = min(max(1, pool_size), ordinary_limit)
            reserve = 2 * POSTGRES_RESERVED_CONNECTIONS_PER_DB_COUNT
            kwargs.update(pool_size=retained, max_overflow=ordinary_limit - retained + reserve, pool_pre_ping=True,
                          pool_timeout=POSTGRES_POOL_TIMEOUT_SECONDS,
                          **({"poolclass": _capacity_queue_pool()} if url.startswith("postgresql") else {}))
        self.engine: Engine = create_engine(url, **kwargs)
        if self.is_sqlite or self.is_postgres:
            capacity = _SqlAlchemyCapacity(self.engine, ordinary_limit)
            event.listen(self.engine, "do_connect", capacity.open)
            event.listen(self.engine, "checkout", capacity.checkout)
            event.listen(self.engine, "checkin", capacity.checkin)
            event.listen(self.engine, "detach", capacity.detach)
        if self.is_sqlite:
            event.listen(self.engine, "connect", _sqlite_on_connect)
            event.listen(self.engine, "begin", _sqlite_emit_begin)

    @classmethod
    def for_path(cls, path: str | Path) -> StorageBackend:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        return cls(sqlite_url(path))

    @classmethod
    def in_memory(cls) -> StorageBackend:
        return cls("sqlite+pysqlite:///:memory:")

    @property
    def dialect(self) -> str:
        return self.engine.dialect.name

    @property
    def is_sqlite(self) -> bool:
        return self.engine.dialect.name == "sqlite"

    @property
    def is_postgres(self) -> bool:
        return self.engine.dialect.name == "postgresql"

    @contextmanager
    def connect(self) -> Iterator[Connection]:
        with self.engine.connect() as conn:
            yield conn

    @contextmanager
    def begin(self) -> Iterator[Connection]:
        """写事务。SQLite 上发 BEGIN IMMEDIATE(起步拿写锁,杜绝 WAL 下升级锁失败崩)。"""
        conn = self.engine.connect()
        conn.info["write_txn"] = True
        try:
            with conn.begin():
                yield conn
        finally:
            conn.info.pop("write_txn", None)  # info 随连接进池复用,必清,否则后续读连接被误升级
            conn.close()

    def scalar(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        with self.engine.connect() as conn:
            from sqlalchemy import text

            return conn.execute(text(sql), params or {}).scalar()

    def dispose(self) -> None:
        self.engine.dispose()


def _sqlite_on_connect(dbapi_connection: Any, _record: Any) -> None:
    dbapi_connection.isolation_level = None  # 关 pysqlite 自发 BEGIN,交 SQLAlchemy 控事务(迁移可事务化 DDL)
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA busy_timeout=30000")  # 必须最先设(见模块 docstring)
        ensure_sqlite_wal(cursor)
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA synchronous=NORMAL")
    finally:
        cursor.close()


def _try_wal_once(cursor: Any) -> bool:
    """切一次 WAL,成功(库头已是 wal)返回 True。"""
    row = cursor.execute("PRAGMA journal_mode=WAL").fetchone()
    return bool(row and str(row[0]).lower() == "wal")


def ensure_sqlite_wal(cursor: Any) -> None:
    """Enable WAL while tolerating concurrent first-open lock contention."""

    last_exc: Exception | None = None
    for attempt in range(8):
        try:
            ok = _try_wal_once(cursor)
        except Exception as exc:  # SQLITE_BUSY 等瞬时锁竞争 → 退避重试
            last_exc = exc
            ok = False
        if ok:
            return
        time.sleep(0.02 * (attempt + 1))
    if last_exc is not None:
        raise last_exc


def _sqlite_emit_begin(conn: Any) -> None:
    conn.exec_driver_sql("BEGIN IMMEDIATE" if conn.info.get("write_txn") else "BEGIN")
