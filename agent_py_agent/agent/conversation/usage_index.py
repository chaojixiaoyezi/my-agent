"""Owner runtime.db 中的单表模型用量账本、首次切换分批导入与会话回收适配。

一次模型调用结算对应 model_usage_events 的一行（原 JSONL 行字节 + 空间 + 会话 + 偏移 + 时间 + 去重键 + 范围键）。
写用量、幂等去重、累计快照增量、会话汇总、跨会话时间窗查询全部在同一张表上完成；
O11 的 legacy_retirements 六列状态一并迁入 model_usage_legacy_retirements，旧投影库与来源抽水库不再保留。
"""
from __future__ import annotations

import errno
import hashlib
import io
import json
import math
import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Any

from ..runtime_errors import DataCorruptionError
from ..user_space import kept_files
from ..user_space.kept_file_families import extract_user_owner_root
from .models import ThreadModelUsageEvent
from .store_io import json_row, jsonl_error, safe_file_stem
from .thread_ledger_segments import (
    _validate_entry,
    archive_dir_for,
    file_stamp,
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
    return kept_files.is_name_marked(owner_root, family_name_for_space(space))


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


def _legacy_source_names(directory: Path):
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if not entry.name.startswith(".") and entry.name.endswith(".jsonl"):
                    yield entry.name[:-6], entry.is_file(follow_symlinks=False)
    except FileNotFoundError:  # absent: no legacy hot ledger directory
        pass
    archive_root = directory / "archive"
    if archive_root.is_symlink():
        raise DataCorruptionError("thread ledger archive must be a real directory")
    try:
        with os.scandir(archive_root) as entries:
            for entry in entries:
                if not entry.name.startswith("."):
                    yield entry.name, entry.is_dir(follow_symlinks=False)
    except FileNotFoundError:  # absent: no sealed ledger directory
        pass


def _scan_legacy_stems(directory: Path) -> list[str]:
    stems = set()
    for stem, regular in _legacy_source_names(directory):
        if not regular:
            raise LegacyUsageConflict("invalid_source_type", stem)
        stems.add(stem)
    return sorted(stems)


class LegacyUsageConflict(DataCorruptionError):
    def __init__(self, reason: str, source: str, count: int = 1):
        self.reason, self.count = reason, count
        super().__init__(f"{reason}: source={source} count={count}; coverage=partial")


def _older_retirements(directory: Path, older: kept_files.OlderFiles):
    old_db = directory / _LEGACY_OWNER_USAGE_DB
    try:
        if file_stamp(old_db) is None:
            return
        with older.database(old_db, timeout=0.0) as old:
            if old is None:
                return
            tables = {name for (name,) in old.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            unknown = tables - {"meta", "thread_meta", "events", "archives", "totals", "active_totals", "carried_totals",
                                "diagnostics", "active_diagnostics", "carried_diagnostics", "legacy_retirements"}
            if unknown or "legacy_retirements" not in tables:
                raise LegacyUsageConflict("unrecognized_legacy_database", old_db.name, len(unknown) or 1)
            yield from old.execute(
                "SELECT thread_id, legacy_name, status, event_count, verified_at, files FROM legacy_retirements"
            )
    except (sqlite3.Error, OSError) as exc:
        raise LegacyUsageConflict("unreadable_legacy_database", old_db.name) from exc


def _adopt_retirements(conn, space: str, directory: Path, older: kept_files.OlderFiles) -> None:
    for row in _older_retirements(directory, older):
        current = conn.execute(
            "SELECT thread_id,legacy_name,status,event_count,verified_at,files "
            "FROM model_usage_legacy_retirements WHERE space=? AND thread_id=?", (space, row[0])
        ).fetchone()
        if current is None:
            conn.execute("INSERT INTO model_usage_legacy_retirements VALUES (?,?,?,?,?,?,?)", (space, *row))
        elif tuple(current) != tuple(row):
            raise LegacyUsageConflict("retirement_conflict", str(row[0]))


def _older_segments(archive: Path, older: kept_files.OlderFiles) -> list:
    path = archive / "manifest.json"
    if file_stamp(path) is None:
        raise LegacyUsageConflict("missing_manifest", archive.name)
    raw = older.read(path)
    if raw is None:
        raise LegacyUsageConflict("unreadable_manifest", archive.name)
    try:
        manifest = json.loads(raw)
        if (not isinstance(manifest, dict) or manifest.get("schema") != "thread_ledger_segments.v1"
                or manifest.get("coverage") != "complete" or manifest.get("pending") is not None
                or not isinstance(manifest.get("segments"), list)):
            raise ValueError("incomplete manifest")
        for seq, entry in enumerate(manifest["segments"], 1):
            _validate_entry(entry, seq - 1)
            if entry["seq"] != seq:
                raise ValueError("missing segment")
    except (UnicodeError, ValueError, KeyError, TypeError) as exc:
        raise LegacyUsageConflict("unreadable_manifest", archive.name) from exc
    listed = {entry["file"] for entry in manifest["segments"]}
    understood = {"manifest.json", "manifest.json.lock", *listed, *(name + ".lock" for name in listed)}
    with os.scandir(archive) as entries:
        extra = sum(entry.name not in understood for entry in entries)
    if extra:
        raise LegacyUsageConflict("unlisted_archive_files", archive.name, extra)
    return [(archive / entry["file"], entry) for entry in manifest["segments"]]


def _iter_validated_stem_rows(
    space: str,
    directory: Path,
    stem: str,
    older: kept_files.OlderFiles,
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
        segments = _older_segments(arch_dir, older)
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
        body = older.read(src_path)
        if body is None:
            raise LegacyUsageConflict("unreadable_file", src_path.name)
        with io.BytesIO(body) as handle:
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
                    pending_raw_rows.append((row_offset, -1 if seg_entry is not None else 1, raw, None))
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
                    event_id=f"__corrupt__:{row_offset}:{hashlib.sha256(raw).hexdigest()}",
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
            raise LegacyUsageConflict("offset_conflict", row.thread_id)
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
        if row.row_kind == 0:
            _project_event(conn, row.space, row.scope_key, ThreadModelUsageEvent.from_dict(json.loads(row.raw_line)), row.byte_offset)
        inserted += cursor.rowcount
    return inserted


def _rmdir_if_empty(directory: Path) -> None:
    try:
        directory.rmdir()
    except FileNotFoundError:  # absent: directory already removed
        pass
    except OSError as exc:
        if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST, errno.EBUSY, errno.ENOENT):
            raise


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
    limit: int | None = None,
    deadline: float | None = None,
) -> dict[str, int]:
    """使用同一事务保存权威原账和标记，提交后只收走确认接手的文件。"""
    if batch_size <= 0:
        raise ValueError("batch_size must be positive")
    result = {"imported": 0, "removed": 0, "sources_examined": 0}
    retry = False
    unsettled: list[str] = []
    installed = False

    def record_issue(conn, stem, reason, count):
        nonlocal retry
        retry = True
        conn.execute(
            "INSERT INTO model_usage_source_issues VALUES (?,?,?,?) "
            "ON CONFLICT(space,stem,reason) DO UPDATE SET source_count=excluded.source_count",
            (space, stem, reason, count),
        )

    def adopt_stem(conn, stem, parent):
        nonlocal retry
        observed = kept_files.OlderFiles()
        try:
            rows, stamps = _iter_validated_stem_rows(
                space, directory, stem, observed, scope_fn=scope_fn, identity_fn=identity_fn
            )
            for path, stamp in stamps:
                if file_stamp(path) != stamp:
                    raise LegacyUsageConflict("source_changed", stem)
        except (DataCorruptionError, OSError) as exc:
            if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                raise
            reason, count = (exc.reason, exc.count) if isinstance(exc, LegacyUsageConflict) else (type(exc).__name__, 1)
            record_issue(conn, stem, reason, count)
            return
        if rows:
            conn.execute("SAVEPOINT usage_stem")
            try:
                added = _merge_legacy_rows(conn, rows, batch_size, _crash_hook)
            except DataCorruptionError as exc:
                conn.execute("ROLLBACK TO usage_stem")
                conn.execute("RELEASE usage_stem")
                reason, count = (exc.reason, exc.count) if isinstance(exc, LegacyUsageConflict) else (type(exc).__name__, 1)
                record_issue(conn, stem, reason, count)
                return
            conn.execute("RELEASE usage_stem")
            result["imported"] += added
        archive = archive_dir_for(directory / f"{stem}.jsonl")
        def retire_observed():
            nonlocal retry
            if observed.retire():
                result["removed"] += len(stamps)
                _rmdir_if_empty(archive)
            else:
                retry = True
                unsettled.append(stem)
        parent.afterwards(retire_observed)

    def install(conn, first, older):
        nonlocal retry, installed
        installed = True
        names = {}
        for stem, regular in _legacy_source_names(directory):
            names[stem] = names.get(stem, True) and regular
        stems = sorted(names)
        if limit is not None:
            failures = {r[0] for r in conn.execute(
                "SELECT stem FROM model_usage_source_issues WHERE space=? AND reason!='pending_adoption'", (space,)
            )}
            stems.sort(key=lambda stem: stem in failures)
        for pos, stem in enumerate(stems):
            if (limit is not None and pos >= limit) or (deadline is not None and monotonic() >= deadline):
                retry = True
                conn.executemany(
                    "INSERT OR IGNORE INTO model_usage_source_issues VALUES(?,?,'pending_adoption',1)",
                    ((space, pending) for pending in stems[pos:]),
                )
                break
            conn.execute("DELETE FROM model_usage_source_issues WHERE space=? AND stem=?", (space, stem))
            if names[stem]:
                adopt_stem(conn, stem, older)
            else:
                record_issue(conn, stem, "invalid_source_type", 1)
            result["sources_examined"] += 1
        sources = directory.parent / f".{directory.name}_sources"
        conn.execute("DELETE FROM model_usage_source_issues WHERE space=? AND stem=''", (space,))
        link = sources.is_symlink()
        if link:
            record_issue(conn, "", "unreadable_source_directory", 1)
        for name in (() if link else ("pending", "quarantine")):
            folder = sources / name
            if not folder.exists():
                continue
            if folder.is_symlink() or not folder.is_dir():
                record_issue(conn, "", name, 1)
                continue
            with os.scandir(folder) as entries:
                count = sum(1 for _ in entries)
            if count:
                record_issue(conn, "", name, count)
        database = kept_files.OlderFiles()
        conn.execute("SAVEPOINT usage_retirements")
        try:
            _adopt_retirements(conn, space, directory, database)
        except LegacyUsageConflict as exc:
            conn.execute("ROLLBACK TO usage_retirements")
            record_issue(conn, "", exc.reason, exc.count)
        else:
            def retire_database():
                nonlocal retry
                if not database.retire():
                    retry = True
                    unsettled.append("")
            older.afterwards(retire_database)
        conn.execute("RELEASE usage_retirements")
        older.afterwards(lambda: _rmdir_if_empty(directory / "archive"))
        if _crash_hook is not None:
            _crash_hook("after_import")
            kept_files.after_commit(owner_root, lambda: _crash_hook("after_marker"), scope="user")
            kept_files.after_commit(owner_root, lambda: _crash_hook("before_unlink"), scope="user")
    try:
        kept_files.adopt_tables(
            owner_root, family_name_for_space(space), found=lambda: _has_legacy_usage_artifacts(directory),
            install=install, scope="user", for_write=True,
        )
    except (sqlite3.OperationalError, OSError) as exc:
        _raise_clear_usage_switch_error(space, exc)
    def publish_coverage():
        if retry:
            kept_files._CHECKED_LEGACY_FAMILIES.discard(_family_cache_key(owner_root, space))
        if unsettled:
            with kept_files.transaction(owner_root, scope="user") as conn:
                for stem in unsettled:
                    record_issue(conn, stem, "source_changed", 1)
                kept_files._bump_family_changes_in_tx(conn, family_name_for_space(space))
    if installed:
        kept_files.after_commit(owner_root, publish_coverage, scope="user")
    return result


def _merge_legacy_rows(conn, rows, batch_size, hook):
    space, thread_id = rows[0].space, rows[0].thread_id
    _prepare_thread_totals(conn, space, thread_id)
    tail = conn.execute(
        "SELECT byte_offset,raw_line FROM model_usage_events WHERE space=? AND thread_id=? "
        "ORDER BY byte_offset DESC LIMIT 1", (space, thread_id),
    ).fetchone()
    inserted = 0
    if tail is None:
        for start in range(0, len(rows), batch_size):
            inserted += _insert_staged_batch_in_tx(conn, rows[start:start + batch_size])
            if hook is not None and start == 0:
                hook("after_first_batch")
        return inserted
    offset = tail[0] + len(tail[1])
    previous = bytes(tail[1])
    for row in rows:
        existing = conn.execute(
            "SELECT raw_line FROM model_usage_events WHERE space=? AND thread_id=? AND event_id=?",
            (space, thread_id, row.event_id),
        ).fetchone()
        if existing is not None:
            if bytes(existing[0]) != row.raw_line:
                raise LegacyUsageConflict("event_conflict", thread_id)
            continue
        if row.row_kind == 1:
            previous_bad = conn.execute(
                "SELECT event_id,raw_line FROM model_usage_events WHERE space=? AND thread_id=? AND byte_offset=? "
                "AND row_kind IN(-1,1)", (space, thread_id, row.byte_offset)
            ).fetchone()
            if (previous_bad is not None and bytes(previous_bad[1]) == row.raw_line
                    and previous_bad[0] in (f"__blank__:{row.byte_offset}", f"__corrupt__:{row.byte_offset}")):
                conn.execute(
                    "UPDATE model_usage_events SET event_id=?,row_kind=1 WHERE space=? AND thread_id=? AND byte_offset=?",
                    (row.event_id, space, thread_id, row.byte_offset),
                )
                continue
        if not previous.endswith(b"\n"):
            raise LegacyUsageConflict("unterminated_existing_tail", thread_id)
        conn.execute(
            "INSERT INTO model_usage_events VALUES (?,?,?,?,?,?,?,?)",
            (space, thread_id, offset, row.event_id, row.scope_key, row.created_at, row.row_kind, row.raw_line),
        )
        if row.row_kind == 0:
            _project_event(conn, space, row.scope_key, ThreadModelUsageEvent.from_dict(json.loads(row.raw_line)), offset)
        previous, offset = row.raw_line, offset + len(row.raw_line)
        inserted += 1
    return inserted


def reconcile_reappeared_legacy_usage(owner_root, space, directory, *, scope_fn, identity_fn) -> int:
    return switch_usage_space(
        owner_root, space, directory, scope_fn=scope_fn, identity_fn=identity_fn,
    )["imported"]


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


def _require_thread_source(conn, space: str, thread_id: str) -> None:
    if not table_exists(conn, "model_usage_source_issues"):
        return
    row = conn.execute(
        "SELECT reason,source_count FROM model_usage_source_issues WHERE space=? AND stem=? LIMIT 1",
        (space, safe_file_stem(thread_id)),
    ).fetchone()
    if row is not None:
        raise LegacyUsageConflict(str(row[0]), thread_id, int(row[1]))


def usage_coverage(conn, space: str) -> list[dict[str, Any]]:
    errors = []
    if table_exists(conn, "model_usage_source_issues"):
        errors.extend({"source": stem, "code": reason, "count": count} for stem, reason, count in conn.execute(
            "SELECT stem,reason,source_count FROM model_usage_source_issues WHERE space=? ORDER BY stem,reason", (space,)
        ))
    if table_exists(conn, "model_usage_events"):
        errors.extend({"source": tid, "code": "malformed_hot_rows", "count": count} for tid, count in conn.execute(
            "SELECT thread_id,count(*) FROM model_usage_events WHERE space=? AND row_kind>0 GROUP BY thread_id", (space,)
        ))
    return errors


def _project_event(conn, space, scope, event, offset):
    from .store_usage import (
        _PURPOSES,
        _accumulate_usage_summary,
        _display_purpose_key,
        _purpose_rows,
        _sum_model_call_summaries,
        _usage_summary_state,
    )
    for key in ("", scope):
        row = conn.execute(
            "SELECT state FROM model_usage_totals WHERE space=? AND thread_id=? AND scope_key=?",
            (space, event.thread_id, key),
        ).fetchone()
        if key:
            calls = [json.loads(row[0]), event.model_calls] if row is not None else [event.model_calls]
            state = _sum_model_call_summaries(calls, count_unknown=False)
        else:
            state = json.loads(row[0]) if row is not None else {**_usage_summary_state(), "unknown": {}}
            _accumulate_usage_summary(state, event)
            for purpose in _purpose_rows(event.model_calls):
                if purpose not in _PURPOSES:
                    name = _display_purpose_key(purpose)
                    state["unknown"][name] = state["unknown"].get(name, 0) + 1
        conn.execute(
            "INSERT INTO model_usage_totals VALUES(?,?,?,?,?) ON CONFLICT(space,thread_id,scope_key) "
            "DO UPDATE SET last_offset=excluded.last_offset, state=excluded.state",
            (space, event.thread_id, key, offset, json.dumps(state, ensure_ascii=False, separators=(",", ":"))),
        )


def _total_position(conn, space, thread_id):
    return conn.execute(
        "SELECT (SELECT byte_offset FROM model_usage_events WHERE space=? AND thread_id=? AND row_kind=0 "
        "ORDER BY byte_offset DESC LIMIT 1), last_offset, state FROM (SELECT 1) AS anchor LEFT JOIN model_usage_totals "
        "ON space=? AND thread_id=? AND scope_key=''", (space, thread_id, space, thread_id),
    ).fetchone()


def _prepare_thread_totals(conn, space, thread_id):
    tail, offset, _ = _total_position(conn, space, thread_id)
    if tail == offset:
        return
    # 旧版本已把原账搬入库、却还没有本版累计；每个会话第一次写入时从原账建立。
    conn.execute("DELETE FROM model_usage_totals WHERE space=? AND thread_id=?", (space, thread_id))
    for offset, scope, raw in conn.execute(
        "SELECT byte_offset,scope_key,raw_line FROM model_usage_events WHERE space=? AND thread_id=? AND row_kind=0 "
        "ORDER BY byte_offset", (space, thread_id),
    ):
        event = ThreadModelUsageEvent.from_dict(json.loads(bytes(raw)))
        if event.thread_id != thread_id:
            raise LegacyUsageConflict("thread_identity_mismatch", thread_id)
        _project_event(conn, space, scope, event, offset)


def read_thread_total(owner, space, thread_id):
    from .store_usage import _usage_summary_state
    with kept_files._borrow_read_connection(owner, "user") as conn:
        _require_thread_source(conn, space, thread_id)
        if not table_exists(conn, "model_usage_totals"):
            return None  # Only the old reader's exact path can serve a read-only pre-upgrade database.
        corrupt = conn.execute(
            "SELECT 1 FROM model_usage_events WHERE space=? AND thread_id=? AND row_kind>0 LIMIT 1", (space, thread_id)
        ).fetchone()
        if corrupt is not None:
            raise LegacyUsageConflict("malformed_hot_rows", thread_id)
        tail, offset, state = _total_position(conn, space, thread_id)
        if tail == offset:
            return json.loads(state) if state is not None else {**_usage_summary_state(), "unknown": {}}
    if not kept_files.is_writable_process():
        return None
    with kept_files.transaction(owner, scope="user") as conn:
        _prepare_thread_totals(conn, space, thread_id)
        _, _, state = _total_position(conn, space, thread_id)
        return json.loads(state) if state is not None else {**_usage_summary_state(), "unknown": {}}


def query_thread_revision(owner_root: Path, space: str, thread_id: str) -> tuple[int, ...]:
    fam_key = _family_cache_key(owner_root, space)
    with kept_files._borrow_read_connection(owner_root, "user") as conn:
        _require_thread_source(conn, space, thread_id)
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
        _require_thread_source(conn, space, thread_id)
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
    family_name = family_name_for_space(space)
    is_snap = snapshot_request is not None
    checked = _family_cache_key(owner_root, space) in kept_files._CHECKED_LEGACY_FAMILIES
    if checked and kept_files.open_transaction(kept_files.db_path_for_root(owner_root, "user")) is None:
        replayed = find_existing_event_readonly(owner_root, space, snapshot.thread_id, snapshot.event_id)
        if replayed is not None:
            return replay_fn(replayed, snapshot, is_snap)
    scope_key = encode_scope_key(scope_fn(snapshot.to_dict()))
    with kept_files.transaction(owner_root, scope="user", durable=True) as conn:
        if not checked:
            switch_usage_space(owner_root, space, directory, scope_fn=scope_fn, identity_fn=identity_fn)
        _require_thread_source(conn, space, snapshot.thread_id)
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

        _prepare_thread_totals(conn, space, snapshot.thread_id)
        prior = []
        if is_snap:
            row = conn.execute(
                "SELECT state FROM model_usage_totals WHERE space=? AND thread_id=? AND scope_key=?",
                (space, snapshot.thread_id, scope_key),
            ).fetchone()
            if row is not None:
                prior.append(json.loads(row[0]))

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
        _project_event(conn, space, scope_key, committed, next_offset)
        kept_files._bump_family_changes_in_tx(conn, family_name)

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
        try:
            _require_thread_source(conn, space, thread_id)
        except LegacyUsageConflict as exc:
            errors.append({"coverage": "partial", "code": exc.reason, "count": exc.count})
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
                    if int(row_kind) == -1:
                        continue
                    if int(row_kind) == 1 and not raw.strip():
                        errors.append(jsonl_error(ValueError("blank model usage row"), "conversation.model_usage", path=ledger_path))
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
        _require_thread_source(conn, space, thread_id)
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
        _require_thread_source(conn, space, thread_id)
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


class UsageSourceChanged(ValueError):
    """已建计划的来源在读取前或读取过程中发生了变化。"""


def _usage_generation(conn: sqlite3.Connection, space: str) -> int:
    row = conn.execute(
        "SELECT changes FROM kept_families WHERE family=? AND enabled=1", (family_name_for_space(space),)
    ).fetchone()
    if row is None:
        raise UsageSourceChanged("usage source index changed; coverage=unknown")
    return int(row[0])


class RuntimeUsageWindowPlan:
    """基于 model_usage_events 单表索引的时间窗会话定位计划。"""

    def __init__(self, owner_root: Path, space: str, since: float, until: float, generation: int) -> None:
        self.owner_root = owner_root
        self.space = space
        self.since = since
        self.until = until
        self.generation = generation

    def rows(self) -> Iterator[tuple[str, tuple[int, ...]]]:
        with kept_files._borrow_read_connection(self.owner_root, "user") as conn:
            if _usage_generation(conn, self.space) != self.generation:
                raise UsageSourceChanged("usage source index changed; coverage=unknown")
            corrupt = conn.execute(
                "SELECT 1 FROM model_usage_events WHERE space=? AND row_kind>0 LIMIT 1",
                (self.space,),
            ).fetchone()
            if corrupt is not None:
                raise ValueError("usage source index incomplete; coverage=unknown")
            cursor = conn.execute(
                """WITH matching AS (
                       SELECT DISTINCT thread_id FROM model_usage_events INDEXED BY idx_model_usage_events_space_time
                       WHERE space=? AND row_kind=0
                       AND created_at>=? AND created_at<?
                   ) SELECT m.thread_id,t.byte_offset,t.byte_offset+length(t.raw_line),
                       (SELECT max(e.created_at) FROM model_usage_events e
                        WHERE e.space=? AND e.thread_id=m.thread_id AND e.row_kind=0) AS last_time
                     FROM matching m JOIN model_usage_events t
                       ON t.space=? AND t.thread_id=m.thread_id AND t.byte_offset=(
                           SELECT max(e.byte_offset) FROM model_usage_events e WHERE e.space=t.space AND e.thread_id=m.thread_id
                       ) ORDER BY last_time,m.thread_id""",
                (self.space, self.since, self.until, self.space, self.space),
            )
            try:
                while True:
                    batch = cursor.fetchmany(_USAGE_QUERY_PAGE_ROWS)
                    if not batch:
                        break
                    for tid, last_off, total_bytes, max_ts in batch:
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
            if _usage_generation(conn, self.space) != self.generation:
                raise UsageSourceChanged("usage source index changed; coverage=unknown")


class EmptyUsageWindowPlan:
    def __init__(self, owner: Path, space: str, directory: Path):
        self.owner, self.space, self.directory = owner, space, directory

    def rows(self):
        if is_space_marked(self.owner, self.space) or _has_legacy_usage_artifacts(self.directory):
            raise UsageSourceChanged("usage source index changed; coverage=unknown")
        return iter(())


def build_window_plan_from_db(
    owner_root: Path,
    space: str,
    *,
    since: float,
    until: float,
) -> RuntimeUsageWindowPlan:
    with kept_files._borrow_read_connection(owner_root, "user") as conn:
        if usage_coverage(conn, space):
            raise ValueError("usage source index incomplete; coverage=unknown")
        generation = _usage_generation(conn, space)
    return RuntimeUsageWindowPlan(owner_root, space, since, until, generation)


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
