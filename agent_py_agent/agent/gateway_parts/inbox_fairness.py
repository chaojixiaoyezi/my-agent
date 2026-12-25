"""先于首次持久受理的 inbox 容量预约，以及各车道的 owner 轮转。"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import stat
import threading
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import Hashable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar

from ..common.heartbeat import process_start_time, windows_process_alive
from ..common.json_io import check_io_deadline
from ..common.process_identity import linux_process_exited
from ..io.projection_read_error import ProjectionReadUnavailableError
from ..observability import health_metrics
from ..runtime_errors import DataCorruptionError
from ..settings.defaults import DEFAULT_GATEWAY_INBOX_LEDGER_RETURN_WAIT_SECONDS
from ..storage_backend import ensure_sqlite_wal
from ..user_space import kept_files
from .gateway_state_bounds import GATEWAY_INTAKE_MAX_BYTES
from .request_owner_binding import frozen_request_owner

if TYPE_CHECKING:
    from .paths import GatewayPaths

_T = TypeVar("_T")
# 入队账本一次恢复检查可取出的到期票据数。
_RECHECK_LIMIT = 8
# 新记录的入队票据首次进入恢复检查前的等待时间。
_PROBE_DELAY = 15.0
# 本轮无法确认入队票据状态时重新检查前的等待时间。
_RECOVERY_RECHECK_DELAY = 5.0
# 入队账本连接的默认等待时间。
_LEDGER_WAIT_SECONDS = 2.0
_PROCESS_IDENTITY_LOCK = threading.Lock()
_ABORTED_TICKETS_LOCK = threading.Lock()
_ABORTED_TICKETS: OrderedDict[str, None] = OrderedDict()
# 入队账本在内存中保留的已撤销票据数量上限。
_ABORTED_TICKETS_LIMIT = 4096
# 同一进程短期保留归还提示的 Gateway 根数上限。
_RETURN_ROOTS_COUNT = 8
# 同一 Gateway 入箱账本持续复核失败时两次告警之间的最短间隔。
_INBOX_RECHECK_WARNING_SECONDS = 30.0
_RECHECK_CODE = "GATEWAY_INBOX_RECHECK_DEFERRED"
_RECHECK_WARNED_AT: OrderedDict[Path, float] = OrderedDict()
# 网关入队达到容量上限时建议客户端等待的时间。
_INBOX_RETRY_AFTER = 2  # 健康 D09 完成吞吐约 0.59 请求/秒，跨一个完成窗口后再重试。


@dataclass
class _ReturnHints:
    active: OrderedDict[str, object] = field(default_factory=OrderedDict)
    passive: OrderedDict[str, object] = field(default_factory=OrderedDict)

    def token(self, key):
        return self.active.get(key) or self.passive.get(key)

    def __bool__(self):
        return bool(self.active or self.passive)


# 两队共用一个上限。提示换代、淘汰或重启都不影响账本的到期复核。
_RETURN_HINTS: OrderedDict[Path, _ReturnHints] = OrderedDict()


@dataclass(frozen=True)
class GatewayInboxPolicy:
    owner_count: int
    global_count: int
    owner_bytes: int
    global_bytes: int
    return_wait_seconds: float = DEFAULT_GATEWAY_INBOX_LEDGER_RETURN_WAIT_SECONDS

    @classmethod
    def from_config(cls, config: object) -> GatewayInboxPolicy:
        names = (
            "gateway_inbox_owner_pending_limit", "gateway_inbox_global_pending_limit",
            "gateway_inbox_owner_pending_max_bytes", "gateway_inbox_global_pending_max_bytes",
        )
        values = tuple(getattr(config, key, 0) for key in names)
        if any(type(value) is not int or value < 0 for value in values):
            raise ValueError("Gateway inbox limits require non-negative integers")
        wait = getattr(config, "gateway_inbox_ledger_return_wait_seconds",
                       DEFAULT_GATEWAY_INBOX_LEDGER_RETURN_WAIT_SECONDS)
        return cls(*values, return_wait_seconds=wait)

    @property
    def enabled(self) -> bool:
        return any((self.owner_count, self.global_count, self.owner_bytes, self.global_bytes))


class GatewayInboxRefused(RuntimeError):
    """未进入首次受理，安全提供重试时间或请求尺寸建议。"""

    effect_outcome = "not_started"
    retry_after = _INBOX_RETRY_AFTER

    def __init__(self, error_code: str, *, bound: str = "", limit: int = 0, occupied: int = 0,
                 requested: int = 0) -> None:
        self.error_code = error_code
        self.bound = bound
        self.limit = limit
        self.occupied = occupied
        self.requested = requested
        self.retryable = not (bound.endswith("_bytes") and requested > limit)
        super().__init__(f"{error_code} bound={bound} limit={limit} occupied={occupied} requested={requested}")


def gateway_inbox_owner(payload: dict) -> tuple[str, str, str]:
    """优先使用宿主冻结身份；老文件沿原结构化通道/用户字段分桶。"""
    owner = frozen_request_owner(payload)
    if owner is not None:
        return owner.provider, owner.owner_kind, owner.owner_id
    conversation = payload.get("conversation")
    conversation = conversation if isinstance(conversation, dict) else {}
    channel = str(conversation.get("channel") or payload.get("channel") or "local").strip().lower()
    if channel in {"local", "cli", "chat", "gateway-cli", "http"}:
        channel = "local"
    user = str(payload.get("user_id") or conversation.get("canonical_user_id")
               or conversation.get("channel_user_id") or "").strip()
    if channel == "local" and user in {"", "local-agent", "local/main", "main"}:
        return "local", "main", "main"
    return channel, "user", user or "anonymous"


class GatewayLaneFairness:
    """每次领取消耗一个工位，等量子 DRR 在每条车道内退化为循环发一个请求。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._lanes: dict[Hashable, OrderedDict[Hashable, None]] = {}

    def ordered(
        self, lane: Hashable, rows_by_owner: Mapping[Hashable, Sequence[_T]], *,
        cost=None,
    ) -> Iterator[_T]:
        # 工位为一单位。FIFO 与同会话依赖由原候选建立方保持。
        if cost is not None:
            raise ValueError("gateway lane costs are one admission slot")
        with self._lock:
            ring = self._lanes.get(lane, OrderedDict())
            live = OrderedDict((owner, None) for owner in ring if rows_by_owner.get(owner))
            for owner, entries in rows_by_owner.items():
                if entries:
                    live.setdefault(owner, None)
            if live:
                self._lanes[lane] = live
            else:
                self._lanes.pop(lane, None)
            queues = deque(iter(rows_by_owner[owner]) for owner in live)
        sentinel = object()
        while queues:
            rows = queues.popleft()
            entry = next(rows, sentinel)
            if entry is not sentinel:
                yield entry
                queues.append(rows)

    def served(self, lane: Hashable, owner: Hashable, *, cost: int = 1) -> None:
        if cost != 1:
            raise ValueError("gateway lane costs are one admission slot")
        with self._lock:
            ring = self._lanes.get(lane)
            if ring is not None and owner in ring:
                ring.move_to_end(owner)


def _ledger(paths: GatewayPaths) -> Path:
    return paths.root / "requests" / "inbox-admission.sqlite3"


def _ledger_return_wait(paths: GatewayPaths) -> float:
    policy = paths.inbox_policy
    return policy.return_wait_seconds if policy is not None else DEFAULT_GATEWAY_INBOX_LEDGER_RETURN_WAIT_SECONDS


def _is_regular(path: Path) -> bool:
    if kept_files.active_ref(path) is not None:
        return kept_files.exists(path)
    try:
        info = path.lstat()
    except FileNotFoundError:  # absent: authority path does not exist on disk
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError("gateway inbox authority path is not a private regular file")
    return True


def _hot_identity(path: Path, *, accept_birth_wait: bool = False):
    from ..io.readonly_sqlite import _reject_reparse

    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    _reject_reparse(info)
    if stat.S_ISREG(info.st_mode):
        if info.st_nlink == 1:
            return info.st_dev, info.st_ino
        if accept_birth_wait and info.st_nlink == 2:
            return None  # 仍须通过原出生锁并核回单链接后才打开。
    raise ValueError("gateway inbox ledger requires a single-link regular file")


@contextmanager
def _connect(
    paths: GatewayPaths, *, create: bool = False, wait: float = _LEDGER_WAIT_SECONDS,
    respect_request_deadline: bool = True, require_budget_before_commit: bool = True,
    read_deadline: float | None = None,
):
    from ..io.readonly_sqlite import (
        _regular_identity,
        projection_writer_directory,
        readonly_sqlite_connection,
    )
    from ..io.sqlite_pool import open_budgeted_sqlite
    from ..io.sqlite_scope import owns_connection_scope, projection_writer_lease
    from .io import _armed_request_deadline
    from .recovery_pending_index import (
        note_projection_write,
        private_projection_connection,
        set_aside_damaged_projection,
        settle_projection_conflict,
        structurally_damaged,
    )

    path = _ledger(paths)
    if read_deadline is not None:
        # 同一账本入口，空载探针只取有界只读租期。退出时核实代次，再让归还端独立取写预算。
        if _hot_identity(path) is None:
            yield None
            return
        try:
            with readonly_sqlite_connection(path, timeout=wait, deadline=read_deadline, stable_wal_snapshot=True) as conn:
                yield conn if _ledger_ready(conn) else None
        except ProjectionReadUnavailableError as error:
            if error.reason == "recovery_pending":
                settle_projection_conflict(path)
            raise
        return
    try:
        path.lstat()
    except FileNotFoundError:
        if not create:
            yield None
            return
        from ..common.nofollow_fs import ensure_private_dir

        ensure_private_dir(path.parent)
    deadline = time.monotonic() + wait
    armed = _armed_request_deadline() if respect_request_deadline else None
    if armed is not None:
        deadline = min(deadline, armed.deadline)
    for _ in range(2):
        check_io_deadline(deadline)
        with projection_writer_directory(path) as (_, verify, before_open):
            identity = _hot_identity(path, accept_birth_wait=create)
            if identity is not None:
                for suffix in ("-journal", "-wal", "-shm"):
                    _regular_identity(path.with_name(path.name + suffix))
                timeout = max(0.0, deadline - time.monotonic())
                # R5-D：本连接改过行时，在事务退出（提交或回滚）后换新账本的进程内写代次令牌，使空载探测证明失效。
                changed = False
                try:
                    writer = (projection_writer_lease(path, timeout=timeout, opener=_connect, before_open=before_open)
                              if os.name == "posix" and owns_connection_scope()
                              else closing(open_budgeted_sqlite(path, path.as_uri() + "?mode=rw", uri=True,
                                                                 timeout=timeout)))
                    with writer as conn, conn:
                        verify()
                        if _regular_identity(path) != identity:
                            raise OSError("gateway inbox ledger changed during connect")
                        if _ledger_ready(conn):
                            conn.execute("PRAGMA synchronous=NORMAL")
                            conn.execute("PRAGMA cache_size=-256")
                            conn.execute("PRAGMA journal_size_limit=262144")
                            if not require_budget_before_commit:
                                # 申请连接和等待写锁共用一个预算，预算耗尽时不开始删除。
                                check_io_deadline(deadline)
                                remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
                                conn.execute(f"PRAGMA busy_timeout={remaining_ms}")
                            before = conn.total_changes
                            try:
                                yield conn
                            finally:
                                changed = _connection_changed(conn, before)
                            verify()
                            if _regular_identity(path) != identity:
                                raise OSError("gateway inbox ledger changed during transaction")
                            if require_budget_before_commit:
                                check_io_deadline(deadline)
                            return
                except sqlite3.DatabaseError as error:
                    if structurally_damaged(error):
                        set_aside_damaged_projection(path, identity, error)
                    raise
                finally:
                    if changed:
                        note_projection_write(identity)
        if not create:
            yield None
            return
        # 冷安装共用现有安全文件门。热受理只由 SQLite 自己串行化写事务。
        with private_projection_connection(path, deadline=deadline) as conn:
            if conn.execute("PRAGMA user_version").fetchone()[0] == 0:
                _initialize(conn)
    raise OSError("gateway inbox ledger schema is unsupported")


def _ledger_ready(conn: sqlite3.Connection) -> bool:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version not in (0, 1):
        raise OSError("gateway inbox ledger schema is unsupported")
    return version == 1


# 函数用途: 判断账本连接是否改过行；读不到计数（连接已坏）时按改过处理。
def _connection_changed(conn: sqlite3.Connection, before: int) -> bool:
    try:
        return conn.total_changes != before
    except sqlite3.Error:
        return True


def _initialize(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
    ensure_sqlite_wal(conn)
    conn.execute("PRAGMA synchronous=NORMAL")
    with conn:
        conn.executescript("""
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS inbox_reservations (
                request_id TEXT PRIMARY KEY, ticket TEXT NOT NULL, owner TEXT NOT NULL,
                size INTEGER NOT NULL, source TEXT NOT NULL, pid INTEGER NOT NULL,
                process_start TEXT, probe_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS inbox_reservations_probe ON inbox_reservations(probe_at);
            CREATE TABLE IF NOT EXISTS inbox_usage (
                scope TEXT PRIMARY KEY, units INTEGER NOT NULL, bytes INTEGER NOT NULL
            );
            CREATE TRIGGER IF NOT EXISTS inbox_usage_charge AFTER INSERT ON inbox_reservations
            BEGIN
                INSERT INTO inbox_usage VALUES ('', 1, NEW.size), (NEW.owner, 1, NEW.size)
                    ON CONFLICT(scope) DO UPDATE SET units=units+1, bytes=bytes+NEW.size;
            END;
            CREATE TRIGGER IF NOT EXISTS inbox_usage_return AFTER DELETE ON inbox_reservations
            BEGIN
                UPDATE inbox_usage SET units=units-1, bytes=bytes-OLD.size
                    WHERE scope IN ('', OLD.owner);
                DELETE FROM inbox_usage WHERE scope IN ('', OLD.owner) AND units=0;
            END;
            PRAGMA user_version=1;
            COMMIT;
        """)


@lru_cache(maxsize=4)
def _identity(pid: int) -> str | None:
    return process_start_time(pid)


def _request_id(payload: dict) -> str:
    value = str(payload["id"])
    if not value or value in {".", ".."} or "/" in value or "\\" in value:
        raise ValueError("invalid gateway inbox request id")
    return value


def _request_bytes(payload: dict) -> int:
    # 与原请求 JSON writer 的 indent/编码一致，键排序不改变字节总量。
    encoder = json.JSONEncoder(ensure_ascii=False, indent=2)
    return sum(len(chunk.encode("utf-8")) for chunk in encoder.iterencode(payload))


def _forbidden(policy, conn, owner, size):
    for scope, owner_scope, count_limit, bytes_limit in (
        (owner, "owner", policy.owner_count, policy.owner_bytes),
        ("", "gateway", policy.global_count, policy.global_bytes),
    ):
        used = conn.execute("SELECT units, bytes FROM inbox_usage WHERE scope=?", (scope,)).fetchone()
        units, total_bytes = used if used is not None else (0, 0)
        if count_limit and units >= count_limit:
            return GatewayInboxRefused("GATEWAY_INBOX_SATURATED", bound=f"{owner_scope}_count",
                                       limit=count_limit, occupied=units, requested=1)
        if bytes_limit and total_bytes + size > bytes_limit:
            code = "GATEWAY_INBOX_PAYLOAD_TOO_LARGE" if size > bytes_limit else "GATEWAY_INBOX_SATURATED"
            return GatewayInboxRefused(code, bound=f"{owner_scope}_bytes",
                                       limit=bytes_limit, occupied=total_bytes, requested=size)
    return None


# LLM: 准入在入站账本的 IMMEDIATE 写事务内原子判定与登记；S5-10：BEGIN IMMEDIATE 的忙等（含失败）按库记入写等待窗口。
# 函数用途: 为一次入站请求在共享账本里预留额度并返回票据。
def _forbidden_kept(policy, conn: sqlite3.Connection, owner: str, size: int):
    owner_row = conn.execute(
        "SELECT active_count, active_bytes FROM gateway_inbox_usage WHERE owner_key=?", (owner,),
    ).fetchone()
    owner_units, owner_bytes = owner_row if owner_row is not None else (0, 0)
    global_row = conn.execute(
        "SELECT COALESCE(SUM(active_count), 0), COALESCE(SUM(active_bytes), 0) FROM gateway_inbox_usage"
    ).fetchone()
    global_units, global_bytes = (int(global_row[0]), int(global_row[1])) if global_row is not None else (0, 0)
    for owner_scope, units, total_bytes, count_limit, bytes_limit in (
        ("owner", owner_units, owner_bytes, policy.owner_count, policy.owner_bytes),
        ("gateway", global_units, global_bytes, policy.global_count, policy.global_bytes),
    ):
        if count_limit and units >= count_limit:
            return GatewayInboxRefused("GATEWAY_INBOX_SATURATED", bound=f"{owner_scope}_count",
                                       limit=count_limit, occupied=units, requested=1)
        if bytes_limit and total_bytes + size > bytes_limit:
            code = "GATEWAY_INBOX_PAYLOAD_TOO_LARGE" if size > bytes_limit else "GATEWAY_INBOX_SATURATED"
            return GatewayInboxRefused(code, bound=f"{owner_scope}_bytes",
                                       limit=bytes_limit, occupied=total_bytes, requested=size)
    return None


def _admit_kept(paths, policy, request_id: str, owner: str, size: int, source: str) -> None:
    with kept_files.transaction(paths.root, scope="gateway", durable=True) as conn:
        prior = conn.execute(
            "SELECT owner_key, bytes, source FROM gateway_inbox_reservations WHERE request_id=?",
            (request_id,),
        ).fetchone()
        if prior is not None:
            old_owner, old_size, old_source = prior
            if (old_owner, old_source) != (owner, source):
                raise DataCorruptionError("gateway inbox reservation owner or source mismatch")
            if old_size == size:
                conn.execute(
                    "UPDATE gateway_inbox_reservations SET created_at=? WHERE request_id=?",
                    (time.time(), request_id),
                )
                return
            if _reservation_has_authority(paths, request_id, source):
                raise DataCorruptionError("gateway inbox reservation payload size mismatch")
            conn.execute("DELETE FROM gateway_inbox_reservations WHERE request_id=?", (request_id,))
        refusal = _forbidden_kept(policy, conn, owner, size)
        if refusal is not None:
            raise refusal
        conn.execute(
            "INSERT INTO gateway_inbox_reservations (request_id, owner_key, source, created_at, bytes) VALUES (?, ?, ?, ?, ?)",
            (request_id, owner, source, time.time(), size),
        )


def _admit(paths, policy, request_id, owner, size, source):
    pid = os.getpid()
    with _PROCESS_IDENTITY_LOCK:
        started = _identity(pid)
    ticket = uuid.uuid4().hex
    stale = None
    with _connect(paths, create=True) as conn:
        asked = health_metrics.monotonic()
        try:
            conn.execute("BEGIN IMMEDIATE")
        finally:
            health_metrics.SQLITE_DB_WRITE_WAIT.observe(health_metrics.monotonic() - asked, str(_ledger(paths)))
        prior = conn.execute("SELECT owner, size, source, ticket FROM inbox_reservations WHERE request_id=?",
                             (request_id,)).fetchone()
        if prior is not None:
            old_owner, old_size, old_source, previous_ticket = prior
            if (old_owner, old_source) != (owner, source):
                raise DataCorruptionError("gateway inbox reservation owner or source mismatch")
            if old_size == size:
                # 幂等重试接过同一额度；旧调用的迟到撤销通过 ticket CAS 失效。
                conn.execute("""
                    UPDATE inbox_reservations SET ticket=?, pid=?, process_start=?, probe_at=? WHERE request_id=?
                """, (ticket, pid, started, time.time() + _PROBE_DELAY, request_id))
                return ticket
            with _ABORTED_TICKETS_LOCK:
                aborted = previous_ticket in _ABORTED_TICKETS
            if not aborted or _reservation_has_authority(paths, request_id, source):
                raise DataCorruptionError("gateway inbox reservation payload size mismatch")
            # 原 T 内，旧调用明确未形成承诺。新准备时间会改变编码字节，按实际新请求重新准入。
            conn.execute("DELETE FROM inbox_reservations WHERE request_id=? AND ticket=?",
                         (request_id, previous_ticket))
            stale = previous_ticket
        refusal = _forbidden(policy, conn, owner, size)
        if refusal is not None:
            raise refusal
        conn.execute("INSERT INTO inbox_reservations VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                     (request_id, ticket, owner, size, source, pid, started, time.time() + _PROBE_DELAY))
    if stale is not None:
        with _ABORTED_TICKETS_LOCK:
            _ABORTED_TICKETS.pop(stale, None)
    return ticket


def _remove(paths, request_id: str, ticket: str | None = None) -> None:
    if kept_files.is_enabled(paths.root, scope="gateway"):
        with kept_files.transaction(paths.root, scope="gateway", durable=False,
                                    wait_ms=int(_ledger_return_wait(paths) * 1000)) as conn:
            conn.execute("DELETE FROM gateway_inbox_reservations WHERE request_id=?", (request_id,))
        return
    # 已领取或明确未受理的请求使用独立归还预算，成功删除后继续提交。
    with _connect(paths, wait=_ledger_return_wait(paths), respect_request_deadline=False,
                  require_budget_before_commit=False) as conn:
        if conn is None:
            return
        if ticket is None:
            conn.execute("DELETE FROM inbox_reservations WHERE request_id=?", (request_id,))
        else:
            conn.execute("DELETE FROM inbox_reservations WHERE request_id=? AND ticket=?", (request_id, ticket))


def _schedule_return(paths, request_id, *, confirmed=False):
    from .request_event_hub import publish_request_wake

    root = paths.root
    with _ABORTED_TICKETS_LOCK:
        hints = _RETURN_HINTS.get(root)
        if confirmed and (not hints or hints.token(request_id) is None):
            return
        if hints is None:
            hints = _RETURN_HINTS[root] = _ReturnHints()
            if len(_RETURN_HINTS) > _RETURN_ROOTS_COUNT:
                _RETURN_HINTS.popitem(last=False)
        _RETURN_HINTS.move_to_end(root)
        hints.passive.pop(request_id, None)
        hints.active[request_id] = object()
        hints.active.move_to_end(request_id)
        if len(hints.active) + len(hints.passive) > _ABORTED_TICKETS_LIMIT:
            (hints.passive or hints.active).popitem(last=False)
    publish_request_wake(paths, "", "inbox_return")


def note_inbox_terminal(paths: GatewayPaths, request_id: str) -> None:
    """领取归还曾推迟时，终态确认后再提示一次，避免等待下一轮到期。"""
    if _RETURN_HINTS:
        _schedule_return(paths, request_id, confirmed=True)


def release_gateway_inbox(paths: GatewayPaths, request_id: str) -> bool:
    """原请求移出 inbox 或已绑定到活动轮时归还；物理失败交有界对账并返回 False。"""
    token = None
    if _RETURN_HINTS:
        with _ABORTED_TICKETS_LOCK:
            hints = _RETURN_HINTS.get(paths.root)
            if hints:
                token = hints.token(request_id)
    try:
        _remove(paths, request_id)
    except (sqlite3.Error, OSError, ValueError) as exc:
        _schedule_return(paths, request_id)
        logging.getLogger(__name__).warning("GATEWAY_INBOX_RETURN_DEFERRED error_type=%s", type(exc).__name__)
        return False
    else:
        if token is not None:
            # 归还期间可能再次回队、领取并推迟归还，不能清掉新一代提示。
            with _ABORTED_TICKETS_LOCK:
                hints = _RETURN_HINTS.get(paths.root)
                if hints and hints.token(request_id) is token:
                    hints.active.pop(request_id, None)
                    hints.passive.pop(request_id, None)
                    if not hints:
                        del _RETURN_HINTS[paths.root]
    return True


def track_gateway_inbox_requeue(paths: GatewayPaths, payload: dict) -> bool:
    """已受理任务回到 pending：登记真实存量，始终保留原 requeue 的结果。"""
    try:
        request_id = _request_id(payload)
        owner = json.dumps(gateway_inbox_owner(payload), ensure_ascii=False, separators=(",", ":"))
        path = paths.inbox / f"{request_id}.json"
        if kept_files.is_enabled(paths.root, scope="gateway"):
            try:
                kstat = kept_files.stat_file(path)
            except FileNotFoundError:  # absent: kept inbox record missing when recording requeue
                return False
            from .io import _armed_request_deadline

            wait = _ledger_return_wait(paths)
            if (armed := _armed_request_deadline()) is not None:
                wait = min(wait, max(0.0, armed.deadline - time.monotonic()))
            with kept_files.transaction(paths.root, scope="gateway", durable=False, wait_ms=int(wait * 1000)) as conn:
                conn.execute("DELETE FROM gateway_inbox_reservations WHERE request_id=?", (request_id,))
                conn.execute(
                    "INSERT INTO gateway_inbox_reservations (request_id, owner_key, source, created_at, bytes) VALUES (?, ?, ?, ?, ?)",
                    (request_id, owner, "request", time.time(), kstat.st_size),
                )
            return True
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return False
        pid = os.getpid()
        with _PROCESS_IDENTITY_LOCK:
            started = _identity(pid)
        with _connect(paths, wait=_ledger_return_wait(paths)) as conn:
            if conn is not None:
                conn.execute("BEGIN IMMEDIATE")
                size = info.st_size
                prior = conn.execute(
                    "SELECT size FROM inbox_reservations WHERE request_id=? AND owner=?",
                    (request_id, owner),
                ).fetchone()
                # 同一请求回队也进入新票据代次，挡住已经读完旧状态的回收器。
                conn.execute("""
                    INSERT INTO inbox_reservations VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(request_id) DO UPDATE SET ticket=excluded.ticket, size=excluded.size, pid=excluded.pid,
                        process_start=excluded.process_start, probe_at=excluded.probe_at
                    WHERE inbox_reservations.owner=excluded.owner
                """, (request_id, uuid.uuid4().hex, owner, size, "request", pid, started,
                      time.time() + _PROBE_DELAY))
                if prior is not None and prior[0] != size:
                    # 新票由 INSERT 触发器计入，原票换代只调整字节差额。
                    conn.execute("UPDATE inbox_usage SET bytes=bytes+? WHERE scope IN ('', ?)",
                                 (size - prior[0], owner))
        return True
    except (sqlite3.Error, OSError, ValueError, DataCorruptionError) as exc:
        logging.getLogger(__name__).warning("GATEWAY_INBOX_REQUEUE_ACCOUNTING_DEFERRED error_type=%s",
                                            type(exc).__name__)
        return False


def _receipt_path(paths, request_id):
    return paths.root / "input_receipts" / f"{request_id}.json"


def _has_source(paths, request_id, source):
    path = _receipt_path(paths, request_id) if source == "receipt" else paths.inbox / f"{request_id}.json"
    return _is_regular(path)


def _reservation_has_authority(paths, request_id, source):
    name = f"{request_id}.json"
    return (
        _has_source(paths, request_id, source)
        or _is_regular(paths.inbox / name)
        or _is_regular(paths.processing / name)
        or _is_regular(paths.terminal / name)
    )


def _remember_aborted(ticket: str) -> None:
    with _ABORTED_TICKETS_LOCK:
        _ABORTED_TICKETS[ticket] = None
        if len(_ABORTED_TICKETS) > _ABORTED_TICKETS_LIMIT:
            _ABORTED_TICKETS.popitem(last=False)


def _original_process_is_gone(pid: int, started: str | None) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        alive = windows_process_alive(pid)
        if alive is not True:
            return alive is False
    else:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            return False  # 权限、平台或探测未知不能回收。
        if linux_process_exited(pid):
            return True
    current = process_start_time(pid) if started is not None else None
    return current is not None and current != started


def _matches_reservation(payload: dict, request_id: str, owner: str) -> bool:
    return payload.get("id") == request_id and json.dumps(
        gateway_inbox_owner(payload), ensure_ascii=False, separators=(",", ":"),
    ) == owner


def _reservation_left_inbox(paths, request_id, owner, source, pid, started, ticket, deadline):
    from .input_delivery_service import read_gateway_input_receipt
    from .io import gateway_request_deadline_scope, read_json_snapshot
    from .response_renderer import read_gateway_terminal_envelope_report

    name = f"{request_id}.json"
    if _is_regular(paths.inbox / name):
        return False
    processing = paths.processing / name
    if _is_regular(processing):
        report = read_json_snapshot(processing, deadline=deadline)
        return not report.load_error and _matches_reservation(report.payload, request_id, owner)

    receipt = None
    if source == "receipt":
        receipt = read_gateway_input_receipt(paths, request_id, snapshot_only=True, deadline=deadline)
        if receipt is not None:
            if receipt.request_id != request_id or not _matches_reservation(receipt.prepared_request, request_id, owner):
                return False
            if receipt.state == "consumed" or (receipt.state == "active_pending" and receipt.target_turn_id):
                return True

    # 复用规范终态及持久确认读口，封存段读取沿同一截止时间。
    with gateway_request_deadline_scope(0, cleanup=True, enqueued_at=deadline):
        terminal = read_gateway_terminal_envelope_report(
            paths.terminal / name, request_id=request_id, include_sealed=True,
        )
    check_io_deadline(deadline)
    if terminal.load_error or terminal.durability_pending:
        return False
    if terminal.payload:
        return _matches_reservation(terminal.payload, request_id, owner)
    if receipt is not None or _has_source(paths, request_id, source):
        return False

    with _ABORTED_TICKETS_LOCK:
        aborted = ticket in _ABORTED_TICKETS
    return aborted or _original_process_is_gone(pid, started)


# 截止、换代等只读失败没有原生 SQLite 原因；投影异常的属性存在但为 None，不是忙锁证据。
def _ledger_failure_details(exc: BaseException) -> tuple[int | None, bool]:
    code = getattr(exc, "sqlite_errorcode", None)
    if type(code) is not int:
        code = None
    busy = (isinstance(exc, (BlockingIOError, TimeoutError))
            or (code is not None and (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)))
    return code, busy


# 投影 reason 不是强制枚举；诊断只允许直接暴露只读层定义的原因码。
def _projection_reason(exc: ProjectionReadUnavailableError) -> str:
    from ..io.sqlite_pool import SQLITE_READ_CAPACITY_REASONS

    reason = exc.reason
    if type(reason) is str and (reason in SQLITE_READ_CAPACITY_REASONS or reason in {
        "projection_read_deadline", "projection_generation_changed", "projection_file_missing",
        "projection_permission_repair_required", "projection_path_access_denied", "projection_path_unverified",
        "fd_open_exhausted", "sqlite_read_busy", "sqlite_hot_journal", "recovery_pending", "schema_unavailable",
    }):
        return reason
    return "unverified_read"


def _warn_recheck(paths: GatewayPaths, stage: str, error_type: str, reason: str, sqlite_code: int | None) -> None:
    with _ABORTED_TICKETS_LOCK:
        now = time.monotonic()
        last = _RECHECK_WARNED_AT.get(paths.root)
        if last is not None and now - last < _INBOX_RECHECK_WARNING_SECONDS:
            return
        _RECHECK_WARNED_AT[paths.root] = now
        _RECHECK_WARNED_AT.move_to_end(paths.root)
        if len(_RECHECK_WARNED_AT) > _RETURN_ROOTS_COUNT:
            _RECHECK_WARNED_AT.popitem(last=False)
    logging.getLogger(__name__).warning(
        "%s stage=%s error_type=%s reason=%s sqlite_code=%s 入箱归还未确认，保留票据等待自动复核",
        _RECHECK_CODE, stage, error_type, reason, sqlite_code,
    )


def reconcile_gateway_inbox(paths: GatewayPaths, *, limit: int, slice_ms: int) -> float | None:
    """取半页即时提示并为持久到期票保留位置。返回下次复核前的最长等待秒数。"""
    limit = min(_RECHECK_LIMIT, max(1, limit))
    with _ABORTED_TICKETS_LOCK:
        hints = _RETURN_HINTS.get(paths.root)
        page = dict(islice(hints.active.items(), max(1, limit // 2))) if hints else {}
    try:
        _, wait = _reap_page(paths, limit, page, slice_ms)
    except (OSError, ValueError, sqlite3.Error, DataCorruptionError) as exc:
        from .loop_health import loop_health

        sqlite_code, busy = _ledger_failure_details(exc)
        projection = isinstance(exc, ProjectionReadUnavailableError)
        reason = _projection_reason(exc) if projection else "ledger_unverified"
        if busy or (projection and exc.retryable is True):
            loop_health.note_loop_deferral("dispatcher")
        else:
            # 健康摘要会展示异常消息；投影读只保留结构化原因，不转发底层路径和详情。
            diagnostic = exc
            if projection:
                diagnostic = ProjectionReadUnavailableError(
                    f"{_RECHECK_CODE} reason={reason} sqlite_code={sqlite_code}",
                    reason=reason, sqlite_errorcode=sqlite_code,
                )
            loop_health.note_loop_error("dispatcher", _RECHECK_CODE, diagnostic)
        _warn_recheck(paths, "ledger", type(exc).__name__, reason, sqlite_code)
        # 不把账本故障当作即时待办。回执仍独立推进，空载时沿车道原有上限退避。
        return None
    return wait


# LLM: R5-D：入箱账本空载探测的进程内沿用。本进程任何改行的账本连接退出后都会换新写代次令牌（_connect）；账本文件戳
#   （主库与 WAL 的 lstat）再兜住其它进程的提交。令牌与戳都未变、证明未超龄时，沿用上次读到的最早到期时刻。
#   返回 (None, 最早到期时刻) 表示可沿用；(读库前前提, None) 供读后登记；账本不可观测时返回 None。
# 函数用途: 不开库地取上次读到的最早到期时刻，或为本次读库准备证明前提。
def _ledger_idle_proof(paths: GatewayPaths):
    from .recovery_pending_index import database_files_stamp, idle_proof

    stamp = database_files_stamp(_ledger(paths))
    if stamp is None:
        return None
    identity = stamp[0][:2]
    key = ("inbox_ledger_idle", *identity)
    proof, basis = idle_proof(key, identity, stamp)
    if proof is not None:
        return None, proof[2]
    return (key, basis), None


# 函数用途: 读库确认没有到期预约后，按读库前取到的前提登记进程内证明。
def _remember_ledger_idle(proof, first) -> None:
    from .recovery_pending_index import remember_idle_proof

    if proof is None or proof[0] is None:
        return
    remember_idle_proof(*proof[0], (first,))


def _reap(paths) -> bool:
    """原拒绝路径仍只核一页持久到期票。"""
    released, _ = _reap_page(paths, _RECHECK_LIMIT)
    return released


class _InboxReapDone(Exception):
    __slots__ = ("result",)

    def __init__(self, result):
        self.result = result


class _InboxDueFound(Exception):
    __slots__ = ("due",)

    def __init__(self, due):
        self.due = due


def _reap_page_kept(paths, limit: int, hints=None, slice_ms=None) -> tuple[bool, float | None]:
    from .io import _armed_request_deadline

    now = time.time()
    deadline = time.monotonic() + _LEDGER_WAIT_SECONDS
    armed = _armed_request_deadline()
    if armed is not None:
        deadline = min(deadline, armed.deadline)
    columns = "SELECT request_id, created_at, source FROM gateway_inbox_reservations"
    with kept_files.read_connection(paths.root, scope="gateway") as conn:
        rows = []
        if hints:
            marks = ",".join("?" for _ in hints)
            rows = conn.execute(f"{columns} WHERE request_id IN ({marks})", tuple(hints)).fetchall()
        due = conn.execute(f"{columns} WHERE created_at <= ? ORDER BY created_at, request_id LIMIT ?",
                           (now - _PROBE_DELAY, limit)).fetchall()
        rows.extend(row for row in due if not hints or row[0] not in hints)
        rows = rows[:limit]
        if not rows:
            first = conn.execute("SELECT MIN(created_at) FROM gateway_inbox_reservations").fetchone()[0]
    if not rows:
        if hints:
            kept_files.after_commit(paths.root, lambda: _finish_hints(paths, hints, (), (), ()))
            return False, 0.0
        return False, None if first is None else max(0.0, first + _PROBE_DELAY - time.time())
    if slice_ms is not None:
        deadline = min(deadline, time.monotonic() + slice_ms / 1000)
    retire, defer = [], []
    for request_id, created, source in rows:
        if time.monotonic() >= deadline:
            break
        if _has_source(paths, request_id, source):
            # 现有列的到期规则为 created_at + _PROBE_DELAY；保留的票按原复核间隔轮到队尾。
            defer.append((now + _RECOVERY_RECHECK_DELAY - _PROBE_DELAY, request_id, created))
        else:
            retire.append((request_id, created))
    if not retire and not defer:
        return False, 0.0
    with kept_files.transaction(paths.root, scope="gateway", durable=False,
                                wait_ms=int(_ledger_return_wait(paths) * 1000)) as conn:
        conn.executemany("UPDATE gateway_inbox_reservations SET created_at=? WHERE request_id=? AND created_at=?", defer)
        retired = conn.executemany("DELETE FROM gateway_inbox_reservations WHERE request_id=? AND created_at=?", retire)
        released = retired.rowcount > 0
    if hints:
        kept_files.after_commit(paths.root, lambda: _finish_hints(paths, hints, rows, retire, defer))
    return released, 0.0


def _reap_page(paths, limit, hints=None, slice_ms=None):
    if kept_files.is_enabled(paths.root, scope="gateway"):
        return _reap_page_kept(paths, limit, hints, slice_ms)
    from ..io.verified_read_cache import read_verified_projection_keys
    from .io import _armed_request_deadline

    maintenance = hints is not None
    now = time.time()
    deadline = time.monotonic() + _LEDGER_WAIT_SECONDS
    armed = _armed_request_deadline()
    if armed is not None:
        deadline = min(deadline, armed.deadline)
    # 先在独立短预算里拿到账本页。连接准备不能吃光后续凭据核验片。
    wait = max(0.0, deadline - time.monotonic())
    if maintenance:
        wait = min(wait, _ledger_return_wait(paths))
    columns = "SELECT request_id, ticket, owner, source, pid, process_start FROM inbox_reservations"
    due = None
    first = None
    if maintenance and not hints:
        # R5-D：本进程账本未写、账本身份未变且证明未超龄时，沿用上次读库得到的最早到期时刻，不开库。
        proof = _ledger_idle_proof(paths)
        if proof is not None and proof[0] is None and (proof[1] is None or proof[1] > now):
            return False, None if proof[1] is None else max(0.0, proof[1] - time.time())

        def _probe_next(_key):
            with _connect(paths, wait=wait, read_deadline=min(deadline, time.monotonic() + wait)) as conn:
                if conn is None:
                    raise _InboxReapDone((False, None))
                older = conn.execute(
                    f"{columns} WHERE probe_at <= ? ORDER BY probe_at LIMIT ?", (now, limit),
                ).fetchall()
                if not older:
                    return conn.execute("SELECT min(probe_at) FROM inbox_reservations").fetchone()[0]
            # 正常读完再退出缓存探测，保留连接退出时的身份复核与预算检查。
            raise _InboxDueFound(older[:limit])

        try:
            first = read_verified_projection_keys(
                _ledger(paths), ("next_probe",), _probe_next, scope=str(paths.root),
            )["next_probe"]
        except _InboxReapDone as done:
            return done.result
        except _InboxDueFound as found:
            due = found.due
        else:
            if first is None or first > now:
                _remember_ledger_idle(proof, first)
                return False, None if first is None else max(0.0, first - time.time())
    if due is None:
        with _connect(paths, wait=wait) as conn:
            if conn is None:
                return False, None
            due = []
            if hints:
                marks = ",".join("?" for _ in hints)
                due = conn.execute(f"{columns} WHERE request_id IN ({marks})", tuple(hints)).fetchall()
            older = conn.execute(
                f"{columns} WHERE probe_at <= ? ORDER BY probe_at LIMIT ?", (now, limit),
            ).fetchall()
            due.extend(row for row in older if not hints or row[0] not in hints)
            due = due[:limit]
            if not due and maintenance:
                first = conn.execute("SELECT min(probe_at) FROM inbox_reservations").fetchone()[0]
    if not due:
        if not maintenance:
            return False, None
        if hints:
            _finish_hints(paths, hints, (), (), ())
            return False, 0.0
        return False, None if first is None else max(0.0, first - time.time())
    if maintenance:
        deadline = min(deadline, time.monotonic() + slice_ms / 1000)
    retire, defer = [], []
    interrupted = None
    ticket_warning = None
    for request_id, ticket, owner, source, pid, started in due:
        if time.monotonic() >= deadline:
            break
        try:
            # 领取即退出待领额度，主动维护和拒绝复核共用同一组凭据。
            transitioned = _reservation_left_inbox(paths, request_id, owner, source, pid, started, ticket, deadline)
            # 状态读取期间可能回队，写入时仍须按原票据做 CAS。
            transitioned = transitioned and not _is_regular(paths.inbox / f"{request_id}.json")
        except (OSError, ValueError, DataCorruptionError, sqlite3.Error) as exc:
            if ticket_warning is None and isinstance(exc, ProjectionReadUnavailableError):
                # 沿用逐票延期；只留本页第一条结构化原因，完成后续票据核验和 CAS 再报告。
                ticket_warning = type(exc).__name__, _projection_reason(exc), _ledger_failure_details(exc)[0]
            transitioned = False
        if time.monotonic() >= deadline:
            if maintenance and transitioned:
                # 软片只限制下一次读取，已完成的凭据仍走独立写预算和票据 CAS。
                retire.append((request_id, ticket))
            else:
                defer.append((time.time() + _RECOVERY_RECHECK_DELAY, request_id, ticket))
                if maintenance:
                    # 持久游标让给下一条，未读完的提示留在活跃队列。
                    interrupted = request_id
            break
        if transitioned:
            retire.append((request_id, ticket))
        else:
            defer.append((now + _RECOVERY_RECHECK_DELAY, request_id, ticket))
    if not retire and not defer:
        return False, 0.0
    # 读片用尽仍可提交片内已核实的决定。归还写入只使用自身短预算。
    with _connect(paths, wait=_ledger_return_wait(paths), respect_request_deadline=False,
                  require_budget_before_commit=not maintenance) as conn:
        if conn is None:
            return False, 0.0
        conn.executemany("UPDATE inbox_reservations SET probe_at=? WHERE request_id=? AND ticket=?", defer)
        retired = conn.executemany("DELETE FROM inbox_reservations WHERE request_id=? AND ticket=?", retire)
        released = retired.rowcount > 0
    with _ABORTED_TICKETS_LOCK:
        for _, ticket in retire:
            _ABORTED_TICKETS.pop(ticket, None)
    if maintenance:
        _finish_hints(paths, hints, due, retire, defer, interrupted)
    if ticket_warning is not None:
        _warn_recheck(paths, "ticket", *ticket_warning)
    return released, 0.0


def _finish_hints(paths, page, due, retire, defer, interrupted=None):
    # 只消费已处理的那一代提示。读写期间抵达的终态唤醒不能被旧页清掉。
    present = {row[0] for row in due}
    waiting = {key for _, key, _ in defer}
    returned = {key for key, _ in retire}
    with _ABORTED_TICKETS_LOCK:
        hints = _RETURN_HINTS.get(paths.root)
        if not hints:
            return
        for key in returned:
            hints.passive.pop(key, None)
        for key, token in page.items():
            if hints.active.get(key) is not token:
                continue
            if key == interrupted:
                hints.active.move_to_end(key)
            elif key in waiting:
                hints.passive[key] = hints.active.pop(key)
            elif key in returned or key not in present:
                del hints.active[key]
        if not hints:
            del _RETURN_HINTS[paths.root]


# LLM: 预约和调用方在 yield 里写的原件（请求或输入回执）同一笔提交：写不成就整笔退回，没有要另外撤的预约。
#   拒绝发生在 yield 之前；清掉到期预约后只再试一次。yield 里的错误原样抛出，结果按未确认处理，由原回执对账。
def _reserve_with_original(paths, policy, request_id, owner, size, source):
    from .io import GatewayLockDeadlineExpired, gateway_request_remaining_seconds

    admitted = False
    for last in (False, True):
        remaining = gateway_request_remaining_seconds()
        wait_ms = None if remaining is None else max(0, int(remaining * 1000))
        try:
            with kept_files.transaction(paths.root, scope="gateway", durable=True, wait_ms=wait_ms):
                _admit_kept(paths, policy, request_id, owner, size, source)
                admitted = True
                yield
            return
        except GatewayInboxRefused as refusal:
            if admitted or last or not refusal.retryable:
                raise
            try:
                freed = _reap(paths)
            except (sqlite3.Error, OSError, ValueError) as exc:
                raise _admission_failure(exc) from exc
            if not freed:
                raise
        except BlockingIOError as exc:
            if admitted:
                raise
            if remaining is not None:
                raise GatewayLockDeadlineExpired() from exc
            raise _admission_failure(exc) from exc
        except (sqlite3.Error, OSError, ValueError) as exc:
            if admitted:
                raise
            raise _admission_failure(exc) from exc


def _admission_failure(exc):
    _, busy = _ledger_failure_details(exc)
    return GatewayInboxRefused("GATEWAY_INBOX_ADMISSION_BUSY" if busy else "GATEWAY_INBOX_ADMISSION_UNAVAILABLE")


@contextmanager
def reserve_gateway_inbox(paths: GatewayPaths, payload: dict, *, source: str):
    """先预约再首次持久化。回执修复及已接受的重放不调用该入口。"""
    policy = getattr(paths, "inbox_policy", None)
    if policy is None or not policy.enabled:
        yield
        return
    if source not in {"request", "receipt"}:
        raise ValueError("gateway inbox reservation source must be request or receipt")
    request_id = _request_id(payload)
    owner = json.dumps(gateway_inbox_owner(payload), ensure_ascii=False, separators=(",", ":"))
    size = _request_bytes(payload)
    if size > GATEWAY_INTAKE_MAX_BYTES:
        raise GatewayInboxRefused("GATEWAY_INBOX_PAYLOAD_TOO_LARGE", bound="request_bytes",
                                  limit=GATEWAY_INTAKE_MAX_BYTES, requested=size)
    if kept_files.is_enabled(paths.root, scope="gateway"):
        yield from _reserve_with_original(paths, policy, request_id, owner, size, source)
        return
    try:
        try:
            ticket = _admit(paths, policy, request_id, owner, size, source)
        except GatewayInboxRefused as refusal:
            if not refusal.retryable or not _reap(paths):
                raise
            ticket = _admit(paths, policy, request_id, owner, size, source)
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise _admission_failure(exc) from exc
    try:
        yield
    except BaseException:
        try:
            absent = not _reservation_has_authority(paths, request_id, source)
        except OSError:
            absent = False  # 读不明不等于已确认未提交。
        if absent:
            try:
                _remove(paths, request_id, ticket)
            except (sqlite3.Error, OSError, ValueError):
                # 本调用已退出且明确没有原承诺。后续对账带同一 ticket 验证撤销。
                _remember_aborted(ticket)
                _schedule_return(paths, request_id)
        raise
