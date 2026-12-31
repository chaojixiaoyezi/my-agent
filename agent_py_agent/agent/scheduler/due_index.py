from __future__ import annotations

"""Process-wide due-owner projection for owner-local scheduler ledgers.

Owner ``store.json`` files define scheduler jobs and run identities. Each
owner-local claim clock stores renewal times. The global due-owner index only
projects earliest wake times and every dispatch revalidates its owner ledger.
"""

import json
import logging
import os
import sqlite3
import threading
import time
from collections import OrderedDict, defaultdict
from collections.abc import Mapping
from contextlib import ExitStack, closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from heapq import heapify, heappop, heappush
from pathlib import Path
from stat import S_ISDIR, S_ISREG
from typing import Any

from ..common import step_looks
from ..common.json_io import LocalIOBudgetExpired, check_io_deadline
from ..common.nofollow_fs import open_directory_beneath
from ..common.settled_files import settled_answer
from ..common.step_looks import step_real_path
from ..io.projection_read_error import ProjectionReadUnavailableError
from ..io.sqlite_connection import TrackedSQLiteConnection, sqlite_error_details
from ..io.sqlite_scope import (
    DamagedProjection,
    current_sqlite_owner,
    ensure_private_sqlite_birth,
    raise_projection_damage,
    rebuild_damaged_projection,
    scoped_budgeted_connection,
    sqlite_connection_factory,
    sqlite_lane_read_scope,
    step_budgeted_read,
)
from ..owner_activity_index import next_hint_revision
from ..storage_backend import ensure_sqlite_wal
from .source_owner_index import (
    SchedulerSourceOwnerIndex,
    create_source_owner_schema,
)
from .timer_service import TIMER_WALL_CLOCK_JUMP_SECONDS, WallClockWatch

_SCHEMA_VERSION = 3
_SCHEMA_INIT_LOCK = threading.Lock()
_SCHEMA_INITIALIZED_DBS: OrderedDict[str, tuple[int, int, int]] = OrderedDict()
_SCHEMA_INITIALIZED_MAX = 256
_ACTIVE_RUN_STATUSES = frozenset({"queued", "claimed", "running", "waiting"})
_LEGACY_SCAN_KEY = "owner_scheduler_ledgers_v1"
# 旧投影可能包含原派发错峰窗口，迁移期间据此提前复核真实预约时间。
_LEGACY_MONITOR_JITTER_WINDOW_SECONDS = 30
_DUE_LISTENER_LOCK = threading.Lock()
_DUE_LISTENERS: dict[str, dict[object, Any]] = {}
_DUE_LISTENER_FAILURES: dict[str, int] = {}
_GATEWAY_DUE_CONSUMERS = {}
_GATEWAY_PICKUP_WINDOWS = {}
_LOGGER = logging.getLogger(__name__)
# 只在开连接的同步调用中绑定读租期，连接及游标都不放进跨请求状态。
_DUE_READ_SCOPE = ContextVar("scheduler_due_read_scope", default=None)


def _open_options(deadline):
    # 物理工厂是车道内部选择，保留原连接入口和逐次 deadline 观察点。
    from ..io.sqlite_pool import capacity_class

    options = {} if deadline is None else {"before_connect": lambda: check_io_deadline(deadline)}
    if current_sqlite_owner() is not None and capacity_class() == "ordinary":
        options["factory"] = sqlite_connection_factory()
    return options


def _reset_timeout(db, timeout, deadline):
    check_io_deadline(deadline)
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic())
    db.execute(f"PRAGMA busy_timeout={max(0, int(timeout * 1000))}")


class SchedulerDueIndexError(RuntimeError):
    """The scheduler projection cannot be read or updated safely."""


@dataclass(frozen=True)
class DueOwner:
    provider: str
    owner_kind: str
    owner_id: str
    next_due_at: float
    recheck_projection: bool = False


@dataclass(frozen=True)
class _LegacyOwnerLedger:
    provider: str
    owner_kind: str
    owner_id: str
    path: Path


# LLM: 到期唤醒全局 SQLite 索引投影，权威 job 状态仍在 owner 账本；按物理文件指纹缓存 schema 初始化，改动须同步 test_scheduler_due_index.py。
# 类用途: 维护跨 owner 的最近到期时刻索引与监控短编号分配，供网关后台按时唤醒目标 owner。
class SchedulerDueIndex(SchedulerSourceOwnerIndex):
    """SQLite projection used only to wake the correct owner at the right time."""

    def __init__(self, path: str | Path) -> None:
        self.path = step_real_path(Path(path).expanduser())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._legacy_retry: tuple[Path, list[_LegacyOwnerLedger]] | None = None
        self._ensure_schema()

    def add_due_listener(self, fn):
        """同物理库的所有实例共享提交后提示；返回解除注册函数。"""
        key, token = str(self.path), object()
        with _DUE_LISTENER_LOCK:
            _DUE_LISTENERS.setdefault(key, {})[token] = fn

        def remove():
            with _DUE_LISTENER_LOCK:
                listeners = _DUE_LISTENERS.get(key, {})
                listeners.pop(token, None)
                if not listeners:
                    _DUE_LISTENERS.pop(key, None)
        return remove

    def add_gateway_due_consumer(self, notice, later):
        """注册同一 Gateway 的轻量入口，注册本身不修改到期权威。"""
        key = str(self.path)
        # owner 冷建、退役重建和重复领取不代表网关重启。登记只活到同代消费者退出。
        registration = (notice, later, time.time(), WallClockWatch())
        with _DUE_LISTENER_LOCK:
            _GATEWAY_DUE_CONSUMERS[key] = registration

        def remove():
            with _DUE_LISTENER_LOCK:
                if _GATEWAY_DUE_CONSUMERS.get(key) is registration:
                    del _GATEWAY_DUE_CONSUMERS[key]

        return remove

    def gateway_started_at(self):
        """同一物理到期库当前连续服务的起点，不从租约或旧心跳推断。"""
        with _DUE_LISTENER_LOCK:
            consumer = _GATEWAY_DUE_CONSUMERS.get(str(self.path))
            return consumer[2] if consumer is not None else None

    def gateway_clock_moved_at(self):
        """网关在场期间墙钟最近一次被拨动后的时刻，没拨动过时返回 None。"""
        with _DUE_LISTENER_LOCK:
            consumer = _GATEWAY_DUE_CONSUMERS.get(str(self.path))
            if consumer is None:
                return None
            consumer[3].moved()
            return consumer[3].moved_at

    def bind_gateway_pickups(self, window):
        """仅在网关存活期间共享同一物理到期库的负载观测，旧代退出不得摘掉新代。"""
        key = str(self.path)
        with _DUE_LISTENER_LOCK:
            _GATEWAY_PICKUP_WINDOWS[key] = window

        def remove():
            with _DUE_LISTENER_LOCK:
                if _GATEWAY_PICKUP_WINDOWS.get(key) is window:
                    del _GATEWAY_PICKUP_WINDOWS[key]

        return remove

    def gateway_pickups(self):
        # 未装配网关的宿主不去争用全局监听器锁；有登记时仍在原锁内选取同库当前代。
        if not _GATEWAY_PICKUP_WINDOWS:
            return None
        with _DUE_LISTENER_LOCK:
            return _GATEWAY_PICKUP_WINDOWS.get(str(self.path))

    def publish_covered_later_due(self, owner, next_due_at, *, confirmed_at, deadline):
        """Gateway 后置更新只入队。其它宿主保持原有直接发布。"""
        with _DUE_LISTENER_LOCK:
            consumer = _GATEWAY_DUE_CONSUMERS.get(str(self.path))
        if consumer is None:
            return self.publish_later_due(owner, next_due_at, confirmed_at=confirmed_at, deadline=deadline)
        try:
            consumer[1](_owner_key(owner), next_due_at, confirmed_at)
        except Exception as exc:
            _LOGGER.warning(
                "SCHEDULER_LATER_DUE_ENQUEUE_FAILED error_type=%s effect_outcome=lease_committed "
                "prior_projection=covered next_action=recheck_due_projection",
                type(exc).__name__, exc_info=True,
            )
        return None

    @property
    def listener_failures(self):
        with _DUE_LISTENER_LOCK:
            return _DUE_LISTENER_FAILURES.get(str(self.path), 0)

    @contextmanager
    def _read_connection(self, *, deadline=None):
        """读写共用连接入口。读租期由调用方持有，查完仍要验证文件代次。"""
        options = {} if deadline is None else {"deadline": deadline}
        with step_looks.managed_once(sqlite_lane_read_scope), ExitStack() as lease:
            token = _DUE_READ_SCOPE.set((self, lease))
            try:
                conn = self._connect(**options)
            finally:
                _DUE_READ_SCOPE.reset(token)
            yield conn

    def next_due_at(self, owner=None, *, deadline=None, conservative_legacy=False) -> float | None:
        """返回可再次领取的时间，保留现有有效租约而不制造忙醒。"""
        where, args = "", ()
        if owner is not None:
            where = "WHERE provider=? AND owner_kind=? AND owner_id=?"
            args = _owner_key(owner) if isinstance(owner, dict) else tuple(owner)
        query = f"SELECT MIN(MAX(next_due_at,lease_until)) FROM scheduler_due_owners {where}"
        if conservative_legacy and owner is None:
            # 一条语句、同一快照，两侧均保留原有 MIN 表达式索引。
            query += (
                f"UNION ALL SELECT MIN(MAX(next_due_at - {_LEGACY_MONITOR_JITTER_WINDOW_SECONDS}, lease_until)) "
                "FROM scheduler_due_owners WHERE projection_at IS NOT updated_at"
            )

        def soonest(conn):
            return min((float(due) for due, in conn.execute(query, args) if due is not None), default=None)

        def look():
            try:
                with self._read_connection(deadline=deadline) as conn:
                    return soonest(conn)
            except ProjectionReadUnavailableError as exc:
                if exc.retryable is not True:
                    raise
            # 没有别的连接开着这个库时只能看快照，看的当口有人提交，这一眼就作废。换成平常的连接再看一遍，不受别人提交影响。
            with self._projection_writer(deadline=deadline) as conn:
                return soonest(conn)

        # 只由库里的行决定，不随时间变；库和它的 -wal 都没动过，上次读到的就还算数。
        return settled_answer(f"scheduler next due {self.path} {args} {query}", (self.path, f"{self.path}-wal"), look)

    def _notify_due_change(self, owner, *, deadline=None, wake_before=None, committed_hint=None):
        key = str(self.path)
        with _DUE_LISTENER_LOCK:
            listeners = tuple(_DUE_LISTENERS.get(key, {}).values())
            consumer = _GATEWAY_DUE_CONSUMERS.get(key)
        if consumer is not None:
            try:
                consumer[0](owner, wake_before)
            except Exception as exc:
                _LOGGER.warning(
                    "SCHEDULER_DUE_NOTICE_ENQUEUE_FAILED error_type=%s effect_outcome=projection_committed "
                    "next_action=authoritative_due_backstop",
                    type(exc).__name__, exc_info=True,
                )
        if not listeners:
            return
        revision = next_hint_revision() if committed_hint is None else committed_hint[1]
        options = {} if deadline is None else {"deadline": deadline}
        for listener in listeners:
            try:
                # 续租后移的有效时刻来自同一条 CAS；提交耗完写片时不再开连接或丢弃本次通知。
                if committed_hint is not None:
                    listener(owner, committed_hint[0], revision)
                elif deadline is None or time.monotonic() < deadline:
                    listener(owner, self.next_due_at(owner, **options), revision)
                else:
                    return
            except Exception:
                # 已提交的权威结果不被可丢失提示或索引读失败反转。
                with _DUE_LISTENER_LOCK:
                    _DUE_LISTENER_FAILURES[key] = _DUE_LISTENER_FAILURES.get(key, 0) + 1

    # LLM: 展示编号使用原全局 SQLite 的原子分配器，唯一 job 仍在 owner 账；丢弃的预留允许留空号，不回收编号。
    #   先退出原事务再立即close短连接，_connect仍返回原始SQLite连接以兼容既有hook。
    # 函数用途: 为同一部署的监控分配不冲突的 job01 编号，完成后立即释放连接。
    def allocate_job_alias(self) -> str:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("CREATE TABLE IF NOT EXISTS scheduler_job_numbers (number INTEGER PRIMARY KEY AUTOINCREMENT)")
            cursor = conn.execute("INSERT INTO scheduler_job_numbers DEFAULT VALUES")
            number = cursor.lastrowid
            conn.commit()
        return f"job{number:02d}"

    # LLM: 索引仍非执行权威；新时间相等或有效租约内向后推进不得清租，更早工作才能提前重新领取。
    #   原提交/回滚完成后立即归还连接，异常归类和租约门不变。
    # 函数用途: 更新 owner 到期投影并释放连接，保留未过期且不阻挡更早工作的领取租约。
    def sync_owner(
        self,
        owner: dict[str, object],
        store: dict[str, object],
        *,
        now: float | None = None,
        deadline=None,
    ) -> float:
        current = float(time.time() if now is None else now)
        options = {} if deadline is None else {"deadline": deadline}
        return self.publish_due(owner, _earliest_due_at(store, now=current), now=current, **options)

    def publish_due(self, owner: dict[str, object], next_due_at: float, *, now: float, deadline=None,
                    expected_projection: tuple[float, float] | None = None) -> float | None:
        """发布由 owner 账本增量计算出的最早时间，保留原 owner 派发租约。"""
        provider, owner_kind, owner_id = _owner_key(owner)
        current = now
        options = {} if deadline is None else {"deadline": deadline}
        wake_before = None
        try:
            with self._projection_writer(**options) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                if expected_projection is not None:
                    row = conn.execute(
                        "SELECT next_due_at, updated_at FROM scheduler_due_owners "
                        "WHERE provider=? AND owner_kind=? AND owner_id=?",
                        (provider, owner_kind, owner_id),
                    ).fetchone()
                    if row is None or tuple(row) != expected_projection:
                        return None
                if next_due_at > 0:
                    published = conn.execute(
                        """
                        INSERT INTO scheduler_due_owners (
                            provider, owner_kind, owner_id, next_due_at, lease_until, updated_at, projection_at
                        ) VALUES (?, ?, ?, ?, 0, ?, ?)
                        ON CONFLICT(provider, owner_kind, owner_id) DO UPDATE SET
                            next_due_at = excluded.next_due_at,
                            lease_until = CASE
                                WHEN scheduler_due_owners.next_due_at = excluded.next_due_at
                                THEN scheduler_due_owners.lease_until
                                WHEN scheduler_due_owners.lease_until > ?
                                     AND excluded.next_due_at >= scheduler_due_owners.next_due_at
                                THEN scheduler_due_owners.lease_until
                                ELSE 0
                            END,
                            updated_at = excluded.updated_at,
                            projection_at = excluded.projection_at,
                            projection_retry_at = 0
                        WHERE excluded.updated_at >= scheduler_due_owners.updated_at
                        RETURNING MAX(next_due_at, lease_until)
                        """,
                        (provider, owner_kind, owner_id, next_due_at, current, current, current),
                    ).fetchall()
                    if published:
                        wake_before = float(published[0][0])
                else:
                    conn.execute(
                        """
                        DELETE FROM scheduler_due_owners
                        WHERE provider = ? AND owner_kind = ? AND owner_id = ?
                        """,
                        (provider, owner_kind, owner_id),
                    )
                conn.commit()
        except (OSError, sqlite3.Error) as exc:
            raise SchedulerDueIndexError("scheduler due index update failed") from exc
        self._notify_due_change((provider, owner_kind, owner_id),
                                wake_before=wake_before, **options)
        return next_due_at

    def owner_due_projection(self, owner: dict[str, object], *, deadline: float) -> tuple[float, float] | None:
        """点查已发表到期与代次，派发租约单独保留，不作为原账覆盖证明。"""
        try:
            try:
                check_io_deadline(deadline)
            except LocalIOBudgetExpired as exc:
                from ..io.readonly_sqlite import projection_read_failure

                raise projection_read_failure(exc, self.path, "not_started") from exc
            key = self.path, _owner_key(owner)
            prior = step_looks.known_record(SchedulerDueIndex.owner_due_projection, key)
            if prior is not None:
                return prior[0]
            with self._read_connection(deadline=deadline) as conn:
                row = conn.execute(
                    "SELECT next_due_at, updated_at FROM scheduler_due_owners "
                    "WHERE provider=? AND owner_kind=? AND owner_id=?",
                    key[1],
                ).fetchone()
        except (OSError, sqlite3.Error) as exc:
            raise SchedulerDueIndexError("scheduler due projection read failed") from exc
        answer = (float(row[0]), float(row[1])) if row is not None else None
        step_looks.remember_record(SchedulerDueIndex.owner_due_projection, key, (answer,))
        return answer

    def repair_due_projection_page(
        self, home_root: Path, *, now: float, limit: int, retry_delay: float, slice_seconds: float,
    ) -> float | None:
        """分片复核旧版写入或重复领取的索引行，续点和失败退避留在同一索引。"""
        from ..user_space.owner_quota import OwnerQuotaExceeded, OwnerQuotaUnavailable
        from ..user_space.owner_resolver import OwnerIdentity, resolve_owner_home
        from .repository import SchedulerRepository, SchedulerStateError

        deadline = time.monotonic() + slice_seconds
        self._restamp_future_rows(deadline)
        with self._read_connection(deadline=deadline) as conn:
            rows = conn.execute(
                "SELECT provider, owner_kind, owner_id, next_due_at, updated_at FROM scheduler_due_owners "
                "WHERE projection_at IS NOT updated_at AND projection_retry_at <= ? "
                "ORDER BY projection_retry_at, next_due_at, provider, owner_kind, owner_id LIMIT ?",
                (now, limit),
            ).fetchall()
        for provider, kind, identity, due, updated_at in rows:
            if time.monotonic() >= deadline:
                break
            expected = (float(due), float(updated_at))
            try:
                if (provider, kind, identity) == ("local", "main", "main"):
                    owner_identity = OwnerIdentity.local_main()
                elif kind == "user":
                    owner_identity = OwnerIdentity.provider_user(provider, identity)
                elif kind == "group":
                    owner_identity = OwnerIdentity.provider_group(provider, identity)
                else:
                    raise ValueError("scheduler due projection owner identity is invalid")
                owner = resolve_owner_home(home_root, owner_identity)
                try:
                    os.close(open_directory_beneath(home_root, owner.scheduler_dir.relative_to(home_root).parts))
                except FileNotFoundError:
                    self.publish_due(
                        {"provider": provider, "kind": kind, "id": identity}, 0.0, now=max(time.time(), expected[1]),
                        deadline=deadline, expected_projection=expected,
                    )
                    continue
                repo = SchedulerRepository(
                    owner.scheduler_dir, owner_provider=provider, owner_kind=kind, owner_id=owner.owner_id,
                    due_owner_id=identity, due_index=self, initialize_storage=False,
                )
                repo.replan_after_clock_moved_back()
                repo.refresh_due_projection(expected, now=now, deadline=deadline, commit_slice=slice_seconds)
            except (OSError, ValueError, sqlite3.Error, SchedulerDueIndexError, SchedulerStateError,
                    OwnerQuotaExceeded, OwnerQuotaUnavailable) as exc:
                # 坏账、锁忙或空间用完只延后该行，后面的 owner 仍可推进。
                retry_deadline = time.monotonic() + slice_seconds
                with closing(self._connect(deadline=retry_deadline)) as conn, conn:
                    conn.execute(
                        "UPDATE scheduler_due_owners SET projection_retry_at=? "
                        "WHERE provider=? AND owner_kind=? AND owner_id=? AND next_due_at=? AND updated_at=? "
                        "AND projection_at IS NOT updated_at",
                        (now + retry_delay, provider, kind, identity, *expected),
                    )
                _LOGGER.warning("SCHEDULER_DUE_PROJECTION_RETRY reason=%s next_action=retry_projection",
                                getattr(exc, "error_code", type(exc).__name__))
        with self._read_connection(deadline=time.monotonic() + slice_seconds) as conn:
            retry_at = conn.execute(
                "SELECT MIN(projection_retry_at) FROM scheduler_due_owners WHERE projection_at IS NOT updated_at",
            ).fetchone()[0]
        return float(retry_at) if retry_at is not None else None

    def _restamp_future_rows(self, deadline):
        """墙钟被向后拨动后，原来的行带着将来的写入时刻，会把新发布当成旧数据拒绝。改成待复核。"""
        newer = "SELECT 1 FROM scheduler_due_owners WHERE updated_at>? LIMIT 1"
        with self._read_connection(deadline=deadline) as conn:
            if conn.execute(newer, (time.time() + TIMER_WALL_CLOCK_JUMP_SECONDS,)).fetchone() is None:
                return
        with self._projection_writer(deadline=deadline) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            # 持有写权后再读钟，已提交的行不会晚于这一刻，除非墙钟被拨回。
            current = time.time()
            conn.execute(
                "UPDATE scheduler_due_owners SET updated_at=?, projection_at=NULL, projection_retry_at=0, lease_until=0 "
                "WHERE updated_at>?", (current, current + TIMER_WALL_CLOCK_JUMP_SECONDS),
            )
            conn.commit()

    def publish_later_due(
        self, owner: dict[str, object], next_due_at: float, *, confirmed_at: float, deadline: float,
    ) -> bool:
        """刷新既有偏早投影，保留更新的发表及已移除的 owner 行。"""
        key = _owner_key(owner)
        try:
            with self._projection_writer(deadline=deadline) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                changed = conn.execute(
                    "UPDATE scheduler_due_owners SET next_due_at=?, updated_at=?, "
                    "projection_at=CASE WHEN projection_at IS updated_at THEN ? ELSE projection_at END, "
                    "lease_until=CASE WHEN lease_until>? THEN lease_until ELSE 0 END "
                    "WHERE provider=? AND owner_kind=? AND owner_id=? "
                    "AND next_due_at>0 AND next_due_at<? AND updated_at<? "
                    "RETURNING MAX(next_due_at, lease_until)",
                    (next_due_at, confirmed_at, confirmed_at, confirmed_at, *key, next_due_at, confirmed_at),
                ).fetchall()
                # 在 SQLite 仍串行化写者时为 CAS 快照定序；回滚可以留号，绝不能发布。
                # 提交后才取号会让晚送达的旧快照压过另一个写者已经发布的新提示。
                hint = (float(changed[0][0]), next_hint_revision()) if changed else None
                conn.commit()
        except (OSError, sqlite3.Error) as exc:
            raise SchedulerDueIndexError("scheduler later due index update failed") from exc
        if hint is not None:
            self._notify_due_change(key, committed_hint=hint)
        return hint is not None

    # 按到期顺序在同一事务内领取并登记租期，释放连接后才发布变更。
    def claim_due_owners(
        self,
        *,
        now: float | None = None,
        limit: int = 8,
        lease_seconds: float = 30.0,
        slow_seconds: float | None = None,
        conservative_legacy: bool = False,
        observe_claim=None,
    ) -> list[DueOwner]:
        current = float(time.time() if now is None else now)
        selected_limit = max(1, min(int(limit or 1), 1024))
        lease_until = current + max(1.0, float(lease_seconds or 1.0))
        try:
            if conservative_legacy:
                # 仅旧账提前；已知未来的当前投影不因错峰窗进入空写事务。
                first = self.next_due_at(conservative_legacy=True)
                if first is None or first > current:
                    return []
            with closing(self._connect()) as conn, conn:
                if not conservative_legacy and conn.execute(
                    "SELECT 1 FROM scheduler_due_owners WHERE next_due_at<=? AND lease_until<=? LIMIT 1",
                    (current, current),
                ).fetchone() is None:
                    return []
                conn.execute("BEGIN IMMEDIATE")
                rows = conn.execute(
                    """
                    SELECT provider, owner_kind, owner_id, next_due_at, updated_at, lease_until
                    FROM scheduler_due_owners
                    WHERE next_due_at <= ? AND lease_until <= ?
                    ORDER BY next_due_at, provider, owner_kind, owner_id
                    LIMIT ?
                    """,
                    (current, current, selected_limit),
                ).fetchall()
                if conservative_legacy and len(rows) < selected_limit:
                    # 投影修复在独立工位推进，旧错峰值仍能及时登记到原 owner 预约器。
                    rows.extend(conn.execute(
                        "SELECT provider, owner_kind, owner_id, next_due_at, updated_at, lease_until FROM scheduler_due_owners "
                        "WHERE next_due_at > ? AND next_due_at <= ? AND lease_until <= ? "
                        "AND projection_at IS NOT updated_at "
                        "ORDER BY next_due_at, provider, owner_kind, owner_id LIMIT ?",
                        (current, current + _LEGACY_MONITOR_JITTER_WINDOW_SECONDS, current,
                         selected_limit - len(rows)),
                    ).fetchall())
                claimed = []
                updates = []
                for row in rows:
                    key = row["provider"], row["owner_kind"], row["owner_id"]
                    due = row["next_due_at"]
                    until = min(lease_until, current + 1.0) if due > current else lease_until
                    # 只比对上一租约的内存回执，不在领取路径打开任何 owner 文件。
                    recheck = (observe_claim is not None and due <= current and observe_claim(
                        key, (due, row["updated_at"], row["lease_until"]), until,
                    ))
                    claimed.append(DueOwner(*key, due, recheck))
                    updates.append((until, recheck, *key))
                if updates:
                    conn.executemany(
                        """
                        UPDATE scheduler_due_owners
                        SET lease_until = ?,
                            projection_at = CASE WHEN ? THEN NULL ELSE projection_at END
                        WHERE provider = ? AND owner_kind = ? AND owner_id = ?
                        """,
                        updates,
                    )
                conn.commit()
        except (OSError, sqlite3.Error) as exc:
            raise SchedulerDueIndexError("scheduler due index claim failed") from exc
        for row in rows:
            self._notify_due_change((str(row["provider"]), str(row["owner_kind"]), str(row["owner_id"])))
        if rows and slow_seconds is not None:
            from .schedule import log_scheduler_latency

            for row in rows:
                log_scheduler_latency(
                    stage="owner_due_claim", outcome="due_lease_acquired",
                    owner=(str(row["provider"]), str(row["owner_kind"]), str(row["owner_id"])),
                    age=current - float(row["next_due_at"]), threshold=slow_seconds, due_index=True,
                )
        return claimed

    # 函数用途: 受控修复旧账到期投影，保留迁移语义并及时释放SQLite连接。
    def repair_legacy_owner_ledgers(self, owners_dir: str | Path) -> dict[str, int | bool]:
        """One-time projection rebuild for jobs created before this index existed."""

        if self._migration_complete(_LEGACY_SCAN_KEY):
            self._legacy_retry = None
            return {"completed": True, "scanned": 0, "indexed": 0, "errors": 0}
        root = Path(owners_dir)
        pending = self._legacy_retry
        try:
            ledgers = pending[1] if pending is not None and pending[0] == root else _discover_legacy_owner_ledgers(root)
            rows, failed = _load_legacy_due_rows(ledgers)
        except OSError as exc:
            raise SchedulerDueIndexError("scheduler due index legacy scan failed") from exc
        try:
            with closing(self._connect()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.executemany(
                    """
                    INSERT INTO scheduler_due_owners (
                        provider, owner_kind, owner_id, next_due_at, lease_until, updated_at
                    ) VALUES (?, ?, ?, ?, 0, ?)
                    ON CONFLICT(provider, owner_kind, owner_id) DO UPDATE SET
                        next_due_at = excluded.next_due_at,
                        lease_until = CASE
                            WHEN scheduler_due_owners.next_due_at = excluded.next_due_at
                            THEN scheduler_due_owners.lease_until
                            ELSE 0
                        END,
                        updated_at = excluded.updated_at
                    WHERE excluded.updated_at >= scheduler_due_owners.updated_at
                    """,
                    rows,
                )
                if not failed:
                    conn.execute(
                        """
                        INSERT INTO scheduler_due_meta (key, value, updated_at)
                        VALUES (?, 'complete', ?)
                        ON CONFLICT(key) DO UPDATE SET
                            value = excluded.value,
                            updated_at = excluded.updated_at
                        """,
                        (_LEGACY_SCAN_KEY, time.time()),
                    )
                conn.commit()
        except (OSError, sqlite3.Error) as exc:
            raise SchedulerDueIndexError("scheduler due index legacy repair failed") from exc
        # 只在已提交的轮次推进续点。进程重启时仍由持久完成标记控制全量补扫。
        self._legacy_retry = (root, failed) if failed else None
        for provider, kind, identity, due, _updated in rows:
            self._notify_due_change((provider, kind, identity), wake_before=due)
        return {
            "completed": not failed,
            "scanned": len(ledgers),
            "indexed": len(rows),
            "errors": len(failed),
        }

    # LLM: 快照仅返回已取出的行数据，原读取异常包装保持；退出事务后立即close，不依赖GC释放句柄。
    # 函数用途: 读取按到期顺序排列的owner投影并关闭本次连接。
    def snapshot(self) -> list[DueOwner]:
        try:
            with closing(self._connect()) as conn, conn:
                rows = conn.execute(
                    """
                    SELECT provider, owner_kind, owner_id, next_due_at
                    FROM scheduler_due_owners
                    ORDER BY next_due_at, provider, owner_kind, owner_id
                    """
                ).fetchall()
        except (OSError, sqlite3.Error) as exc:
            raise SchedulerDueIndexError("scheduler due index read failed") from exc
        return [
            DueOwner(
                provider=str(row["provider"]),
                owner_kind=str(row["owner_kind"]),
                owner_id=str(row["owner_id"]),
                next_due_at=float(row["next_due_at"]),
            )
            for row in rows
        ]

    @contextmanager
    def _projection_writer(self, *, deadline=None):
        # 只缓存写投影用的物理句柄，读仍走原只读代次门和 WAL 覆盖核验。
        options = {} if deadline is None else {"deadline": deadline}
        check_io_deadline(deadline)
        step_looks.forget_records(SchedulerDueIndex.owner_due_projection)
        with scoped_budgeted_connection(self.path, "due", partial(self._connect, **options),
                                        prepare=lambda db: _reset_timeout(db, 10.0, deadline), shared_index=True) as db:
            yield db

    def _connect(self, *, deadline=None) -> sqlite3.Connection:
        scope = _DUE_READ_SCOPE.get()
        if scope is not None and scope[0] is self:
            from ..io.readonly_sqlite import readonly_sqlite_connection

            return scope[1].enter_context(readonly_sqlite_connection(
                self.path, deadline=deadline, timeout=10.0, stable_wal_snapshot=True, require_private_directory=False,
            ))
        step_looks.forget_records(SchedulerDueIndex.owner_due_projection)
        from ..io.sqlite_pool import open_budgeted_sqlite
        timeout = 10.0 if deadline is None else max(0.0, min(10.0, deadline - time.monotonic()))
        options = _open_options(deadline)
        conn = open_budgeted_sqlite(self.path, timeout=timeout, isolation_level=None, **options)
        try:
            conn.row_factory = sqlite3.Row
            _reset_timeout(conn, timeout, deadline)
            return conn
        except BaseException:
            conn.close()
            raise

    # LLM: 缓存只绑定实际验证的文件代次；换代有界重试且不发布旧成功；短连接始终close，不遗留WAL锁。
    # 函数用途: 热构造只stat不连接SQLite；进程冷启动验证已有表，新库才执行DDL与版本写入。
    def _ensure_schema(self) -> None:
        try:
            with _SCHEMA_INIT_LOCK:
                key, identity = str(self.path), _schema_file_key(self.path)
                if identity is not None and _SCHEMA_INITIALIZED_DBS.get(key) == identity:
                    _SCHEMA_INITIALIZED_DBS.move_to_end(key)
                    return
                _SCHEMA_INITIALIZED_DBS.pop(key, None)
                for _attempt in range(3):
                    try:
                        identity = self._initialize_current_schema()
                    except sqlite3.DatabaseError as error:
                        if sqlite_error_details(error).get("category") != "structural":
                            raise
                        # 全体用户共用的到期投影坏了不能让网关起不来。各 owner 的 store.json 才是账本；
                        # 新库没有补扫完成标记，原启动补扫会把全部 owner 重新登记，轮次只会晚到。
                        rebuild_damaged_projection(self.path, error, lambda: {"source": "owner_scheduler_ledgers"})
                        _LOGGER.warning("SCHEDULER_DUE_INDEX_REBUILT path=%s reason=%s", self.path, error)
                        continue
                    if identity is None:
                        continue
                    _SCHEMA_INITIALIZED_DBS[key] = identity
                    _SCHEMA_INITIALIZED_DBS.move_to_end(key)
                    while len(_SCHEMA_INITIALIZED_DBS) > _SCHEMA_INITIALIZED_MAX:
                        _SCHEMA_INITIALIZED_DBS.popitem(last=False)
                    return
                raise SchedulerDueIndexError("scheduler due index changed during initialization")
        except (OSError, sqlite3.Error) as exc:
            raise SchedulerDueIndexError("scheduler due index initialization failed") from exc

    # LLM: 连接前后及关闭后均核对物理文件身份；换代只返回None交调用方有界重试，不发布缓存或旧成功。
    # 函数用途: 用必关闭的短连接验证/初始化当前库，返回可以安全发布的schema文件代次。
    def _initialize_current_schema(self) -> tuple[int, int, int] | None:
        before = _schema_file_key(self.path, allow_empty=True)
        with closing(self._connect()) as conn, conn:
            connected = _schema_file_key(self.path, allow_empty=True)
            if connected is None or (before is not None and connected != before):
                return None
            initialized = (conn.execute("PRAGMA user_version").fetchone()[0] == _SCHEMA_VERSION
                           and conn.execute("SELECT count(*) FROM sqlite_master WHERE type='table' "
                                            "AND name IN ('scheduler_due_owners', 'scheduler_due_meta', 'scheduler_source_owners')").fetchone()[0] == 3)
            ensure_sqlite_wal(conn)
            if not initialized:
                _create_due_schema(conn)
            _ensure_due_projection_schema(conn)
        after = _schema_file_key(self.path)
        return after if after == connected else None

    # LLM: 只查原迁移标记，查询或异常后均关闭连接；不改标记或吞掉原SQLite读取错误。
    # 函数用途: 用短连接检查指定迁移是否完成。
    def _migration_complete(self, key: str) -> bool:
        try:
            with closing(self._connect()) as conn, conn:
                row = conn.execute(
                    "SELECT value FROM scheduler_due_meta WHERE key = ?",
                    (key,),
                ).fetchone()
        except (OSError, sqlite3.Error) as exc:
            raise SchedulerDueIndexError("scheduler due index migration state read failed") from exc
        return bool(row is not None and str(row["value"]) == "complete")


# LLM: 仅非空普通文件可命中schema缓存；空文件身份仅用于初始化前后代次核对，不按业务mtime重复建表。
# 函数用途: 取得SQLite文件的设备/inode/版本键，缺失或空文件交给原初始化路径。
def _schema_file_key(path: Path, *, allow_empty: bool = False) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return ((int(st.st_dev), int(st.st_ino), _SCHEMA_VERSION)
            if S_ISREG(st.st_mode) and (allow_empty or st.st_size > 0) else None)


# LLM: 只在版本/表验证未通过时执行原schema定义；不改owner权限、业务表内容或claim协议。
# 函数用途: 初始化原due表、元数据表、到期索引和schema版本。
def _create_due_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS scheduler_due_owners (
        provider TEXT NOT NULL, owner_kind TEXT NOT NULL, owner_id TEXT NOT NULL,
        next_due_at REAL NOT NULL, lease_until REAL NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL, PRIMARY KEY (provider, owner_kind, owner_id))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS scheduler_due_meta (
        key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at REAL NOT NULL)""")
    conn.execute("""CREATE INDEX IF NOT EXISTS scheduler_due_owner_ready_idx
        ON scheduler_due_owners (next_due_at, lease_until)""")
    create_source_owner_schema(conn)
    conn.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")


def _ensure_due_projection_schema(conn: sqlite3.Connection) -> None:
    query = "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='scheduler_due_owners' AND name IN (?, ?, ?)"
    refresh = "scheduler_due_projection_refresh_idx"
    early_wake = "scheduler_due_projection_early_wake_idx"
    wake = "scheduler_due_owner_wake_idx"
    indexes = (refresh, early_wake, wake)
    if len(conn.execute(query, indexes).fetchall()) == len(indexes):
        return
    # 1203 写入只更新原 updated_at。两值失配时用原账重建，回滚仍能正常读取和写入原列。
    conn.execute("BEGIN IMMEDIATE")
    installed = {row[0] for row in conn.execute(query, indexes)}
    # 租约参与最早可领取时间。恢复旧库和缺索引的同版库均需保证 MIN(MAX(...)) 可直接定位端点。
    if wake not in installed:
        conn.execute("""CREATE INDEX scheduler_due_owner_wake_idx
            ON scheduler_due_owners (MAX(next_due_at, lease_until))""")
    if refresh not in installed:
        conn.execute("ALTER TABLE scheduler_due_owners ADD COLUMN projection_at REAL")
        conn.execute("ALTER TABLE scheduler_due_owners ADD COLUMN projection_retry_at REAL NOT NULL DEFAULT 0")
        conn.execute(
            "CREATE INDEX scheduler_due_projection_refresh_idx ON scheduler_due_owners "
            "(projection_retry_at, next_due_at, provider, owner_kind, owner_id) "
            "WHERE projection_at IS NOT updated_at"
        )
    if early_wake not in installed:
        conn.execute(
            "CREATE INDEX scheduler_due_projection_early_wake_idx ON scheduler_due_owners "
            f"(MAX(next_due_at - {_LEGACY_MONITOR_JITTER_WINDOW_SECONDS}, lease_until)) "
            "WHERE projection_at IS NOT updated_at"
        )
    conn.commit()


def _load_legacy_due_rows(
    ledgers: list[_LegacyOwnerLedger],
) -> tuple[list[tuple[str, str, str, float, float]], list[_LegacyOwnerLedger]]:
    rows: list[tuple[str, str, str, float, float]] = []
    failed: list[_LegacyOwnerLedger] = []
    for ledger in ledgers:
        row, unreadable = _read_legacy_due_row(ledger)
        if unreadable:
            failed.append(ledger)
        elif row is not None:
            rows.append(row)
    return rows, failed


def _discover_legacy_owner_ledgers(owners_dir: str | Path) -> list[_LegacyOwnerLedger]:
    ledgers: list[_LegacyOwnerLedger] = []
    for provider_dir in _child_directories(Path(owners_dir) / "providers"):
        ledgers.extend(_provider_legacy_owner_ledgers(provider_dir))
    return ledgers


def _provider_legacy_owner_ledgers(provider_dir: Path) -> list[_LegacyOwnerLedger]:
    return [
        *_bucket_legacy_owner_ledgers(provider_dir, "users", "user"),
        *_bucket_legacy_owner_ledgers(provider_dir, "groups", "group"),
    ]


def _bucket_legacy_owner_ledgers(
    provider_dir: Path,
    bucket: str,
    owner_kind: str,
) -> list[_LegacyOwnerLedger]:
    ledgers: list[_LegacyOwnerLedger] = []
    for owner_home in _child_directories(provider_dir / bucket):
        path = owner_home / "data" / "scheduler" / "store.json"
        try:
            if not S_ISREG(path.stat().st_mode):
                continue
        except FileNotFoundError:
            continue
        except OSError:
            # 暂时不可探测的旧账交给读取阶段登记重试。
            pass
        ledgers.append(_LegacyOwnerLedger(provider_dir.name, owner_kind, owner_home.name, path))
    return ledgers


def _read_legacy_due_row(
    ledger: _LegacyOwnerLedger,
) -> tuple[tuple[str, str, str, float, float] | None, bool]:
    try:
        # 重试续点可能已被退役或换成软链。按初次发现的目录边界重新核验。
        if not all(S_ISDIR(path.lstat().st_mode) for path in (ledger.path.parents[4], ledger.path.parents[2])):
            return None, False
        stat = ledger.path.stat()
        if not S_ISREG(stat.st_mode):
            return None, False
    except FileNotFoundError:
        return None, False
    except OSError:
        return None, True
    try:
        store = json.loads(ledger.path.read_text(encoding="utf-8"))
        if not isinstance(store, dict):
            raise ValueError("scheduler store must be an object")
        updated_at = _positive_timestamp(store.get("updated_at")) or stat.st_mtime
        next_due_at = _earliest_due_at(store, now=updated_at)
    except (OSError, UnicodeError, ValueError):
        return None, True
    if next_due_at <= 0:
        return None, False
    return (
        ledger.provider,
        ledger.owner_kind,
        ledger.owner_id,
        next_due_at,
        updated_at,
    ), False


def _owner_key(owner: dict[str, object]) -> tuple[str, str, str]:
    provider = str(owner.get("provider") or "").strip()
    owner_kind = str(owner.get("kind") or "").strip()
    owner_id = str(owner.get("id") or "").strip()
    if not provider or not owner_kind or not owner_id:
        raise SchedulerDueIndexError("scheduler due index owner identity is incomplete")
    return provider, owner_kind, owner_id


def _sole_unleased_run(runs):
    """只判断常见的单条快照；不额外遍历多个运行。"""
    if len(runs) == 1:
        row = next(iter(runs.values()))
        if isinstance(row, Mapping) and row.get("status") in {"queued", "waiting"}:
            return row
    return None


# LLM: 活动 job/rule 不再重复投影旧周期；queued 按派发、claimed/running 按租约唤醒，waiting 由原会话续接。
# 函数用途: 合并可运行规则与活动进程的真实关注时间，避免等待阶段用 now 重复唤醒 owner。
class SchedulerClaimClock:
    """持有 owner 活跃 claim 的续租时间，并维护有索引的到期最小值。

    身份、阶段和恢复历史仍由 store.json 决定。旧账本首次写时播种；
    没有同一 run/claim 身份的行不能为已释放或替换的 claim 续命。
    """

    # auto_vacuum 初始化时 SQLite 会在事务外先写一页头，先按这页核准配额。
    BOOTSTRAP_BYTES = 4096

    def __init__(self, path: Path) -> None:
        self.path = path

    def exists(self) -> bool:
        return self._file_info() is not None

    def file_size(self) -> int | None:
        info = self._file_info()
        return info.st_size if info is not None else None

    # 函数用途: 沿用开库前的检查，留下报错时要核对的文件身份。
    def _file_info(self):
        try:
            info = self.path.lstat()
        # absent: 未播种的时钟本来就没有文件，首写才建。
        except FileNotFoundError:
            return None
        if (not S_ISREG(info.st_mode) or info.st_nlink != 1
                or os.name != "nt" and info.st_uid != os.geteuid()):
            raise SchedulerDueIndexError("scheduler claim clock is not a private regular file")
        return info

    def connect(
        self, *, write: bool = False, timeout: float = 5.0, deadline: float | None = None,
    ) -> sqlite3.Connection:
        from ..io.sqlite_pool import open_budgeted_sqlite
        info = self._file_info()
        if write and info is None:
            ensure_private_sqlite_birth(self.path)
            # 首写可能由别人先发表，按实际打开的一代留身份。
            info = self._file_info()
        uri = self.path.as_uri() + ("?mode=rw" if write else "?mode=ro")
        check_io_deadline(deadline)
        options = _open_options(deadline)
        if not write and step_looks.in_step():
            options["factory"] = TrackedSQLiteConnection
        if deadline is not None:
            timeout = max(0.0, min(timeout, deadline - time.monotonic()))
        try:
            db = open_budgeted_sqlite(self.path, uri, uri=True, isolation_level=None, timeout=timeout, **options)
        except sqlite3.DatabaseError as error:
            raise_projection_damage(self.path, info, error)
        db._clock_file = info
        return db

    # 函数用途: 损坏的时钟只留证据，身份和阶段仍取自主账，首写按原流程播种。
    def _rebuild(self, damage):
        kept = rebuild_damaged_projection(self.path, damage.error, lambda: {"source": "owner_scheduler_ledger"},
                                          expected_identity=damage.identity)
        if kept is not None:
            _LOGGER.warning("SCHEDULER_CLAIM_CLOCK_DAMAGED kept_as=%s reason=%s", kept, damage.error)

    @contextmanager
    def _connection(self, *, write=False, timeout=5.0, deadline=None):
        # mode=ro 不向写句柄借；每次重新计算这一笔操作的忙等上限。
        check_io_deadline(deadline)
        if write:
            step_looks.forget_records(SchedulerClaimClock.apply_renewals)
        connect = partial(self.connect, write=write, timeout=timeout, deadline=deadline)
        reuse = not write and current_sqlite_owner() is None and step_looks.in_step()
        lease = (step_budgeted_read(self.path, connect, verify=self._file_info) if reuse else
                 scoped_budgeted_connection(self.path, "clock_rw" if write else "clock_ro", connect,
                                            prepare=lambda db: _reset_timeout(db, timeout, deadline)))
        with lease as db:
            try:
                if reuse:
                    _reset_timeout(db, timeout, deadline)
                yield db
            except sqlite3.DatabaseError as error:
                raise_projection_damage(self.path, db._clock_file, error, db)

    @contextmanager
    def write_scope(self, *, timeout: float = 5.0):
        """初始化与首次数据写共用事务，配额拒绝时不提交新 schema。"""
        with ExitStack() as stack:
            try:
                conn = stack.enter_context(self._writer(timeout))
            except DamagedProjection as damage:
                self._rebuild(damage)
                conn = stack.enter_context(self._writer(timeout))
            yield conn

    # 函数用途: 只在把连接交给调用方之前建表，不能在换库后重放调用方的业务。
    @contextmanager
    def _writer(self, timeout):
        with self._connection(write=True, timeout=timeout) as conn, conn:
            initialize = conn.execute("PRAGMA user_version").fetchone()[0] == 0
            if initialize:
                conn.execute(f"PRAGMA page_size={self.BOOTSTRAP_BYTES}")
                conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
            conn.execute("PRAGMA journal_size_limit=262144")
            conn.execute("BEGIN IMMEDIATE")
            if initialize:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS claim_clock_state (
                        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                        source TEXT NOT NULL, static_due REAL NOT NULL
                    )
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS claim_clock (
                        run_id TEXT PRIMARY KEY, claim_id TEXT NOT NULL,
                        expires_at REAL NOT NULL, updated_at REAL NOT NULL,
                        renewed INTEGER NOT NULL DEFAULT 0
                    )
                """)
                conn.execute("CREATE INDEX IF NOT EXISTS claim_clock_due ON claim_clock(expires_at)")
                conn.execute("""
                    CREATE INDEX IF NOT EXISTS claim_clock_renewed ON claim_clock(run_id)
                    WHERE renewed = 1
                """)
                conn.execute("PRAGMA user_version=1")
            yield conn

    # 函数用途: 索引坏页可能到写入才发现。只在换库后按主账播种，不重做主账提交。
    def write_projection(self, apply, *, timeout=None):
        options = {} if timeout is None else {"timeout": timeout}
        try:
            with self.write_scope(**options) as conn:
                return apply(conn)
        except DamagedProjection as damage:
            self._rebuild(damage)
        with self.write_scope(**options) as conn:
            return apply(conn)

    @staticmethod
    def logical_bytes(conn: sqlite3.Connection) -> int:
        return conn.execute("PRAGMA page_count").fetchone()[0] * conn.execute("PRAGMA page_size").fetchone()[0]

    def apply_renewals(self, store: Mapping[str, Any]) -> Mapping[str, Any]:
        """只从已存在的权威时间表读取，并按当前活动身份叠合。"""
        try:
            return self._apply_renewals(store)
        except DamagedProjection as damage:
            self._rebuild(damage)
            return store

    # 函数用途: 读完本代续租再改事务里的行，坏页前读到的半份结果不能进入主账。
    def _apply_renewals(self, store):
        from .repository import _claim_matches, _TrackedTable

        runs = store["runs"]
        if not runs or not self.exists():
            return store
        # 单条排队或等待记录不接受续租；不为了预检再遍历整份多运行账本。
        if _sole_unleased_run(runs) is not None:
            return store
        # 只有写事务独占的行表可直接叠合，转成普通字典会丢失变更键和编码基座。
        result = None
        with self._connection() as conn:
            # 安全创建空文件后，首个 schema 事务可能尚未提交。
            if not conn.execute("PRAGMA user_version").fetchone()[0]:
                return store
            for key, identity, expiry, updated in conn.execute(
                "SELECT run_id, claim_id, expires_at, updated_at FROM claim_clock WHERE renewed = 1"
            ):
                row = runs.get(key)
                if (isinstance(row, Mapping) and row.get("status") in {"claimed", "running"}
                        and _claim_matches(row, identity)):
                    if result is None:
                        result = {} if isinstance(runs, _TrackedTable) else dict(runs)
                    result[key] = {
                        **row, "claim_expires_at": expiry,
                        "updated_at": max(updated, _positive_timestamp(row.get("updated_at"))),
                    }
        if result is None:
            return store
        if isinstance(runs, _TrackedTable):
            runs.update(result)
            return store
        return {**store, "runs": result}

    def apply_selected_renewals(
        self, runs: Mapping[str, Any], claim_ids: Mapping[str, str], *, deadline: float,
        static_projection: tuple[str, float] | None = None,
    ) -> Mapping[str, Any]:
        """复核当前恢复片中的原 claim，一次连接内按主键查询。"""
        try:
            return self._selected_renewals(runs, claim_ids, deadline, static_projection)
        except DamagedProjection as damage:
            self._rebuild(damage)
            return runs

    # 函数用途: 只读本页领取，静态时间只写回同一代。
    def _selected_renewals(self, runs, claim_ids, deadline, static_projection):
        from .repository import _claim_matches, _thaw_store_payload

        check_io_deadline(deadline)
        keys = {
            key: identity for key, identity in claim_ids.items()
            if isinstance(row := runs.get(key), Mapping)
            and row.get("status") in {"claimed", "running"}
            and _claim_matches(row, identity)
        }
        if not keys or not self.exists():
            return runs
        updates = {}

        def set_remaining_timeout(conn):
            check_io_deadline(deadline)
            conn.execute(f"PRAGMA busy_timeout={max(0, int((deadline - time.monotonic()) * 1000))}")

        with self._connection(write=static_projection is not None, deadline=deadline) as conn:
            set_remaining_timeout(conn)
            if not conn.execute("PRAGMA user_version").fetchone()[0]:
                check_io_deadline(deadline)
                return runs
            # 只按本页编号点查，整页共享一份读快照。换过领取编号的行绝不续到新租约上。
            set_remaining_timeout(conn)
            for key, identity, expiry, updated in conn.execute(
                "SELECT c.run_id, c.claim_id, c.expires_at, c.updated_at "
                "FROM json_each(?) AS ids CROSS JOIN claim_clock AS c "
                "WHERE c.run_id=ids.value AND c.renewed=1", (json.dumps(list(keys)),),
            ):
                check_io_deadline(deadline)
                if identity == keys[key]:
                    # 叠合后外层变成普通字典，解析器不再能从外层识别冻结的嵌套字段。
                    row = _thaw_store_payload(runs[key])
                    updates[key] = {
                        **row, "claim_expires_at": expiry,
                        "updated_at": max(updated, _positive_timestamp(row.get("updated_at"))),
                    }
            if static_projection is not None:
                # 调用者持原账叶锁。刷新同代静态时钟，下一次心跳仍可正确推进当前租约。
                set_remaining_timeout(conn)
                source, due = static_projection
                conn.execute(
                    "UPDATE claim_clock_state SET static_due=? WHERE singleton=1 AND source=? AND static_due<>?",
                    (due, source, due),
                )
            check_io_deadline(deadline)
        return {**runs, **updates} if updates else runs

    @staticmethod
    def current_source(conn: sqlite3.Connection) -> str | None:
        row = conn.execute("SELECT source FROM claim_clock_state WHERE singleton = 1").fetchone()
        return str(row[0]) if row is not None else None

    def round_check_page(self, source, limit, deadline, *, now):
        """与 claim 原代次同事务维护的只读索引；旧代或未播种交给维护工位。"""
        try:
            return self._round_check_page(source, limit, deadline, now)
        except DamagedProjection as damage:
            self._rebuild(damage)
            return None

    # 函数用途: 在同一读事务内核对主账代次并挑出到期轮次。
    def _round_check_page(self, source, limit, deadline, now):
        if not self.exists():
            return None
        with self._connection(timeout=0, deadline=deadline) as conn:
            conn.execute('BEGIN')
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='round_checks'").fetchone():
                return None
            if self.current_source(conn) != source:
                return None
            # 同一观察时刻已到期的轮次优先完成。多读一个索引键判断是否还有一页，之后一次汇总。
            runs = conn.execute("SELECT due_at,kind,item FROM round_checks WHERE kind='run' AND due_at<=? "
                                "ORDER BY due_at,item LIMIT ?", (now, limit + 1)).fetchall()
            if runs:
                return runs[:limit], len(runs) > limit
            rows = conn.execute('SELECT due_at,kind,item FROM round_checks ORDER BY due_at,kind,item LIMIT ?',
                                (limit,)).fetchall()
            return rows, False

    def sync(self, conn: sqlite3.Connection, source: str, store: dict[str, Any], *, now: float, components=None,
             round_checks=None, clock_delta: _ClaimClockDelta | None = None, previous_source=None) -> None:
        if round_checks is None:
            from .schedule import compute_next_run
            from .watchdog import due_entries
            round_checks = due_entries(store, compute_next_run)
        static_due, claims = _due_components(store, now=now, round_checks=round_checks) if components is None else components
        if (
            clock_delta is not None
            and clock_delta.previous_source
            and previous_source == clock_delta.previous_source
            and conn.execute("SELECT 1 FROM sqlite_master WHERE name='round_checks'").fetchone() is not None
        ):
            if clock_delta.removed_checks:
                conn.executemany(
                    'DELETE FROM round_checks WHERE due_at=? AND kind=? AND item=?',
                    clock_delta.removed_checks,
                )
            if clock_delta.added_checks:
                conn.executemany('INSERT OR IGNORE INTO round_checks VALUES(?,?,?)', clock_delta.added_checks)
            if clock_delta.removed_claims:
                conn.executemany(
                    "DELETE FROM claim_clock WHERE run_id=?",
                    ((key,) for key in clock_delta.removed_claims),
                )
            if clock_delta.upserted_claims:
                _upsert_claim_clock_rows(conn, clock_delta.upserted_claims)
            conn.execute("INSERT OR REPLACE INTO claim_clock_state VALUES (1, ?, ?)", (source, static_due))
            return
        conn.execute('CREATE TABLE IF NOT EXISTS round_checks (due_at REAL, kind TEXT, item TEXT, '
                     'PRIMARY KEY(due_at,kind,item)) WITHOUT ROWID')
        conn.execute('CREATE INDEX IF NOT EXISTS round_checks_by_kind ON round_checks(kind,due_at,item)')
        existing_checks = set(conn.execute('SELECT due_at,kind,item FROM round_checks'))
        requested_checks = set(round_checks)
        conn.executemany('DELETE FROM round_checks WHERE due_at=? AND kind=? AND item=?',
                         existing_checks - requested_checks)
        conn.executemany('INSERT INTO round_checks VALUES(?,?,?)', requested_checks - existing_checks)
        existing = {key for key, in conn.execute("SELECT run_id FROM claim_clock")}
        conn.executemany("DELETE FROM claim_clock WHERE run_id=?", ((key,) for key in existing - claims.keys()))
        _upsert_claim_clock_rows(conn, claims)
        conn.execute("INSERT OR REPLACE INTO claim_clock_state VALUES (1, ?, ?)", (source, static_due))

    @staticmethod
    def earliest(conn: sqlite3.Connection) -> float:
        static_due = conn.execute("SELECT static_due FROM claim_clock_state WHERE singleton = 1").fetchone()[0]
        lease_due = conn.execute("SELECT MIN(expires_at) FROM claim_clock").fetchone()[0]
        return min((due for due in (static_due, lease_due) if due), default=0.0)

    @staticmethod
    def renew(conn: sqlite3.Connection, run_id: str, claim_id: str, expiry: float, now: float) -> bool:
        row = conn.execute("SELECT expires_at, updated_at FROM claim_clock WHERE run_id=? AND claim_id=?",
                           (run_id, claim_id)).fetchone()
        if row is None:
            return False
        if (expiry, now) != tuple(row):
            conn.execute("""
                UPDATE claim_clock SET expires_at=?, updated_at=?, renewed=1
                WHERE run_id=? AND claim_id=?
            """, (expiry, now, run_id, claim_id))
        return True


def _upsert_claim_clock_rows(
    conn: sqlite3.Connection, claims: Mapping[str, tuple[str, float, float]]
) -> None:
    # 续租只随原 claim 保留，由 SQLite 在原主键冲突处合并。
    conn.executemany("""
        INSERT INTO claim_clock VALUES (?, ?, ?, ?, 0)
        ON CONFLICT(run_id) DO UPDATE SET
            claim_id=excluded.claim_id,
            expires_at=CASE WHEN claim_clock.renewed=1 AND claim_clock.claim_id=excluded.claim_id
                            THEN claim_clock.expires_at ELSE excluded.expires_at END,
            updated_at=CASE WHEN claim_clock.renewed=1 AND claim_clock.claim_id=excluded.claim_id
                           THEN MAX(claim_clock.updated_at, excluded.updated_at) ELSE excluded.updated_at END,
            renewed=CASE WHEN claim_clock.claim_id=excluded.claim_id THEN claim_clock.renewed ELSE 0 END
        WHERE claim_clock.claim_id != excluded.claim_id
           OR (claim_clock.renewed=0 AND (claim_clock.expires_at != excluded.expires_at
                                          OR claim_clock.updated_at != excluded.updated_at))
           OR (claim_clock.renewed=1 AND excluded.updated_at > claim_clock.updated_at)
    """, ((key, identity, expiry, updated) for key, (identity, expiry, updated) in claims.items()))


class _MinCountHeap:
    """维护可重集合的最小值，支持增量增删而不全表重排。"""

    __slots__ = ("_counts", "_heap")

    def __init__(self) -> None:
        self._counts: dict[Any, int] = {}
        self._heap: list[Any] = []

    def copy(self) -> _MinCountHeap:
        cloned = _MinCountHeap()
        cloned._counts = dict(self._counts)
        cloned._heap = list(self._counts)
        heapify(cloned._heap)
        return cloned

    def add(self, item: Any) -> None:
        current = self._counts.get(item, 0)
        self._counts[item] = current + 1
        if current == 0:
            heappush(self._heap, item)

    def remove(self, item: Any) -> None:
        remaining = self._counts[item] - 1
        if remaining > 0:
            self._counts[item] = remaining
        else:
            del self._counts[item]

    def minimum(self, default: Any = None) -> Any:
        counts = self._counts
        heap = self._heap
        while heap and heap[0] not in counts:
            heappop(heap)
        return heap[0] if heap else default

    def __bool__(self) -> bool:
        return bool(self._counts)

    def distinct_items(self) -> set[Any]:
        return set(self._counts)


class _RoundChecksView:
    """按需暴露 round_checks 首项与完整有序序列，热路径不复制全集。"""

    __slots__ = ("_heap",)

    def __init__(self, heap: _MinCountHeap) -> None:
        self._heap = heap

    def __bool__(self) -> bool:
        return bool(self._heap)

    def __len__(self) -> int:
        return len(self._heap._counts)

    def __getitem__(self, index: int):
        if index == 0:
            first = self._heap.minimum()
            if first is None:
                raise IndexError("round_checks is empty")
            return first
        return sorted(self._heap.distinct_items())[index]

    def __iter__(self):
        return iter(sorted(self._heap.distinct_items()))


@dataclass(frozen=True)
class _ClaimClockDelta:
    previous_source: str | None
    removed_checks: frozenset[tuple[float, str, str]]
    added_checks: frozenset[tuple[float, str, str]]
    removed_claims: frozenset[str]
    upserted_claims: dict[str, tuple[str, float, float]]


@dataclass(frozen=True)
class _IncrementalDueState:
    owner: dict[str, Any]
    static_heap: _MinCountHeap
    claim_heap: _MinCountHeap
    round_checks_heap: _MinCountHeap
    claims: dict[str, tuple[str, float, float]]
    run_parsed: dict[str, dict[str, Any] | None]
    run_job_key: dict[str, str]
    runs_by_job: dict[str, frozenset[str]]
    active_rule_counts: dict[str, dict[str, int]]
    job_candidates: dict[str, tuple[float, ...]]
    job_effective_id: dict[str, str]
    job_keys_by_effective_id: dict[str, frozenset[str]]
    now_dependent_jobs: frozenset[str]
    run_candidates: dict[str, tuple[float, ...]]
    now_dependent_runs: frozenset[str]
    run_round_checks: dict[str, tuple[float, str, str]]
    health_round_checks: dict[str, tuple[tuple[float, str, str], ...]]
    health_due_snapshot: dict[str, Any]
    batch_round_check: tuple[float, str, str] | None
    stall_batch_until: Any


@dataclass
class _DueIncrementalInput:
    prior_state: _IncrementalDueState | None
    changed_jobs: set[str]
    changed_runs: set[str]
    previous_source: str | None = None
    next_state: _IncrementalDueState | None = None
    round_checks: Any = None
    clock_delta: _ClaimClockDelta | None = None
    claim_due: float = 0.0


def _job_static_candidates(
    raw: Any, active_rules_for_job: Any, now: float, retryable_notices_fn: Any
) -> tuple[tuple[float, ...], bool]:
    items: list[float] = []
    if isinstance(raw, dict) and raw.get("attention"):
        for notice in retryable_notices_fn(raw):
            if notice.get("retry_at"):
                items.append(notice["retry_at"])
    is_active = isinstance(raw, dict) and str(raw.get("status") or "") == "active"
    if is_active:
        items.extend(_job_due_times(raw, active_rules_for_job, now))
    return tuple(items), bool(is_active and raw.get("event_source_state"))


def _run_due_contribution(
    run_key: str,
    raw: Any,
    parsed: dict[str, Any] | None,
    owner_id: str,
    now: float,
    claim_matches_fn: Any,
) -> tuple[tuple[float, ...], tuple[str, float, float] | None, bool]:
    if not isinstance(raw, dict):
        return (), None, False
    status = str(raw.get("status") or "")
    if status not in _ACTIVE_RUN_STATUSES or status == "waiting":
        return (), None, False
    if status == "queued":
        depends_on_now = not _positive_timestamp(raw.get("dispatch_after"))
        return (_queued_due_at(raw, owner_id, now),), None, depends_on_now
    raw_expiry = _positive_timestamp(raw.get("claim_expires_at"))
    depends_on_now = not raw_expiry
    value = raw_expiry or now
    run_id = str(raw.get("run_id") or "")
    identity = raw.get("claim_id")
    if (
        status in {"claimed", "running"}
        and isinstance(identity, str)
        and identity
        and run_id == run_key
        and parsed is not None
        and str(parsed["run_id"]) == run_key
        and claim_matches_fn(parsed, identity)
    ):
        return (), (identity, value, _positive_timestamp(raw.get("updated_at"))), depends_on_now
    return (value,), None, depends_on_now


def _validate_runs_by_key(
    store: dict[str, Any], active_items: list[tuple[str, dict[str, Any]]]
) -> dict[str, dict[str, Any] | None]:
    if not active_items:
        return {}
    validated = _validated_active_runs(store, [raw for _, raw in active_items])
    if len(validated) == len(active_items):
        return {key: parsed for (key, _), parsed in zip(active_items, validated, strict=True)}
    result: dict[str, dict[str, Any] | None] = {}
    for key, raw in active_items:
        single = _validated_active_runs(store, [raw])
        result[key] = single[0] if single else None
    return result


def _build_incremental_due_state(
    store: dict[str, Any], *, now: float
) -> tuple[float, dict[str, tuple[str, float, float]], _IncrementalDueState]:
    from .monitor_attention import retryable_notices
    from .repository import _claim_matches
    from .schedule import compute_next_run
    from .watchdog import due_entries

    raw_owner = store.get("owner")
    owner_copy = dict(raw_owner) if isinstance(raw_owner, dict) else {}
    owner_id = str(owner_copy.get("id") or "")
    raw_jobs = store.get("jobs")
    jobs = raw_jobs if isinstance(raw_jobs, dict) else {}
    raw_runs = store.get("runs")
    runs_map = raw_runs if isinstance(raw_runs, dict) else {}

    static_heap = _MinCountHeap()
    claim_heap = _MinCountHeap()
    round_checks_heap = _MinCountHeap()
    claims: dict[str, tuple[str, float, float]] = {}
    run_parsed: dict[str, dict[str, Any] | None] = {}
    run_job_key: dict[str, str] = {}
    runs_by_job_mut: dict[str, set[str]] = defaultdict(set)
    active_rule_counts: dict[str, dict[str, int]] = {}
    run_candidates: dict[str, tuple[float, ...]] = {}
    now_dep_runs: set[str] = set()

    active_items: list[tuple[str, dict[str, Any]]] = []
    for rkey, raw in runs_map.items():
        if isinstance(raw, Mapping) and isinstance(jid := raw.get("job_id"), str):
            run_job_key[rkey] = jid
            runs_by_job_mut[jid].add(rkey)
        if isinstance(raw, dict) and str(raw.get("status") or "") in _ACTIVE_RUN_STATUSES:
            active_items.append((rkey, raw))

    parsed_by_key = _validate_runs_by_key(store, active_items)
    for rkey, _raw in active_items:
        parsed = parsed_by_key[rkey]
        run_parsed[rkey] = parsed
        if parsed is not None:
            ejid = str(parsed["job_id"])
            rid = str(parsed.get("rule_id") or "")
            bucket = active_rule_counts.setdefault(ejid, {})
            bucket[rid] = bucket.get(rid, 0) + 1

    for rkey, raw in active_items:
        cands, claim_entry, dep_now = _run_due_contribution(
            rkey, raw, run_parsed.get(rkey), owner_id, now, _claim_matches
        )
        if cands:
            run_candidates[rkey] = cands
            for val in cands:
                static_heap.add(val)
        if claim_entry is not None:
            claims[rkey] = claim_entry
            claim_heap.add(claim_entry[1])
        if dep_now:
            now_dep_runs.add(rkey)

    job_candidates: dict[str, tuple[float, ...]] = {}
    job_effective_id: dict[str, str] = {}
    job_keys_mut: dict[str, set[str]] = defaultdict(set)
    now_dep_jobs: set[str] = set()
    for jkey, raw in jobs.items():
        eff_id = str((raw.get("job_id") if isinstance(raw, Mapping) else None) or jkey)
        job_effective_id[jkey] = eff_id
        job_keys_mut[eff_id].add(jkey)
        cands, dep_now = _job_static_candidates(
            raw, active_rule_counts.get(eff_id, ()), now, retryable_notices
        )
        if cands:
            job_candidates[jkey] = cands
            for val in cands:
                static_heap.add(val)
        if dep_now:
            now_dep_jobs.add(jkey)

    run_round_checks: dict[str, tuple[float, str, str]] = {}
    health_mut: dict[str, list[tuple[float, str, str]]] = defaultdict(list)
    batch_round_check: tuple[float, str, str] | None = None
    for entry in due_entries(store, compute_next_run):
        round_checks_heap.add(entry)
        _, kind, item = entry
        if kind == "run":
            run_round_checks[item] = entry
        elif kind == "batch":
            batch_round_check = entry
        else:
            health_mut[item].append(entry)

    raw_health = store.get("health_due")
    health_due_snapshot = dict(raw_health) if isinstance(raw_health, Mapping) and raw_health else {}
    batch = store.get("stall_batch") or {}
    stall_batch_until = batch.get("until") if isinstance(batch, Mapping) else None

    state = _IncrementalDueState(
        owner=owner_copy,
        static_heap=static_heap,
        claim_heap=claim_heap,
        round_checks_heap=round_checks_heap,
        claims=claims,
        run_parsed=run_parsed,
        run_job_key=run_job_key,
        runs_by_job={k: frozenset(v) for k, v in runs_by_job_mut.items() if v},
        active_rule_counts={k: dict(v) for k, v in active_rule_counts.items() if v},
        job_candidates=job_candidates,
        job_effective_id=job_effective_id,
        job_keys_by_effective_id={k: frozenset(v) for k, v in job_keys_mut.items() if v},
        now_dependent_jobs=frozenset(now_dep_jobs),
        run_candidates=run_candidates,
        now_dependent_runs=frozenset(now_dep_runs),
        run_round_checks=run_round_checks,
        health_round_checks={k: tuple(v) for k, v in health_mut.items()},
        health_due_snapshot=health_due_snapshot,
        batch_round_check=batch_round_check,
        stall_batch_until=stall_batch_until,
    )
    min_static = static_heap.minimum()
    first_check = round_checks_heap.minimum()
    top_candidates = [v for v in (min_static, first_check[0] if first_check is not None else None) if v is not None]
    return min(top_candidates, default=0.0), claims, state


def _advance_incremental_due_state(
    prior: _IncrementalDueState,
    store: dict[str, Any],
    *,
    now: float,
    changed_jobs: set[str],
    changed_runs: set[str],
    previous_source: str | None,
) -> tuple[float, dict[str, tuple[str, float, float]], _IncrementalDueState, _ClaimClockDelta]:
    from .monitor_attention import retryable_notices
    from .repository import _claim_matches, _run_lane_key
    from .schedule import compute_next_run
    from .watchdog import due_entries

    raw_jobs = store["jobs"]
    raw_runs = store["runs"]
    owner_id = str(prior.owner.get("id") or "")

    static_heap = prior.static_heap.copy()
    claim_heap = prior.claim_heap.copy()
    round_checks_heap = prior.round_checks_heap.copy()
    claims = dict(prior.claims)
    run_parsed = dict(prior.run_parsed)
    run_job_key = dict(prior.run_job_key)
    runs_by_job = dict(prior.runs_by_job)
    active_rule_counts = dict(prior.active_rule_counts)
    job_candidates = dict(prior.job_candidates)
    job_effective_id = dict(prior.job_effective_id)
    job_keys_by_effective_id = dict(prior.job_keys_by_effective_id)
    now_dep_jobs = set(prior.now_dependent_jobs)
    run_candidates = dict(prior.run_candidates)
    now_dep_runs = set(prior.now_dependent_runs)
    run_round_checks = dict(prior.run_round_checks)
    health_round_checks = dict(prior.health_round_checks)
    health_due_snapshot = prior.health_due_snapshot
    batch_round_check = prior.batch_round_check
    stall_batch_until = prior.stall_batch_until

    removed_checks: set[tuple[float, str, str]] = set()
    added_checks: set[tuple[float, str, str]] = set()
    removed_claims: set[str] = set()
    upserted_claims: dict[str, tuple[str, float, float]] = {}
    affected_effective_jobs: set[str] = set()

    active_changed_items = [
        (rkey, raw)
        for rkey in changed_runs
        if isinstance(raw := raw_runs.get(rkey), dict)
        and str(raw.get("status") or "") in _ACTIVE_RUN_STATUSES
    ]
    new_parsed_by_key = _validate_runs_by_key(store, active_changed_items)

    for rkey in changed_runs:
        raw = raw_runs.get(rkey)
        old_jid = run_job_key.get(rkey)
        new_jid = raw.get("job_id") if isinstance(raw, Mapping) else None
        if old_jid != new_jid:
            if old_jid is not None:
                del run_job_key[rkey]
                remaining_runs = runs_by_job[old_jid] - {rkey}
                if remaining_runs:
                    runs_by_job[old_jid] = remaining_runs
                else:
                    del runs_by_job[old_jid]
            if isinstance(new_jid, str):
                run_job_key[rkey] = new_jid
                runs_by_job[new_jid] = runs_by_job.get(new_jid, frozenset()) | {rkey}

        old_parsed = run_parsed.pop(rkey, None)
        new_parsed = new_parsed_by_key.get(rkey)
        if rkey in new_parsed_by_key:
            run_parsed[rkey] = new_parsed
        # 同一车道从排队到执行始终占用规则。租约和监督时间仍由下面的运行增量重算。
        if (old_parsed is not None and new_parsed is not None
                and _run_lane_key(old_parsed) == _run_lane_key(new_parsed)):
            continue
        if old_parsed is not None:
            old_ejid = str(old_parsed["job_id"])
            old_rule = str(old_parsed.get("rule_id") or "")
            counts = dict(active_rule_counts[old_ejid])
            rem = counts[old_rule] - 1
            if rem > 0:
                counts[old_rule] = rem
            else:
                del counts[old_rule]
                affected_effective_jobs.add(old_ejid)
            if counts:
                active_rule_counts[old_ejid] = counts
            else:
                del active_rule_counts[old_ejid]

        if new_parsed is not None:
            new_ejid = str(new_parsed["job_id"])
            new_rule = str(new_parsed.get("rule_id") or "")
            counts = dict(active_rule_counts.get(new_ejid, {}))
            prev_cnt = counts.get(new_rule, 0)
            counts[new_rule] = prev_cnt + 1
            if prev_cnt == 0:
                affected_effective_jobs.add(new_ejid)
            active_rule_counts[new_ejid] = counts

    runs_to_eval = set(changed_runs) | (now_dep_runs & raw_runs.keys())
    for rkey in runs_to_eval:
        for old_val in run_candidates.pop(rkey, ()):
            static_heap.remove(old_val)
        old_claim = claims.pop(rkey, None)
        if old_claim is not None:
            claim_heap.remove(old_claim[1])
        raw = raw_runs.get(rkey)
        if raw is None:
            now_dep_runs.discard(rkey)
            if old_claim is not None:
                removed_claims.add(rkey)
            continue
        cands, claim_entry, dep_now = _run_due_contribution(
            rkey, raw, run_parsed.get(rkey), owner_id, now, _claim_matches
        )
        if cands:
            run_candidates[rkey] = cands
            for val in cands:
                static_heap.add(val)
        if claim_entry is not None:
            claims[rkey] = claim_entry
            claim_heap.add(claim_entry[1])
            upserted_claims[rkey] = claim_entry
        elif old_claim is not None:
            removed_claims.add(rkey)
        if dep_now:
            now_dep_runs.add(rkey)
        else:
            now_dep_runs.discard(rkey)

    for jkey in changed_jobs:
        old_eff = job_effective_id.pop(jkey, None)
        if old_eff is not None:
            rem_keys = job_keys_by_effective_id[old_eff] - {jkey}
            if rem_keys:
                job_keys_by_effective_id[old_eff] = rem_keys
            else:
                job_keys_by_effective_id.pop(old_eff, None)
        if jkey in raw_jobs:
            raw_j = raw_jobs[jkey]
            new_eff = str((raw_j.get("job_id") if isinstance(raw_j, Mapping) else None) or jkey)
            job_effective_id[jkey] = new_eff
            job_keys_by_effective_id[new_eff] = job_keys_by_effective_id.get(new_eff, frozenset()) | {jkey}

    jobs_to_eval = set(changed_jobs) | (now_dep_jobs & raw_jobs.keys())
    for eff_id in affected_effective_jobs:
        jobs_to_eval.update(job_keys_by_effective_id.get(eff_id, ()))

    for jkey in jobs_to_eval:
        old_cands = job_candidates.pop(jkey, ())
        if jkey not in raw_jobs:
            for old_val in old_cands:
                static_heap.remove(old_val)
            now_dep_jobs.discard(jkey)
            continue
        eff_id = job_effective_id[jkey]
        cands, dep_now = _job_static_candidates(
            raw_jobs[jkey], active_rule_counts.get(eff_id, ()), now, retryable_notices
        )
        if cands:
            job_candidates[jkey] = cands
            for val in cands:
                static_heap.add(val)
        for old_val in old_cands:
            static_heap.remove(old_val)
        if dep_now:
            now_dep_jobs.add(jkey)
        else:
            now_dep_jobs.discard(jkey)

    watchdog_runs = set(changed_runs)
    for jkey in changed_jobs:
        watchdog_runs.update(prior.runs_by_job.get(jkey, ()))
        watchdog_runs.update(runs_by_job.get(jkey, ()))
    for rkey in watchdog_runs:
        old_rc = run_round_checks.pop(rkey, None)
        if old_rc is not None:
            round_checks_heap.remove(old_rc)
            removed_checks.add(old_rc)
        raw_r = raw_runs.get(rkey)
        if raw_r is not None:
            entries = due_entries({"runs": {rkey: raw_r}, "jobs": raw_jobs}, compute_next_run)
            if entries:
                new_rc = entries[0]
                run_round_checks[rkey] = new_rc
                round_checks_heap.add(new_rc)
                added_checks.add(new_rc)

    raw_health = store.get("health_due")
    cur_health = dict(raw_health) if isinstance(raw_health, Mapping) and raw_health else {}
    if cur_health != health_due_snapshot or (changed_jobs & cur_health.keys()):
        health_keys = (set(health_due_snapshot) ^ set(cur_health)) | {
            k for k in cur_health if health_due_snapshot.get(k) != cur_health[k] or k in changed_jobs
        }
        for hkey in health_keys:
            for old_entry in health_round_checks.pop(hkey, ()):
                round_checks_heap.remove(old_entry)
                removed_checks.add(old_entry)
            if hkey in cur_health:
                h_entries = tuple(
                    due_entries(
                        {"runs": {}, "jobs": raw_jobs, "health_due": {hkey: cur_health[hkey]}},
                        compute_next_run,
                    )
                )
                if h_entries:
                    health_round_checks[hkey] = h_entries
                    for entry in h_entries:
                        round_checks_heap.add(entry)
                        added_checks.add(entry)
        health_due_snapshot = cur_health

    batch = store.get("stall_batch") or {}
    cur_until = batch.get("until") if isinstance(batch, Mapping) else None
    if cur_until != stall_batch_until:
        if batch_round_check is not None:
            round_checks_heap.remove(batch_round_check)
            removed_checks.add(batch_round_check)
            batch_round_check = None
        if cur_until:
            b_entries = due_entries({"runs": {}, "jobs": {}, "stall_batch": batch}, compute_next_run)
            if b_entries:
                batch_round_check = b_entries[0]
                round_checks_heap.add(batch_round_check)
                added_checks.add(batch_round_check)
        stall_batch_until = cur_until

    unchanged_checks = removed_checks & added_checks
    if unchanged_checks:
        removed_checks -= unchanged_checks
        added_checks -= unchanged_checks

    next_state = _IncrementalDueState(
        owner=prior.owner,
        static_heap=static_heap,
        claim_heap=claim_heap,
        round_checks_heap=round_checks_heap,
        claims=claims,
        run_parsed=run_parsed,
        run_job_key=run_job_key,
        runs_by_job=runs_by_job,
        active_rule_counts=active_rule_counts,
        job_candidates=job_candidates,
        job_effective_id=job_effective_id,
        job_keys_by_effective_id=job_keys_by_effective_id,
        now_dependent_jobs=frozenset(now_dep_jobs),
        run_candidates=run_candidates,
        now_dependent_runs=frozenset(now_dep_runs),
        run_round_checks=run_round_checks,
        health_round_checks=health_round_checks,
        health_due_snapshot=health_due_snapshot,
        batch_round_check=batch_round_check,
        stall_batch_until=stall_batch_until,
    )
    delta = _ClaimClockDelta(
        previous_source=previous_source,
        removed_checks=frozenset(removed_checks),
        added_checks=frozenset(added_checks),
        removed_claims=frozenset(removed_claims),
        upserted_claims=upserted_claims,
    )
    min_static = static_heap.minimum()
    first_check = round_checks_heap.minimum()
    top_candidates = [v for v in (min_static, first_check[0] if first_check is not None else None) if v is not None]
    return min(top_candidates, default=0.0), claims, next_state, delta


def _earliest_due_at(store: dict[str, object], *, now: float) -> float:
    static, claims = _due_components(store, now=now)
    claim_due = min((row[1] for row in claims.values()), default=0.0)
    return min((due for due in (static, claim_due) if due), default=0.0)


def _due_components(
    store: dict[str, object],
    *,
    now: float,
    round_checks=None,
    incremental_input: _DueIncrementalInput | None = None,
) -> tuple[float, dict[str, tuple[str, float, float]]]:
    if incremental_input is not None:
        prior = incremental_input.prior_state
        if (
            prior is not None
            and isinstance(store.get("jobs"), dict)
            and isinstance(store.get("runs"), dict)
            and store.get("owner") == prior.owner
        ):
            static_due, claims, next_state, delta = _advance_incremental_due_state(
                prior,
                store,
                now=now,
                changed_jobs=incremental_input.changed_jobs,
                changed_runs=incremental_input.changed_runs,
                previous_source=incremental_input.previous_source,
            )
            incremental_input.clock_delta = delta
        else:
            static_due, claims, next_state = _build_incremental_due_state(store, now=now)
            incremental_input.clock_delta = None
        incremental_input.next_state = next_state
        incremental_input.round_checks = _RoundChecksView(next_state.round_checks_heap)
        incremental_input.claim_due = next_state.claim_heap.minimum(default=0.0)
        return static_due, claims

    from .monitor_attention import retryable_notices
    from .repository import _claim_matches

    candidates: list[float] = []
    claims: dict[str, tuple[str, float, float]] = {}
    raw_runs = store.get("runs")
    runs = [raw for raw in raw_runs.values() if isinstance(raw, dict)
            and str(raw.get("status") or "") in _ACTIVE_RUN_STATUSES] if isinstance(raw_runs, dict) else []
    valid_runs = _validated_active_runs(store, runs)
    active_rules: dict[str, set[str]] = defaultdict(set)
    for run in valid_runs:
        active_rules[str(run["job_id"])].add(str(run.get("rule_id") or ""))
    valid_by_id = {str(run["run_id"]): run for run in valid_runs}
    jobs = store.get("jobs")
    if isinstance(jobs, dict):
        for job_id, raw in jobs.items():
            # 暂停的监控也可能有欠发提醒。延后到真实重试点，避免退避期间常驻空转。
            if isinstance(raw, dict) and raw.get('attention'):
                for notice in retryable_notices(raw):
                    if notice.get('retry_at'):
                        candidates.append(notice['retry_at'])
            if not isinstance(raw, dict) or str(raw.get("status") or "") != "active":
                continue
            candidates.extend(_job_due_times(raw, active_rules.get(str(raw.get("job_id") or job_id), ()), now))
    for raw in runs:
        status = str(raw.get("status") or "")
        if status == "waiting":
            continue
        if status == "queued":
            candidates.append(_queued_due_at(raw, (store.get("owner") or {}).get("id", ""), now))
            continue
        value = _positive_timestamp(raw.get("claim_expires_at")) or now
        run_id = str(raw.get("run_id") or "")
        identity = raw.get("claim_id")
        if (status in {"claimed", "running"} and isinstance(identity, str) and identity
                and raw_runs.get(run_id) is raw and run_id in valid_by_id
                and _claim_matches(valid_by_id[run_id], identity)):
            claims[run_id] = (identity, value, _positive_timestamp(raw.get("updated_at")))
        else:
            candidates.append(value)
    if round_checks is None:
        from .schedule import compute_next_run
        from .watchdog import due_entries
        round_checks = due_entries(store, compute_next_run)
    if round_checks:
        candidates.append(round_checks[0][0])
    return min(candidates, default=0.0), claims


# LLM: 只借用原纯解析器，不构造 Repository 或访问目录；坏 schema/owner/epoch 等记录不得排除合法周期。
# 函数用途: 让索引的活动运行阻挡口径与原 owner 账本完全一致，避免坏 waiting 导致漏唤醒。
def _validated_active_runs(store: dict, runs: list[dict]) -> list[dict]:
    from .repository import _SchedulerRecordParsing

    owner = store.get("owner")
    if not isinstance(owner, dict):
        return []
    parser = _SchedulerRecordParsing()
    parser.owner = owner
    return [run for raw in runs if (run := parser._parse_run(raw)[0]) is not None]


# LLM: 周期规则同时服从原预约的父 job 时间/退避门槛；活动运行按 job/rule 排除，事件 pending 仍按原事件入口投影。
# 函数用途: 合并未被占用规则的父子有效到期时间，避免旧顶层退避引起空轮取锁。
def _job_due_times(job: dict, active_rules, now: float, *, scheduled_only=False) -> list[float]:
    from .event_sources import event_due_times
    from .monitor_state import retired_workflow

    if retired_workflow(job):
        return []

    rules = job.get("rules")
    if isinstance(rules, list):
        available = [rule for rule in rules if isinstance(rule, dict) and rule.get("enabled")
                     and str(rule.get("id") or "") not in active_rules]
    elif active_rules:
        return []
    else:
        available = [job]
    job_next = _positive_timestamp(job.get("next_run_at"))
    gate = max(job_next, _positive_timestamp(job.get("backoff_until")))
    due = [max(gate, value, _positive_timestamp(rule.get("backoff_until"))) for rule in available
           if job_next > 0 and (value := _positive_timestamp(rule.get("next_run_at"))) > 0]
    # 先按原槽位预约。错峰只影响已预约 run 的派发时间。
    return due if scheduled_only else [*due, *event_due_times(job, now, blocked_rule_ids=active_rules)]


def _queued_due_at(run: dict, owner_id: str, now: float) -> float:
    ready = _positive_timestamp(run.get("dispatch_after")) or now
    if isinstance(run.get("execution_target"), dict):
        from .schedule import monitor_dispatch_after

        ready = max(ready, monitor_dispatch_after(run, owner_id=owner_id))
    return ready


def _positive_timestamp(value: Any) -> float:
    try:
        parsed = float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return parsed if parsed > 0 else 0.0


def _child_directories(root: Path) -> list[Path]:
    try:
        if not S_ISDIR(root.stat().st_mode):
            return []
        children = list(root.iterdir())
    except FileNotFoundError:
        return []
    directories = []
    for child in children:
        try:
            if S_ISDIR(child.lstat().st_mode):
                directories.append(child)
        except FileNotFoundError:
            continue
    return directories


__all__ = [
    "DueOwner",
    "SchedulerDueIndex",
    "SchedulerDueIndexError",
]
