"""LocalStore 原位域。维护片在停旧且封住旧入口后逐库激活。"""
from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
from collections import Counter, OrderedDict
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from threading import local
from time import monotonic
from weakref import ref

from ..common.derived_record_facts import derived_terminal_timestamp, derived_timestamp
from ..common.nofollow_fs import open_directory_beneath, open_readonly_file_beneath
from ..common.runtime_process_discovery import (
    FenceResult,
    HostInventory,
    RuntimeLayout,
    discover_runtime_processes,
)
from ..io.projection_read_error import ProjectionReadUnavailableError
from ..io.sqlite_scope import sqlite_owner_lane
from ..local_storage import records, short_body_inventory
from ..local_storage.candidate_paths import local_store_database_candidate_exists
from ..local_storage.events import read_events_db_identity
from ..local_storage.schema import _read_local_state, _write_local_state
from ..local_storage.short_body_export import (
    FTS_PENDING,
    downgrade_pending,
    workspace_key,
    workspace_value,
)
from ..memory_store.retention_scan import (
    _derived_owner_pin_ids,
    _row_has_pinned_id,
    current_retention_pins,
)
from ..memory_store.retention_scan_budget import RetentionScanBudget
from ..runtime_db.recovery_guard import classify_sqlite_operational_error
from ..runtime_db.repository import RuntimeRepository
from ..runtime_db.schema import runtime_db_path
from ..runtime_db.storage_generation import EXPORT_TOKEN_KEY, storage_headers
from . import owner_state as state
from .home_layout_v2 import owner_retention_view
from .storage_migration import idle_foreground_window

_LOG = logging.getLogger(__name__)
_RETRY = "LOCAL_STORE_ACTIVATION_RETRY"
_HELD = "LOCAL_STORE_ACTIVATION_HELD"
_STORE_ERRORS = (OSError, sqlite3.Error, ValueError, TypeError, KeyError, RuntimeError, IndexError, OverflowError, AttributeError)
# 只退经核验能由完整预览接管的检索副本。不是派生 TTL 白名单，也不删除权威记录。
_PREVIEW_SOURCES = frozenset({"conversation_message", "daily_event", "memory"})


# 无明确时间的临时阻塞项在一天后重新核验；不缩短原有的七天保留期。
_RECHECK_SECONDS = 86400
# 外置短正文的最短保留期始终是七天，独立于任务复查频率。
_BODY_AGE_SECONDS = 7 * 86400
# Hints only for time/event-dependent outcomes. Permanent, ambiguous, duplicate and
# lockless shapes are not stock to retry. Never derive a restore entry from this set.
_DEFERRED_REASONS = frozenset({"recent", "recent_run", "pinned", "open_run", "protected_group",
                               "projection_dirty", "group_unverified", "changed"})


def _refused(reason):
    _LOG.info("local_store_short_body dormant reason=%s", reason)
    return {"state": "dormant", "reason": reason}


def _main(root):
    if root.parts[-3:-1] == ("owners", "local"):
        return root.parent / "main"
    if root.parts[-5:-3] == ("owners", "providers") and root.parent.name in ("users", "groups"):
        return root.parents[3] / "local" / "main"
    raise ValueError("LOCAL_STORE_OWNER_REQUIRED")


def _generation(root, *, require_ticket):
    with state._owner(root) as owner:
        if owner.runtime_id is None:
            return None
        repo = RuntimeRepository(runtime_db_path(root), read_only=True, existing_only=True)
        with repo._runtime_connection() as conn:
            owner.check()
            if not storage_headers(conn)[1] or conn.execute(
                "SELECT 1 FROM metadata WHERE key=?", (EXPORT_TOKEN_KEY,)
            ).fetchone():
                return None
            if not require_ticket:
                return True
            ticket = state._ticket(conn, owner)
            owner.check()
            return ticket.epoch if ticket and ticket.published and ticket.epoch.count(":") == 3 else ""


@dataclass
class _Ticket:
    root: Path
    db: Path
    identity: str
    epoch: str
    done: bool = False
    pin_batch: object | None = field(default_factory=object, repr=False, compare=False)
    deadline_s: float = field(default=float("inf"), repr=False, compare=False)
    due_pages: bool = field(default=False, repr=False, compare=False)
    catchup_idle: Callable[[], bool] | None = field(default=None, repr=False, compare=False)

    # 原位域主动接入写票，通用 records 不回引维护、回导模块。
    track_write = staticmethod(short_body_inventory.track_write)

    def check_local(self, store, conn):
        raw = _read_local_state(conn, records.SHORT_BODY_CURSOR)
        cursor = json.loads(raw) if raw else {}
        if (store.db_path != self.db or store.files_dir != self.db.parent / "files"
                or store.root != self.db.parent or cursor.get("epoch") != self.epoch
                or cursor.get("inventory") != 1 or _read_local_state(conn, short_body_inventory.EXPORT_KEY) is not None
                or read_events_db_identity(conn) != self.identity):
            raise state.OwnerStateError("LOCAL_STORE_WORKSPACE_CHANGED")
        return cursor


def _cursor_complete(cursor):
    generation = cursor.get("cycle_generation", 0)
    if type(cursor["complete"]) is not bool or type(generation) is not int or generation < 0:
        raise ValueError("invalid_short_body_cursor")
    return cursor["complete"] and cursor["pending"] is None and "pending_version" not in cursor


def _owes_round(cursor, cycle_generation):
    return "due_table" not in cursor or (cycle_generation > 0 and cursor.get("cycle_generation", 0) != cycle_generation)


def _bind(root, store, epoch, cycle_generation=0):
    if type(cycle_generation) is not int or cycle_generation < 0:
        raise ValueError("invalid_short_body_cursor")
    db = store.db_path
    key = workspace_key(root, db)
    if (not local_store_database_candidate_exists(root, db) or store.root != db.parent
            or store.files_dir != db.parent / "files" or store.events_path != db.parent / "events.jsonl"):
        return _refused("LOCAL_STORE_UNMANAGED")
    with store._connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if downgrade_pending(conn):
            return _refused(FTS_PENDING)
        binding = state.Row(key, 1, workspace_value(db, conn))
        result = state.activate(root, state.LOCAL_STORE_SHORT_BODY, ready=True, workspace=binding)
        if result.state != "imported" or state._moved_epoch(root, state.LOCAL_STORE_SHORT_BODY) != epoch:
            return _refused("LOCAL_STORE_REGISTRATION_PENDING")
        ticket = _Ticket(root, db, read_events_db_identity(conn), epoch)
        saved = _read_local_state(conn, records.SHORT_BODY_CURSOR)
        if saved is None:
            if _read_local_state(conn, short_body_inventory.EXPORT_KEY) is not None:
                return _refused("LOCAL_STORE_WORKSPACE_CHANGED")
            cursor = dict(epoch=epoch, pending=None)
            if conn.execute("SELECT 1 FROM sqlite_schema WHERE name='maintenance_short_bodies'").fetchone():
                return _refused("LOCAL_STORE_WORKSPACE_CHANGED")
            short_body_inventory.start(conn, cursor)
        else:
            cursor = ticket.check_local(store, conn)
            short_body_inventory.due_layout(conn, cursor)
        # 只在原事务内按重读的完成断点开轮。清单跨轮累积，既不重建也不重计。
        if saved is None or (_cursor_complete(cursor) and _owes_round(cursor, cycle_generation)):
            if saved is not None and not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='maintenance_short_bodies'"
            ).fetchone():
                return _refused("LOCAL_STORE_WORKSPACE_CHANGED")
            if "due_table" not in cursor:
                # Do not discard an unfinished pre-upgrade page/pending intent. Its normal
                # completion owes exactly one new full round to seed the previously passed prefix.
                short_body_inventory.require_restore_inventory(conn, cursor)
                short_body_inventory.start_due(conn, cursor)
            through = conn.execute("SELECT max(rowid) FROM records").fetchone()[0]
            cursor.update(after=None, through=through, complete=through is None, skipped={}, samples={})
            if cycle_generation:
                cursor["cycle_generation"] = cycle_generation
            _save(conn, cursor)
        ticket.done = _cursor_complete(cursor)
        conn.commit()
    store._short_body_write_ticket = ticket
    return {"state": "active", "rev": result.rev, "workspace": key, "epoch": epoch}


def _fenced(layout):
    discovery = discover_runtime_processes(layout, inventory_factory=HostInventory)
    return (type(discovery) is FenceResult and discovery.status == "ready" and not discovery.old
            and not discovery.unattributed and discovery.retry_at is None)


def activate_workspace(root: Path, store, *, layout: RuntimeLayout, cycle_generation=0):
    """每个工作区的写入句柄须在发布门内取得自己的票；重启后显式重验，不从路径推测激活。"""
    if not _fenced(layout):
        return _refused("LOCAL_STORE_FENCE_NOT_READY")
    try:
        root = Path(root)
        main = _main(root)
        epoch = _generation(root, require_ticket=True)
        if epoch is None:
            return _refused("LOCAL_STORE_OWNER_GENERATION_REQUIRED")
        if not epoch:
            return _refused("LOCAL_STORE_OWNER_WITNESS_REQUIRED")
        if main != root and not _generation(main, require_ticket=False):
            return _refused("LOCAL_STORE_MAIN_GENERATION_REQUIRED")
        with sqlite_owner_lane(root):
            if cycle_generation:
                return _bind(root, store, epoch, cycle_generation)
            return _bind(root, store, epoch)
    except state.OwnerStateError as exc:
        return _refused(exc.code)
    except short_body_inventory.DueLayoutChanged:
        return _refused("LOCAL_STORE_WORKSPACE_CHANGED")
    except _STORE_ERRORS as exc:
        return _refused(_activation_error(exc, "bind"))


def _save(conn, cursor):
    _write_local_state(conn, records.SHORT_BODY_CURSOR, json.dumps(cursor, sort_keys=True))


def _proof(store, conn, plan):
    if conn.execute("SELECT 1 FROM records LIMIT 1 OFFSET 256").fetchone():
        if not records._projection_ready(conn, plan):
            raise BlockingIOError("LOCAL_STORE_PROJECTION_PENDING")
        return records._projection_exclusions(store, conn, plan)
    return records._small_body_proof(store, conn, plan)


@dataclass(frozen=True)
class _Existing:
    sidecar: tuple


@dataclass
class _Page:
    store: object
    conn: sqlite3.Connection
    cursor: dict
    plan: records._DerivedPrunePlan
    proof: object
    pins: object
    budget: RetentionScanBudget
    idle: object
    counts: Counter
    version: int
    next_due: float | None = None


def _can_work(budget, idle):
    return budget.entries < budget.max_entries and budget.size < budget.max_bytes and idle()


def _lock_deadline(budget):
    # _existing_sidecar 固定 blocking=False；首条已无余时只试取，不追加等待窗口。
    return budget.deadline if monotonic() < budget.deadline else None


def _path_or_group_hold(page, path, row, keys, derived):
    # 路径投影覆盖所有记录，运行图只覆盖派生类。非派生来源没有对应运行是正常情况；
    # 命中已有组仍须遵守同一保护，派生来源则必须有组证明。
    exclusions = isinstance(page.proof, records._ProjectionExclusions)
    path_key = records._body_key(path)
    if exclusions:
        # 大库投影已闭合后，同库新变更只作排除集：脏行、它们现指的路径和受阻组本片都保留。
        if row["id"] in page.proof.dirty or path_key.casefold() in page.proof.paths:
            return "projection_dirty"
        if keys.intersection(page.proof.blocked):
            return "protected_group"
    elif page.proof is not None:
        paths, parents, blocked = page.proof
        if paths[path_key.casefold()] != 1:
            return "shared_path"
        if any(records._derived_group_root(parents, key) in blocked for key in keys if key in parents):
            return "protected_group"
        if derived and any(key not in parents for key in keys):
            return "group_unverified"
        return None
    holders = page.conn.execute("SELECT record_id FROM maintenance_derived_paths WHERE path=? LIMIT 2",
                                (path_key,)).fetchall()
    if len(holders) != 1 or holders[0][0] != row["id"]:
        return "shared_path" if len(holders) > 1 else "path_unverified"
    for key in keys:
        if not derived and not page.conn.execute(
            "SELECT 1 FROM maintenance_derived_groups WHERE key=?", (key,)
        ).fetchone():
            continue
        root, unsafe, _ = records._derived_step_root(page.conn, key, create=False)
        if unsafe or exclusions and root in page.proof.blocked:
            return "protected_group"
    return None


def _reference_hold(page, path, row):
    plan = page.plan
    derived = row["source_type"] in plan.sources
    if not derived and row["source_type"] not in _PREVIEW_SOURCES:
        return "out_of_scope"
    metadata = records._derived_metadata(row)
    if metadata is None:
        return "invalid_metadata"
    keys = records.derived_run_keys(metadata, source_id=row["source_id"])
    if (row["id"] in plan.protected_records or plan.protects_body(row["content_path"])
            or plan.protects_body(row["content_path"] + ".lock")
            or page.pins.protects(path, []) or page.pins.protects(path.with_name(path.name + ".lock"), [])):
        return "pinned"
    # Daily 的消息身份还可能嵌在 refs 中；只按结构化 ID 查，不搜索正文，也不改派生投影签名。
    for refs in (plan.protected_sources, page.pins.held_task_ids, page.pins.curator_threads):
        if refs and (not keys.isdisjoint(refs) or _row_has_pinned_id(metadata, refs)):
            return "pinned"
    if derived:
        if not keys:
            return "missing_run_identity"
        if metadata.get("status") == "work_pending" or not records._derived_state_safe(row, metadata):
            return "open_run"
        if not records._old_and_closed(row, metadata, plan, plan.cutoff):
            return "recent_run"
    return _path_or_group_hold(page, path, row, keys, derived)


def _check_row(page, path, row):
    fresh = page.conn.execute("SELECT rowid AS scan_id,* FROM records WHERE id=?", (row["id"],)).fetchone()
    if fresh is None or tuple(fresh) != tuple(row):
        return "changed"
    if path is None or row["id"] != page.store.make_record_id(row["source_type"], row["source_id"]):
        return "unmanaged"
    if not 0 < row["updated_at"] < page.plan.cutoff:
        return "recent"
    reason = _reference_hold(page, path, row)
    if reason:
        return reason
    other = page.store._legacy_content_file(row["id"])
    if other == path:
        other = page.store._content_file(row["id"])
    if os.path.lexists(other) or os.path.lexists(other.with_name(other.name + ".lock")):
        return "duplicate"
    return None


def _unlink(fd, name):
    os.unlink(name, dir_fd=fd)
    os.fsync(fd)


def _publish_pending(page, pending):
    # 仅保存当前行的断点，不保存正文。没有这项证明，孤锁不归本域。
    page.cursor["pending"] = pending
    _save(page.conn, page.cursor)
    page.conn.commit()
    page.conn.execute("BEGIN IMMEDIATE")
    if page.conn.execute("PRAGMA data_version").fetchone()[0] != page.version:
        raise BlockingIOError("LOCAL_STORE_CHANGED")


def _recent(page, row, stamp):
    updated = derived_timestamp(row["updated_at"])
    mtime = derived_timestamp(stamp[3] / 1e9) if stamp else None
    if updated is not None and mtime is not None:
        page.next_due = max(updated, mtime) + _BODY_AGE_SECONDS
    return "recent"


def _under_lock(page, fd, verify, path, row, sidecar, raw):
    reason = _check_row(page, path, row)
    if reason == "recent":
        return _recent(page, row, state._private_leaf(fd, path.name))
    if reason:
        return reason
    name = path.name
    stamp = state._private_leaf(fd, name)
    pending = [row["scan_id"], row["id"], row["content_hash"], row["content_path"], list(sidecar)]
    if stamp is None:
        if (page.cursor["pending"] != pending or page.cursor.get("pending_version")
                != short_body_inventory.pending_version(page.cursor, pending, row)):
            return "missing"
    else:
        if stamp[2] != len(raw):
            return "mismatch"
        if not 0 < stamp[3] / 1e9 < page.plan.cutoff:
            return _recent(page, row, stamp)
        if page.budget.size + len(raw) + 1 > page.budget.max_bytes:
            raise BlockingIOError("LOCAL_STORE_BYTES_EXHAUSTED")
        parts = path.relative_to(page.pins.home).parts
        with os.fdopen(open_readonly_file_beneath(page.pins.home, parts), "rb") as body:
            before = os.fstat(body.fileno())
            data = body.read(len(raw) + 1)
            page.budget.charge(size=len(data))
            if data != raw:
                return "mismatch"
            page.cursor["pending_version"] = short_body_inventory.pending_version(page.cursor, pending, row)
            _publish_pending(page, pending)
            verify()
            if (state._private_leaf(fd, name) != stamp or records._version(before) != records._version(os.fstat(body.fileno()))
                    or stamp[:2] != (before.st_dev, before.st_ino)):
                return "changed"
            # 时间只控制下一行的准入。已提交本行断点后仍须让前台先行。
            if not page.idle():
                raise BlockingIOError("LOCAL_STORE_YIELDED")
            _unlink(fd, name)
            page.counts["bodies"] += 1
    verify()
    if state._private_leaf(fd, name) is not None:
        raise BlockingIOError("LOCAL_STORE_CHANGED")
    _unlink(fd, name + ".lock")
    page.counts["locks"] += 1
    return "retired" if stamp else "resumed_lock"


def _retire_one(page, row):
    path = records.managed_body(page.store, row)
    if path is None:
        return "unmanaged"
    raw = records.complete_preview(row)
    if raw is None:
        return "long_or_hash_mismatch"
    if b"\x00" in raw:
        return "nul"
    if b"\r" in raw:
        return "cr"
    text = row["content_preview"]
    if "\ufffd" in text:
        return "replacement"
    if not text or text != text.strip():
        return "whitespace"
    parts = path.parent.relative_to(page.pins.home).parts
    try:
        fd = open_directory_beneath(page.pins.home, parts, require_dir_fd=True)
    except FileNotFoundError:
        return "missing"
    try:
        sidecar = state._private_leaf(fd, path.name + ".lock")
        if not sidecar or sidecar[2]:
            return "no_empty_lock" if state._private_leaf(fd, path.name) else "missing"
        with state._existing_sidecar(path, fd, _Existing(sidecar), _lock_deadline(page.budget)) as verify:
            return _under_lock(page, fd, verify, path, row, sidecar, raw)
    finally:
        os.close(fd)


def _due_page(conn, now, limit, pending):
    hints = conn.execute("SELECT rid,version FROM maintenance_short_body_due "
                         "WHERE due<=? ORDER BY due LIMIT ?", (now, limit)).fetchall()
    if pending is not None:
        # An intent already published before a stop gets the same first-row treatment
        # as a regular round, even if wall time moved back. Missing evidence is not success.
        head = conn.execute("SELECT rid,version FROM maintenance_short_body_due WHERE rid=?", (pending[0],)).fetchone()
        if head is None:
            raise state.OwnerStateError("LOCAL_STORE_WORKSPACE_CHANGED")
        hints = ([head] + [h for h in hints if h[0] != head[0]])[:limit]
    # A hint contains no path or content. Read the actual row in this write transaction;
    # a reused rowid is reconsidered from scratch, never as the old revision.
    for rid, hint_version in hints:
        row = conn.execute("SELECT rowid AS scan_id,* FROM records WHERE rowid=?", (rid,)).fetchone()
        yield rid, hint_version, row


def _schedule_hint(page, rid, hint_version, row, reason, now):
    due = None
    if reason in _DEFERRED_REASONS:
        due = now + _RECHECK_SECONDS
        if reason == "recent":
            due = page.next_due
        elif reason == "recent_run":
            closed = derived_terminal_timestamp(records._derived_metadata(row) or {})
            if closed is not None and closed + _BODY_AGE_SECONDS >= now:
                due = closed + _BODY_AGE_SECONDS
        if due is not None and due <= now:
            # Equality still fails the existing strictly-older gate. Do not spin at that instant.
            due = math.nextafter(now, math.inf)
    if due is not None:
        stamp = short_body_inventory.version(row)
        page.conn.execute("INSERT INTO maintenance_short_body_due(rid,version,due,reason) VALUES(?,?,?,?) "
                          "ON CONFLICT(rid) DO UPDATE SET version=excluded.version,due=excluded.due,reason=excluded.reason",
                          (rid, stamp, due, reason))
    elif hint_version is None:
        # A daily full round may settle an older hint at the same time.
        page.conn.execute("DELETE FROM maintenance_short_body_due WHERE rid=?", (rid,))
    else:
        page.conn.execute("DELETE FROM maintenance_short_body_due WHERE rid=? AND version=?", (rid, hint_version))


def _scan(store, ticket, conn, pins, plan, budget, idle):
    cursor = ticket.check_local(store, conn)
    now = plan.cutoff + _BODY_AGE_SECONDS
    # In a due page the normal high-water marks stay fixed. The complete bit continues
    # to describe the regular round; a pending intent always takes precedence over it.
    complete = _cursor_complete(cursor)
    has_due = short_body_inventory.due_layout(conn, cursor)
    due_page = cursor["complete"] and has_due
    if complete and not (due_page and ticket.due_pages and short_body_inventory.owed(conn, now)):
        ticket.done = True
        return {"state": "complete", "checked": 0}
    pending = cursor["pending"]
    if ((pending is None and "pending_version" in cursor)
            or (pending is not None and (not isinstance(pending, list) or len(pending) != 5))):
        raise ValueError("invalid_short_body_cursor")
    if due_page:
        short_body_inventory.require_restore_inventory(conn, cursor)
    proof = _proof(store, conn, plan)
    # Only the original positive pending/version evidence can enroll a restore entry,
    # including when an interrupted unlink has already removed the body.
    short_body_inventory.track_pending(conn, cursor)
    page = _Page(store, conn, cursor, plan, proof, pins, budget, idle, Counter(),
                 conn.execute("PRAGMA data_version").fetchone()[0])
    limit = max(0, budget.max_entries - budget.entries)
    if due_page:
        # If a formerly multi-store owner now has one store, finish its outstanding
        # positive intent, but let the regular daily cadence handle other hints.
        items = _due_page(conn, now, limit if ticket.due_pages else min(1, limit), pending)
    else:
        cursor["complete"] = False
        where, args = ("", ()) if cursor["after"] is None else ("AND rowid>?", (cursor["after"],))
        rows = conn.execute(f"SELECT rowid AS scan_id,* FROM records WHERE rowid<=? {where} ORDER BY rowid LIMIT ?",
                            (cursor["through"], *args, limit)).fetchall()
        if pending is not None and (not rows or rows[0]["scan_id"] != pending[0]):
            raise ValueError("invalid_short_body_cursor")
        items = ((row["scan_id"], None, row) for row in rows)
    checked = 0
    paused = False
    reserve = 0.0
    for rid, hint_version, row in items:
        # Admit one item once qualified, then leave room for the slowest observed item
        # including its fence, unlink, queue and inventory work.
        started = monotonic()
        if not _can_work(budget, idle) or (checked and started + reserve >= budget.deadline):
            break
        page.next_due = None
        try:
            reason = _retire_one(page, row) if row is not None else "gone"
        except (BlockingIOError, TimeoutError):
            paused = True
            break
        except state.OwnerStateError as exc:
            if exc.code != "RETIRE_UNSAFE_LEAF":
                raise
            reason = "unsafe"
        if reason == "retired":
            short_body_inventory.track_pending(conn, cursor)
        elif row is not None and (not cursor["pending"] or cursor["pending"][0] != rid):
            short_body_inventory.observe_skip(store, cursor, row, reason)
        if has_due:
            _schedule_hint(page, rid, hint_version, row, reason, now)
        page.counts[reason] += 1
        budget.charge(entries=1)
        checked += 1
        if not due_page:
            cursor["after"] = rid
        short_body_inventory.clear_pending(cursor)
        reserve = max(reserve, monotonic() - started)
    if not due_page and ((not rows and _can_work(budget, idle)) or cursor["after"] == cursor["through"]):
        cursor["complete"] = True
    # Never overwrite someone else's post-checkpoint commit. The pending intent remains
    # the only resume witness; a hint is never installed in the positive inventory.
    if not paused or (conn.in_transaction and conn.execute("PRAGMA data_version").fetchone()[0] == page.version):
        _save(conn, cursor)
        conn.commit()
    ticket.done = _cursor_complete(cursor) and not (
        ticket.due_pages and has_due and short_body_inventory.owed(conn, now))
    status = "complete" if ticket.done else "yielded" if paused else "more"
    return {"state": status, "after": cursor["after"],
            "checked": checked, "bytes": budget.size, "counts": dict(page.counts)}


def _slice_budget(ticket):
    budget = RetentionScanBudget.default()
    budget.deadline = min(budget.deadline, ticket.deadline_s)
    return budget


_PENDING = "LOCAL_STORE_PROJECTION_PENDING"


class _ProjectionStore(records._LocalStoreRecordHelpers):
    """仅供本次补账的现存库。不能调用 LocalStore 构造器：它可建库、补表或迁移。"""

    def __init__(self, path):
        self.db_path = path
        self.root = path.parent
        self.files_dir = self.root / "files"

    @contextmanager
    def _passive_connection(self):
        from ..io.readonly_sqlite import readonly_sqlite_connection

        with readonly_sqlite_connection(self.db_path, blocking=False, stable_wal_snapshot=True) as conn:
            conn.execute("BEGIN")
            yield conn

    @contextmanager
    def _connection(self):
        from ..io.readonly_sqlite import _projection_directory, _verify_sidefiles
        from ..io.sqlite_probe import require_plain_sqlite_files
        from ..io.sqlite_scope import connect_projection_sqlite, scoped_guarded_connection
        from ..local_storage.schema import _retire_local_connection
        from ..runtime_db.recovery_guard import guarded_runtime_connect, suppress_close_checkpoint

        # 保留原写代次门、准入和作用域；遇恢复意图或切换日志直接让位，绝不在补账时修复。
        path = self.db_path
        with _projection_directory(path, read_only=True) as (_, verify):
            def connect():
                verify()
                require_plain_sqlite_files(path, beneath=self.root)
                _verify_sidefiles(path)
                if not _ordinary_store(path):
                    raise BlockingIOError("LOCAL_STORE_WORKSPACE_CHANGED")
                db = connect_projection_sqlite(path, read_only=False, timeout=0)
                try:
                    suppress_close_checkpoint(db)
                    db.row_factory = sqlite3.Row
                    db.execute("PRAGMA foreign_keys=ON")
                    db.execute("PRAGMA trusted_schema=OFF")
                except BaseException as exc:
                    _retire_local_connection(db, exc)
                    raise
                return db

            def guarded():
                return guarded_runtime_connect(path, connect, admission_wait_seconds=0)

            if not _ordinary_store(path):
                raise BlockingIOError("LOCAL_STORE_WORKSPACE_CHANGED")
            with scoped_guarded_connection(path, False, guarded, admission_wait_seconds=0) as conn:
                verify()
                if not _ordinary_store(path):
                    raise BlockingIOError("LOCAL_STORE_WORKSPACE_CHANGED")
                if not conn.execute("PRAGMA foreign_keys").fetchone()[0]:
                    raise ValueError("LOCAL_STORE_WORKSPACE_CHANGED")
                yield conn


def _ordinary_store(path):
    from ..io.readonly_sqlite import _generation_identity, _regular_file_stat
    from ..local_storage.schema import _shadow_fences
    from ..local_storage.shadow_rebuild import _journal
    from ..runtime_db.recovery_guard import runtime_db_recovery_pending

    info = _regular_file_stat(path, require_owner=True)
    return (info is not None and info.st_size > 0 and not info.st_mode & 0o077
            and _generation_identity(path.with_name(path.name + ".generation.lock")) is not None
            and path not in _shadow_fences and not os.path.lexists(_journal(path))
            and not os.path.lexists(path.with_name(path.name + "-journal"))
            and not runtime_db_recovery_pending(path))


@dataclass(frozen=True)
class _Catchup:
    epoch: str
    events_id: str
    workspace: bytes
    identity: tuple
    schema: int


def _catchup_stamp(path, conn, cursor):
    if (not cursor or type(cursor.get("inventory")) is not int or cursor["inventory"] != 1 or not cursor.get("epoch")
            or _read_local_state(conn, short_body_inventory.EXPORT_KEY) is not None
            or not _ordinary_store(path)):
        return None
    job = json.loads(_read_local_state(conn, "derived_scan_cursor") or "{}")
    signature = job.get("signature")
    if (not isinstance(signature, str) or len(signature) != 64 or not set(signature) <= set("0123456789abcdef")
            or type(job.get("epoch")) is not int or job["epoch"] < 0):
        return None
    window = records._derived_window(_ProjectionStore(path), conn, job)
    if (not window.inventory or not window.identity or not window.published(conn)
            or conn.execute("SELECT 1 FROM sqlite_schema WHERE type='trigger' AND tbl_name IN "
                            "('maintenance_derived_groups','maintenance_derived_dirty','maintenance_derived_paths') "
                            "LIMIT 1").fetchone()):
        return None
    # 同一读事务内 workspace_value 校验 32 位事件身份；单独保存该字段，不解释投影内部元组。
    return _Catchup(cursor["epoch"], read_events_db_identity(conn), workspace_value(path, conn),
                    window.identity, window.schema)


def _catchup_grant(root, owner, *, require_ticket):
    """原代际和导出门。仅用现有只读快照，热库缺配对侧件就让位，不重开读设施。"""
    from ..runtime_db.recovery_guard import runtime_db_recovery_pending
    from ..runtime_db.schema import require_runtime_schema_generation
    from .storage_control import runtime_snapshot

    path = runtime_db_path(root)
    if not owner.runtime_id or os.path.lexists(path.with_name(path.name + "-journal")):
        return None
    with runtime_snapshot(path, blocking=False, readonly_shm=True) as db:
        require_runtime_schema_generation(db)
        owner.check()
        if (runtime_db_recovery_pending(path) or not storage_headers(db)[1]
                or db.execute("SELECT 1 FROM metadata WHERE key=?", (EXPORT_TOKEN_KEY,)).fetchone()):
            return None
        return state._ticket(db, owner) if require_ticket else True


def _bound_workspace(ticket, stamp):
    """同一快照严核原域版本、已发布户票及该工作区，不借另一库的同户切换。"""
    from ..io.readonly_sqlite import readonly_sqlite_connection

    root = ticket.root
    main = _main(root)
    if main != root:
        with state._owner(main) as primary:
            if not _catchup_grant(main, primary, require_ticket=False):
                return False
    with state._owner(root) as owner:
        grant = _catchup_grant(root, owner, require_ticket=True)
        if (not grant or not grant.published or grant.epoch.count(":") != 3 or grant.epoch != stamp.epoch
                or os.path.lexists(owner.path.with_name(owner.path.name + "-journal"))):
            return False
        with readonly_sqlite_connection(owner.path, blocking=False, stable_wal_snapshot=True,
                                        require_private_directory=False, readonly_shm=True) as db:
            db.execute("BEGIN")
            domain = state.LOCAL_STORE_SHORT_BODY
            row = db.execute("SELECT epoch FROM owner_header WHERE id=1").fetchone()
            status = state._status(db, domain, grant)
            if (not row or row[0] != stamp.epoch or status.state != "imported"
                    or type(status.rev) is not int or status.rev < 1):
                return False
            binding = db.execute("SELECT revision,value FROM local_store_short_body_rows WHERE key=?",
                                 (workspace_key(root, ticket.db),)).fetchone()
            owner.check()
            owner.state_file(grant)
            return binding is not None and tuple(binding) == (1, stamp.workspace)


def _reconcile(store, ticket, stamp, conn, plan, budget, idle, verify):
    cursor = ticket.check_local(store, conn)
    if _catchup_stamp(ticket.db, conn, cursor) != stamp or not _bound_workspace(ticket, stamp):
        return _refused("LOCAL_STORE_WORKSPACE_CHANGED")
    count = records._catch_up_projection(store, conn, plan, budget, idle)
    if not count:
        return _refused(_PENDING)
    verify()
    if _catchup_stamp(ticket.db, conn, ticket.check_local(store, conn)) != stamp or not _bound_workspace(ticket, stamp):
        raise state.OwnerStateError("LOCAL_STORE_WORKSPACE_CHANGED")
    conn.commit()
    return {"state": "more", "checked": count, "bytes": budget.size}


def _advance(store, ticket, now, idle, *, catchup=None):
    root = ticket.root
    if not idle():
        return {"state": "yielded"}
    # R14 在任何引用扫描和文件操作前拦下；取现有派生排他门后重核，防止排队期间状态改变。
    with store._passive_connection() as conn:
        if downgrade_pending(conn):
            return _refused(FTS_PENDING)
    main = _main(root)
    if catchup is not None:
        authorized = _bound_workspace(ticket, catchup)
    else:
        authorized = (_generation(root, require_ticket=True) == ticket.epoch
                      and (main == root or _generation(main, require_ticket=False))
                      and state._moved_epoch(root, state.LOCAL_STORE_SHORT_BODY) == ticket.epoch)
    if not authorized:
        _rotate_batch(ticket)
        return _refused("LOCAL_STORE_GENERATION_CHANGED")
    if isinstance(ticket.pin_batch, _UnpublishedBatch):
        # 资格片之后才建成状态库，不能把发布前的批交给新代，也不跳过新代的资格核对。
        ticket.pin_batch = _pin_batch(root)
        return {"state": "yielded"}
    view, errors = owner_retention_view(root), []
    # 排队或换线程后不借旧票。前奏计入整拍，只有真正开始验源时才领引用片。
    ticket.pin_batch = _resume_pin_batch(ticket)
    if not idle():
        return {"state": "yielded"}
    budget = _slice_budget(ticket)
    pins, complete = current_retention_pins(view, (), errors, now=now, scan_budget=budget,
                                            batch=ticket.pin_batch)
    if not complete or errors or not pins.complete:
        # 提交扫失配会撤下发布值并交回续验；预算用尽、锁忙或法律保留不是换批证据。
        if not complete and budget.entries and not budget.exhausted() and not errors and not pins.deferred_reason:
            _rotate_batch(ticket)
        return {"state": "references_pending"}
    protected = frozenset(_derived_owner_pin_ids(view, pins))
    plan = records._DerivedPrunePlan(now.timestamp() - _BODY_AGE_SECONDS, records.DERIVED_PRUNABLE_SOURCE_TYPES,
                                    protected, protected, 0).for_store(store)
    # 引用核验与正文扫描各一片，时间、字节、条目独立；前台窗口仍贯穿两片。
    budget = _slice_budget(ticket)
    if not _can_work(budget, idle):
        return {"state": "yielded"}
    lock = records._derived_lock_path(store)
    fd = open_directory_beneath(root, lock.parent.relative_to(root).parts, require_dir_fd=True)
    try:
        sidecar = state._private_leaf(fd, lock.name + ".lock")
        if not sidecar or sidecar[2]:
            return _refused("LOCAL_STORE_MUTATION_GATE_UNAVAILABLE")
        with (state._existing_sidecar(lock, fd, _Existing(sidecar), _lock_deadline(budget)) as verify,
              store._connection() as conn):
            conn.execute("PRAGMA busy_timeout=0")
            conn.execute("BEGIN IMMEDIATE")
            if downgrade_pending(conn):
                return _refused(FTS_PENDING)
            if catchup is not None:
                return _reconcile(store, ticket, catchup, conn, plan, budget, idle, verify)
            return _scan(store, ticket, conn, pins, plan, budget, idle)
    finally:
        os.close(fd)


def _failure_site(exc):
    trace = exc.__traceback__
    if trace is None:
        return type(exc).__name__
    while trace.tb_next:
        trace = trace.tb_next
    return f"{type(exc).__name__}@{Path(trace.tb_frame.f_code.co_filename).name}:{trace.tb_lineno}"


def _activation_error(exc, stage):
    # 重试只依据原生码或投影层的明确判定。清理也失败时，不能只拿首因的 BUSY 作证。
    retry = False
    if getattr(exc, "sqlite_cleanup_error", None) is None:
        if isinstance(exc, ProjectionReadUnavailableError):
            retry = (exc.retryable and classify_sqlite_operational_error(exc) != "integrity_review"
                     and getattr(exc.__cause__, "sqlite_cleanup_error", None) is None)
        elif isinstance(exc, sqlite3.Error):
            retry = (classify_sqlite_operational_error(exc) == "bounded_backoff"
                     or getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT)
        else:
            retry = isinstance(exc, (BlockingIOError, InterruptedError, TimeoutError))
    reason = _RETRY if retry else _HELD
    _LOG.info("local_store_activation stage=%s reason=%s error=%s cause=%s", stage, reason,
              _failure_site(exc), _failure_site(exc.__cause__) if exc.__cause__ else "-")
    return reason


def retire_owner_short_bodies(root: Path, store, *, now: datetime):
    """每库每访一片；轮内上界固定，下一轮只由维护入口重新绑定。"""
    ticket = getattr(store, "_short_body_write_ticket", None)
    if not ticket or ticket.root != root or ticket.db != store.db_path:
        return _refused("LOCAL_STORE_NOT_ACTIVATED")
    if ticket.done:
        return {"state": "complete", "checked": 0}
    return _visit(root, store, ticket, now)


def _visit(root, store, ticket, now, *, catchup=None):
    idle = idle_foreground_window()
    extra = ticket.catchup_idle
    if idle is None or (extra is not None and not extra()):
        return {"state": "foreground"}
    try:
        with sqlite_owner_lane(root):
            return _advance(store, ticket, now,
                            lambda: monotonic() < ticket.deadline_s and idle() and (extra is None or extra()),
                            catchup=catchup)
    except (BlockingIOError, TimeoutError):
        return {"state": "yielded"}
    except state.OwnerStateError as exc:
        return _refused(exc.code)
    except short_body_inventory.DueLayoutChanged:
        return _refused("LOCAL_STORE_WORKSPACE_CHANGED")
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError, RuntimeError) as exc:
        # 只记录类型和代码位置，不记异常正文、库路径和用户数据。不在当前调用内重放事务。
        retry = (isinstance(exc, ProjectionReadUnavailableError) and exc.retryable
                 or isinstance(exc, sqlite3.Error) and classify_sqlite_operational_error(exc) == "bounded_backoff")
        _LOG.info("local_store_short_body retry=%s error=%s cause=%s", retry, _failure_site(exc),
                  _failure_site(exc.__cause__) if exc.__cause__ else "-")
        if retry:
            return {"state": "yielded"}
        return _refused("LOCAL_STORE_RETIRE_UNAVAILABLE")


def _workspaces(root):
    from ..local_storage.fts_upgrade import next_owner_local_store_database
    from .directory_paging import directory_page

    # 与回导共用工作区合同；旧的 local_store.sqlite3 并不是可接管的 local.db。
    paths = []
    legacy = root / "data/local.db"
    if local_store_database_candidate_exists(root, legacy):
        paths.append(legacy)
    cursor = {}
    for _ in range(state._OWNER_STATE_MAX_ENTRIES):
        path, complete = next_owner_local_store_database(root, cursor, directory_page=directory_page)
        if path is not None and path.name == "local.db":
            workspace_key(root, path)
            paths.append(path)
        if complete:
            return paths
    # 门禁必须覆盖本户所有候选，不把半页结果当成完整工作区集。
    raise state.OwnerStateError("LOCAL_STORE_INVENTORY_INCOMPLETE")


# 与执行维护的线程共生；只保留不透明令牌，绝不保存引用、资格或删除结论。
_PIN_BATCHES = local()


class _UnpublishedBatch:
    """取资格批时还没有状态库。只携带阶段，不含引用或授权。"""
    __slots__ = ()


def _pin_file_identity(info, *, owner_root):
    # 根目录的 ctime 会随账本替换变化。无出生戳时单靠 dev/ino 无法排除重建后复用。
    born = getattr(info, "st_birthtime_ns", None) or getattr(info, "st_birthtime", None)
    if owner_root and not (born and 0 < born < float("inf")):
        born = object()
    return info.st_dev, info.st_ino, born


def _rotate_batch(ticket):
    # 只撤销同一线程、同一户的原令牌，不能覆盖另一调用已换好的批。
    batches = getattr(_PIN_BATCHES, "by_root", {})
    current = batches.get(ticket.root)
    previous, ticket.pin_batch = ticket.pin_batch, object()
    if current and current[1] is previous:
        batches[ticket.root] = current[0], ticket.pin_batch


def _pin_owner_stamp(root, verified_epoch=None):
    """只认本次受约束的只读快照；不借用别次资格或据此放宽激活门。"""
    from ..io.readonly_sqlite import readonly_sqlite_connection

    try:
        with state._owner(root) as owner:
            ticket = state._read_ticket(owner) if owner.runtime_id else None
            if (not ticket or not ticket.published or ticket.epoch.count(":") != 3
                    or verified_epoch is not None and ticket.epoch != verified_epoch):
                return None
            with readonly_sqlite_connection(owner.path, blocking=False, stable_wal_snapshot=True) as db:
                row = db.execute("SELECT epoch,committed_rev FROM owner_header WHERE id=1").fetchone()
                owner.check()
                owner.state_file(ticket)
            if row and row[0] == ticket.epoch and type(row[1]) is int and row[1] > 0:
                return ticket.epoch, row[1]
    except _STORE_ERRORS:
        # 身份不可读时只放弃跨片共享，不能替代推进前的正式资格核对。
        return None
    return None


def _pin_generation(root, verified_epoch=None):
    from .managed_owner_generation import current_managed_owner_generation

    revision = 0

    def identity(path):
        nonlocal revision
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        if (path == root and getattr(info, "st_birthtime_ns", None) is None
                and getattr(info, "st_birthtime", None) is None):
            stamp = _pin_owner_stamp(root, verified_epoch)
            if stamp is not None:
                epoch, revision = stamp
                return info.st_dev, info.st_ino, epoch
        return _pin_file_identity(info, owner_root=path == root)

    managed = current_managed_owner_generation()
    generation = (os.getpid(), identity(root), identity(runtime_db_path(root)),
                  identity(root / state._FILE), ref(managed) if managed is not None else None)
    return generation, revision


def _resume_pin_batch(ticket):
    if ticket.pin_batch is None:
        return object()  # 热来源的独立复核，不能发布到共享批。
    batches = getattr(_PIN_BATCHES, "by_root", None)
    generation, revision = _pin_generation(ticket.root, ticket.epoch)
    current = batches.get(ticket.root) if batches else None
    if (current and current[1] is ticket.pin_batch and generation[1] is not None
            and current[0] == (generation, revision)):
        batches.move_to_end(ticket.root)
        return ticket.pin_batch
    return _cache_pin_batch(ticket.root, generation, revision)


def _pin_batch(root):
    return _cache_pin_batch(root, *_pin_generation(root))


def _cache_pin_batch(root, generation, revision):
    batches = getattr(_PIN_BATCHES, "by_root", None)
    if batches is None:
        batches = _PIN_BATCHES.by_root = OrderedDict()
    previous, token = batches.pop(root, (None, None))
    # 正常提交只推进水位；同代恢复到早先快照时不能沿用较新的核验批。
    if previous is None or previous[0] != generation or previous[1] > revision or generation[1] is None:
        token = _UnpublishedBatch() if generation[3] is None else object()
    batches[root] = (generation, revision), token
    if len(batches) > state._OWNER_STATE_MAX_ENTRIES:
        batches.popitem(last=False)
    return token


@dataclass
class _WorkspacePlan:
    """本户调度提示，不记授权；重启或续办均重走本轮核验。"""
    visit: int = 0
    held: dict[Path, tuple[int, int, bool]] = field(default_factory=dict)
    after: Path | None = None
    recheck_at: int = 0
    inventory_delay: int = 1
    fresh_pins: bool = False
    # 仅负面提示：(原定复查访次, 本次最早的库)。路径为空只表示盘点失败；无提示不作推断。
    timed_recheck: tuple[int, Path | None] | None = None

    retirement_stock: bool = False

    def note_retirement_page(self, outcome, siblings):
        # 只从真实正文页的正进展领快片。扫描了行、等 pin、前台让位或投影的 more 都不是退源证据。
        status = outcome["state"]
        self.retirement_stock = ((status == "more" or status == "complete" and siblings)
                                 and outcome.get("counts", {}).get("retired", 0) > 0)

    def resume_timed_recheck(self):
        # 整户已经实等到期，仍由 check 再核。只消去同一库的叠加等待，不快进访次。
        if self.timed_recheck is None or self.recheck_at <= self.visit + 1:
            return
        due, path = self.timed_recheck
        if self.recheck_at != due:
            return
        if path is not None:
            held = self.held.get(path)
            if held is None or held[1] != due:
                return
            self.held[path] = held[0], self.visit + 1, held[2]
        self.recheck_at = self.visit + 1
        self.timed_recheck = None

    def postpone(self, path, readable):
        delay = min(64, self.held.get(path, (1, 0, False))[0] * 2)
        self.held[path] = delay, self.visit + delay, readable

    def order(self, paths):
        # 只保留当前有界清单中的库，失败库下次排到其他库之后。
        if self.held:
            current = set(paths)
            self.held = {k: v for k, v in self.held.items() if k in current}
        if self.after in paths:
            split = paths.index(self.after) + 1
            return paths[split:] + paths[:split]
        return paths


@dataclass
class WorkspacePass:
    """只传本片观察；不在注册表、控制库或业务写句柄缓存删除授权。"""
    layout: RuntimeLayout | None = None
    reason: str = "idle"
    selected: Path | None = None
    catchup: _Catchup | None = None
    more: bool = False
    batch: object = field(default_factory=object)
    plan: _WorkspacePlan = field(default_factory=_WorkspacePlan)
    retry: bool = False
    projection_waits: dict[Path, str] = field(default_factory=dict)
    cycle_generation: int = 0
    multi_store: bool = False
    due_work: bool = False
    catchup_idle: Callable[[], bool] | None = None

    def _reject(self, path, reason, *, readable=True):
        if reason == _RETRY:
            self.retry = True
        else:
            self.plan.postpone(path, readable)
        return reason

    def _remaining(self):
        if self.retry:
            return _RETRY
        if self.projection_waits:
            # 另一库确有故障时不能把整户归咎于投影；保留逐库退避，不冻结待建库的复查。
            if any(path not in self.projection_waits for path in self.plan.held):
                return _HELD
            return "LOCAL_STORE_PROJECTION_PENDING"
        if self.plan.held:
            # 已经没有可前进的库时，空片不再反复枚举目录、打开健康库或索取引用片。
            target = min(self.plan.held, key=lambda path: self.plan.held[path][1])
            self.plan.recheck_at = self.plan.held[target][1]
            self.plan.timed_recheck = self.plan.recheck_at, target
            return _HELD
        return "imported"

    def check(self, root):
        from ..io.readonly_sqlite import (
            ProjectionPermissionRepairRequired,
            readonly_sqlite_connection,
        )
        from ..local_storage.body_chunks import body_folder_private
        from ..observability import health_metrics

        self.plan.retirement_stock = False
        self.projection_waits.clear()
        self.selected = self.catchup = None
        # 快片不兑现兄弟库已预约的分钟访次；原暂缓日程只随普通维护前进。
        if self.catchup_idle is None:
            self.plan.visit += 1
        if self.plan.visit < self.plan.recheck_at:
            return _HELD
        self.plan.timed_recheck = None
        paths = _workspaces(root)
        if not paths:
            return "idle"
        self.multi_store = len(paths) > 1
        self.due_work = False
        if self.multi_store:
            # 多库维持原调度，不把整户的日复查都重复交给第一库。
            self.cycle_generation = 0
        now = datetime.now(timezone.utc)
        candidates = []
        due_paths = set()
        for path in self.plan.order(paths):
            if self.catchup_idle is not None and not self.catchup_idle():
                return "foreground"
            _, due, had_metadata = self.plan.held.get(path, (0, 0, False))
            if due > self.plan.visit and not had_metadata:
                continue
            readable = False
            try:
                with readonly_sqlite_connection(path, blocking=False, stable_wal_snapshot=True) as conn:
                    conn.execute("BEGIN")
                    if downgrade_pending(conn):
                        return FTS_PENDING
                    # 已能查到降级登记的库，即使正文处于退避，也不能跳过整户降级门。
                    if due > self.plan.visit:
                        continue
                    readable = True
                    large = bool(conn.execute("SELECT 1 FROM records LIMIT 1 OFFSET 256").fetchone())
                    # 只可提前拒绝。下方仍用本次实取的保护集重核，删除事务内也要再核。
                    projection = records._projection_state(conn) if large else records._ProjectionState.VERIFIABLE
                    raw = _read_local_state(conn, records.SHORT_BODY_CURSOR)
                    complete = False
                    stamp = None
                    if raw is not None:
                        cursor = json.loads(raw)
                        complete = _cursor_complete(cursor)
                        if projection is records._ProjectionState.OVER_LIMIT:
                            stamp = _catchup_stamp(path, conn, cursor)
                        if _owes_round(cursor, self.cycle_generation):
                            # 旧轮尚未结束时先续旧片，完成后仍欠一次绑定，不能在本拍多取一片。
                            self.more |= not complete
                            complete = False
                        elif cursor["complete"] and (self.multi_store or not complete):
                            short_body_inventory.due_layout(conn, cursor)
                            if not complete or short_body_inventory.owed(conn, now.timestamp()):
                                # Presence selects work, not permission. The bound write transaction
                                # rechecks the clock, current row, references, content and sidecar.
                                complete = False
                                due_paths.add(path)
                # 包含离开只读上下文时的代际复核；失败的库不能被选中。
                if projection is not records._ProjectionState.VERIFIABLE:
                    self.projection_waits[path] = _PENDING
                    if stamp is None:
                        continue
                candidates.append((path, large, complete and stamp is None, stamp))
            except short_body_inventory.DueLayoutChanged:
                raise state.OwnerStateError("LOCAL_STORE_WORKSPACE_CHANGED") from None
            except state.OwnerStateError:
                raise
            except _STORE_ERRORS as exc:
                # Count only a real workspace visit refused by the private-directory gate.
                # Keep the short-body lane's original decision and backoff, including all other failures.
                cause = exc.__cause__ if isinstance(exc, ProjectionReadUnavailableError) else exc
                if isinstance(cause, ProjectionPermissionRepairRequired) and body_folder_private(path.parent) is False:
                    health_metrics.MAINTENANCE.record_receipt("local_store_long_body",
                                                             deferred_reason="LS_BODY_STORE_NOT_PRIVATE")
                self._reject(path, _activation_error(exc, "inspect"), readable=readable)
        # 不让已完成的兄弟库反复借用引用片；真正有工作时仍须先取得完整的整户保护。
        if not candidates or (self.projection_waits and all(
                done and path not in self.plan.held for path, _, done, _ in candidates)):
            return self._remaining()
        if self.catchup_idle is not None and not self.catchup_idle():
            return "foreground"
        self.batch = _pin_batch(root)
        view, errors = owner_retention_view(root), []
        # 退避到期时只在该拍独立复核一次，避免热批快扫反复推迟绑定；未完下拍共享续验。
        due = self.plan.held and self.plan.visit == self.plan.recheck_at
        pins, complete = current_retention_pins(view, (), errors, now=now,
                                                scan_budget=RetentionScanBudget.default(),
                                                batch=object() if due else self.batch)
        if not complete or errors or not pins.complete:
            if errors:
                return errors[0].error_code
            return "legal_hold" if getattr(pins, "deferred_reason", "") == "legal_hold" else "references_pending"
        plan = None
        rotate = False
        for path, large, done, stamp in candidates:
            if self.catchup_idle is not None and not self.catchup_idle():
                return "foreground"
            if large:
                if plan is None:
                    protected = frozenset(_derived_owner_pin_ids(view, pins))
                    plan = records._DerivedPrunePlan(now.timestamp() - _BODY_AGE_SECONDS, records.DERIVED_PRUNABLE_SOURCE_TYPES,
                                                    protected, protected, 0)
                try:
                    with readonly_sqlite_connection(path, blocking=False, stable_wal_snapshot=True) as conn:
                        conn.execute("BEGIN")
                        if stamp is not None:
                            cursor = json.loads(_read_local_state(conn, records.SHORT_BODY_CURSOR) or "null")
                            if (records._projection_state(conn) is not records._ProjectionState.OVER_LIMIT
                                    or _catchup_stamp(path, conn, cursor) != stamp):
                                continue
                        elif not records._projection_ready(conn, plan):
                            # 首检后才超限的库只延期，不能把正文资格换成补账机会。
                            self.projection_waits[path] = _PENDING
                            continue
                except state.OwnerStateError:
                    raise
                except _STORE_ERRORS as exc:
                    self._reject(path, _activation_error(exc, "projection"))
                    continue
            if not done or path in self.plan.held:
                rotate |= stamp is not None
                if self.selected is None:
                    self.selected = path
                    self.catchup = stamp
                else:
                    self.more = True
        if self.selected is None:
            if self.retry or self.plan.held or self.projection_waits:
                return self._remaining()
            # 全部已有完成断点时仍须经原绑定核代；完成标记不能自行授予激活权。
            self.selected = candidates[0][0]
        self.due_work = self.selected in due_paths
        if rotate or due_paths:
            self.plan.after = self.selected
        return "catchup" if self.catchup is not None else "ready"


def eligible(root, *, work=None):
    work = work or WorkspacePass()
    try:
        work.reason = work.check(root)
        if work.reason != _HELD:
            work.plan.inventory_delay = 1
    except state.OwnerStateError as exc:
        work.reason = exc.code
    except _STORE_ERRORS as exc:
        work.reason = _activation_error(exc, "eligibility")
        if work.reason == _HELD:
            # 未定位到库时不借用半份清单；退避后从完整盘点重新开始。
            work.plan.inventory_delay = min(64, work.plan.inventory_delay * 2)
            work.plan.recheck_at = work.plan.visit + work.plan.inventory_delay
            work.plan.timed_recheck = work.plan.recheck_at, None
    return work.reason in {"ready", "catchup"}


def activate_stores(root, *, ready, proof_for, deadline_s, work):
    """每次最多一个库的一片正文；其他工作区由原队列再次校验并推进。"""
    from ..contracts.storage_lane_budget import STORAGE_LANE_SLICE_BYTES, STORAGE_LANE_SLICE_ENTRIES
    from ..local_storage import LocalStore
    from ..local_storage.maintenance import _FTS_BATCH_LIMITS
    from ..local_storage.schema import _LOCAL_CONNECTION_TIMEOUT

    def result(code):
        return {state.LOCAL_STORE_SHORT_BODY.name: (state.Result(code), None)}

    def deferred(code):
        if code in {_HELD, _RETRY, "LOCAL_STORE_RETIRE_UNAVAILABLE"}:
            work.plan.after = work.selected
            code = work._reject(work.selected, _RETRY if code == _RETRY else _HELD)
        return result(code)

    expected = "catchup" if work.catchup is not None else "ready"
    if ready is not True or work.layout is None or work.reason != expected or work.selected is None:
        return result("LOCAL_STORE_FENCE_NOT_READY")
    if monotonic() >= deadline_s:
        return result("RETIRE_BUDGET_EXHAUSTED")
    if work.catchup_idle is not None and not work.catchup_idle():
        return result("foreground")
    if not local_store_database_candidate_exists(root, work.selected):
        return result("LOCAL_STORE_WORKSPACE_CHANGED")
    if work.catchup is not None:
        try:
            if not _fenced(work.layout):
                return result("LOCAL_STORE_FENCE_NOT_READY")
            stamp = work.catchup
            store = _ProjectionStore(work.selected)
            # 仅携带本拍已观察的原绑定。不给 Store 安装写票，不登记、不重开正文轮。
            ticket = _Ticket(root, work.selected, stamp.events_id, stamp.epoch,
                             pin_batch=None if work.plan.fresh_pins else work.batch, deadline_s=deadline_s)
            outcome = _visit(root, store, ticket, datetime.now(timezone.utc), catchup=stamp)
        except state.OwnerStateError as exc:
            return result(exc.code)
        except _STORE_ERRORS as exc:
            return deferred(_activation_error(exc, "catchup"))
        work.plan.fresh_pins = outcome["state"] == "references_pending" and not work.plan.fresh_pins
        code = outcome.get("reason", outcome["state"])
        if code == "more":
            work.plan.held.pop(work.selected, None)
        return deferred(_PENDING if code == "yielded" else code)
    timeout = _LOCAL_CONNECTION_TIMEOUT.set(0.0)
    try:
        try:
            with _FTS_BATCH_LIMITS.set((STORAGE_LANE_SLICE_ENTRIES, STORAGE_LANE_SLICE_BYTES, deadline_s)):
                store = LocalStore(work.selected)
        except state.OwnerStateError as exc:
            return result(exc.code)
        except _STORE_ERRORS as exc:
            return deferred(_activation_error(exc, "open"))
        if work.catchup_idle is not None and not work.catchup_idle():
            return result("foreground")
        bound = activate_workspace(root, store, layout=work.layout, cycle_generation=work.cycle_generation)
        if bound["state"] != "active":
            return deferred(bound["reason"])
        # 热来源要求重核时，None 表示本片进通道后领独立新令牌；跨片仍交还共享批续进。
        store._short_body_write_ticket.pin_batch = None if work.plan.fresh_pins else work.batch
        store._short_body_write_ticket.deadline_s = deadline_s
        store._short_body_write_ticket.catchup_idle = work.catchup_idle
        store._short_body_write_ticket.due_pages = work.multi_store
        if work.due_work:
            # Only re-enter after this visit's normal release, generation and workspace bind.
            # _scan re-reads the clock, cursor and due index in the mutation transaction.
            store._short_body_write_ticket.done = False
        outcome = retire_owner_short_bodies(root, store, now=datetime.now(timezone.utc))
        work.plan.note_retirement_page(outcome, work.more)
        work.plan.fresh_pins = outcome["state"] == "references_pending" and not work.plan.fresh_pins
        if outcome["state"] == "complete":
            work.plan.held.pop(work.selected, None)
            return result("more" if work.more else work._remaining())
        return deferred(outcome.get("reason", outcome["state"]))
    finally:
        _LOCAL_CONNECTION_TIMEOUT.reset(timeout)


class LocalStoreMigration:
    """按需装配维护入口，业务冷读不加载引用服务与本地检索。"""
    pin_batch = staticmethod(_pin_batch)
    prepare = WorkspacePass
    eligible = staticmethod(eligible)
    activate = staticmethod(activate_stores)
