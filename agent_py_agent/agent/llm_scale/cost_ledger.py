"""本地估算成本观测。租户/UTC 日聚合可以持久化，run 明细仅保留近期数据。"""

from __future__ import annotations

import logging
import math
import sqlite3
import sys
import threading
import time
from collections import OrderedDict
from contextlib import ExitStack, contextmanager
from datetime import date, datetime, timezone
from functools import lru_cache
from pathlib import Path

from ..observability.metrics import record_cost_accounting_issue

# 模型费用账本对可跟踪运行数量的默认上限。
_MAX_RUN_COUNT = 10_000
# 模型费用账本对可跟踪租户数量的默认上限。
_MAX_TENANT_COUNT = 5_000
# 模型费用账本可积存的待写租户与日期分组数。
_MAX_PENDING_DAYS = 5_000
# 待写租户与日期分组数达到此阈值时唤醒模型费用账本的写者。
_BATCH_READY_DAYS = 256
# 模型费用账本积攒稀疏批次时等待后续写入的时间。
_BATCH_DELAY_SECONDS = 0.015
# S4-1：写者写完一批后常驻等新记录，空闲这么久才退出（原先队列一空就退出，负载下每秒新建约 2 个写者线程）。
_WRITER_IDLE_SECONDS = 30.0
# 解释器关停时（在等待非守护线程之前）置位：常驻写者不再空等，写完已排队的记录即退出，不拖住进程退出。
_WRITERS_STOP = threading.Event()


# 有常驻写者的账本；写者退出时自行摘除。关停时逐个唤醒。
_LIVE_LEDGERS: set = set()
_LIVE_LEDGERS_LOCK = threading.Lock()


def _stop_writers_at_exit() -> None:
    _WRITERS_STOP.set()
    with _LIVE_LEDGERS_LOCK:
        ledgers = tuple(_LIVE_LEDGERS)
    for ledger in ledgers:
        with ledger._condition:
            ledger._condition.notify_all()


threading._register_atexit(_stop_writers_at_exit)


def _track_writer(ledger, live: bool) -> None:
    with _LIVE_LEDGERS_LOCK:
        if live:
            _LIVE_LEDGERS.add(ledger)
        else:
            _LIVE_LEDGERS.discard(ledger)


class _CostWriter(threading.Thread):
    """连接和父目录描述符归写者所有。等下一批时既不占写权，也不留读快照。"""

    def __init__(self, ledger: CostLedger) -> None:
        super().__init__(name="local-cost-ledger", daemon=False)
        self.ledger = ledger
        self.opened = None
        self.resources = ExitStack()

    def run(self) -> None:
        try:
            with self.resources:
                self.ledger._write_pending()
                if self.opened is not None:
                    connection, verify = self.opened
                    try:
                        # 空闲退出时若是最后一个连接，让 SQLite 自己收掉日志。
                        if verify():
                            connection.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, False)
                    except (OSError, ValueError, sqlite3.Error) as error:  # keep: 不再动身份不明的日志，已交批次仍在。
                        logging.getLogger(__name__).warning("COST_WAL_RETAINED 批次已提交，请核对费用库及其目录：%s", error)
        finally:
            self.ledger._retire_writer(self)

    def close_database(self) -> None:
        self.opened = None
        self.resources.close()


class CostLedger:
    def __init__(self, *, max_runs: int = _MAX_RUN_COUNT, max_tenants: int = _MAX_TENANT_COUNT,
                 database: Path | None = None) -> None:
        self._tenant_usd: OrderedDict[str, float] = OrderedDict()
        self._run_usd: dict[str, float] = {}
        self._max_runs = max(1, int(max_runs))
        self._max_tenants = max(1, int(max_tenants))
        self._database = database.absolute() if database is not None else None
        self._total = 0.0
        self._tenant_evicted = False
        self._run_evicted = False
        self._persistence_errors = 0
        self._persistence_error = ""
        self._pending: dict[tuple[str, str], float] = {}
        self._pending_records = 0
        self._inflight_records = 0
        self._writer = None
        self._flush_requested = False
        self._started_at = time.time()
        self._lock = threading.Lock()
        self._condition = threading.Condition(self._lock)

    @contextmanager
    def _connect(self):
        writer = self._writer
        if writer is not threading.current_thread():
            with self._open() as (connection, _):
                yield connection
            return
        # 此时尚未写本批。换代后按原入口重新核验目录、旁件及库版本，再交给写入方。
        if writer.opened is not None and not writer.opened[1]():
            writer.close_database()
        if writer.opened is None:
            writer.opened = writer.resources.enter_context(self._open())
        yield writer.opened[0]

    @contextmanager
    def _open(self):
        from ..io.readonly_sqlite import _projection_directory, _regular_identity, _verify_sidefiles
        from ..io.sqlite_pool import open_budgeted_sqlite

        path = self._database
        with _projection_directory(path) as (_, verify):
            identity = _regular_identity(path, require_owner=True)
            _verify_sidefiles(path)
            connection = open_budgeted_sqlite(path, timeout=0.025)
            try:
                verify()
                opened = _regular_identity(path, require_owner=True)
                if opened is None or identity is not None and opened != identity:
                    raise ValueError("cost ledger database changed before write")
                _verify_sidefiles(path)
                connection.execute("PRAGMA journal_size_limit=4194304")
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                if version == 0:
                    connection.execute("PRAGMA auto_vacuum=INCREMENTAL")
                    connection.execute("PRAGMA journal_mode=WAL")
                    with connection:
                        connection.execute("BEGIN IMMEDIATE")
                        connection.execute("CREATE TABLE IF NOT EXISTS cost_totals "
                                           "(tenant TEXT, day TEXT, usd REAL NOT NULL, PRIMARY KEY (tenant, day)) "
                                           "WITHOUT ROWID")
                        connection.execute("PRAGMA user_version=1")
                elif version != 1:
                    raise ValueError("unsupported local cost ledger schema version")
                # 初建同步提交。批次沿用 NORMAL 和 SQLite 原来的自动检查点。
                wal = connection.execute("PRAGMA journal_mode").fetchone() == ("wal",)
                if wal:
                    connection.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
                    connection.execute("PRAGMA synchronous=NORMAL")

                def files():
                    return tuple(_regular_identity(Path(f"{path}{suffix}"), require_owner=True)
                                 for suffix in ("", "-journal", "-wal", "-shm"))

                # 持有 WAL 连接时 SQLite 不会回收这两个旁件。换掉其中任何一个都不能往旧描述符记账。
                pinned = files()[2:] if wal else ()

                def verify_batch() -> bool:
                    verify()
                    main, _, log, shm = files()
                    if main != opened or wal and (log, shm) != pinned:
                        logging.getLogger(__name__).warning("COST_DATABASE_REPLACED 费用库文件已换代，释放旧连接：%s", path)
                        return False
                    if connection.execute("PRAGMA user_version").fetchone()[0] != 1:
                        raise ValueError(f"费用库版本已改变：{path}")
                    return True

                yield connection, verify_batch
            finally:
                connection.close()

    def _persist(self, batch: dict[tuple[str, str], float]) -> None:
        tenants: dict[str, float] = {}
        for (tenant, _day), cost_usd in batch.items():
            tenants[tenant] = tenants.get(tenant, 0.0) + cost_usd
        rows = [(tenant, day, cost) for (tenant, day), cost in batch.items()]
        rows.extend((tenant, "", cost) for tenant, cost in tenants.items())
        rows.append(("", "", sum(tenants.values())))
        with self._connect() as connection, connection:
            # 空日期是租户生命周期累计，空租户/日期是账本总计。所有明细和汇总随同一事务提交。
            connection.executemany(
                "INSERT INTO cost_totals (tenant, day, usd) VALUES (?, ?, ?) "
                "ON CONFLICT (tenant, day) DO UPDATE SET usd=usd+excluded.usd", rows,
            )

    def _write_batch(self, batch: dict[tuple[str, str], float]) -> str:
        try:
            self._persist(batch)
        except (OSError, sqlite3.Error, ValueError, RuntimeError, OverflowError) as error:
            # 失败的批次只记一次缺口。下批按原入口重新打开，绝不重放上一批。
            self._writer.close_database()
            # absent: 只有 SQLite 原生错误有此字段，其余按原异常类型登记批次缺口。
            return getattr(error, "sqlite_errorname", None) or type(error).__name__
        return ""

    def _write_pending(self) -> None:
        stop = _WRITERS_STOP
        while True:
            with self._condition:
                if not self._pending:
                    # 队列已空：先放行 flush 等待者，再常驻等新记录；空闲超时或进程关停才退出。
                    self._condition.notify_all()
                    if stop.is_set() or not self._condition.wait_for(
                            lambda: self._pending or stop.is_set(), timeout=_WRITER_IDLE_SECONDS) or not self._pending:
                        return
                self._condition.wait_for(
                    lambda: self._flush_requested or stop.is_set() or len(self._pending) >= _BATCH_READY_DAYS,
                    timeout=_BATCH_DELAY_SECONDS,
                )
                batch, self._pending = self._pending, {}
                self._inflight_records, self._pending_records = self._pending_records, 0
                self._flush_requested = False
            error_code = self._write_batch(batch)
            with self._condition:
                affected = self._finish_batch_locked(error_code)
            if error_code:
                record_cost_accounting_issue("write_error", affected)

    def _finish_batch_locked(self, error_code: str) -> int:
        affected = self._inflight_records
        if error_code:
            self._persistence_errors += affected
            self._persistence_error = error_code
        self._inflight_records = 0
        self._condition.notify_all()
        return affected

    def _retire_writer(self, writer: _CostWriter) -> None:
        with self._condition:
            if self._writer is not writer:
                return
            self._writer = None
            _track_writer(self, False)
            # 意外退出时在手批次结果未明，只记缺口。关库期间新排入的记录交给下一位写者。
            affected = self._finish_batch_locked(type(sys.exception()).__name__) if self._inflight_records else 0
            if self._pending:
                self._start_writer_locked()
        if affected:
            record_cost_accounting_issue("write_error", affected)

    def _enqueue_cost_locked(self, key: tuple[str, str], cost_usd: float) -> None:
        if key not in self._pending and len(self._pending) >= _MAX_PENDING_DAYS:
            self._persistence_errors += 1
            self._persistence_error = "COST_BATCH_CAPACITY"
            record_cost_accounting_issue("batch_capacity")
            return
        first = not self._pending
        self._pending[key] = self._pending.get(key, 0.0) + cost_usd
        self._pending_records += 1
        if self._writer is None:
            self._start_writer_locked()
        if first or len(self._pending) >= _BATCH_READY_DAYS:
            # 常驻写者在空闲等待里：队列由空变非空时唤醒它（批内续到的记录仍按批延迟合并）。
            self._condition.notify_all()

    def _start_writer_locked(self) -> None:
        self._writer = _CostWriter(self)
        try:
            # SQLite 准入依赖间接导入线程池模块。它首次导入要注册退出回调，等关停唤醒写者时已太迟。
            # 只提前完成注册，不建线程池；末批仍由原写者按正常准入和路径校验同步写入。
            from concurrent.futures import ThreadPoolExecutor  # noqa: F401

            _track_writer(self, True)
            self._writer.start()
        except RuntimeError:
            _track_writer(self, False)
            self._writer = None
            self._persistence_errors += self._pending_records
            self._persistence_error = "COST_WRITER_START_FAILED"
            record_cost_accounting_issue("writer_start_failed", self._pending_records)
            self._pending.clear()
            self._pending_records = 0
            self._condition.notify_all()

    def record(self, cost_usd: float, *, tenant: str = "", run_id: str = "") -> None:
        """忽略非正或非有限成本。运行内存与持久观测各自保留可核实的覆盖范围。"""
        if not math.isfinite(cost_usd) or cost_usd <= 0:
            return
        day = datetime.now(timezone.utc).date().isoformat() if self._database is not None and tenant else None
        with self._condition:
            if tenant:
                self._total += cost_usd
                if self._database is None:
                    self._tenant_usd[tenant] = self._tenant_usd.get(tenant, 0.0) + cost_usd
                    self._tenant_usd.move_to_end(tenant)
                    if len(self._tenant_usd) > self._max_tenants:
                        self._tenant_usd.popitem(last=False)
                        self._tenant_evicted = True
                else:
                    self._enqueue_cost_locked((tenant, day), cost_usd)
            if run_id:
                self._record_run_locked(run_id, cost_usd)

    def flush(self, *, timeout: float = 0.5) -> bool:
        """有界等待已排队的写入结算。成功只表示队列清空，失败批次另见 coverage。"""
        with self._condition:
            if self._pending:
                self._flush_requested = True
                self._condition.notify_all()
            return self._condition.wait_for(
                lambda: not self._pending_records and not self._inflight_records, timeout=timeout)

    def _record_run_locked(self, run_id: str, cost_usd: float) -> None:
        if run_id not in self._run_usd and len(self._run_usd) >= self._max_runs:
            self._run_usd.pop(next(iter(self._run_usd)))
            self._run_evicted = True
        self._run_usd[run_id] = self._run_usd.get(run_id, 0.0) + cost_usd

    def _persisted_cost(self, tenant: str, day: str) -> float:
        from ..io.readonly_sqlite import readonly_sqlite_connection

        if not self.flush():
            raise TimeoutError("local cost ledger still has pending records; inspect coverage and retry the read")
        if not self._database.exists():
            return 0.0
        with readonly_sqlite_connection(self._database, timeout=0.025) as connection:
            row = connection.execute(
                "SELECT usd FROM cost_totals WHERE tenant=? AND day=?", (tenant, day)).fetchone()
        return row[0] if row else 0.0

    def tenant_cost(self, tenant: str) -> float:
        if self._database is not None:
            return self._persisted_cost(tenant, "") if tenant else 0.0
        with self._lock:
            return self._tenant_usd.get(tenant, 0.0)

    def tenant_day_cost(self, tenant: str, day: date) -> float | None:
        if self._database is None or not tenant:
            return None
        return self._persisted_cost(tenant, day.isoformat())

    def run_cost(self, run_id: str) -> float:
        with self._lock:
            return self._run_usd.get(run_id, 0.0)

    def total_cost(self) -> float:
        if self._database is not None:
            return self._persisted_cost("", "")
        with self._lock:
            return self._total

    def coverage(self) -> dict:
        """进程内覆盖标识。按 run 的历史在新进程开始或淘汰后可能缺失。"""
        with self._lock:
            pending_records = self._pending_records + self._inflight_records
            return {
                "process_started_at": self._started_at,
                "run_scope": "process",
                "run_evicted": self._run_evicted,
                "tenant_scope": "persisted" if self._database is not None else "process",
                "tenant_evicted": self._tenant_evicted,
                "process_status": "partial" if pending_records or self._persistence_errors or self._tenant_evicted
                or self._run_evicted else "complete",
                "process_persistence_errors": self._persistence_errors,
                "last_persistence_error_code": self._persistence_error or None,
                "pending_records": pending_records,
            }


_GLOBAL_LEDGER: CostLedger | None = None
_GLOBAL_LOCK = threading.Lock()


def global_cost_ledger() -> CostLedger:
    """进程级全局成本账本。"""
    global _GLOBAL_LEDGER
    with _GLOBAL_LOCK:
        if _GLOBAL_LEDGER is None:
            _GLOBAL_LEDGER = CostLedger()
        return _GLOBAL_LEDGER


def local_cost_ledger(metrics_dir: Path) -> CostLedger:
    """调用者只传部署已解析的宿主指标目录，不从 owner 名或请求文本重建路径。"""
    with _GLOBAL_LOCK:
        return _local_cost_ledger(metrics_dir)


@lru_cache(maxsize=8)
def _local_cost_ledger(metrics_dir: Path) -> CostLedger:
    return CostLedger(database=metrics_dir / "local-model-cost.sqlite3")


def reset_global_cost_ledger_for_test() -> None:
    """测试独占进程级观测，不混入宿主持久化账本。"""
    global _GLOBAL_LEDGER
    with _GLOBAL_LOCK:
        _GLOBAL_LEDGER = CostLedger()
