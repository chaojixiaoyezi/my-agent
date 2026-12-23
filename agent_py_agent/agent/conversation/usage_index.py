"""Owner runtime.db 中的单表模型用量账本、首次切换分批导入与会话回收适配。

一次模型调用结算对应 model_usage_events 的一行（原 JSONL 行字节 + 空间 + 会话 + 偏移 + 时间 + 去重键 + 范围键）。
写用量、幂等去重、累计快照增量、会话汇总、跨会话时间窗查询全部在同一张表上完成；
O11 的 legacy_retirements 六列状态一并迁入 model_usage_legacy_retirements，旧投影库与来源抽水库不再保留。
"""
from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import sqlite3
import stat
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..runtime_errors import DataCorruptionError
from ..user_space import kept_files
from ..user_space.kept_file_families import extract_user_owner_root
from .models import ThreadModelUsageEvent
from .store_io import json_row, jsonl_error, safe_file_stem
from .thread_ledger_segments import (
    archive_dir_for,
    file_stamp,
    read_manifest,
    recover_pending,
)

USAGE_FAMILY_PREFIX = "user_model_usage:"
_LEGACY_OWNER_USAGE_DB = ".owner-usage-index.sqlite3"
_LEGACY_THREAD_USAGE_SUFFIX = "-usage.sqlite3"

# measured: 2026-12-23 256 usage events per SQLite import batch keeps Python RSS delta under 4 MiB on multi-segment ledgers
_USAGE_IMPORT_BATCH_ROWS = 256
# measured: 2026-12-23 128 rows per SQLite cursor fetch keeps per-page row objects under 128 KiB without full-thread loads
_USAGE_QUERY_PAGE_ROWS = 128
# measured: 2026-12-23 1 MiB + 1 byte readline bound matches historical single-row canonical JSONL corruption ceiling
_MAX_USAGE_ROW_READ_BYTES = 1048577
# measured: 2026-12-23 1 MiB maximum valid usage JSONL row length prevents unbounded memory allocation on malformed files
_MAX_USAGE_ROW_BYTES = 1048576


def _valid_workspace_segment(part: str) -> bool:
    return bool(part) and part not in (".", "..", "*") and not part.startswith(".") and "/" not in part and "\\" not in part


def valid_usage_space(space: str) -> bool:
    parts = tuple(space.split("/"))
    if parts == ("conversations", "model_usage"):
        return True
    return (
        len(parts) == 6
        and parts[:3] == ("workspace", "runtime", "workspaces")
        and _valid_workspace_segment(parts[3])
        and parts[4:] == ("conversations", "model_usage")
    )


def resolve_usage_space(directory: Path) -> tuple[Path, str] | None:
    """纯路径分量解析 (owner_root, space)，0 次文件系统调用。"""
    abs_parts = Path(os.path.abspath(os.fspath(directory))).parts
    split = extract_user_owner_root(abs_parts)
    if split is None:
        return None
    owner_root, remainder = split
    if remainder == ("conversations", "model_usage"):
        return owner_root, "conversations/model_usage"
    if (
        len(remainder) == 6
        and remainder[:3] == ("workspace", "runtime", "workspaces")
        and _valid_workspace_segment(remainder[3])
        and remainder[4:] == ("conversations", "model_usage")
    ):
        return owner_root, "/".join(remainder)
    return None


def family_name_for_space(space: str) -> str:
    return f"{USAGE_FAMILY_PREFIX}{space}"


def _family_cache_key(owner_root: Path, space: str) -> str:
    return f"user:{owner_root}:{family_name_for_space(space)}"


def table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
            (table_name,),
        ).fetchone()
        is not None
    )


def encode_scope_key(scope: tuple[str, ...]) -> str:
    return json.dumps(list(scope), ensure_ascii=False, separators=(",", ":"))


def serialize_usage_event_line(event: ThreadModelUsageEvent) -> bytes:
    return (json.dumps(event.to_dict(), ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")


def format_usage_revision(last_offset: int, total_bytes: int, max_created_at: float | None) -> tuple[int, int, int, int]:
    stamp_ns = math.ceil(float(max_created_at) * 1_000_000_000) if max_created_at is not None else 0
    return (1, int(last_offset), int(total_bytes), int(stamp_ns))


def is_space_marked(owner_root: Path, space: str) -> bool:
    fam_key = _family_cache_key(owner_root, space)
    if fam_key in kept_files._ENABLED_FAMILIES:
        return True
    db_path = kept_files.db_path_for_root(owner_root, "user")
    if not os.path.exists(db_path):
        return False
    family_name = family_name_for_space(space)
    with kept_files._borrow_read_connection(owner_root, "user", writable_hint=False) as conn:
        marked = kept_files._query_family_enabled_in_db(conn, family_name, "user")
        if marked:
            kept_files._note_marked_families(conn, owner_root, "user")
    if marked:
        kept_files._ENABLED_FAMILIES.add(fam_key)
        kept_files._ENABLED_ROOTS[kept_files._root_cache_key(owner_root, "user")] = str(db_path)
    return marked


def _mark_space_cached(owner_root: Path, space: str) -> None:
    fam_key = _family_cache_key(owner_root, space)
    kept_files._ENABLED_FAMILIES.add(fam_key)
    kept_files._CHECKED_LEGACY_FAMILIES.add(fam_key)
    kept_files._ENABLED_ROOTS[kept_files._root_cache_key(owner_root, "user")] = str(
        kept_files.db_path_for_root(owner_root, "user")
    )


def _has_legacy_usage_artifacts(directory: Path) -> bool:
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                name = entry.name
                if name == "archive" or name.startswith(_LEGACY_OWNER_USAGE_DB):
                    return True
                if not name.startswith(".") and name.endswith(".jsonl"):
                    return True
    except FileNotFoundError:  # absent: model_usage directory has not been created yet
        pass
    sources_dir = directory.parent / f".{directory.name}_sources"
    return os.path.lexists(sources_dir)


@dataclass(frozen=True, slots=True)
class _StagedUsageRow:
    space: str
    thread_id: str
    byte_offset: int
    event_id: str
    scope_key: str
    created_at: float
    row_kind: int
    raw_line: bytes


def _scan_legacy_stems(directory: Path) -> list[str]:
    stems: set[str] = set()
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if not entry.name.startswith(".") and entry.name.endswith(".jsonl"):
                    if not entry.is_file(follow_symlinks=False):
                        raise DataCorruptionError("thread ledger must be a single regular file")
                    stems.add(entry.name[:-6])
    except FileNotFoundError:  # absent: usage directory does not exist when scanning legacy stems
        pass
    archive_root = directory / "archive"
    try:
        with os.scandir(archive_root) as entries:
            for entry in entries:
                if not entry.name.startswith("."):
                    if not entry.is_dir(follow_symlinks=False):
                        raise DataCorruptionError("thread ledger archive must be a real directory")
                    stems.add(entry.name)
    except FileNotFoundError:  # absent: archive directory does not exist when no segments were sealed
        pass
    return sorted(stems)


def _read_legacy_retirements_from_old_db(directory: Path) -> list[tuple[str, str, str, int, float, str]]:
    old_db = directory / _LEGACY_OWNER_USAGE_DB
    stamp = file_stamp(old_db)
    if stamp is None:
        return []
    uri = old_db.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
        if not table_exists(conn, "legacy_retirements"):
            return []
        rows = conn.execute(
            "SELECT thread_id, legacy_name, status, event_count, verified_at, files "
            "FROM legacy_retirements ORDER BY thread_id"
        ).fetchall()
    return [
        (str(r[0]), str(r[1]), str(r[2]), int(r[3]), float(r[4]), str(r[5]))
        for r in rows
    ]


def _iter_validated_stem_rows(
    space: str,
    directory: Path,
    stem: str,
    *,
    scope_fn: Callable[[dict[str, Any]], tuple[str, ...]],
    identity_fn: Callable[[ThreadModelUsageEvent], dict[str, Any]],
) -> tuple[list[_StagedUsageRow], list[tuple[Path, tuple[Any, ...]]]]:
    """校验并读取单个旧会话的全部封存段与活动热尾，保持逐字节原样与偏移连续。"""
    active_path = directory / f"{stem}.jsonl"
    arch_dir = archive_dir_for(active_path)
    if os.path.lexists(arch_dir):
        if not arch_dir.is_dir() or arch_dir.is_symlink():
            raise DataCorruptionError("thread ledger archive must be a real directory")
        recover_pending(active_path)
        manifest = read_manifest(arch_dir)
        if manifest.get("load_errors") or manifest["coverage"] != "complete" or manifest.get("pending") is not None:
            raise DataCorruptionError(f"conversation model usage ledger is unreadable: {stem}; coverage=partial")
        segments = [(arch_dir / entry["file"], entry) for entry in manifest["segments"]]
    else:
        segments = []

    sources: list[tuple[Path, dict[str, Any] | None]] = list(segments)
    active_stamp = file_stamp(active_path)
    if active_stamp is not None:
        sources.append((active_path, None))

    observed_stamps: list[tuple[Path, tuple[Any, ...]]] = []
    pending_raw_rows: list[tuple[int, int, bytes, ThreadModelUsageEvent | None]] = []
    resolved_thread_id: str | None = None
    seen_events: dict[str, dict[str, Any]] = {}
    logical_offset = 0
    prev_raw: bytes | None = None

    for src_path, seg_entry in sources:
        before_stamp = file_stamp(src_path)
        if before_stamp is None:
            if seg_entry is not None:
                raise DataCorruptionError(f"conversation model usage ledger is unreadable: {stem}; coverage=partial")
            continue
        digest = hashlib.sha256()
        file_bytes = 0
        with src_path.open("rb") as handle:
            while raw := handle.readline(_MAX_USAGE_ROW_READ_BYTES):
                if len(raw) > _MAX_USAGE_ROW_BYTES:
                    raise DataCorruptionError("model usage row exceeds bounded read limit")
                if prev_raw is not None and not prev_raw.endswith(b"\n"):
                    raise DataCorruptionError(
                        f"conversation model usage segment missing newline boundary: {stem}"
                    )
                row_offset = logical_offset
                logical_offset += len(raw)
                file_bytes += len(raw)
                digest.update(raw)
                prev_raw = raw

                if not raw.strip():
                    pending_raw_rows.append((row_offset, -1, raw, None))
                    continue

                parsed: dict[str, Any] | None = None
                event: ThreadModelUsageEvent | None = None
                try:
                    decoded = raw.decode("utf-8")
                    loaded = json.loads(decoded)
                    if isinstance(loaded, dict):
                        parsed = loaded
                        candidate = ThreadModelUsageEvent.from_dict(parsed)
                        if safe_file_stem(candidate.thread_id) != stem:
                            raise ValueError("thread model usage scope mismatch")
                        if resolved_thread_id is not None and candidate.thread_id != resolved_thread_id:
                            raise ValueError("thread model usage scope mismatch")
                        resolved_thread_id = candidate.thread_id
                        event = candidate
                except (UnicodeDecodeError, ValueError, TypeError, KeyError):  # keep: corrupt row preserved with row_kind=1 for exact error reporting
                    event = None

                if event is None:
                    if seg_entry is not None:
                        raise DataCorruptionError(
                            f"conversation model usage ledger is unreadable: {stem}; coverage=partial"
                        )
                    pending_raw_rows.append((row_offset, 1, raw, None))
                    continue

                ident_payload = identity_fn(event)
                if event.event_id in seen_events:
                    if seen_events[event.event_id] != ident_payload:
                        raise DataCorruptionError(
                            f"model usage event id reused with different input: {event.event_id}"
                        )
                    raise DataCorruptionError(
                        f"duplicate physical model usage event id in ledger: {event.event_id}; coverage=partial"
                    )
                seen_events[event.event_id] = ident_payload
                pending_raw_rows.append((row_offset, 0, raw, event))

        after_stamp = file_stamp(src_path)
        if after_stamp != before_stamp:
            raise DataCorruptionError("model usage source changed during switch")
        if seg_entry is not None and (file_bytes != seg_entry["bytes"] or digest.hexdigest() != seg_entry["sha256"]):
            raise DataCorruptionError("thread ledger segment digest mismatch")
        observed_stamps.append((src_path, before_stamp))

    final_thread_id = resolved_thread_id if resolved_thread_id is not None else stem
    staged: list[_StagedUsageRow] = []
    for row_offset, row_kind, raw, event in pending_raw_rows:
        if row_kind == 0 and event is not None:
            staged.append(
                _StagedUsageRow(
                    space=space,
                    thread_id=final_thread_id,
                    byte_offset=row_offset,
                    event_id=event.event_id,
                    scope_key=encode_scope_key(scope_fn(event.to_dict())),
                    created_at=float(event.created_at),
                    row_kind=0,
                    raw_line=raw,
                )
            )
        elif row_kind == -1:
            staged.append(
                _StagedUsageRow(
                    space=space,
                    thread_id=final_thread_id,
                    byte_offset=row_offset,
                    event_id=f"__blank__:{row_offset}",
                    scope_key="",
                    created_at=0.0,
                    row_kind=-1,
                    raw_line=raw,
                )
            )
        else:
            staged.append(
                _StagedUsageRow(
                    space=space,
                    thread_id=final_thread_id,
                    byte_offset=row_offset,
                    event_id=f"__corrupt__:{row_offset}",
                    scope_key="",
                    created_at=0.0,
                    row_kind=1,
                    raw_line=raw,
                )
            )
    return staged, observed_stamps


def _insert_staged_batch_in_tx(conn: sqlite3.Connection, batch: list[_StagedUsageRow]) -> int:
    inserted = 0
    for row in batch:
        existing = conn.execute(
            "SELECT event_id, raw_line FROM model_usage_events WHERE space=? AND thread_id=? AND byte_offset=?",
            (row.space, row.thread_id, row.byte_offset),
        ).fetchone()
        if existing is not None:
            if str(existing[0]) == row.event_id and bytes(existing[1]) == row.raw_line:
                continue
            conn.execute(
                "DELETE FROM model_usage_events WHERE space=? AND thread_id=? AND byte_offset>=?",
                (row.space, row.thread_id, row.byte_offset),
            )
        cursor = conn.execute(
            """INSERT INTO model_usage_events(
                   space, thread_id, byte_offset, event_id, scope_key, created_at, row_kind, raw_line
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                row.space,
                row.thread_id,
                row.byte_offset,
                row.event_id,
                row.scope_key,
                row.created_at,
                row.row_kind,
                row.raw_line,
            ),
        )
        inserted += cursor.rowcount
    return inserted


def _unlink_if_exists(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:  # absent: legacy file or sidecar already removed
        return False
    if stat.S_ISDIR(info.st_mode):
        return False
    try:
        path.unlink()
        return True
    except FileNotFoundError:  # absent: legacy file unlinked concurrently
        return False


def _rmdir_if_empty(directory: Path) -> None:
    try:
        directory.rmdir()
    except FileNotFoundError:  # absent: directory already removed
        pass
    except OSError as exc:
        if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST, errno.EBUSY, errno.ENOENT):
            raise


def _cleanup_legacy_space_files(directory: Path, stems: list[str]) -> int:
    removed = 0
    for stem in stems:
        active = directory / f"{stem}.jsonl"
        for candidate in (
            active,
            active.with_name(f"{active.name}.lock"),
            active.with_name(f".{active.name}.append-once"),
            active.with_name(f".{active.name}.append-once.lock"),
        ):
            if _unlink_if_exists(candidate):
                removed += 1
        arch_dir = archive_dir_for(active)
        if os.path.lexists(arch_dir) and arch_dir.is_dir() and not arch_dir.is_symlink():
            try:
                with os.scandir(arch_dir) as entries:
                    leaf_names = [e.name for e in entries]
            except FileNotFoundError:  # absent: archive directory already removed
                leaf_names = []
            for leaf in leaf_names:
                if _unlink_if_exists(arch_dir / leaf):
                    removed += 1
            _rmdir_if_empty(arch_dir)

    _rmdir_if_empty(directory / "archive")

    for suffix in ("", "-wal", "-shm", "-journal", ".lock"):
        if _unlink_if_exists(directory / f"{_LEGACY_OWNER_USAGE_DB}{suffix}"):
            removed += 1
    for schema_sidecar in (".owner-usage-index.schema", ".owner-usage-index.schema.lock"):
        if _unlink_if_exists(directory / schema_sidecar):
            removed += 1

    sources_dir = directory.parent / f".{directory.name}_sources"
    if os.path.lexists(sources_dir) and sources_dir.is_dir() and not sources_dir.is_symlink():
        for subdir_name in ("pending", "quarantine"):
            sub = sources_dir / subdir_name
            if os.path.lexists(sub) and sub.is_dir() and not sub.is_symlink():
                try:
                    with os.scandir(sub) as entries:
                        names = [e.name for e in entries]
                except FileNotFoundError:  # absent: sources sub-directory already removed
                    names = []
                for name in names:
                    if _unlink_if_exists(sub / name):
                        removed += 1
                _rmdir_if_empty(sub)
        try:
            with os.scandir(sources_dir) as entries:
                top_names = [e.name for e in entries]
        except FileNotFoundError:  # absent: sources directory already removed
            top_names = []
        for name in top_names:
            if _unlink_if_exists(sources_dir / name):
                removed += 1
        _rmdir_if_empty(sources_dir)
    return removed


def _raise_clear_usage_switch_error(space: str, exc: BaseException) -> None:
    if isinstance(exc, sqlite3.OperationalError):
        code = exc.sqlite_errorcode if "sqlite_errorcode" in exc.__dict__ else 0
        low = str(exc).lower()
        if code == sqlite3.SQLITE_FULL or "full" in low:
            detail = f"model_usage 切换空间 {space} 失败（磁盘空间不足 / database or disk is full）: {exc}"
        elif code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or "busy" in low or "locked" in low:
            detail = f"model_usage 切换空间 {space} 失败（数据库正忙 / database is busy）: {exc}"
        else:
            detail = f"model_usage 切换空间 {space} 失败: {exc}"
        wrapped = sqlite3.OperationalError(detail)
        if "sqlite_errorcode" in exc.__dict__:
            wrapped.sqlite_errorcode = exc.sqlite_errorcode
        if "sqlite_errorname" in exc.__dict__:
            wrapped.sqlite_errorname = exc.sqlite_errorname
        raise wrapped from exc
    if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
        raise OSError(errno.ENOSPC, f"model_usage 切换空间 {space} 失败（磁盘空间不足）: {exc}") from exc
    raise exc


def switch_usage_space(
    owner_root: Path,
    space: str,
    directory: Path,
    *,
    scope_fn: Callable[[dict[str, Any]], tuple[str, ...]],
    identity_fn: Callable[[ThreadModelUsageEvent], dict[str, Any]],
    batch_size: int = _USAGE_IMPORT_BATCH_ROWS,
    _crash_hook: Callable[[str], None] | None = None,
) -> dict[str, int]:
    """首次触碰切换一个用量空间：分批导入旧 JSONL/封存段 + 搬迁 legacy_retirements -> 打标提交 -> 清理旧文件。"""
    if batch_size <= 0:
        raise ValueError("batch_size must be positive")
    family_name = family_name_for_space(space)
    fam_key = _family_cache_key(owner_root, space)

    stems = _scan_legacy_stems(directory)
    retirements = _read_legacy_retirements_from_old_db(directory)
    all_rows: list[_StagedUsageRow] = []
    all_stamps: list[tuple[Path, tuple[Any, ...]]] = []
    for stem in stems:
        stem_rows, stem_stamps = _iter_validated_stem_rows(
            space,
            directory,
            stem,
            scope_fn=scope_fn,
            identity_fn=identity_fn,
        )
        all_rows.extend(stem_rows)
        all_stamps.extend(stem_stamps)

    imported = 0
    already_marked = False
    try:
        # 超过单批上限时先按 batch_size 分批落库（durable=False），最后一批与启用标记同在一个 durable=True 事务内原子封口；
        # 单批以内（含空目录）只开一次 durable=True 事务。
        prefix_end = (
            ((len(all_rows) - 1) // batch_size) * batch_size
            if len(all_rows) > batch_size
            else 0
        )
        for start in range(0, prefix_end, batch_size):
            chunk = all_rows[start : start + batch_size]
            with kept_files.transaction(owner_root, scope="user", durable=False) as conn:
                if kept_files._query_family_enabled_in_db(conn, family_name, "user"):
                    already_marked = True
                    break
                imported += _insert_staged_batch_in_tx(conn, chunk)
            if _crash_hook is not None and start == 0:
                _crash_hook("after_first_batch")

        if not already_marked:
            tail_chunk = all_rows[prefix_end:]
            with kept_files.transaction(owner_root, scope="user", durable=True) as conn:
                if kept_files._query_family_enabled_in_db(conn, family_name, "user"):
                    already_marked = True
                else:
                    for src_path, expected_stamp in all_stamps:
                        if file_stamp(src_path) != expected_stamp:
                            raise DataCorruptionError("model usage source changed during switch")
                    if _scan_legacy_stems(directory) != stems:
                        raise DataCorruptionError("model usage directory changed during switch")
                    if tail_chunk:
                        imported += _insert_staged_batch_in_tx(conn, tail_chunk)
                    for thread_id, legacy_name, status, event_count, verified_at, files_json in retirements:
                        conn.execute(
                            """INSERT OR REPLACE INTO model_usage_legacy_retirements(
                                   space, thread_id, legacy_name, status, event_count, verified_at, files
                               ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                            (space, thread_id, legacy_name, status, event_count, verified_at, files_json),
                        )
                    if _crash_hook is not None:
                        _crash_hook("after_import")
                    conn.execute(
                        """INSERT INTO kept_families(family, enabled, changes)
                           VALUES (?, 1, ?)
                           ON CONFLICT(family) DO UPDATE SET
                               enabled = 1,
                               changes = kept_families.changes + excluded.changes""",
                        (family_name, max(1, len(all_rows) + len(retirements))),
                    )
    except (sqlite3.OperationalError, OSError) as exc:
        _raise_clear_usage_switch_error(space, exc)

    _mark_space_cached(owner_root, space)
    if already_marked:
        if fam_key not in kept_files._CHECKED_LEGACY_FAMILIES:
            reconcile_reappeared_legacy_usage(
                owner_root,
                space,
                directory,
                scope_fn=scope_fn,
                identity_fn=identity_fn,
            )
        return {"imported": 0, "removed": 0}

    if _crash_hook is not None:
        _crash_hook("after_marker")
    if _crash_hook is not None:
        _crash_hook("before_unlink")

    removed = _cleanup_legacy_space_files(directory, stems)
    return {"imported": imported, "removed": removed}


def reconcile_reappeared_legacy_usage(
    owner_root: Path,
    space: str,
    directory: Path,
    *,
    scope_fn: Callable[[dict[str, Any]], tuple[str, ...]],
    identity_fn: Callable[[ThreadModelUsageEvent], dict[str, Any]],
) -> int:
    """已启用标记下每进程最多巡检一次回退/恢复遗留的旧 JSONL：补入缺失事件后清理旧文件。"""
    fam_key = _family_cache_key(owner_root, space)
    kept_files._CHECKED_LEGACY_FAMILIES.add(fam_key)
    if not _has_legacy_usage_artifacts(directory):
        return 0
    stems = _scan_legacy_stems(directory)
    retirements = _read_legacy_retirements_from_old_db(directory)
    stemmed_rows: list[list[_StagedUsageRow]] = []
    for stem in stems:
        rows, _ = _iter_validated_stem_rows(
            space,
            directory,
            stem,
            scope_fn=scope_fn,
            identity_fn=identity_fn,
        )
        if rows:
            stemmed_rows.append(rows)

    added = 0
    family_name = family_name_for_space(space)
    with kept_files.transaction(owner_root, scope="user", durable=True) as conn:
        for rows in stemmed_rows:
            thread_id = rows[0].thread_id
            tail = conn.execute(
                "SELECT byte_offset, raw_line FROM model_usage_events "
                "WHERE space=? AND thread_id=? ORDER BY byte_offset DESC LIMIT 1",
                (space, thread_id),
            ).fetchone()
            if tail is None:
                added += _insert_staged_batch_in_tx(conn, rows)
                continue
            next_offset = int(tail[0]) + len(bytes(tail[1]))
            last_raw = bytes(tail[1])
            for row in rows:
                if row.row_kind != 0:
                    continue
                present = conn.execute(
                    "SELECT raw_line FROM model_usage_events WHERE space=? AND thread_id=? AND event_id=?",
                    (space, thread_id, row.event_id),
                ).fetchone()
                if present is not None:
                    existing_event = ThreadModelUsageEvent.from_dict(json.loads(bytes(present[0])))
                    candidate_event = ThreadModelUsageEvent.from_dict(json.loads(row.raw_line))
                    if identity_fn(existing_event) != identity_fn(candidate_event):
                        raise DataCorruptionError(
                            f"model usage event id reused with different input: {row.event_id}"
                        )
                    continue
                if not last_raw.endswith(b"\n"):
                    fixed = last_raw + b"\n"
                    conn.execute(
                        "UPDATE model_usage_events SET raw_line=? WHERE space=? AND thread_id=? AND byte_offset=?",
                        (fixed, space, thread_id, next_offset - len(last_raw)),
                    )
                    next_offset += 1
                    last_raw = fixed
                conn.execute(
                    """INSERT INTO model_usage_events(
                           space, thread_id, byte_offset, event_id, scope_key, created_at, row_kind, raw_line
                       ) VALUES (?, ?, ?, ?, ?, ?, 0, ?)""",
                    (space, thread_id, next_offset, row.event_id, row.scope_key, row.created_at, row.raw_line),
                )
                next_offset += len(row.raw_line)
                last_raw = row.raw_line
                added += 1
        for thread_id, legacy_name, status, event_count, verified_at, files_json in retirements:
            cursor = conn.execute(
                """INSERT OR IGNORE INTO model_usage_legacy_retirements(
                       space, thread_id, legacy_name, status, event_count, verified_at, files
                   ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (space, thread_id, legacy_name, status, event_count, verified_at, files_json),
            )
            added += cursor.rowcount
        if added:
            kept_files._bump_family_changes_in_tx(conn, family_name)

    _cleanup_legacy_space_files(directory, stems)
    return added


def ensure_space_for_read(
    owner_root: Path,
    space: str,
    directory: Path,
    *,
    scope_fn: Callable[[dict[str, Any]], tuple[str, ...]],
    identity_fn: Callable[[ThreadModelUsageEvent], dict[str, Any]],
) -> str:
    """返回读模式：'db' 读 runtime.db；'empty' 已证实为空无需查库；'legacy' 只读进程未切换读磁盘旧文件。"""
    fam_key = _family_cache_key(owner_root, space)
    if fam_key in kept_files._ENABLED_FAMILIES:
        if kept_files.is_writable_process() and fam_key not in kept_files._CHECKED_LEGACY_FAMILIES:
            reconcile_reappeared_legacy_usage(
                owner_root,
                space,
                directory,
                scope_fn=scope_fn,
                identity_fn=identity_fn,
            )
        return "db"
    if is_space_marked(owner_root, space):
        if kept_files.is_writable_process() and fam_key not in kept_files._CHECKED_LEGACY_FAMILIES:
            reconcile_reappeared_legacy_usage(
                owner_root,
                space,
                directory,
                scope_fn=scope_fn,
                identity_fn=identity_fn,
            )
        return "db"
    if not kept_files.is_writable_process():
        return "legacy"
    if _has_legacy_usage_artifacts(directory):
        switch_usage_space(
            owner_root,
            space,
            directory,
            scope_fn=scope_fn,
            identity_fn=identity_fn,
        )
        return "db"
    return "empty"


def query_thread_revision(owner_root: Path, space: str, thread_id: str) -> tuple[int, ...]:
    fam_key = _family_cache_key(owner_root, space)
    with kept_files._borrow_read_connection(owner_root, "user") as conn:
        if fam_key not in kept_files._ENABLED_FAMILIES and not table_exists(conn, "model_usage_events"):
            return ()
        row = conn.execute(
            """SELECT
                   (SELECT byte_offset FROM model_usage_events
                     WHERE space=? AND thread_id=? ORDER BY byte_offset DESC LIMIT 1),
                   (SELECT byte_offset + length(raw_line) FROM model_usage_events
                     WHERE space=? AND thread_id=? ORDER BY byte_offset DESC LIMIT 1),
                   (SELECT created_at FROM model_usage_events
                     WHERE space=? AND thread_id=? AND row_kind=0 ORDER BY created_at DESC LIMIT 1)""",
            (space, thread_id, space, thread_id, space, thread_id),
        ).fetchone()
    if row is None or row[0] is None or row[1] is None:
        return ()
    return format_usage_revision(int(row[0]), int(row[1]), float(row[2]) if row[2] is not None else None)


def find_existing_event_readonly(
    owner_root: Path,
    space: str,
    thread_id: str,
    event_id: str,
) -> ThreadModelUsageEvent | None:
    fam_key = _family_cache_key(owner_root, space)
    if fam_key not in kept_files._ENABLED_FAMILIES:
        db_path = kept_files.db_path_for_root(owner_root, "user")
        if not os.path.exists(db_path):
            return None
    with kept_files._borrow_read_connection(owner_root, "user") as conn:
        if fam_key not in kept_files._ENABLED_FAMILIES and not table_exists(conn, "model_usage_events"):
            return None
        row = conn.execute(
            "SELECT raw_line FROM model_usage_events WHERE space=? AND thread_id=? AND event_id=? AND row_kind=0",
            (space, thread_id, event_id),
        ).fetchone()
    if row is None:
        return None
    return ThreadModelUsageEvent.from_dict(json.loads(bytes(row[0])))


def append_event_in_db(
    owner_root: Path,
    space: str,
    directory: Path,
    snapshot: ThreadModelUsageEvent,
    *,
    snapshot_request: dict[str, Any] | None,
    scope_fn: Callable[[dict[str, Any]], tuple[str, ...]],
    identity_fn: Callable[[ThreadModelUsageEvent], dict[str, Any]],
    replay_fn: Callable[[ThreadModelUsageEvent, ThreadModelUsageEvent, bool], ThreadModelUsageEvent],
    delta_fn: Callable[[ThreadModelUsageEvent, dict[str, Any] | None, list[dict[str, Any]]], ThreadModelUsageEvent],
) -> ThreadModelUsageEvent:
    fam_key = _family_cache_key(owner_root, space)
    family_name = family_name_for_space(space)
    is_snap = snapshot_request is not None

    db_key = str(kept_files.db_path_for_root(owner_root, "user"))
    in_outer_tx = kept_files._LOCAL.txn_depth.get(db_key, 0) > 0

    if fam_key in kept_files._ENABLED_FAMILIES:
        if kept_files.is_writable_process() and fam_key not in kept_files._CHECKED_LEGACY_FAMILIES:
            reconcile_reappeared_legacy_usage(
                owner_root,
                space,
                directory,
                scope_fn=scope_fn,
                identity_fn=identity_fn,
            )
        if not in_outer_tx:
            replayed = find_existing_event_readonly(owner_root, space, snapshot.thread_id, snapshot.event_id)
            if replayed is not None:
                return replay_fn(replayed, snapshot, is_snap)
    elif is_space_marked(owner_root, space):
        if kept_files.is_writable_process() and fam_key not in kept_files._CHECKED_LEGACY_FAMILIES:
            reconcile_reappeared_legacy_usage(
                owner_root,
                space,
                directory,
                scope_fn=scope_fn,
                identity_fn=identity_fn,
            )
        if not in_outer_tx:
            replayed = find_existing_event_readonly(owner_root, space, snapshot.thread_id, snapshot.event_id)
            if replayed is not None:
                return replay_fn(replayed, snapshot, is_snap)
    elif _has_legacy_usage_artifacts(directory):
        switch_usage_space(
            owner_root,
            space,
            directory,
            scope_fn=scope_fn,
            identity_fn=identity_fn,
        )
        replayed = find_existing_event_readonly(owner_root, space, snapshot.thread_id, snapshot.event_id)
        if replayed is not None:
            return replay_fn(replayed, snapshot, is_snap)

    scope_key = encode_scope_key(scope_fn(snapshot.to_dict()))
    with kept_files.transaction(owner_root, scope="user", durable=True) as conn:
        if fam_key not in kept_files._ENABLED_FAMILIES and not kept_files._query_family_enabled_in_db(
            conn, family_name, "user"
        ):
            if _has_legacy_usage_artifacts(directory):
                # 罕见并发窗口：事务开启前恰好出现旧文件，交由完整切换处理后再写。
                pass_through_needed = True
            else:
                pass_through_needed = False
        else:
            pass_through_needed = False

        if not pass_through_needed:
            corrupt = conn.execute(
                "SELECT 1 FROM model_usage_events WHERE space=? AND thread_id=? AND row_kind>0 LIMIT 1",
                (space, snapshot.thread_id),
            ).fetchone()
            if corrupt is not None:
                raise DataCorruptionError(
                    f"conversation model usage ledger is unreadable: {snapshot.thread_id}; coverage=partial"
                )
            existing_row = conn.execute(
                "SELECT raw_line FROM model_usage_events WHERE space=? AND thread_id=? AND event_id=? AND row_kind=0",
                (space, snapshot.thread_id, snapshot.event_id),
            ).fetchone()
            if existing_row is not None:
                existing_event = ThreadModelUsageEvent.from_dict(json.loads(bytes(existing_row[0])))
                return replay_fn(existing_event, snapshot, is_snap)

            prior: list[dict[str, Any]] = []
            if is_snap:
                for (raw_blob,) in conn.execute(
                    "SELECT raw_line FROM model_usage_events "
                    "WHERE space=? AND thread_id=? AND scope_key=? AND row_kind=0 ORDER BY byte_offset",
                    (space, snapshot.thread_id, scope_key),
                ).fetchall():
                    prev_evt = ThreadModelUsageEvent.from_dict(json.loads(bytes(raw_blob)))
                    prior.append(prev_evt.model_calls)

            committed = delta_fn(snapshot, snapshot_request, prior)
            raw_line = serialize_usage_event_line(committed)
            tail = conn.execute(
                "SELECT byte_offset, raw_line FROM model_usage_events "
                "WHERE space=? AND thread_id=? ORDER BY byte_offset DESC LIMIT 1",
                (space, snapshot.thread_id),
            ).fetchone()
            if tail is None:
                next_offset = 0
            else:
                tail_offset = int(tail[0])
                tail_raw = bytes(tail[1])
                if not tail_raw.endswith(b"\n"):
                    fixed_tail = tail_raw + b"\n"
                    conn.execute(
                        "UPDATE model_usage_events SET raw_line=? WHERE space=? AND thread_id=? AND byte_offset=?",
                        (fixed_tail, space, snapshot.thread_id, tail_offset),
                    )
                    next_offset = tail_offset + len(fixed_tail)
                else:
                    next_offset = tail_offset + len(tail_raw)

            conn.execute(
                """INSERT INTO model_usage_events(
                       space, thread_id, byte_offset, event_id, scope_key, created_at, row_kind, raw_line
                   ) VALUES (?, ?, ?, ?, ?, ?, 0, ?)""",
                (
                    space,
                    committed.thread_id,
                    next_offset,
                    committed.event_id,
                    encode_scope_key(scope_fn(committed.to_dict())),
                    float(committed.created_at),
                    raw_line,
                ),
            )
            kept_files._bump_family_changes_in_tx(conn, family_name)

    if pass_through_needed:
        switch_usage_space(
            owner_root,
            space,
            directory,
            scope_fn=scope_fn,
            identity_fn=identity_fn,
        )
        return append_event_in_db(
            owner_root,
            space,
            directory,
            snapshot,
            snapshot_request=snapshot_request,
            scope_fn=scope_fn,
            identity_fn=identity_fn,
            replay_fn=replay_fn,
            delta_fn=delta_fn,
        )

    _mark_space_cached(owner_root, space)
    return committed


def collect_events_report_from_db(
    owner_root: Path,
    space: str,
    thread_id: str,
    *,
    ledger_path: Path,
    after: int = 0,
    limit: int = 0,
) -> tuple[list[ThreadModelUsageEvent], list[dict[str, Any]]]:
    if type(after) is not int or after < 0:
        raise ValueError("after must be a non-negative logical byte offset")
    events: list[ThreadModelUsageEvent] = []
    errors: list[dict[str, Any]] = []
    fam_key = _family_cache_key(owner_root, space)
    with kept_files._borrow_read_connection(owner_root, "user") as conn:
        if fam_key not in kept_files._ENABLED_FAMILIES and not table_exists(conn, "model_usage_events"):
            if after > 0:
                raise ValueError("model usage cursor exceeds canonical ledger")
            return [], []
        if after > 0:
            tail = conn.execute(
                "SELECT byte_offset + length(raw_line) FROM model_usage_events "
                "WHERE space=? AND thread_id=? ORDER BY byte_offset DESC LIMIT 1",
                (space, thread_id),
            ).fetchone()
            total_bytes = int(tail[0]) if tail is not None else 0
            if after > total_bytes:
                raise ValueError("model usage cursor exceeds canonical ledger")
            if after < total_bytes:
                boundary = conn.execute(
                    "SELECT 1 FROM model_usage_events WHERE space=? AND thread_id=? AND byte_offset=? LIMIT 1",
                    (space, thread_id, after),
                ).fetchone()
                if boundary is None:
                    raise ValueError("model usage cursor is not a complete row boundary")

        cursor = conn.execute(
            "SELECT byte_offset, row_kind, raw_line FROM model_usage_events "
            "WHERE space=? AND thread_id=? AND byte_offset>=? ORDER BY byte_offset",
            (space, thread_id, after),
        )
        try:
            line_no = 0
            while rows := cursor.fetchmany(_USAGE_QUERY_PAGE_ROWS):
                for _offset, row_kind, raw_blob in rows:
                    line_no += 1
                    raw = bytes(raw_blob)
                    if int(row_kind) == -1 or not raw.strip():
                        continue
                    row_dict, err = json_row(
                        raw.decode("utf-8", errors="replace"),
                        context="conversation.model_usage",
                        path=ledger_path,
                        line_number=line_no,
                    )
                    if err is not None:
                        errors.append(err)
                        continue
                    try:
                        event = ThreadModelUsageEvent.from_dict(row_dict)
                        if event.thread_id != thread_id:
                            raise ValueError("thread model usage scope mismatch")
                    except (ValueError, TypeError, KeyError) as exc:
                        errors.append(jsonl_error(exc, "conversation.model_usage", path=ledger_path))
                    else:
                        events.append(event)
                        if limit > 0 and len(events) >= limit:
                            return events, errors
        finally:
            cursor.close()
    return events, errors


def iter_exact_thread_events_from_db(
    owner_root: Path,
    space: str,
    thread_id: str,
) -> Iterator[ThreadModelUsageEvent]:
    with kept_files._borrow_read_connection(owner_root, "user") as conn:
        if not table_exists(conn, "model_usage_events"):
            return
        corrupt = conn.execute(
            "SELECT 1 FROM model_usage_events WHERE space=? AND thread_id=? AND row_kind>0 LIMIT 1",
            (space, thread_id),
        ).fetchone()
        if corrupt is not None:
            raise DataCorruptionError(
                f"conversation model usage ledger is unreadable: {thread_id}; coverage=partial"
            )
        cursor = conn.execute(
            "SELECT raw_line FROM model_usage_events "
            "WHERE space=? AND thread_id=? AND row_kind=0 ORDER BY byte_offset",
            (space, thread_id),
        )
        try:
            while True:
                batch = cursor.fetchmany(_USAGE_QUERY_PAGE_ROWS)
                if not batch:
                    break
                for (raw_blob,) in batch:
                    try:
                        event = ThreadModelUsageEvent.from_dict(json.loads(bytes(raw_blob)))
                    except (UnicodeDecodeError, ValueError, TypeError, KeyError) as exc:
                        raise DataCorruptionError(
                            f"conversation model usage ledger is unreadable: {thread_id}; coverage=partial"
                        ) from exc
                    if event.thread_id != thread_id:
                        raise DataCorruptionError(
                            f"conversation model usage ledger is unreadable: {thread_id}; coverage=partial"
                        )
                    yield event
        finally:
            cursor.close()


def iter_owner_events_from_db(owner_root: Path) -> Iterator[ThreadModelUsageEvent]:
    """跨同一 owner 的全部会话空间汇总读取 model_usage_events。"""
    with kept_files._borrow_read_connection(owner_root, "user") as conn:
        if not table_exists(conn, "model_usage_events"):
            return
        corrupt = conn.execute(
            "SELECT thread_id FROM model_usage_events WHERE row_kind>0 LIMIT 1"
        ).fetchone()
        if corrupt is not None:
            raise DataCorruptionError(
                f"conversation model usage ledger is unreadable: {corrupt[0]}; coverage=partial"
            )
        cursor = conn.execute(
            "SELECT thread_id, raw_line FROM model_usage_events "
            "WHERE row_kind=0 ORDER BY space, thread_id, byte_offset"
        )
        try:
            while True:
                batch = cursor.fetchmany(_USAGE_QUERY_PAGE_ROWS)
                if not batch:
                    break
                for expected_tid, raw_blob in batch:
                    try:
                        event = ThreadModelUsageEvent.from_dict(json.loads(bytes(raw_blob)))
                    except (UnicodeDecodeError, ValueError, TypeError, KeyError) as exc:
                        raise DataCorruptionError(
                            f"conversation model usage ledger is unreadable: {expected_tid}; coverage=partial"
                        ) from exc
                    if event.thread_id != str(expected_tid):
                        raise DataCorruptionError(
                            f"conversation model usage ledger is unreadable: {expected_tid}; coverage=partial"
                        )
                    yield event
        finally:
            cursor.close()


def _stream_window_events_from_db(
    owner_root: Path,
    space: str,
    thread_id: str,
    *,
    since: float,
    until: float,
    limit: int,
) -> Iterator[ThreadModelUsageEvent]:
    with kept_files._borrow_read_connection(owner_root, "user") as conn:
        if not table_exists(conn, "model_usage_events"):
            return
        cursor = conn.execute(
            "SELECT raw_line FROM model_usage_events "
            "WHERE space=? AND thread_id=? AND row_kind=0 AND created_at>=? AND created_at<? "
            "ORDER BY created_at, event_id",
            (space, thread_id, since, until),
        )
        try:
            while True:
                batch = cursor.fetchmany(limit)
                if not batch:
                    break
                for (raw_blob,) in batch:
                    try:
                        event = ThreadModelUsageEvent.from_dict(json.loads(bytes(raw_blob)))
                    except (UnicodeDecodeError, ValueError, TypeError, KeyError) as exc:
                        raise DataCorruptionError("model usage indexed row is unreadable") from exc
                    if event.thread_id != thread_id:
                        raise DataCorruptionError("model usage indexed row identity mismatch")
                    yield event
        finally:
            cursor.close()


def iter_window_events_from_db(
    owner_root: Path,
    space: str,
    thread_id: str,
    *,
    since: float,
    until: float,
    limit: int = 128,
) -> Iterator[ThreadModelUsageEvent]:
    if type(limit) is not int or not 0 < limit <= 128 or until < since:
        raise ValueError("invalid model usage window")
    with kept_files._borrow_read_connection(owner_root, "user") as conn:
        if table_exists(conn, "model_usage_events"):
            corrupt = conn.execute(
                "SELECT 1 FROM model_usage_events WHERE space=? AND thread_id=? AND row_kind>0 LIMIT 1",
                (space, thread_id),
            ).fetchone()
            if corrupt is not None:
                raise DataCorruptionError("model usage time index incomplete; coverage=unknown")
    return _stream_window_events_from_db(
        owner_root,
        space,
        thread_id,
        since=since,
        until=until,
        limit=limit,
    )


class RuntimeUsageWindowPlan:
    """基于 model_usage_events 单表索引的时间窗会话定位计划。"""

    def __init__(self, owner_root: Path, space: str, since: float, until: float) -> None:
        self.owner_root = owner_root
        self.space = space
        self.since = since
        self.until = until

    def rows(self) -> Iterator[tuple[str, tuple[int, ...]]]:
        with kept_files._borrow_read_connection(self.owner_root, "user") as conn:
            if not table_exists(conn, "model_usage_events"):
                return
            corrupt = conn.execute(
                "SELECT 1 FROM model_usage_events WHERE space=? AND row_kind>0 LIMIT 1",
                (self.space,),
            ).fetchone()
            if corrupt is not None:
                raise ValueError("usage source index incomplete; coverage=unknown")
            cursor = conn.execute(
                """SELECT thread_id,
                          MAX(byte_offset),
                          MAX(byte_offset + length(raw_line)),
                          MAX(CASE WHEN row_kind=0 THEN created_at END),
                          MIN(CASE WHEN row_kind=0 THEN created_at END)
                     FROM model_usage_events
                    WHERE space=?
                    GROUP BY thread_id
                   HAVING MAX(CASE WHEN row_kind=0 THEN created_at END) >= ?
                      AND MIN(CASE WHEN row_kind=0 THEN created_at END) < ?
                    ORDER BY MAX(CASE WHEN row_kind=0 THEN created_at END), thread_id""",
                (self.space, self.since, self.until),
            )
            try:
                while True:
                    batch = cursor.fetchmany(_USAGE_QUERY_PAGE_ROWS)
                    if not batch:
                        break
                    for tid, last_off, total_bytes, max_ts, _min_ts in batch:
                        yield (
                            str(tid),
                            format_usage_revision(
                                int(last_off),
                                int(total_bytes),
                                float(max_ts) if max_ts is not None else None,
                            ),
                        )
            finally:
                cursor.close()


def build_window_plan_from_db(
    owner_root: Path,
    space: str,
    *,
    since: float,
    until: float,
) -> RuntimeUsageWindowPlan:
    with kept_files._borrow_read_connection(owner_root, "user") as conn:
        if table_exists(conn, "model_usage_events"):
            corrupt = conn.execute(
                "SELECT 1 FROM model_usage_events WHERE space=? AND row_kind>0 LIMIT 1",
                (space,),
            ).fetchone()
            if corrupt is not None:
                raise ValueError("usage source index incomplete; coverage=unknown")
    return RuntimeUsageWindowPlan(owner_root, space, since, until)


class UsageIndex:
    """供 retention_apply 会话过期回收清理单个会话在 runtime.db 中的 model_usage_events 行。"""

    def __init__(self, path: Path, thread_id: str) -> None:
        self.source = Path(path)
        self.thread_id = thread_id
        self.legacy_path = self.source.parent / f".{self.source.stem}{_LEGACY_THREAD_USAGE_SUFFIX}"
        resolved = resolve_usage_space(self.source.parent)
        if resolved is not None:
            self._owner_root: Path | None = resolved[0]
            self._space: str | None = resolved[1]
            self.path = kept_files.db_path_for_root(resolved[0], "user")
        else:
            self._owner_root = None
            self._space = None
            self.path = self.source.parent / _LEGACY_OWNER_USAGE_DB

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection | None]:
        if self._owner_root is None:
            yield None
            return
        with kept_files.transaction(self._owner_root, scope="user", durable=True) as conn:
            yield conn

    def drop_thread_projection(self, conn: sqlite3.Connection | None) -> None:
        if conn is None or self._owner_root is None or self._space is None:
            return
        if table_exists(conn, "model_usage_events"):
            cursor = conn.execute(
                "DELETE FROM model_usage_events WHERE space=? AND thread_id=?",
                (self._space, self.thread_id),
            )
            if cursor.rowcount:
                kept_files._bump_family_changes_in_tx(conn, family_name_for_space(self._space))
