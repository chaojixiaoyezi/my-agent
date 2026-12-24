# LLM: SQLite 只作定位；新 ack 的权威是独立私有追加日志，损坏投影可按持久字节游标重放。
# 模块用途: 按 ID 保存确认并以固定切片索引观察账，不在热路读取或改写整图。
from __future__ import annotations

import copy
import errno
import itertools
import json
import math
import os
import sqlite3
import stat
import sys
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import ExitStack, closing, contextmanager, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from weakref import WeakValueDictionary

from ..common.cache_freshness import CACHE_TRUST_AGE_SECONDS, cache_entry_trustworthy
from ..common.json_io import check_io_deadline, locked_json_path
from ..common.nofollow_fs import ensure_private_dir
from ..io.sqlite_connection import TrackedSQLiteConnection, sqlite_error_details
from ..io.sqlite_lease import SQLiteConnectionLease
from ..io.sqlite_pool import open_budgeted_sqlite
from ..io.sqlite_scope import (
    _GuardedKey,
    connect_projection_sqlite,
    current_connection_scope,
    owns_connection_scope,
    retire_borrowed_connection,
    scoped_connection,
    sqlite_connection_factory,
)
from ..runtime_db.recovery_guard import (
    RuntimeDatabaseDeferred,
    runtime_db_corruption_recovery_pending,
)
from ..runtime_db.schema import RuntimeWriteFence
from ..user_space import kept_files
from ..user_space.kept_file_families import (
    _valid_wildcard_value,
    extract_user_owner_root,
)
from .models import ObservationEvent
from .projection_sqlite import close_failed_factory, readonly_rows

# 每个会话库最近一次本进程改动的标记：改一次换一个新对象，写一个字典项本身就是原子的，不需要锁。
_LOCAL_CONV_MUTATION_MARKS: dict[str, object] = {}
_NO_OBS_ARCHIVE_SCOPES: set[str] = set()
_LAST_INGESTED_OBS_PLAN_REVS: dict[str, int] = {}
_EXPECT_NEXT_OBS_PLAN_BUMP: set[str] = set()
_OBS_CLOSE_HOOK_REGISTERED = False


def _ensure_obs_close_hook() -> None:
    global _OBS_CLOSE_HOOK_REGISTERED
    if not _OBS_CLOSE_HOOK_REGISTERED:
        _OBS_CLOSE_HOOK_REGISTERED = True
        kept_files.register_close_hook(_on_obs_kept_close)


def _on_obs_kept_close(root: Path | None) -> None:
    if root is None:
        _LAST_INGESTED_OBS_PLAN_REVS.clear()
        _EXPECT_NEXT_OBS_PLAN_BUMP.clear()
        _NO_OBS_ARCHIVE_SCOPES.clear()
        return
    fam_prefix = f"user:{root}:"
    for key in [k for k in _LAST_INGESTED_OBS_PLAN_REVS if k.startswith(fam_prefix)]:
        _LAST_INGESTED_OBS_PLAN_REVS.pop(key, None)
    for key in [k for k in _EXPECT_NEXT_OBS_PLAN_BUMP if k.startswith(fam_prefix)]:
        _EXPECT_NEXT_OBS_PLAN_BUMP.discard(key)
    scope_prefix = f"{root}:"
    for key in [k for k in _NO_OBS_ARCHIVE_SCOPES if k.startswith(scope_prefix)]:
        _NO_OBS_ARCHIVE_SCOPES.discard(key)


@dataclass(frozen=True, slots=True)
class ConvTurnFlags:
    has_pending_guidance: bool
    has_guidance_errors: bool
    has_guidance_turn_or_batches: bool
    has_pending_replies: bool
    has_unhandled_observations: bool


def resolve_conv_db_scope(storage_root: Path) -> tuple[Path, str] | None:
    """从会话根纯路径分量识别 (owner_root, conv_scope)，不做任何系统调用。"""
    split = extract_user_owner_root(Path(storage_root).parts)
    if split is None:
        return None
    owner_root, remainder = split
    if remainder == ("conversations",):
        return owner_root, "conversations"
    if (
        len(remainder) == 5
        and remainder[:3] == ("workspace", "runtime", "workspaces")
        and _valid_wildcard_value(remainder[3])
        and remainder[4] == "conversations"
    ):
        return owner_root, "/".join(remainder)
    return None


def guidance_table_marker(conv_scope: str) -> str:
    return f"user_guidance_table:{conv_scope}"


def observations_table_marker(conv_scope: str) -> str:
    return f"user_observations_table:{conv_scope}"


def _conv_scope_cache_id(owner_root: Path, conv_scope: str) -> str:
    return f"{owner_root}:{conv_scope}"


def note_conv_db_mutation(owner_root: Path, conv_scope: str) -> None:
    _LOCAL_CONV_MUTATION_MARKS[_conv_scope_cache_id(owner_root, conv_scope)] = object()


def local_conv_mutation_mark(owner_root: Path, conv_scope: str) -> object | None:
    return _LOCAL_CONV_MUTATION_MARKS.get(_conv_scope_cache_id(owner_root, conv_scope))


_CONV_WATERMARK_OPENER = "conv_db_watermark"


@dataclass(frozen=True, slots=True)
class ConvDbWatermark:
    owner_root: Path
    conv_scope: str
    observations_dir: Path | None = None


def _unwrap_physical_sqlite_conn(conn: sqlite3.Connection) -> sqlite3.Connection:
    if isinstance(conn, RuntimeWriteFence):
        conn = conn._connection
    if isinstance(conn, SQLiteConnectionLease):
        conn = conn._target
    return conn


def _physical_conn_version(conn: sqlite3.Connection) -> tuple[object, int]:
    physical = _unwrap_physical_sqlite_conn(conn)
    if isinstance(physical, TrackedSQLiteConnection):
        token = physical.__dict__.get("_conv_conn_token")
        if token is None:
            token = object()
            physical.__dict__["_conv_conn_token"] = token
    else:
        token = object()
    with closing(conn.execute("PRAGMA data_version")) as cur:
        row = cur.fetchone()
        dv = int(row[0]) if row is not None else 0
    return token, dv


def conv_db_watermark_for_storage(storage: object) -> ConvDbWatermark | None:
    resolved = resolve_conv_db_scope(storage.root)
    if resolved is None:
        return None
    owner_root, conv_scope = resolved
    if not (
        kept_files.is_writable_process()
        or is_conv_table_marked(owner_root, guidance_table_marker(conv_scope))
        or is_conv_table_marked(owner_root, observations_table_marker(conv_scope))
    ):
        return None
    return ConvDbWatermark(
        owner_root=owner_root,
        conv_scope=conv_scope,
        observations_dir=storage.observations_dir,
    )


def conv_db_watermark_stamp(watermark: ConvDbWatermark) -> tuple[object, ...] | None:
    owner_root = watermark.owner_root
    conv_scope = watermark.conv_scope
    local_mark = local_conv_mutation_mark(owner_root, conv_scope)
    obs_rev = (
        _current_obs_planning_rev(watermark.observations_dir)
        if watermark.observations_dir is not None
        else 0
    )
    db_path = kept_files.db_path_for_root(owner_root, "user")
    db_key = str(db_path)
    active = kept_files._LOCAL.conns.get(db_key)
    if active is not None:
        conn_tok, dv = _physical_conn_version(active)
        return (local_mark, conn_tok, dv, obs_rev, True)
    if not os.path.exists(db_path):
        return (local_mark, None, 0, obs_rev, False)
    g_fam = f"user:{owner_root}:{guidance_table_marker(conv_scope)}"
    o_fam = f"user:{owner_root}:{observations_table_marker(conv_scope)}"
    try:
        if kept_files.is_writable_process() or db_key in kept_files._USER_REPOS:
            repo = kept_files._user_repo(owner_root, writable=True)
            with repo._short_parked_runtime_connection(_CONV_WATERMARK_OPENER) as conn:
                conn_tok, dv = _physical_conn_version(conn)
                if g_fam not in kept_files._ENABLED_FAMILIES and o_fam not in kept_files._ENABLED_FAMILIES:
                    kept_files._note_marked_families(conn, owner_root, "user")
        else:
            with kept_files._borrow_read_connection(owner_root, "user", writable_hint=False) as conn:
                conn_tok, dv = _physical_conn_version(conn)
                if g_fam not in kept_files._ENABLED_FAMILIES and o_fam not in kept_files._ENABLED_FAMILIES:
                    kept_files._note_marked_families(conn, owner_root, "user")
    except (OSError, sqlite3.Error, RuntimeDatabaseDeferred):  # keep: transient database busy or deferred read leaves watermark unknown so caller rechecks
        return None
    marked = g_fam in kept_files._ENABLED_FAMILIES or o_fam in kept_files._ENABLED_FAMILIES
    return (local_mark, conn_tok, dv, obs_rev, marked)


def is_conv_table_marked(owner_root: Path, marker_name: str) -> bool:
    return kept_files.is_name_marked(owner_root, marker_name)


def mark_conv_table_cached(owner_root: Path, marker_name: str) -> None:
    _ensure_obs_close_hook()
    fam_key = f"user:{owner_root}:{marker_name}"
    kept_files._ENABLED_FAMILIES.add(fam_key)
    kept_files._ENABLED_ROOTS[f"user:{owner_root}"] = str(kept_files.db_path_for_root(owner_root, "user"))


def query_conv_table_changes(owner_root: Path, marker_name: str) -> int:
    db_path = kept_files.db_path_for_root(owner_root, "user")
    if not os.path.exists(db_path):
        return 0

    def ask(conn: sqlite3.Connection) -> int:
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_families' LIMIT 1"
        ).fetchone() is None:
            return 0
        row = conn.execute(
            "SELECT changes FROM kept_families WHERE family=? AND enabled=1",
            (marker_name,),
        ).fetchone()
        return int(row[0]) if row is not None else 0

    return kept_files.peek(owner_root, ask)


def mark_obs_direct_db_write(owner_root: Path, conv_scope: str) -> None:
    _ensure_obs_close_hook()
    marker = observations_table_marker(conv_scope)
    fam_key = f"user:{owner_root}:{marker}"
    _EXPECT_NEXT_OBS_PLAN_BUMP.add(fam_key)


def sync_obs_ingested_plan_rev(owner_root: Path, conv_scope: str, obs_dir: Path) -> None:
    _ensure_obs_close_hook()
    marker = observations_table_marker(conv_scope)
    fam_key = f"user:{owner_root}:{marker}"
    if fam_key in kept_files._CHECKED_LEGACY_FAMILIES:
        _LAST_INGESTED_OBS_PLAN_REVS[fam_key] = _current_obs_planning_rev(obs_dir)
        _EXPECT_NEXT_OBS_PLAN_BUMP.discard(fam_key)


def insert_observation_in_tx(
    conn: sqlite3.Connection,
    owner_root: Path,
    conv_scope: str,
    event: ObservationEvent,
    *,
    allow_existing_identical: bool = False,
) -> ObservationEvent:
    from ..runtime_errors import DataCorruptionError

    if allow_existing_identical:
        existing_row = conn.execute(
            "SELECT is_corrupt, event_json FROM conversation_observations "
            "WHERE conv_scope=? AND observation_id=? LIMIT 1",
            (conv_scope, event.observation_id),
        ).fetchone()
        if existing_row is not None:
            if int(existing_row[0]) != 0:
                raise DataCorruptionError(
                    "wake publication observation conflicts with frozen content",
                    record_family="conversation.observations",
                    invariant="frozen_observation_content",
                    record_key=f"observation:{event.observation_id}",
                )
            existing_ev = ObservationEvent.from_dict(json.loads(str(existing_row[1])))
            if replace(existing_ev, handled_at=0.0).to_dict() != replace(event, handled_at=0.0).to_dict():
                raise DataCorruptionError(
                    "wake publication observation conflicts with frozen content",
                    record_family="conversation.observations",
                    invariant="frozen_observation_content",
                    record_key=f"observation:{event.observation_id}",
                )
            return existing_ev

    ack_row = conn.execute(
        "SELECT handled_at FROM conversation_observation_acks WHERE conv_scope=? AND observation_id=?",
        (conv_scope, event.observation_id),
    ).fetchone()
    eff_handled = (
        float(ack_row[0])
        if ack_row is not None and float(ack_row[0]) > 0
        else float(event.handled_at or 0.0)
    )
    if eff_handled > 0 and (ack_row is None or float(ack_row[0]) <= 0):
        conn.execute(
            """INSERT INTO conversation_observation_acks(conv_scope, observation_id, handled_at)
               VALUES (?, ?, ?)
               ON CONFLICT(conv_scope, observation_id) DO UPDATE SET
                   handled_at = excluded.handled_at
               WHERE conversation_observation_acks.handled_at <= 0""",
            (conv_scope, event.observation_id, eff_handled),
        )
    stored_event = replace(event, handled_at=eff_handled) if eff_handled != event.handled_at else event
    needs_main = int(bool(stored_event.requires_main_agent or stored_event.requires_llm_report))
    ej = json.dumps(stored_event.to_dict(), ensure_ascii=False, sort_keys=True)
    conn.execute(
        """INSERT INTO conversation_observations(
               conv_scope, observation_id, thread_id, needs_main,
               observed_at, handled_at, wake_signal_id, is_corrupt, event_json)
           VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)""",
        (
            conv_scope,
            stored_event.observation_id,
            stored_event.thread_id,
            needs_main,
            float(stored_event.observed_at or 0.0),
            eff_handled,
            str(stored_event.wake_signal_id or ""),
            ej,
        ),
    )
    kept_files._bump_family_changes_in_tx(conn, observations_table_marker(conv_scope))
    return stored_event


def ensure_storage_obs_db_active(storage) -> tuple[Path, str] | None:
    return ObservationIndex(storage).ensure_obs_db_active()


def unlink_sqlite_family_quietly(db_path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal", ".lock", ".generation.lock", ".recovery-intent.json"):
        target = Path(f"{db_path}{suffix}") if suffix else db_path
        try:
            target.unlink()
        except FileNotFoundError:  # absent: legacy projection sqlite or sidecar does not exist
            pass


def _current_obs_planning_rev(obs_dir: Path) -> int:
    wakes_mod = sys.modules.get("agent_py_agent.agent.conversation.store_wakes")
    if wakes_mod is None:
        return 0
    fn = wakes_mod.__dict__.get("planning_dir_revision")
    return int(fn(obs_dir)) if callable(fn) else 0


def _atomic_export_obs_bytes(dest: Path, body: bytes) -> None:
    ensure_private_dir(dest.parent)
    tmp = dest.parent / f".{dest.name}.{uuid.uuid4().hex}.tmp"
    replaced = False
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        tmp.replace(dest)
        replaced = True
        kept_files._sync_parent_dir(dest.parent)
    finally:
        if not replaced:
            try:
                tmp.unlink()
            except FileNotFoundError:  # absent: temporary observation export file never created or already removed
                pass


def _interleave_export_lines(
    valid_chunks: list[bytes],
    error_rows: list[tuple[int, bytes]],
) -> bytes:
    """按原字节偏移把无法解析的原始字节行与有效记录交织写回老流水。"""
    if not error_rows:
        return b"".join(valid_chunks)
    out: list[bytes] = []
    pos = 0
    err_idx = 0
    n_err = len(error_rows)
    for chunk in valid_chunks:
        while err_idx < n_err and error_rows[err_idx][0] <= pos:
            raw = error_rows[err_idx][1]
            if not raw.endswith(b"\n"):
                raw = raw + b"\n"
            out.append(raw)
            pos += len(error_rows[err_idx][1])
            err_idx += 1
        out.append(chunk)
        pos += len(chunk)
    while err_idx < n_err:
        raw = error_rows[err_idx][1]
        if err_idx + 1 < n_err and not raw.endswith(b"\n"):
            raw = raw + b"\n"
        out.append(raw)
        pos += len(error_rows[err_idx][1])
        err_idx += 1
    return b"".join(out)


def export_observations_to_files(owner_root: Path, *, target_root: Path | None = None) -> list[Path]:
    """退回 1208 导回：把观察和确认还原到原来的账本位置。"""
    from .store_io import publish_ledger_copy

    owner_root = Path(owner_root)
    dest_root = owner_root if target_root is None else Path(target_root)
    in_place = target_root is None or dest_root.resolve(strict=False) == owner_root.resolve(strict=False)
    db_path = kept_files.db_path_for_root(owner_root, "user")
    if not os.path.exists(db_path):
        return []
    ack_error_rows: list[tuple[str, str, int, bytes]] = []
    with kept_files._borrow_read_connection(owner_root, "user", writable_hint=False) as conn:
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_observations' LIMIT 1"
        ).fetchone() is None:
            return []
        obs_rows = conn.execute(
            "SELECT conv_scope, thread_id, is_corrupt, event_json "
            "FROM conversation_observations ORDER BY conv_scope, seq ASC"
        ).fetchall()
        ack_rows = conn.execute(
            "SELECT conv_scope, observation_id, handled_at "
            "FROM conversation_observation_acks ORDER BY conv_scope, rowid ASC"
        ).fetchall()
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_guidance_errors' LIMIT 1"
        ).fetchone() is not None:
            err_cols = {
                row[1] for row in conn.execute("PRAGMA table_info(conversation_guidance_errors)").fetchall()
            }
            if "raw_bytes" in err_cols:
                ack_error_rows = [
                    (str(r[0]), str(r[1]), int(r[2]), bytes(r[3]))
                    for r in conn.execute(
                        "SELECT conv_scope, queue_name, byte_offset, raw_bytes "
                        "FROM conversation_guidance_errors "
                        "WHERE queue_name = 'observation_handled.json' OR queue_name LIKE '.%-observation-acks.jsonl' "
                        "ORDER BY conv_scope, queue_name, byte_offset ASC"
                    ).fetchall()
                    if str(r[1]) == "observation_handled.json" or bytes(r[3])
                ]
        has_markers = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_families' LIMIT 1"
        ).fetchone() is not None and conn.execute(
            "SELECT 1 FROM kept_families WHERE family LIKE 'user_observations_table:%' LIMIT 1"
        ).fetchone() is not None

    if not obs_rows and not ack_rows and not ack_error_rows and not (in_place and has_markers):
        return []

    written: list[Path] = []
    by_thread: dict[tuple[str, str], list[bytes]] = {}
    for idx, (scope_val, tid, is_corrupt, ej) in enumerate(obs_rows):
        next_same = (
            idx + 1 < len(obs_rows)
            and (str(obs_rows[idx + 1][0]), str(obs_rows[idx + 1][1])) == (str(scope_val), str(tid))
        )
        if int(is_corrupt):
            line_bytes = (
                bytes(ej)
                if isinstance(ej, (bytes, memoryview))
                else str(ej).encode("utf-8", errors="surrogateescape")
            )
            if next_same and not line_bytes.endswith(b"\n"):
                line_bytes += b"\n"
        else:
            payload = json.loads(str(ej))
            if isinstance(payload, dict) and float(payload.get("handled_at") or 0.0) > 0:
                payload = {**payload, "handled_at": 0.0}
            line_bytes = (json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        by_thread.setdefault((str(scope_val), str(tid)), []).append(line_bytes)

    for (scope_val, tid), chunks in by_thread.items():
        conv_dir = dest_root.joinpath(*scope_val.split("/"))
        odest = conv_dir / "observations" / f"{tid}.jsonl"
        _atomic_export_obs_bytes(odest, b"".join(chunks))
        written.append(odest)

    by_acks: dict[str, list[bytes]] = {}
    for scope_val, oid, ts in ack_rows:
        by_acks.setdefault(str(scope_val), []).append(
            (json.dumps({"id": str(oid), "at": float(ts)}, ensure_ascii=False) + "\n").encode("utf-8")
        )
    by_ack_errs: dict[str, list[tuple[int, bytes]]] = {}
    saved_maps = []
    map_errors = []
    for scope_val, qname, boffset, rbytes in ack_error_rows:
        if qname == "observation_handled.json":
            dest = dest_root.joinpath(*scope_val.split("/"), qname)
            try:
                publish_ledger_copy(dest, rbytes)
            except OSError as exc:
                exc.add_note(f"observation_handled_export count=1 destination={dest}")
                map_errors.append(exc)
            else:
                written.append(dest)
                saved_maps.append((scope_val, qname, boffset, rbytes))
            continue
        by_ack_errs.setdefault(scope_val, []).append((boffset, rbytes))
    for scope_val in dict.fromkeys([*by_acks.keys(), *by_ack_errs.keys()]):
        conv_dir = dest_root.joinpath(*scope_val.split("/"))
        adest = conv_dir.parent / f".{conv_dir.name}-observation-acks.jsonl"
        body = _interleave_export_lines(by_acks.get(scope_val, []), by_ack_errs.get(scope_val, []))
        _atomic_export_obs_bytes(adest, body)
        written.append(adest)

    if in_place:
        with kept_files.transaction(owner_root, scope="user", durable=True) as conn:
            conn.execute("DELETE FROM conversation_observations")
            conn.execute("DELETE FROM conversation_observation_acks")
            conn.execute(
                "DELETE FROM conversation_guidance_errors WHERE queue_name LIKE '.%-observation-acks.jsonl'"
            )
            conn.executemany(
                "DELETE FROM conversation_guidance_errors "
                "WHERE conv_scope=? AND queue_name=? AND byte_offset=? AND raw_bytes=?", saved_maps,
            )
            conn.execute(
                "DELETE FROM kept_families WHERE family LIKE 'user_observations_table:%' AND NOT EXISTS "
                "(SELECT 1 FROM conversation_guidance_errors WHERE queue_name='observation_handled.json' "
                "AND family='user_observations_table:' || conv_scope)"
            )
        kept_files.close_connections(owner_root, scope="user")
    if map_errors:
        raise ExceptionGroup(f"observation_handled_export count={len(map_errors)}", map_errors)
    return written


def _turn_batch_family_query_params(conv_scope: str) -> tuple[tuple[str, str, str], str, str | None]:
    if conv_scope == "conversations":
        return (
            ("user_guidance_turn_index", "user_guidance_submission_batch", "user_guidance_ack_batch"),
            "",
            None,
        )
    ws_id = conv_scope.split("/")[3]
    prefix = f"{ws_id}/"
    upper = prefix[:-1] + chr(ord(prefix[-1]) + 1)
    return (
        ("user_ws_guidance_turn_index", "user_ws_guidance_submission_batch", "user_ws_guidance_ack_batch"),
        prefix,
        upper,
    )


def _peek_scoped_conv_db_version(owner_root: Path, scope) -> tuple[object, int] | None:
    db_path = kept_files.db_path_for_root(owner_root, "user")
    active = kept_files._LOCAL.conns.get(str(db_path))
    if active is not None:
        return _physical_conn_version(active)
    abs_path = Path(os.path.abspath(db_path))
    key = _GuardedKey(scope.pid, scope.thread_id, abs_path, False, None, None)
    entry = scope.entries.get(key)
    if (
        entry is None
        or entry.in_use
        or not entry.cacheable
        or not isinstance(entry.conn, TrackedSQLiteConnection)
        or entry.conn._lease_error is not None
    ):
        return None
    try:
        version = _physical_conn_version(entry.conn)
        entry.conn.close_lease_cursors()
    except sqlite3.Error:  # keep: connection unusable; caller falls through to fresh borrow and re-query
        return None
    return version


def query_conv_turn_flags(
    owner_root: Path,
    conv_scope: str,
    *,
    storage=None,
) -> ConvTurnFlags:
    """同一回合连接作用域内核对连接身份与 (本进程改动标记, data_version, 观察目录修订号, 是否已搬家)，跨进程提交或换连接即重查。"""
    obs_plan_rev = _current_obs_planning_rev(storage.observations_dir) if storage is not None else 0
    obs_marked = is_conv_table_marked(owner_root, observations_table_marker(conv_scope))
    local_mark = local_conv_mutation_mark(owner_root, conv_scope)
    scope = current_connection_scope() if owns_connection_scope() else None
    cache_key = ("fc119_turn_flags", str(owner_root), conv_scope)
    if scope is not None:
        cached = scope.directories.get(cache_key)
        if cached is not None:
            peeked = _peek_scoped_conv_db_version(owner_root, scope)
            if peeked is not None:
                conn_tok, dv = peeked
                if conn_tok is cached[0] and cached[1] == (local_mark, dv, obs_plan_rev, obs_marked):
                    return cached[2]

    fams, prefix, upper = _turn_batch_family_query_params(conv_scope)
    with kept_files._borrow_read_connection(owner_root, "user") as conn:
        conn_tok, dv = _physical_conn_version(conn)
        if upper is not None:
            row = conn.execute(
                """SELECT
                    EXISTS(SELECT 1 FROM conversation_guidance_entries
                           WHERE conv_scope=? AND status IN ('pending', 'unknown') LIMIT 1),
                    EXISTS(SELECT 1 FROM conversation_guidance_errors
                           WHERE conv_scope=? LIMIT 1),
                    EXISTS(SELECT 1 FROM kept_files
                           WHERE family IN (?, ?, ?) AND key >= ? AND key < ? LIMIT 1),
                    EXISTS(SELECT 1 FROM conversation_guidance_replies
                           WHERE conv_scope=? AND delivery_committed=0 LIMIT 1),
                    CASE WHEN ? THEN EXISTS(
                        SELECT 1 FROM conversation_observations
                        WHERE conv_scope=? AND handled_at <= 0 AND is_corrupt = 0 LIMIT 1
                    ) ELSE 1 END""",
                (
                    conv_scope,
                    conv_scope,
                    fams[0], fams[1], fams[2], prefix, upper,
                    conv_scope,
                    1 if obs_marked else 0,
                    conv_scope,
                ),
            ).fetchone()
        else:
            row = conn.execute(
                """SELECT
                    EXISTS(SELECT 1 FROM conversation_guidance_entries
                           WHERE conv_scope=? AND status IN ('pending', 'unknown') LIMIT 1),
                    EXISTS(SELECT 1 FROM conversation_guidance_errors
                           WHERE conv_scope=? LIMIT 1),
                    EXISTS(SELECT 1 FROM kept_files
                           WHERE family IN (?, ?, ?) LIMIT 1),
                    EXISTS(SELECT 1 FROM conversation_guidance_replies
                           WHERE conv_scope=? AND delivery_committed=0 LIMIT 1),
                    CASE WHEN ? THEN EXISTS(
                        SELECT 1 FROM conversation_observations
                        WHERE conv_scope=? AND handled_at <= 0 AND is_corrupt = 0 LIMIT 1
                    ) ELSE 1 END""",
                (
                    conv_scope,
                    conv_scope,
                    fams[0], fams[1], fams[2],
                    conv_scope,
                    1 if obs_marked else 0,
                    conv_scope,
                ),
            ).fetchone()
    flags = ConvTurnFlags(
        has_pending_guidance=bool(row[0]),
        has_guidance_errors=bool(row[1]),
        has_guidance_turn_or_batches=bool(row[2]),
        has_pending_replies=bool(row[3]),
        has_unhandled_observations=bool(row[4]),
    )
    if scope is not None:
        token = (local_mark, dv, obs_plan_rev, obs_marked)
        scope.remember_directory(cache_key, (conn_tok, token, flags))
    return flags

# 安装提示按文件身份淘汰，路径锁仅在持有者或等待者存活时保留。
_INSTALLED_MAX_ENTRIES_COUNT = 1024
_INSTALLED: OrderedDict[tuple[str, int, int], None] = OrderedDict()
_INSTALLED_LOCK = threading.Lock()
_SCHEMA_LOCKS: WeakValueDictionary[str, threading.Lock] = WeakValueDictionary()


@contextmanager
def _schema_slot(path, blocking, deadline):
    # 同一路径即使更换 inode，也不能在前一次安装结束前开启另一次安装。
    key = str(path.absolute())
    with _INSTALLED_LOCK:
        lock = _SCHEMA_LOCKS.get(key)
        if lock is None:
            lock = _SCHEMA_LOCKS[key] = threading.Lock()
    check_io_deadline(deadline)
    if blocking and deadline is not None:
        acquired = lock.acquire(timeout=min(threading.TIMEOUT_MAX, max(0, deadline - time.monotonic())))
    else:
        acquired = lock.acquire(blocking=blocking)
    try:
        check_io_deadline(deadline)
        yield acquired
    finally:
        if acquired:
            lock.release()


def _bounded_seconds(blocking, deadline):
    seconds = 5 if blocking else 0
    if deadline is not None:
        seconds = min(seconds, max(0, deadline - time.monotonic()))
    return seconds


def _schema_installed(key):
    with _INSTALLED_LOCK:
        if key not in _INSTALLED:
            return False
        _INSTALLED.move_to_end(key)
        return True


def _remember_schema(path, key):
    current = _identity(path)
    if current is None or current[:2] != key[1:]:
        raise _ObservationReadSnapshotChanged("projection replaced during schema installation")
    with _INSTALLED_LOCK:
        _INSTALLED[key] = None
        _INSTALLED.move_to_end(key)
        if len(_INSTALLED) > _INSTALLED_MAX_ENTRIES_COUNT:
            _INSTALLED.popitem(last=False)


def _forget_schema(key):
    with _INSTALLED_LOCK:
        _INSTALLED.pop(key, None)

# 单次同步确认追加日志的最大读取字节数
_ACK_READ_BYTES = 65536
# 单次目录增量扫描最多发现的观察文件条目数
_DISCOVER_ENTRIES_COUNT = 1024
# 每个索引实例最多记住的空结果查询范围数，超出时淘汰最早记住的
_QUIET_SCOPE_CACHE_MAX_ENTRIES_COUNT = 512
# 只保留短的未决批；长批每次仍按原分片预算核验。
_THREAD_BATCH_CACHE_MAX_COUNT = 16
# 单批未决观察的读取量超过此字节数时，不缓存该批结果。
_THREAD_BATCH_CACHE_MAX_BYTES = 16384


def _directory_stamp(path):
    """只看目录代次，不遍历已完成的历史来源。"""
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns


# LLM: 迁移/损坏不能伪装成空集合，原 list 接口没有 coverage 字段时通过异常明确暴露。
# 类用途: 表示观察索引或权威确认源无法可靠读取。
class ObservationIndexError(ValueError):
    pass


# LLM: unknown 与 pending 是不同状态，调用者重试时继续同一持久切片。
# 类用途: 暴露索引尚未追平，避免未迁移 ack 再次上报。
class ObservationIndexIncomplete(ObservationIndexError):
    pass


class _ObservationReadSnapshotChanged(BlockingIOError):
    """冷/热只读快照在批查询期间发生变化，需丢弃整批并重读。"""

    def __init__(self, message: str = "projection snapshot changed during read"):
        super().__init__(errno.EAGAIN, message)


def _stat_identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _remounted(path, previous, current):
    """持久身份允许设备号重映射，文件调用方仍需自行核对大小与时间戳。"""
    if previous[0] == current[0] or previous[1] != current[1]:
        return False
    try:
        parent = path.parent.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISDIR(parent.st_mode) and parent.st_dev == current[0]


def _unchanged_after_remount(path, previous, current):
    return previous[1:] == list(current[1:]) and _remounted(path, previous, current)


# LLM: 缺失来源（None）之后出生必然改变签名；存在的文件身份/目录代次须 mtime 已离开粗粒度窗口，
#   空结果才可在单片信任期之外继续命中，同片原子替换仍由窗口挡住。
# 函数用途: 判断一组来源签名是否都已稳定到可长期信任。
def _quiet_sources_settled(signature):
    for item in signature:
        if item is not None and not cache_entry_trustworthy(item[3] if len(item) == 5 else item[2]):
            return False
    return True


# LLM: 所有来源拒绝链接及特殊文件，missing 仅代表真实不存在。
# 函数用途: 返回包含 ctime 的文件身份。
def _identity(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ObservationIndexError("observation source must be a single regular file")
    return _stat_identity(info)


def _path_is_absent(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:  # absent: 索引库或确认日志尚未落盘时直接判空而不建库
        return True
    return False


def _real_dir_stamp(path: Path) -> tuple[bool, tuple[int, int, int, int] | None]:
    try:
        info = path.lstat()
    except FileNotFoundError:  # absent: 来源目录尚未创建时视同无待处理记录
        return True, None
    if not stat.S_ISDIR(info.st_mode):
        return False, None
    return True, (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)


def _file_unlink_snapshot(info: os.stat_result) -> tuple[int, int, int, int]:
    return int(info.st_dev), int(info.st_ino), int(info.st_size), int(info.st_mtime_ns)


# LLM: 不依赖普通 open 的跟随链接行为，打开后再次核对同一 inode。
# 函数用途: 打开只读来源并关闭异常出口的 FD。
@contextmanager
def _reader(path, snapshots: dict[Path, tuple[int, int, int, int]] | None = None):
    expected = _identity(path)
    if expected is None:
        raise FileNotFoundError(path)
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        info = os.fstat(fd)
        actual = _stat_identity(info)
        # 追加及权限刷新会改变时间戳；同一私有 inode 未缩短即可继续读实际打开的文件。
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or actual[:2] != expected[:2] or actual[2] < expected[2]):
            raise ObservationIndexError("observation source changed while opening")
        if snapshots is not None:
            snapshots[path] = _file_unlink_snapshot(info)
        with os.fdopen(fd, "rb", closefd=False) as handle:
            yield handle
            if snapshots is not None:
                end_info = os.fstat(fd)
                snapshots[path] = (
                    int(end_info.st_dev),
                    int(end_info.st_ino),
                    int(handle.tell()),
                    int(end_info.st_mtime_ns),
                )
    finally:
        os.close(fd)


# LLM: 同 owner 的投影与 ack 日志用相同锁序；派生表可丢弃，独立确认日志绝不截断。
# 类用途: 提供精确确认、只读迁移和 pending 候选索引。
class ObservationIndex:
    # LLM: 延迟 IO 保持只读构造语义；路径遵循 SessionListIndex 的同级私有命名约定。
    # 函数用途: 绑定唯一观察根和恢复源。
    def __init__(self, storage):
        self.storage = storage
        self.path = storage.root.parent / f".{storage.root.name}-observations.sqlite3"
        self.journal_path = storage.root.parent / f".{storage.root.name}-observation-acks.jsonl"
        self.last_work = {}
        self._probe_after = ""
        self._quiet = None
        self._empty_dir_stamp: tuple[int, int, int, int] | None = None
        self._empty_parent_stamp: tuple[int, int, int, int] | None = None
        self._thread_batches = OrderedDict()
        self._state_lock = threading.Lock()
        self._obs_db_scope = resolve_conv_db_scope(storage.root)
        self._last_ingested_plan_rev = 0
        self._expect_next_plan_bump = False

    def has_no_legacy_obs_archive(self, owner_root: Path, conv_scope: str) -> bool:
        scope_id = _conv_scope_cache_id(owner_root, conv_scope)
        if scope_id in _NO_OBS_ARCHIVE_SCOPES:
            return True
        exists_now = os.path.exists(self.storage.observations_dir / "archive")
        if not exists_now:
            _NO_OBS_ARCHIVE_SCOPES.add(scope_id)
            return True
        return False

    def is_runtime_db_backed(self) -> bool:
        if type(self) is not ObservationIndex or self._obs_db_scope is None:
            return False
        owner_root, conv_scope = self._obs_db_scope
        if kept_files.is_writable_process():
            return True
        return is_conv_table_marked(owner_root, observations_table_marker(conv_scope))

    def ensure_obs_db_active(self, *, _crash_hook=None) -> tuple[Path, str] | None:
        if type(self) is not ObservationIndex or self._obs_db_scope is None:
            return None
        _ensure_obs_close_hook()
        owner_root, conv_scope = self._obs_db_scope
        marker = observations_table_marker(conv_scope)
        fam_key = f"user:{owner_root}:{marker}"
        if fam_key in kept_files._ENABLED_FAMILIES or is_conv_table_marked(owner_root, marker):
            if kept_files.is_writable_process():
                plan_rev = _current_obs_planning_rev(self.storage.observations_dir)
                if (
                    (self._expect_next_plan_bump or fam_key in _EXPECT_NEXT_OBS_PLAN_BUMP)
                    and fam_key in kept_files._CHECKED_LEGACY_FAMILIES
                ):
                    self._last_ingested_plan_rev = plan_rev
                    self._expect_next_plan_bump = False
                    _LAST_INGESTED_OBS_PLAN_REVS[fam_key] = plan_rev
                    _EXPECT_NEXT_OBS_PLAN_BUMP.discard(fam_key)
                elif (
                    fam_key not in kept_files._CHECKED_LEGACY_FAMILIES
                    or plan_rev != _LAST_INGESTED_OBS_PLAN_REVS.get(fam_key, self._last_ingested_plan_rev)
                ):
                    self._reconcile_legacy_obs_files(owner_root, conv_scope, plan_rev=plan_rev)
            return self._obs_db_scope
        if not kept_files.is_writable_process():
            return None
        self.switch_obs_to_runtime_db(_crash_hook=_crash_hook)
        return self._obs_db_scope

    def _collect_legacy_obs_acks(
        self, snapshots: dict[Path, tuple[int, int, int, int]] | None = None,
    ) -> tuple[list[tuple[str, float]], list[tuple[str, int, str, bytes]]]:
        pairs: list[tuple[str, float]] = []
        ack_errors: list[tuple[str, int, str, bytes]] = []
        legacy_map_path = self.storage.observation_handled_path
        if _identity(legacy_map_path) is not None:
            with _reader(legacy_map_path, snapshots) as handle:
                raw_map_bytes = handle.read()
            try:
                raw_map = json.loads(raw_map_bytes.decode("utf-8"))
                if not isinstance(raw_map, dict):
                    raise ValueError("observation handled map must be an object")
                for key, val in raw_map.items():
                    oid = str(key or "").strip()
                    ts = float(val or 0.0)
                    if oid and math.isfinite(ts) and ts > 0:
                        pairs.append((oid, ts))
            except (UnicodeDecodeError, ValueError, TypeError) as exc:
                ack_errors.append((legacy_map_path.name, 0, str(exc), raw_map_bytes))
        if _identity(self.journal_path) is not None:
            with _reader(self.journal_path, snapshots) as handle:
                start = handle.tell()
                while raw := handle.readline():
                    cur_offset = start
                    start = handle.tell()
                    if not raw.strip():
                        continue
                    try:
                        payload = json.loads(raw.decode("utf-8"))
                        if not isinstance(payload, dict):
                            raise ValueError("observation ack row must be an object")
                        oid = str(payload["id"] or "").strip()
                        ts = float(payload["at"])
                        if not oid or not math.isfinite(ts):
                            raise ValueError("invalid ack")
                    except (UnicodeDecodeError, ValueError, KeyError, TypeError) as exc:
                        ack_errors.append((self.journal_path.name, cur_offset, str(exc), raw))
                        continue
                    pairs.append((oid, ts))
        return pairs, ack_errors

    def _collect_legacy_obs_files(self) -> list[Path]:
        odir = self.storage.observations_dir
        if not odir.is_dir():
            return []
        found: list[Path] = []
        try:
            with os.scandir(odir) as entries:
                for item in entries:
                    if item.name.endswith(".jsonl") and not item.name.startswith(".") and item.is_file(follow_symlinks=False):
                        found.append(Path(item.path))
        except FileNotFoundError:  # absent: legacy observations directory vanished concurrently before scan
            return []
        found.sort(key=lambda p: p.name)
        return found

    def _import_legacy_obs_in_tx(
        self,
        conn: sqlite3.Connection,
        conv_scope: str,
        ack_pairs: list[tuple[str, float]],
        obs_files: list[Path],
        *,
        ack_errors: list[tuple[str, int, str, bytes]] = (),
        snapshots: dict[Path, tuple[int, int, int, int]] | None = None,
    ) -> int:
        changed = 0
        for qname, boffset, etext, rbytes in ack_errors:
            conn.execute(
                """INSERT OR REPLACE INTO conversation_guidance_errors(
                       conv_scope, queue_name, byte_offset, error_text, raw_bytes)
                   VALUES (?, ?, ?, ?, ?)""",
                (conv_scope, qname, boffset, etext, sqlite3.Binary(rbytes)),
            )
            changed += 1
        for oid, ts in ack_pairs:
            conn.execute(
                """INSERT INTO conversation_observation_acks(conv_scope, observation_id, handled_at)
                   VALUES (?, ?, ?)
                   ON CONFLICT(conv_scope, observation_id) DO UPDATE SET
                       handled_at = excluded.handled_at
                   WHERE conversation_observation_acks.handled_at <= 0""",
                (conv_scope, oid, ts),
            )
            if ts > 0:
                conn.execute(
                    "UPDATE conversation_observations SET handled_at = ? "
                    "WHERE conv_scope = ? AND observation_id = ? AND handled_at <= 0",
                    (ts, conv_scope, oid),
                )
            changed += 1

        for opath in obs_files:
            if _identity(opath) is None:
                continue
            thread_fallback = opath.stem
            with _reader(opath, snapshots) as handle:
                start = handle.tell()
                while raw := handle.readline():
                    cur_offset = start
                    start = handle.tell()
                    if not raw.strip():
                        continue
                    try:
                        text = raw.decode("utf-8")
                        payload = json.loads(text)
                        if not isinstance(payload, dict):
                            raise ValueError("observation row must be an object")
                        event = ObservationEvent.from_dict(payload)
                        if not event.observation_id:
                            raise ValueError("observation_id is required")
                    except (UnicodeDecodeError, ValueError, TypeError, KeyError):
                        corrupt_id = f"__corrupt__:{thread_fallback}:{cur_offset}"
                        present = conn.execute(
                            "SELECT 1 FROM conversation_observations WHERE conv_scope=? AND observation_id=? LIMIT 1",
                            (conv_scope, corrupt_id),
                        ).fetchone()
                        if present is None:
                            conn.execute(
                                """INSERT INTO conversation_observations(
                                       conv_scope, observation_id, thread_id, needs_main,
                                       observed_at, handled_at, wake_signal_id, is_corrupt, event_json)
                                   VALUES (?, ?, ?, 0, 0, 0, '', 1, ?)""",
                                (conv_scope, corrupt_id, thread_fallback, sqlite3.Binary(raw)),
                            )
                            changed += 1
                        continue
                    ack_row = conn.execute(
                        "SELECT handled_at FROM conversation_observation_acks WHERE conv_scope=? AND observation_id=?",
                        (conv_scope, event.observation_id),
                    ).fetchone()
                    eff_handled = (
                        float(ack_row[0])
                        if ack_row is not None and float(ack_row[0]) > 0
                        else float(event.handled_at or 0.0)
                    )
                    if eff_handled > 0 and (ack_row is None or float(ack_row[0]) <= 0):
                        conn.execute(
                            """INSERT INTO conversation_observation_acks(conv_scope, observation_id, handled_at)
                               VALUES (?, ?, ?)
                               ON CONFLICT(conv_scope, observation_id) DO UPDATE SET
                                   handled_at = excluded.handled_at
                               WHERE conversation_observation_acks.handled_at <= 0""",
                            (conv_scope, event.observation_id, eff_handled),
                        )
                    present = conn.execute(
                        "SELECT 1 FROM conversation_observations WHERE conv_scope=? AND observation_id=? LIMIT 1",
                        (conv_scope, event.observation_id),
                    ).fetchone()
                    if present is None:
                        stored_ev = replace(event, handled_at=eff_handled) if eff_handled != event.handled_at else event
                        needs_main = int(bool(stored_ev.requires_main_agent or stored_ev.requires_llm_report))
                        ej = json.dumps(stored_ev.to_dict(), ensure_ascii=False, sort_keys=True)
                        conn.execute(
                            """INSERT INTO conversation_observations(
                                   conv_scope, observation_id, thread_id, needs_main,
                                   observed_at, handled_at, wake_signal_id, is_corrupt, event_json)
                               VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)""",
                            (
                                conv_scope,
                                stored_ev.observation_id,
                                stored_ev.thread_id or thread_fallback,
                                needs_main,
                                float(stored_ev.observed_at or 0.0),
                                eff_handled,
                                str(stored_ev.wake_signal_id or ""),
                                ej,
                            ),
                        )
                        changed += 1
        return changed

    def _unlink_legacy_obs_artifacts(
        self,
        obs_files: list[Path],
        snapshots: dict[Path, tuple[int, int, int, int]] | None = None,
    ) -> bool:
        all_unlinked = True
        candidates = (*obs_files, self.journal_path, self.storage.observation_handled_path)
        for artifact in candidates:
            try:
                cur = artifact.lstat()
            except FileNotFoundError:  # absent: legacy observation artifact does not exist or already unlinked
                continue
            if not stat.S_ISREG(cur.st_mode):
                all_unlinked = False
                continue
            if snapshots is not None:
                expected = snapshots.get(artifact)
                if expected is None or _file_unlink_snapshot(cur) != expected:
                    all_unlinked = False
                    continue
            kept_files._unlink_legacy_file_and_lock(artifact)
        unlink_sqlite_family_quietly(self.path)
        return all_unlinked

    def switch_obs_to_runtime_db(self, *, _crash_hook=None) -> dict[str, int]:
        if self._obs_db_scope is None:
            return {"imported": 0}
        from ..user_space.kept_file_families import FAMILIES

        _ensure_obs_close_hook()
        owner_root, conv_scope = self._obs_db_scope
        marker = observations_table_marker(conv_scope)
        fam_key = f"user:{owner_root}:{marker}"
        already_marked = False
        imported = 0
        obs_files: list[Path] = []
        snapshots: dict[Path, tuple[int, int, int, int]] = {}
        try:
            with kept_files.transaction(owner_root, scope="user", durable=True) as conn:
                row = conn.execute(
                    "SELECT enabled FROM kept_families WHERE family=?",
                    (marker,),
                ).fetchone()
                if row is not None and int(row[0]) == 1:
                    already_marked = True
                else:
                    snapshots.clear()
                    ack_pairs, ack_errors = self._collect_legacy_obs_acks(snapshots)
                    obs_files = self._collect_legacy_obs_files()
                    imported = self._import_legacy_obs_in_tx(
                        conn, conv_scope, ack_pairs, obs_files, ack_errors=ack_errors, snapshots=snapshots,
                    )
                    if _crash_hook is not None:
                        _crash_hook("after_import")
                    conn.execute(
                        """INSERT INTO kept_families(family, enabled, changes)
                           VALUES (?, 1, ?)
                           ON CONFLICT(family) DO UPDATE SET
                               enabled = 1,
                               changes = kept_families.changes + excluded.changes""",
                        (marker, imported),
                    )
        except (sqlite3.OperationalError, OSError) as exc:
            kept_files._raise_clear_switch_error(FAMILIES["user_guidance_dedupe"], exc)

        mark_conv_table_cached(owner_root, marker)
        self.has_no_legacy_obs_archive(owner_root, conv_scope)
        plan_rev = _current_obs_planning_rev(self.storage.observations_dir)
        self._last_ingested_plan_rev = plan_rev
        self._expect_next_plan_bump = False
        note_conv_db_mutation(owner_root, conv_scope)
        if already_marked:
            if fam_key not in kept_files._CHECKED_LEGACY_FAMILIES:
                self._reconcile_legacy_obs_files(owner_root, conv_scope, plan_rev=plan_rev)
            return {"imported": 0}

        if _crash_hook is not None:
            _crash_hook("after_marker")
        if _crash_hook is not None:
            _crash_hook("before_unlink")
        if self._unlink_legacy_obs_artifacts(obs_files, snapshots):
            kept_files._CHECKED_LEGACY_FAMILIES.add(fam_key)
            _LAST_INGESTED_OBS_PLAN_REVS[fam_key] = plan_rev
            _EXPECT_NEXT_OBS_PLAN_BUMP.discard(fam_key)
        else:
            kept_files._CHECKED_LEGACY_FAMILIES.discard(fam_key)
        return {"imported": imported}

    def _reconcile_legacy_obs_files(self, owner_root: Path, conv_scope: str, *, plan_rev: int) -> None:
        marker = observations_table_marker(conv_scope)
        fam_key = f"user:{owner_root}:{marker}"
        self._last_ingested_plan_rev = plan_rev
        self._expect_next_plan_bump = False
        obs_files = self._collect_legacy_obs_files()
        has_acks = _identity(self.journal_path) is not None or _identity(self.storage.observation_handled_path) is not None
        has_old_db = os.path.lexists(self.path)
        if not (obs_files or has_acks or has_old_db):
            kept_files._CHECKED_LEGACY_FAMILIES.add(fam_key)
            _LAST_INGESTED_OBS_PLAN_REVS[fam_key] = plan_rev
            _EXPECT_NEXT_OBS_PLAN_BUMP.discard(fam_key)
            return
        snapshots: dict[Path, tuple[int, int, int, int]] = {}
        if obs_files or has_acks:
            with kept_files.transaction(owner_root, scope="user", durable=True) as conn:
                snapshots.clear()
                ack_pairs, ack_errors = self._collect_legacy_obs_acks(snapshots)
                fresh_files = self._collect_legacy_obs_files()
                changed = self._import_legacy_obs_in_tx(
                    conn, conv_scope, ack_pairs, fresh_files, ack_errors=ack_errors, snapshots=snapshots,
                )
                if changed:
                    conn.execute(
                        """INSERT INTO kept_families(family, enabled, changes)
                           VALUES (?, 1, ?)
                           ON CONFLICT(family) DO UPDATE SET
                               enabled = 1,
                               changes = kept_families.changes + excluded.changes""",
                        (marker, changed),
                    )
                obs_files = fresh_files
            note_conv_db_mutation(owner_root, conv_scope)
        if self._unlink_legacy_obs_artifacts(obs_files, snapshots):
            kept_files._CHECKED_LEGACY_FAMILIES.add(fam_key)
            _LAST_INGESTED_OBS_PLAN_REVS[fam_key] = plan_rev
            _EXPECT_NEXT_OBS_PLAN_BUMP.discard(fam_key)
        else:
            kept_files._CHECKED_LEGACY_FAMILIES.discard(fam_key)

    def _db_and_journal_absent(self) -> bool:
        parent_ok, parent_stamp = _real_dir_stamp(self.path.parent)
        if parent_ok and parent_stamp is None:
            return True
        if parent_ok and parent_stamp is not None:
            with self._state_lock:
                if self._empty_parent_stamp == parent_stamp:
                    return True
        if not _path_is_absent(self.path) or not _path_is_absent(self.journal_path):
            with self._state_lock:
                self._empty_parent_stamp = None
            return False
        if parent_ok and parent_stamp is not None and cache_entry_trustworthy(max(parent_stamp[2], parent_stamp[3])):
            after_ok, after_parent = _real_dir_stamp(self.path.parent)
            if after_ok and after_parent == parent_stamp:
                with self._state_lock:
                    self._empty_parent_stamp = parent_stamp
        return True

    def _is_empty_without_db(self) -> bool:
        """无索引库、无确认日志且观察目录无分片文件时，不建库直接确认空集。"""
        if not self._db_and_journal_absent():
            return False
        is_dir_or_missing, stamp = _real_dir_stamp(self.storage.observations_dir)
        if not is_dir_or_missing:
            return False
        if stamp is None:
            return True
        with self._state_lock:
            if self._empty_dir_stamp == stamp:
                return True
        try:
            with os.scandir(self.storage.observations_dir) as iterator:
                has_sources = any(entry.name.endswith(".jsonl") for entry in iterator)
        except FileNotFoundError:  # absent: 观察目录在列举前被移除等同尚无观察分片
            return True
        if has_sources:
            with self._state_lock:
                if self._empty_dir_stamp == stamp:
                    self._empty_dir_stamp = None
            return False
        still_ok, after_stamp = _real_dir_stamp(self.storage.observations_dir)
        if still_ok and after_stamp == stamp and cache_entry_trustworthy(max(stamp[2], stamp[3])):
            with self._state_lock:
                self._empty_dir_stamp = stamp
        return True

    # LLM: busy/磁盘写错不是损坏，只允许 CORRUPT/NOTADB 重建投影，且保留 ack 日志。
    # 函数用途: 在原路径锁内打开、提交和关闭连接。
    @contextmanager
    def _connection(self):
        ensure_private_dir(self.path.parent)
        with locked_json_path(self.path):
            if not self.path.exists():
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
                os.close(fd)
            _identity(self.path)
            os.chmod(self.path, 0o600, follow_symlinks=False)
            for suffix in ("-wal", "-shm", "-journal"):
                _identity(Path(str(self.path) + suffix))
            # S3-11a：写事务在借用处开启、工厂超时固定；按类区分开启方，物理连接可跨线程停放复用。
            with scoped_connection(self.path, False, self._open, rebuild_projection=self._projection_rebuild_proof,
                                   shared=(type(self).__qualname__, "write")) as conn:
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    yield conn
                    conn.commit()
                except BaseException:
                    conn.rollback()
                    raise

    def _projection_rebuild_proof(self):
        """来源缺失不能成为空投影完整证明；Usage继承只接受仍存在的原JSONL。"""
        if hasattr(self, 'source'):
            return _identity(self.source)
        journal = _identity(self.journal_path)
        directory = _directory_stamp(self.storage.observations_dir)
        return (journal, directory) if directory and journal else None

    # LLM: ack 与 pending 同事务更新；全局及 thread 两种访问均有匹配的排序索引。
    # 函数用途: 初始化私有 WAL 数据库。
    def _open(self):
        # S3-10h：工厂里的设置固定，BEGIN IMMEDIATE 在 _connection 的借用处执行，可在作用域里复用。只读快路的
        #   BEGIN、按期限的 busy_timeout 与 meta 探测在它的 prepare 里按次执行（S3-11b，见 _read_connection）。
        identity = _identity(self.path)
        conn = connect_projection_sqlite(self.path, timeout=5, reusable=True)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA cache_size=-1024")
            with _schema_slot(self.path, True, None):
                current = _identity(self.path)
                if current is None or identity is None or current[:2] != identity[:2]:
                    raise _ObservationReadSnapshotChanged("projection replaced while opening for schema installation")
                key = (str(self.path), *current[:2])
                if not current[2] or not _schema_installed(key):
                    conn.execute("PRAGMA journal_mode=WAL")
                    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
                    conn.execute("CREATE TABLE IF NOT EXISTS acks (id TEXT PRIMARY KEY, at REAL NOT NULL)")
                    conn.execute("CREATE TABLE IF NOT EXISTS sources (path TEXT PRIMARY KEY, stamp TEXT, offset INTEGER, complete INTEGER)")
                    conn.execute("CREATE TABLE IF NOT EXISTS fragments (path TEXT PRIMARY KEY, start INTEGER, raw BLOB)")
                    conn.execute("CREATE TABLE IF NOT EXISTS pending (id TEXT PRIMARY KEY, thread TEXT, needs_main INTEGER, status TEXT, due REAL, path TEXT, offset INTEGER, length INTEGER, wake TEXT)")
                    conn.execute("CREATE INDEX IF NOT EXISTS pending_thread ON pending(thread,needs_main,status,due,id)")
                    conn.execute("CREATE INDEX IF NOT EXISTS pending_all ON pending(needs_main,status,due,id)")
                    conn.execute("CREATE INDEX IF NOT EXISTS pending_source ON pending(path)")
                    conn.execute("CREATE INDEX IF NOT EXISTS pending_wake ON pending(wake,status,due,id)")
                    conn.execute("CREATE INDEX IF NOT EXISTS source_work ON sources(complete,path)")
                    conn.commit()
                    _remember_schema(self.path, key)
            return conn
        except BaseException as error:
            close_failed_factory(conn, error)
            raise

    # LLM: S3-11b：工厂只开连接、设行工厂（固定设置）；busy_timeout（按本次 blocking 与期限）、读事务与 meta 探测都在
    #   prepare 里按次执行，作用域命中或停放借出的连接因此与新开等价。prepare 的异常与原先工厂里的同路：CORRUPT/NOTADB
    #   退回写路径、损坏意图下的推迟让给写路径、其它照旧上抛。按类区分开启方（观测、插话、用量各一个标签）。
    # 函数用途: 借出一条已安装投影的只读快照连接；不满足快路前提时给 None。
    @contextmanager
    def _read_connection(self, *, blocking=True, deadline=None, confirm_schema=None):
        """已安装且 WAL 设施齐备或冷 WAL 静止时只读；返回 None 由调用方在退出后进入原写路径。"""
        check_io_deadline(deadline)
        for _attempt in range(3):
            check_io_deadline(deadline)
            try:
                identity = _identity(self.path)
            except ObservationIndexError:
                yield None
                return
            key = (str(self.path), *identity[:2]) if identity else None
            # 安装槽只防"同路径安装进行中"；本 inode 已登记安装完成时直接读登记表，不去 try-lock 槽。自由线程下
            # 并发读者彼此 try-lock 失败会被误判成安装中，退回持文件锁的写路径，正好被持锁写者挡住。
            installed = key is not None and _schema_installed(key)
            acquired = True
            if not installed:
                with _schema_slot(self.path, blocking, deadline) as acquired:
                    installed = acquired and _schema_installed(key)
            if not acquired or not identity or not identity[2] or (not installed and confirm_schema is None):
                yield None
                return
            seconds = _bounded_seconds(blocking, deadline)
            try:
                wal_id = _identity(Path(str(self.path) + "-wal"))
                shm_id = _identity(Path(str(self.path) + "-shm"))
                journal_id = _identity(Path(str(self.path) + "-journal"))
            except ObservationIndexError:
                yield None
                return
            if wal_id is None and shm_id is None and journal_id is None:
                if runtime_db_corruption_recovery_pending(self.path):
                    yield None
                    return
                uri = self.path.absolute().as_uri() + "?mode=ro&immutable=1"
                conn = None
                retry = False
                data_version = None

                def _cold_snapshot_intact(*, ro_conn=None, expected_data_version=None) -> bool:
                    current = _identity(self.path)
                    if (
                        current is None
                        or current != identity
                        or any(_identity(Path(str(self.path) + suffix)) is not None for suffix in ("-wal", "-shm", "-journal"))
                        or runtime_db_corruption_recovery_pending(self.path)
                    ):
                        return False
                    if ro_conn is not None and expected_data_version is not None:
                        return ro_conn.execute("PRAGMA data_version").fetchone()[0] == expected_data_version
                    return True

                try:
                    conn = open_budgeted_sqlite(self.path, uri, uri=True, timeout=seconds,
                                                factory=sqlite_connection_factory())
                    try:
                        conn.row_factory = sqlite3.Row
                        conn.execute("PRAGMA query_only=ON")
                        conn.execute("BEGIN")
                        if not installed and not confirm_schema(conn):
                            conn.close()
                            conn = None
                        else:
                            conn.execute("SELECT 1 FROM meta LIMIT 1").fetchone()
                            data_version = conn.execute("PRAGMA data_version").fetchone()[0]
                            if not _cold_snapshot_intact(ro_conn=conn, expected_data_version=data_version):
                                conn.rollback()
                                conn.close()
                                conn = None
                                retry = not runtime_db_corruption_recovery_pending(self.path)
                    except BaseException:
                        if conn is not None:
                            conn.close()
                            conn = None
                        raise
                except RuntimeDatabaseDeferred:
                    if not runtime_db_corruption_recovery_pending(self.path):
                        raise
                    conn = None
                except ObservationIndexError:
                    conn = None
                except sqlite3.DatabaseError as exc:
                    if getattr(exc, "sqlite_errorcode", 0) & 255 not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
                        raise
                    _forget_schema(key)
                    conn = None
                if retry:
                    continue
                caller_exc = None
                try:
                    yield conn
                    check_io_deadline(deadline)
                except BaseException as exc:
                    caller_exc = exc
                    if conn is not None and isinstance(exc, sqlite3.DatabaseError):
                        try:
                            intact = _cold_snapshot_intact()
                        except ObservationIndexError:
                            intact = False
                        if not intact:
                            raise _ObservationReadSnapshotChanged(
                                "cold projection snapshot changed during read"
                            ) from exc
                    raise
                finally:
                    try:
                        if conn is not None and caller_exc is None:
                            try:
                                intact = _cold_snapshot_intact(ro_conn=conn, expected_data_version=data_version)
                            except ObservationIndexError:
                                intact = False
                            if not intact:
                                raise _ObservationReadSnapshotChanged(
                                    "cold projection snapshot changed during read"
                                )
                    finally:
                        if conn is not None:
                            try:
                                if conn.in_transaction:
                                    conn.rollback()
                            finally:
                                conn.close()
                return
            if wal_id is None or shm_id is None:
                if _attempt < 2:
                    pause = 0.001 if deadline is None else min(0.001, max(0.0, deadline - time.monotonic()))
                    if pause > 0:
                        time.sleep(pause)
                    check_io_deadline(deadline)
                    continue
                yield None
                return
            conn = None
            with ExitStack() as stack:
                def connect():
                    return readonly_rows(connect_projection_sqlite, self.path, timeout=5)

                schema_ready = False

                def begin(conn):
                    nonlocal schema_ready
                    conn.execute(f"PRAGMA busy_timeout={int(seconds * 1000)}")
                    conn.execute("PRAGMA query_only=ON")
                    conn.execute("BEGIN")
                    schema_ready = installed or confirm_schema(conn)
                    if schema_ready:
                        conn.execute("SELECT 1 FROM meta LIMIT 1").fetchone()
                try:
                    conn = stack.enter_context(scoped_connection(
                        self.path, True, connect, admission_wait_seconds=seconds,
                        shared=(type(self).__qualname__, "read"), prepare=begin))
                    current = _identity(self.path)
                    if current is None or current[:2] != identity[:2]:
                        # T4-10：借用前后库身份不同，这条连接可能拿着旧库：标为借用失败再退出，归还路径关闭它而不是停放。
                        retire_borrowed_connection(conn, ObservationIndexError("observation index replaced while borrowing"))
                        stack.close()
                        conn = None
                    elif not schema_ready:
                        stack.close()
                        conn = None
                except RuntimeDatabaseDeferred:
                    if not runtime_db_corruption_recovery_pending(self.path):
                        raise
                    # 原只读快路退出后由既有写/prepare路径消费损坏意图，不把blocked误当空结果。
                    conn = None
                except sqlite3.DatabaseError as exc:
                    code = getattr(exc, "sqlite_errorcode", 0) & 255
                    if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
                        _forget_schema(key)
                        conn = None
                    elif code in (sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_READONLY) and _attempt < 2:
                        continue
                    else:
                        raise
                caller_exc = None
                try:
                    yield conn
                    check_io_deadline(deadline)
                except BaseException as exc:
                    caller_exc = exc
                    raise
                finally:
                    if conn is not None and caller_exc is None:
                        try:
                            current = _identity(self.path)
                        except ObservationIndexError:
                            current = None
                        if current is None or current[:2] != identity[:2]:
                            err = _ObservationReadSnapshotChanged(
                                "warm projection identity changed during read"
                            )
                            retire_borrowed_connection(conn, err)
                            raise err
                return
        yield None

    def _journal_current(self, conn):
        """只比较持久游标与权威字节身份，不在查询事务中回放或改写。"""
        identity = _identity(self.journal_path)
        offset = int(self._get(conn, "journal_offset"))
        if identity is None:
            return offset == 0
        return (offset == identity[2]
                and self._get(conn, "journal_identity", "") == json.dumps(identity[:2])
                and self._get(conn, "journal_stamp", "") == json.dumps(identity))

    def _quiet_signature(self, scope=None):
        signature = (_identity(self.journal_path), _directory_stamp(self.storage.observations_dir))
        # 已有分片追加不会改变目录版本；按线程读必须同时核对这一个文件。
        if scope is not None and scope[2] is not None:
            return (*signature, _identity(self.storage.observation_path(scope[2])))
        return signature

    # LLM: 同一回合轮流询问多个 scope（插话的 thread/request/agent_run/task 目标、观察的不同 wake）；单槽空结果
    #   会被下一个 scope 顶掉，每次询问都重开 SQLite 写事务。按 scope 各留一份，来源签名与可信窗口规则不变；
    #   投影库只比 dev/inode：任一 scope 的空刷新都会改库的 ctime/mtime，重建换 inode 仍失效，内容变化由来源签名覆盖。
    #   只整份替换、从不原地改；来源已稳定的条目按签名长期有效，未稳定的出窗口即丢，总数按最早记住淘汰有界。
    def _quiet_hit(self, scope, signature):
        lock = getattr(self, "_state_lock", None)
        with (lock if lock is not None else nullcontext()):
            current = self._quiet
            quiet = current.get(scope) if isinstance(current, dict) else None
        if not quiet or signature is None or time.time() >= quiet[1]:
            return False
        try:
            database = (_identity(self.path) or ())[:2]
        except ObservationIndexError:
            return False
        return quiet[0] == (signature, database) and (
            quiet[3] or 0 <= time.monotonic() - quiet[2] < CACHE_TRUST_AGE_SECONDS)

    # LLM: 无锁快路遇来源瞬时双链接（同目录硬链接出生窗口）只放弃快路，由持锁路径照原规则核验并报错。
    # 函数用途: 计算本次查询的来源签名并判断是否命中已记住的空结果。
    def _quiet_lookup(self, scope):
        try:
            signature = self._quiet_signature(scope)
        except ObservationIndexError:
            return None, False
        return signature, self._quiet_hit(scope, signature)

    def _remember_quiet(self, scope, before, earliest_due):
        # 不能把查询结束后新到的来源签名配给旧的空结果。
        try:
            after, database = self._quiet_signature(scope), (_identity(self.path) or ())[:2]
        except ObservationIndexError:
            after = database = None
        now = time.monotonic()
        settled = self._quiet_settled(after) if before is not None and before == after else False
        lock = getattr(self, "_state_lock", None)
        with (lock if lock is not None else nullcontext()):
            current = self._quiet
            quiet = {key: value for key, value in current.items()
                     if key != scope and (value[3] or 0 <= now - value[2] < CACHE_TRUST_AGE_SECONDS)} if isinstance(current, dict) else {}
            if before is not None and before == after:
                while len(quiet) >= _QUIET_SCOPE_CACHE_MAX_ENTRIES_COUNT:
                    del quiet[next(iter(quiet))]
                quiet[scope] = ((after, database), earliest_due, now, settled)
            self._quiet = quiet

    # 全局查询只核目录，仍限单片；准确线程签名还覆盖分片追加。
    def _quiet_settled(self, signature):
        return len(signature) == 3 and _quiet_sources_settled(signature)

    # LLM: 某一 scope 查到待处理项只说明该 scope 不再安静；其他 scope 的条目仍由各自签名把关。
    # 函数用途: 只撤下一个 scope 的空结果记录。
    def _forget_quiet(self, scope):
        lock = getattr(self, "_state_lock", None)
        with (lock if lock is not None else nullcontext()):
            current = self._quiet
            if isinstance(current, dict) and scope in current:
                self._quiet = {key: value for key, value in current.items() if key != scope}

    # LLM: 标量元数据不复制整个历史。
    # 函数用途: 精确读取一个持久游标。
    def _get(self, conn, key, default="0"):
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    # LLM: 游标更新与该批数据同事务提交。
    # 函数用途: 保存一个恢复位置。
    def _put(self, conn, key, value):
        if self._get(conn, key, None) == str(value):
            return
        conn.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, str(value)))

    # LLM: 首次正处理时间单调保留，零值仍可由之后真正的确认提升。
    # 函数用途: 幂等安装一批 ack 并从候选表清理对应 ID。
    def _install(self, conn, pairs):
        conn.executemany("INSERT INTO acks VALUES (?,?) ON CONFLICT(id) DO UPDATE SET at=excluded.at WHERE acks.at<=0", pairs)
        conn.executemany("DELETE FROM pending WHERE id=? AND ? > 0", [(key, value) for key, value in pairs])

    # LLM: 新权威日志只能追加，成功 fsync 后才提交派生表，失败重试由日志游标幂等恢复。
    # 函数用途: 持久保存当前精确 ack 批次。
    def _append(self, pairs):
        raw = b"".join((json.dumps({"id": key, "at": value}, ensure_ascii=False) + "\n").encode() for key, value in pairs)
        expected = _identity(self.journal_path)
        fd = os.open(self.journal_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or (expected and (info.st_dev, info.st_ino) != expected[:2]):
                raise ObservationIndexError("observation ack journal identity changed")
            os.fchmod(fd, 0o600)
            view = memoryview(raw)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("observation ack journal short write")
                view = view[written:]
            os.fsync(fd)
            end = os.fstat(fd).st_size
        finally:
            os.close(fd)
        if expected is None and os.name == "posix":
            parent = os.open(self.journal_path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
        return end, len(raw)

    # LLM: 恢复一次最多128行，达到64KiB后在完整行边界停止；单行仍受64KiB限制。
    # 函数用途: 将权威 ack 日志的下一批安装到投影。
    def _sync(self, conn, work):
        offset = int(self._get(conn, "journal_offset"))
        identity = _identity(self.journal_path)
        if identity is None:
            if offset:
                raise ObservationIndexError("observation ack journal is missing")
            return True
        saved_identity = self._get(conn, "journal_identity", "")
        previous = json.loads(saved_identity) if saved_identity else None
        saved_stamp = self._get(conn, "journal_stamp", "")
        stamp = json.loads(saved_stamp) if saved_stamp else None
        remounted = False
        if previous and previous != list(identity[:2]):
            remounted = (stamp is not None and stamp[:2] == previous
                         and _remounted(self.journal_path, stamp, identity))
            if not remounted:
                raise ObservationIndexError("observation ack journal was replaced")
        if offset > identity[2] or (remounted and identity[2] < stamp[2]):
            raise ObservationIndexError("observation ack journal was truncated")
        if remounted and identity[2] == stamp[2] and identity[3] != stamp[3]:
            raise ObservationIndexError("observation ack journal changed without append")
        if offset == identity[2]:
            if stamp and stamp[1:4] != list(identity[1:4]):
                raise ObservationIndexError("observation ack journal changed without append")
            if stamp and not remounted and stamp[0] != identity[0]:
                raise ObservationIndexError("observation ack journal changed without append")
            # fchmod 仅刷新 ctime，不能把权限维护误判为等长正文改写。
            if remounted:
                self._put(conn, "journal_identity", json.dumps(identity[:2]))
            self._put(conn, "journal_stamp", json.dumps(identity))
            return True
        pairs, consumed = [], 0
        with _reader(self.journal_path) as handle:
            opened = _stat_identity(os.fstat(handle.fileno()))
            if opened[:2] != identity[:2] or opened[2] < identity[2]:
                raise ObservationIndexError("observation ack journal changed while opening")
            identity = opened
            handle.seek(offset)
            for _ in range(128):
                raw = handle.readline(_ACK_READ_BYTES + 1)
                if not raw:
                    break
                work["bytes_read"] += len(raw)
                if len(raw) > _ACK_READ_BYTES:
                    raise ObservationIndexError("observation ack journal has an incomplete or oversized record")
                if not raw.endswith(b"\n"):
                    current = _stat_identity(os.fstat(handle.fileno()))
                    if current != identity and current[2] >= identity[2]:
                        # 写者仍在追加尾行，本拍只提交此前完整行，下一拍从该行开头重读。
                        break
                    raise ObservationIndexError("observation ack journal has an incomplete or oversized record")
                try:
                    payload = json.loads(raw)
                    key, value = payload["id"], float(payload["at"])
                    if not isinstance(key, str) or not key or not math.isfinite(value):
                        raise ValueError("invalid ack")
                except (ValueError, KeyError, TypeError) as exc:
                    raise ObservationIndexError("observation ack journal is unreadable") from exc
                pairs.append((key, value))
                consumed += len(raw)
                if consumed >= _ACK_READ_BYTES:
                    break
            info = os.fstat(handle.fileno())
            if info.st_nlink != 1 or info.st_size < max(identity[2], offset + consumed):
                raise ObservationIndexError("observation ack journal changed while reading")
            # 游标与实际 FD 的代次一起提交，不使用打开前可能已过时的大小和时间戳。
            identity = _stat_identity(info)
        self._install(conn, pairs)
        self._put(conn, "journal_offset", offset + consumed)
        self._put(conn, "journal_identity", json.dumps(identity[:2]))
        self._put(conn, "journal_stamp", json.dumps(identity))
        work["json_decodes"] += len(pairs)
        return offset + consumed == identity[2]

    # LLM: 对有限 ID 列表逐主键查询；不创建与历史等大的 dict 或 IN 参数列表。
    # 函数用途: 查询请求涉及的 ack 时间。
    def _lookup(self, conn, ids):
        result = {}
        for key in ids:
            row = conn.execute("SELECT at FROM acks WHERE id=?", (key,)).fetchone()
            if row:
                result[key] = row[0]
        return result

    # LLM: ack 不依赖 legacy 迁移，超过旧 cap 也能立即提交精确新确认；重复确认不追加日志。
    # 函数用途: 保存一批 ID，保持首次正处理时间不变。
    def ack(self, ids, current):
        current = float(current)
        if not math.isfinite(current):
            raise ValueError("observation handled time must be finite")
        db_scope = self.ensure_obs_db_active()
        if db_scope is not None:
            owner_root, conv_scope = db_scope
            self.last_work = {"bytes_read": 0, "bytes_written": 0, "json_decodes": 0}
            unique_ids = tuple(dict.fromkeys(str(k) for k in ids if str(k or "").strip()))
            if not unique_ids:
                return
            marker = observations_table_marker(conv_scope)
            with kept_files.transaction(owner_root, scope="user", durable=True) as conn:
                changed = 0
                for key in unique_ids:
                    existing = conn.execute(
                        "SELECT handled_at FROM conversation_observation_acks WHERE conv_scope=? AND observation_id=?",
                        (conv_scope, key),
                    ).fetchone()
                    if existing is not None and float(existing[0]) > 0:
                        continue
                    conn.execute(
                        """INSERT INTO conversation_observation_acks(conv_scope, observation_id, handled_at)
                           VALUES (?, ?, ?)
                           ON CONFLICT(conv_scope, observation_id) DO UPDATE SET
                               handled_at = excluded.handled_at
                           WHERE conversation_observation_acks.handled_at <= 0""",
                        (conv_scope, key, current),
                    )
                    if current > 0:
                        conn.execute(
                            "UPDATE conversation_observations SET handled_at = ? "
                            "WHERE conv_scope = ? AND observation_id = ? AND handled_at <= 0",
                            (current, conv_scope, key),
                        )
                    changed += 1
                if changed:
                    kept_files._bump_family_changes_in_tx(conn, marker)
            note_conv_db_mutation(owner_root, conv_scope)
            return
        work = {"bytes_read": 0, "bytes_written": 0, "json_decodes": 0}
        complete = False
        with self._connection() as conn:
            complete = self._sync(conn, work)
            if complete:
                known = self._lookup(conn, ids)
                pairs = [(key, current) for key in dict.fromkeys(ids) if known.get(key, 0) <= 0]
                if pairs:
                    end, written = self._append(pairs)
                    self._install(conn, pairs)
                    self._put(conn, "journal_offset", end)
                    identity = _identity(self.journal_path)
                    self._put(conn, "journal_identity", json.dumps(identity[:2]))
                    self._put(conn, "journal_stamp", json.dumps(identity))
                    work["bytes_written"] += written
        self.last_work = work
        if not complete:
            raise ObservationIndexIncomplete("observation ack recovery is partial; retry continues its cursor")

    # LLM: 已持久确认的 ID 不受旧 map 缺失/损坏影响；unknown 必须先完成 bounded 迁移才能当作未处理。
    # 函数用途: 为当前候选读取精确处理时间。
    def handled(self, ids):
        ids = list(dict.fromkeys(ids))
        work = {"bytes_read": 0, "bytes_written": 0, "json_decodes": 0}
        db_scope = self.ensure_obs_db_active()
        if db_scope is not None:
            self.last_work = work
            if not ids:
                return {}
            owner_root, conv_scope = db_scope
            found: dict[str, float] = {}
            with kept_files._borrow_read_connection(owner_root, "user") as conn:
                for key in ids:
                    if not key:
                        continue
                    row = conn.execute(
                        "SELECT handled_at FROM conversation_observation_acks WHERE conv_scope=? AND observation_id=?",
                        (conv_scope, key),
                    ).fetchone()
                    if row is not None:
                        found[key] = float(row[0])
            return found
        if self._is_empty_without_db():
            self.last_work = work
            return {}
        complete, result = False, {}
        for _ in range(3):
            fast_result = None
            try:
                with self._read_connection() as conn:
                    if conn is not None and self._journal_current(conn):
                        fast_result = self._lookup(conn, ids)
            except _ObservationReadSnapshotChanged:
                continue
            if fast_result is not None:
                self.last_work = work
                return fast_result
            break
        with self._connection() as conn:
            complete = self._sync(conn, work)
            result = self._lookup(conn, ids) if complete else {}
        self.last_work = work
        if not complete:
            raise ObservationIndexIncomplete("observation ack coverage is partial; retry continues its cursor")
        return result

    def _directory_stamp_str(self):
        try:
            info = self.storage.observations_dir.lstat()
        except FileNotFoundError:
            return "missing"
        if not stat.S_ISDIR(info.st_mode):
            raise ObservationIndexError("observation source directory must be a real directory")
        return f"{info.st_dev}:{info.st_ino}:{info.st_mtime_ns}:{info.st_ctime_ns}"

    def _sources_current_readonly(self, conn, *, thread_id=None, persist_remap=False):
        if not self._journal_current(conn):
            return False
        if self._get(conn, "directory", "") != self._directory_stamp_str():
            return False
        if self._get(conn, "directory_complete") != "1":
            return False
        if conn.execute("SELECT 1 FROM sources WHERE complete=0 LIMIT 1").fetchone() is not None:
            return False
        directory = self.storage.observations_dir
        lock = getattr(self, "_state_lock", None)
        with (lock if lock is not None else nullcontext()):
            after = self._probe_after
        rows = conn.execute("SELECT path, stamp FROM sources WHERE path>? ORDER BY path LIMIT 2", (after,)).fetchall()
        if not rows:
            rows = conn.execute("SELECT path, stamp FROM sources ORDER BY path LIMIT 2").fetchall()
        checked = {row["path"]: row["stamp"] for row in rows}
        if thread_id is not None:
            target_name = self.storage.observation_path(thread_id).name
            if target_name not in checked:
                target_row = conn.execute("SELECT stamp FROM sources WHERE path=?", (target_name,)).fetchone()
                checked[target_name] = target_row["stamp"] if target_row is not None else None
        for name, expected_stamp in checked.items():
            actual = _identity(directory / name)
            if expected_stamp is None:
                if actual is not None:
                    return False
            elif actual is None:
                return False
            elif json.dumps(actual) != expected_stamp:
                # 调度读快照可复用已验证的旧引用，维护走原有界探测持久化新代次。
                if persist_remap or not _unchanged_after_remount(directory / name, json.loads(expected_stamp), actual):
                    return False
        with (lock if lock is not None else nullcontext()):
            self._probe_after = rows[-1]["path"] if rows else ""
        return True

    # LLM: 文件目录只发现来源引用，正文下一阶段按独立持久字节游标读取。
    # 函数用途: 每轮最多发现1024个目录项并抽查两个已知来源身份，常见目录变化可一拍覆盖。
    def _discover(self, conn):
        directory = self.storage.observations_dir
        stamp = self._directory_stamp_str()
        previous = self._get(conn, "directory", "")
        if previous != stamp:
            self._put(conn, "directory", stamp)
            remounted = False
            if previous not in ("", "missing") and stamp != "missing":
                old = tuple(map(int, previous.split(":")))
                new = tuple(map(int, stamp.split(":")))
                remounted = old[1:] == new[1:] and _remounted(directory, old, new)
            if not remounted:
                self._put(conn, "directory_offset", 0)
                self._put(conn, "directory_complete", 0)
        if self._get(conn, "directory_complete") != "1":
            offset = int(self._get(conn, "directory_offset"))
            selected = []
            if stamp != "missing":
                with os.scandir(directory) as iterator:
                    selected = list(itertools.islice(iterator, offset, offset + _DISCOVER_ENTRIES_COUNT + 1))
                for entry in selected[:_DISCOVER_ENTRIES_COUNT]:
                    if entry.name.endswith(".jsonl") and entry.is_file(follow_symlinks=False):
                        self._source(conn, Path(entry.path))
            self._put(conn, "directory_offset", offset + min(len(selected), _DISCOVER_ENTRIES_COUNT))
            self._put(conn, "directory_complete", int(len(selected) <= _DISCOVER_ENTRIES_COUNT))
        lock = getattr(self, "_state_lock", None)
        with (lock if lock is not None else nullcontext()):
            after = self._probe_after
        rows = conn.execute("SELECT path FROM sources WHERE path>? ORDER BY path LIMIT 2", (after,)).fetchall()
        if not rows:
            rows = conn.execute("SELECT path FROM sources ORDER BY path LIMIT 2").fetchall()
        for row in rows:
            self._source(conn, directory / row[0])
        with (lock if lock is not None else nullcontext()):
            self._probe_after = rows[-1][0] if rows else ""

    # LLM: 观察账按追加协议增长；替换/缩短/等长改写丢弃引用及未完成行，删除源也清理片段。
    # 函数用途: 更新一个来源的身份与待回填位置。
    def _source(self, conn, path):
        name = path.name
        identity = _identity(path)
        row = conn.execute("SELECT * FROM sources WHERE path=?", (name,)).fetchone()
        if identity is None:
            conn.execute("DELETE FROM pending WHERE path=?", (name,))
            conn.execute("DELETE FROM fragments WHERE path=?", (name,))
            conn.execute("DELETE FROM sources WHERE path=?", (name,))
            return
        stamp = json.dumps(identity)
        if row and row["stamp"] == stamp:
            return
        previous = json.loads(row["stamp"]) if row else None
        remounted = previous and _remounted(path, previous, identity)
        if remounted and row["offset"] <= identity[2] and previous[1:] == list(identity[1:]):
            conn.execute("UPDATE sources SET stamp=? WHERE path=?", (stamp, name))
            return
        follows = previous and (remounted or previous[:2] == list(identity[:2]))
        offset = row["offset"] if follows and identity[2] > previous[2] else 0
        if not offset:
            conn.execute("DELETE FROM pending WHERE path=?", (name,))
            conn.execute("DELETE FROM fragments WHERE path=?", (name,))
        conn.execute("INSERT OR REPLACE INTO sources VALUES (?,?,?,0)", (name, stamp, offset))

    # LLM: 所有源合计128行/64KiB；未完成行与字节游标同事务持久化，删除竞态不回滚探测进度。
    # 函数用途: 建立下一批 canonical 行引用，不复制整条历史账。
    def _refresh(self, conn, work):
        self._discover(conn)
        sources = conn.execute("SELECT * FROM sources WHERE complete=0 ORDER BY path LIMIT 4").fetchall()
        remaining, lines = 65536, 128
        for source in sources:
            if remaining <= 0 or lines <= 0:
                break
            path = self.storage.observations_dir / source["path"]
            try:
                remaining, lines = self._advance_source(conn, source, work, remaining, lines)
            except FileNotFoundError:
                self._source(conn, path)
        return self._get(conn, "directory_complete") == "1" and conn.execute("SELECT 1 FROM sources WHERE complete=0 LIMIT 1").fetchone() is None

    # LLM: 大于单轮预算的合法行分批暂存；片段只用于重建且可丢弃，返回事件仍点读canonical。
    # 函数用途: 用剩余预算推进一个来源，记录跨轮行片段而不收紧原合法行长度。
    def _advance_source(self, conn, source, work, remaining, lines):
        name = source["path"]
        path = self.storage.observations_dir / name
        identity = _identity(path)
        if identity is None:
            self._source(conn, path)
            return remaining, lines
        if json.dumps(identity) != source["stamp"]:
            self._source(conn, path)
            source = conn.execute("SELECT * FROM sources WHERE path=?", (name,)).fetchone()
            if source is None or json.dumps(identity) != source["stamp"]:
                raise ObservationIndexIncomplete("observation source changed before indexing")
        fragment = conn.execute("SELECT start,raw FROM fragments WHERE path=?", (name,)).fetchone()
        offset = source["offset"]
        with _reader(path) as handle:
            handle.seek(offset)
            while remaining > 0 and lines > 0:
                start = fragment["start"] if fragment else handle.tell()
                raw = handle.readline(remaining)
                if not raw:
                    break
                remaining -= len(raw)
                work["bytes_read"] += len(raw)
                offset = handle.tell()
                data = bytes(fragment["raw"]) + raw if fragment else raw
                if not raw.endswith(b"\n") and offset != identity[2]:
                    conn.execute("INSERT OR REPLACE INTO fragments VALUES (?,?,?)", (name, start, data))
                    break
                fragment = None
                conn.execute("DELETE FROM fragments WHERE path=?", (name,))
                lines -= 1
                if not data.strip():
                    continue
                try:
                    work["json_decodes"] += 1
                    event = ObservationEvent.from_dict(json.loads(data))
                except (ValueError, TypeError, KeyError) as exc:
                    work.setdefault("row_errors", []).append({"path": str(path), "offset": start, "message": str(exc)})
                    continue
                handled = conn.execute("SELECT at FROM acks WHERE id=?", (event.observation_id,)).fetchone()
                if event.handled_at > 0 or (handled and handled[0] > 0):
                    continue
                conn.execute("INSERT OR REPLACE INTO pending VALUES (?,?,?,'pending',?,?,?,?,?)",
                    (event.observation_id, event.thread_id, int(event.requires_main_agent or event.requires_llm_report),
                     event.observed_at, name, start, len(data), event.wake_signal_id))
        if _identity(path) != identity:
            self._source(conn, path)
            raise ObservationIndexIncomplete("observation source changed during indexing")
        conn.execute("UPDATE sources SET offset=?,complete=? WHERE path=?", (offset, int(offset == identity[2]), name))
        return remaining, lines

    # LLM: 显式维护与普通查询使用相同固定预算；恢复进度在返回 partial 前已经提交。
    # 函数用途: 推进一次恢复并返回真实覆盖与 IO 计数。
    def maintenance(self):
        db_scope = self.ensure_obs_db_active()
        if db_scope is not None:
            owner_root, conv_scope = db_scope
            query_conv_turn_flags(owner_root, conv_scope, storage=self.storage)
            work = {
                "bytes_read": 0,
                "bytes_written": 0,
                "json_decodes": 0,
                "load_errors": [],
                "coverage": "complete",
            }
            self.last_work = work
            return work
        if self._is_empty_without_db():
            work = {
                "bytes_read": 0,
                "bytes_written": 0,
                "json_decodes": 0,
                "load_errors": [],
                "coverage": "complete",
            }
            self.last_work = work
            return work
        for _ in range(3):
            fast_work = None
            try:
                with self._read_connection(blocking=False) as conn:
                    if conn is not None and self._sources_current_readonly(conn, persist_remap=True):
                        fast_work = {
                            "bytes_read": 0, "bytes_written": 0, "json_decodes": 0,
                            "load_errors": [],
                            "coverage": "complete",
                        }
            except _ObservationReadSnapshotChanged:
                continue
            except (BlockingIOError, RuntimeDatabaseDeferred, ObservationIndexError):
                break
            except sqlite3.OperationalError as exc:
                if sqlite_error_details(exc).get("category") not in {"busy", "locked"}:
                    raise
                break
            if fast_work is not None:
                self.last_work = fast_work
                return fast_work
            break
        work = {"bytes_read": 0, "bytes_written": 0, "json_decodes": 0, "load_errors": []}
        complete = False
        with self._connection() as conn:
            try:
                synced = self._sync(conn, work)
                sources = self._refresh(conn, work) if synced else False
                complete = synced and sources
            except ObservationIndexError as exc:
                work["load_errors"].append({"message": str(exc), "type": type(exc).__name__})
        work["coverage"] = "complete" if complete else "partial"
        self.last_work = work
        return work

    # LLM: 每次 SQL 最多 128 个活跃候选；limit<=0 的旧调用合同只放开活跃结果量，不触碰 handled 历史。
    # 函数用途: 通过 keyset 分页取请求涉及的 pending 引用。
    def _candidates(self, conn, limit, wake=None, thread_id=None, *, after=None, observation_ids=None):
        rows = []
        if observation_ids is not None:
            # 只按本批主键定位。与普通读取一样，下游还须逐条复核原分片及确认账。
            path = self.storage.observation_path(thread_id).name
            for key in dict.fromkeys(observation_ids):
                row = conn.execute("SELECT * FROM pending WHERE id=?", (key,)).fetchone()
                if (row is not None and row["status"] == "pending" and row["needs_main"] == 1
                        and row["thread"] == thread_id and row["path"] == path):
                    rows.append(row)
            return rows
        while limit <= 0 or len(rows) < limit:
            size = min(128, limit - len(rows)) if limit > 0 else 128
            clause = " AND (due,id)>(?,?)" if after else ""
            args = (*after, size) if after else (size,)
            where = "needs_main=1" if wake is None else "wake=?"
            args = args if wake is None else (wake, *args)
            if thread_id is not None:
                where = "thread=? AND " + where
                args = (thread_id, *args)
            page = conn.execute("SELECT * FROM pending WHERE " + where + " AND status='pending'" + clause + " ORDER BY due,id LIMIT ?", args).fetchall()
            rows.extend(page)
            if len(page) < size:
                break
            after = (page[-1]["due"], page[-1]["id"])
        return rows

    # LLM: LIMIT 下推到 pending 索引，仅读候选 canonical 字节；未知 legacy 覆盖明确拒绝，不用空表推断未处理。
    # 函数用途: 返回指定数量的活跃待处理观察，不扫描历史；旧 limit<=0 返回全部活跃项。
    def pending(self, limit, *, wake=None, thread_id=None, observation_ids=None):
        return self._pending_result(limit, wake=wake, thread_id=thread_id, observation_ids=observation_ids)[0]

    def planning_pending_page(self, limit, *, after=None, deadline=None):
        if type(limit) is not int or not 1 <= limit <= 128:
            raise ValueError("observation planning requires a page size in [1, 128]")
        return self._pending_result(limit, after=after, paging=True, deadline=deadline)

    @staticmethod
    def _planning_schema_ready(conn):
        return conn.execute(
            """SELECT COUNT(*) = 7 FROM sqlite_schema
               WHERE (type='table' AND name IN ('meta','acks','sources','fragments','pending'))
                  OR (type='index' AND name IN ('pending_wake','source_work'))"""
        ).fetchone()[0]

    def _thread_batch(self, scope, signature):
        if signature is None or scope[2] is None:
            return None
        with self._state_lock:
            entry = self._thread_batches.get(scope)
        if entry is None or entry[0] != signature:
            return None
        try:
            if entry[1] == (_identity(self.path) or ())[:2]:
                return copy.deepcopy(entry[2])
        except ObservationIndexError:
            pass
        return None

    def _remember_pending(self, scope, signature, events, work, earliest_due):
        if not events:
            self._remember_quiet(scope, signature, earliest_due)
            return
        self._forget_quiet(scope)
        if (scope[2] is None or signature is None or work["bytes_read"] > _THREAD_BATCH_CACHE_MAX_BYTES):
            return
        try:
            if signature != self._quiet_signature(scope):
                return
            database = (_identity(self.path) or ())[:2]
        except ObservationIndexError:
            return
        # 只缓存观察原文的独立快照。关联唤醒、恢复门、打断和退避仍须逐拍判断。
        snapshot = copy.deepcopy(events)
        with self._state_lock:
            self._thread_batches[scope] = (signature, database, snapshot)
            self._thread_batches.move_to_end(scope)
            while len(self._thread_batches) > _THREAD_BATCH_CACHE_MAX_COUNT:
                self._thread_batches.popitem(last=False)

    def _pending_result(self, limit, *, wake=None, thread_id=None, after=None, paging=False, deadline=None,
                        observation_ids=None):
        if paging and deadline is not None and time.monotonic() >= deadline:
            raise ObservationIndexIncomplete("observation planning deadline expired")
        db_scope = self.ensure_obs_db_active()
        if db_scope is not None:
            owner_root, conv_scope = db_scope
            flags = query_conv_turn_flags(owner_root, conv_scope, storage=self.storage)
            if not flags.has_unhandled_observations:
                self.last_work = {"bytes_read": 0, "bytes_written": 0, "json_decodes": 0, "candidate_rows": 0}
                return [], None
            events: list[ObservationEvent] = []
            cursor: tuple[float, str] | None = None
            with kept_files._borrow_read_connection(owner_root, "user") as conn:
                if observation_ids is not None:
                    raw_rows = []
                    for key in dict.fromkeys(observation_ids):
                        row = conn.execute(
                            "SELECT observed_at, observation_id, event_json FROM conversation_observations "
                            "WHERE conv_scope=? AND observation_id=? AND thread_id=? "
                            "AND handled_at <= 0 AND is_corrupt = 0 AND needs_main = 1",
                            (conv_scope, key, thread_id),
                        ).fetchone()
                        if row is not None:
                            raw_rows.append(row)
                else:
                    args: list[object] = [conv_scope]
                    where = "conv_scope=? AND handled_at <= 0 AND is_corrupt = 0"
                    if wake is not None:
                        where += " AND wake_signal_id = ?"
                        args.append(wake)
                    else:
                        where += " AND needs_main = 1"
                    if thread_id is not None:
                        where += " AND thread_id = ?"
                        args.append(thread_id)
                    if after is not None:
                        where += " AND (observed_at, observation_id) > (?, ?)"
                        args.extend((after[0], after[1]))
                    sql = (
                        f"SELECT observed_at, observation_id, event_json "
                        f"FROM conversation_observations WHERE {where} "
                        f"ORDER BY observed_at, observation_id"
                    )
                    fetch_limit = (limit + 1) if paging else limit
                    if fetch_limit > 0:
                        sql += " LIMIT ?"
                        args.append(fetch_limit)
                    raw_rows = conn.execute(sql, args).fetchall()
            if paging and len(raw_rows) > limit:
                raw_rows = raw_rows[:limit]
                cursor = (float(raw_rows[-1][0]), str(raw_rows[-1][1]))
            for i, row in enumerate(raw_rows):
                if paging and deadline is not None and time.monotonic() >= deadline:
                    if i == 0:
                        raise ObservationIndexIncomplete("observation planning deadline expired")
                    previous = raw_rows[i - 1]
                    cursor = (float(previous[0]), str(previous[1]))
                    break
                ev = ObservationEvent.from_dict(json.loads(str(row[2])))
                if ev.handled_at > 0:
                    ev = replace(ev, handled_at=0.0)
                events.append(ev)
            self.last_work = {
                "bytes_read": 0,
                "bytes_written": 0,
                "json_decodes": len(events),
                "candidate_rows": len(raw_rows),
            }
            if not paging:
                check_io_deadline(deadline)
            return events, cursor
        work = {"bytes_read": 0, "bytes_written": 0, "json_decodes": 0}
        # 精确复核既不能拿整线程快照充数，也不能把小集合覆盖到整线程缓存。
        cacheable = not paging and observation_ids is None
        scope = (limit, wake, thread_id)
        signature, quiet = self._quiet_lookup(scope) if cacheable else (None, False)
        if quiet:
            self.last_work = {**work, "candidate_rows": 0}
            return [], None
        batch = self._thread_batch(scope, signature)
        if batch is not None:
            self.last_work = {**work, "candidate_rows": 0}
            return batch, None
        check_io_deadline(deadline)
        if self._is_empty_without_db():
            self.last_work = {**work, "candidate_rows": 0}
            if cacheable:
                self._remember_quiet(scope, signature, math.inf)
            return [], None
        selection = {} if observation_ids is None else {"observation_ids": observation_ids}
        for _ in range(3):
            work = {"bytes_read": 0, "bytes_written": 0, "json_decodes": 0}
            fast_payload = None
            try:
                options = {} if deadline is None else {"deadline": deadline}
                if paging:
                    options["confirm_schema"] = self._planning_schema_ready
                with self._read_connection(blocking=False, **options) as conn:
                    if conn is not None and self._sources_current_readonly(conn, thread_id=thread_id):
                        rows = self._candidates(conn, limit + 1 if paging else limit, wake, thread_id, after=after, **selection)
                        fast_cursor = None
                        if paging and len(rows) > limit:
                            rows = rows[:limit]
                            fast_cursor = (rows[-1]["due"], rows[-1]["id"])
                        fast_result = []
                        fast_ok = True
                        last = None
                        for row in rows:
                            if deadline is not None and time.monotonic() >= deadline:
                                if last is None:
                                    raise ObservationIndexIncomplete("observation planning deadline expired")
                                fast_cursor = (last["due"], last["id"])
                                break
                            last = row
                            ack = conn.execute("SELECT at FROM acks WHERE id=?", (row["id"],)).fetchone()
                            if ack and ack[0] > 0:
                                continue
                            path = self.storage.observations_dir / row["path"]
                            try:
                                with _reader(path) as handle:
                                    handle.seek(row["offset"])
                                    raw = handle.read(row["length"])
                                work["bytes_read"] += len(raw)
                                work["json_decodes"] += 1
                                event = ObservationEvent.from_dict(json.loads(raw))
                            except (FileNotFoundError, ObservationIndexError, ValueError, TypeError, KeyError):
                                fast_ok = False
                                break
                            if (event.observation_id != row["id"]
                                    or (thread_id is not None and event.thread_id != thread_id)):
                                fast_ok = False
                                break
                            if event.handled_at <= 0 and ((wake is not None and event.wake_signal_id == wake) or
                                                           (wake is None and (event.requires_main_agent or event.requires_llm_report))):
                                fast_result.append(event)
                            else:
                                fast_ok = False
                                break
                        if fast_ok:
                            fast_payload = (
                                fast_result,
                                fast_cursor,
                                len(rows),
                                min((row["due"] for row in rows), default=math.inf),
                            )
            except _ObservationReadSnapshotChanged:
                continue
            except (BlockingIOError, RuntimeDatabaseDeferred, ObservationIndexError):
                break
            except sqlite3.OperationalError as exc:
                if sqlite_error_details(exc).get("category") not in {"busy", "locked"}:
                    raise
                break
            if fast_payload is not None:
                fast_result, fast_cursor, candidate_rows, earliest_due = fast_payload
                work["candidate_rows"] = candidate_rows
                self.last_work = work
                if cacheable:
                    self._remember_pending(scope, signature, fast_result, work, earliest_due)
                return fast_result, fast_cursor
            break
        if deadline is not None:
            # 规划拍只读既有快照；冷源和追平债务由有界维护执行器接手。
            raise ObservationIndexIncomplete("observation planning coverage is partial; maintenance must continue")
        work = {"bytes_read": 0, "bytes_written": 0, "json_decodes": 0}
        result, complete, cursor = [], False, None
        with self._connection() as conn:
            synced = self._sync(conn, work)
            # 只读快路可能因目标追加而失效；不能只轮询另外两个分片后就签发空结果。
            if synced and thread_id is not None:
                self._source(conn, self.storage.observation_path(thread_id))
            sources = self._refresh(conn, work) if synced else False
            rows = []
            complete = synced and sources
            if complete:
                rows = self._candidates(conn, limit + 1 if paging else limit, wake, thread_id, after=after, **selection)
                if paging and len(rows) > limit:
                    rows = rows[:limit]
                    cursor = (rows[-1]["due"], rows[-1]["id"])
                for row in rows:
                    ack = conn.execute("SELECT at FROM acks WHERE id=?", (row["id"],)).fetchone()
                    if ack and ack[0] > 0:
                        continue
                    path = self.storage.observations_dir / row["path"]
                    try:
                        with _reader(path) as handle:
                            handle.seek(row["offset"])
                            raw = handle.read(row["length"])
                        work["bytes_read"] += len(raw)
                        work["json_decodes"] += 1
                        event = ObservationEvent.from_dict(json.loads(raw))
                    except FileNotFoundError:
                        self._source(conn, path)
                        complete = False
                        continue
                    if (event.observation_id != row["id"]
                            or (thread_id is not None and event.thread_id != thread_id)):
                        conn.execute("UPDATE sources SET offset=0,complete=0 WHERE path=?", (row["path"],))
                        complete = False
                    elif event.handled_at <= 0 and ((wake is not None and event.wake_signal_id == wake) or
                                                   (wake is None and (event.requires_main_agent or event.requires_llm_report))):
                        result.append(event)
                    else:
                        conn.execute("DELETE FROM pending WHERE id=?", (row["id"],))
        work["candidate_rows"] = len(rows)
        self.last_work = work
        if not complete:
            raise ObservationIndexIncomplete("observation pending coverage is partial; retry continues its cursor")
        if cacheable:
            self._remember_pending(scope, signature, result, work, min((row["due"] for row in rows), default=math.inf))
        return result, cursor
