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
import stat
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from functools import partial
from itertools import batched, chain, islice
from pathlib import Path
from typing import Any, NamedTuple

from ..common import step_looks
from ..common.packed_body import pack, size_sql, unpack
from ..io.sqlite_connection import main_table_exists as table_exists
from ..io.sqlite_connection import sqlite_error_details
from ..runtime_db.schema import RuntimeWriteFence, one_read_snapshot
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
_LINE_SIZE_SQL = size_sql("raw_line")
_LEGACY_OWNER_USAGE_DB = ".owner-usage-index.sqlite3"
_LEGACY_THREAD_USAGE_SUFFIX = "-usage.sqlite3"

# measured: 2026-12-23，多段用量账本每批导入 256 行时，Python 进程的常驻内存增量小于 4 MiB。
_USAGE_IMPORT_BATCH_ROWS = 256
# measured: 2026-12-23，用量查询每页取 128 行时，每页的行对象小于 128 KiB，不必一次载入整个线程的记录。
_USAGE_QUERY_PAGE_ROWS = 128
# 旧账本不超过这么多份就一次接完；更多的只接眼前这个会话的，其余由后台一批这么多份地接。
_USAGE_BATCH_LEDGERS_COUNT = 128  # measured: 12-26 真实主账号每份平均二十行，一批占着他的库约 0.2 秒
# 接旧账本时一叠的份数：一叠交给一个读者去读、核对、算累计。
_USAGE_PILE_LEDGERS_COUNT = 4  # measured: 12-26 真实主账号每份约 5 毫秒，几乎全是计算；一批 128 份分成 32 叠，八个读者才都有活
# 算累计时一次加这么多行。
_USAGE_TOTALS_ROWS_COUNT = 256  # measured: 12-26 一行一加，每次都把整份累计重算一遍，58 万行要 200 多秒 CPU；一次加 256 行只剩零头
# measured: 2026-12-23 用量 JSONL 单行读取上限（1 MiB + 1 字节），与历史单行规范 JSONL 损坏检测边界对齐
_MAX_USAGE_ROW_READ_BYTES = 1048577
# measured: 2026-12-23 合法用量 JSONL 单行最大长度（1 MiB），防止损坏文件引起无界内存分配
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
    stored: bytes
    event: ThreadModelUsageEvent | None


class _OlderLedger(NamedTuple):
    """读好、核对过、压好、累计也算好，还没写进库的一份旧账本；fault 是没读懂的原因。"""

    stem: str
    seen: kept_files.OlderFiles
    rows: list[_StagedUsageRow]
    totals: list[tuple[str, int, bytes]]
    stamps: list[tuple[Path, tuple[Any, ...]]]
    fault: Exception | None = None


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
        if (sqlite_error_details(exc).get("category") in {"busy", "locked"}
                or isinstance(exc, OSError) and exc.errno == errno.EAGAIN):
            raise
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
                    stored=pack(raw),
                    event=event,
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
                    stored=pack(raw),
                    event=None,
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
                    stored=pack(raw),
                    event=None,
                )
            )
    return staged, observed_stamps


# 函数用途: 把一个库里还没有账的会话的一批旧行写进库，返回写了几行。
def _insert_staged_batch_in_tx(conn: sqlite3.Connection, batch: list[_StagedUsageRow]) -> int:
    return conn.executemany(
        """INSERT INTO model_usage_events(
               space, thread_id, byte_offset, event_id, scope_key, created_at, row_kind, raw_line
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        [(row.space, row.thread_id, row.byte_offset, row.event_id, row.scope_key, row.created_at, row.row_kind, row.stored)
         for row in batch],
    ).rowcount


# LLM: 用得久的人有十万行旧账；一行一行地读累计、加一行、再写回，要七分多钟，而且全程锁着他的库。这里只读旧文件、不碰库，
#   累计也在内存里一次加完，所以可以几个读者同时做，写库的只管写。读完再核对一遍文件没有变过。
# 函数用途: 读一份旧账本，连同它的封存段，逐行核对、压好，算出累计。
def _read_older_ledger(space: str, directory: Path, names: dict[str, bool], stem: str, *,
                       scope_fn: Callable, identity_fn: Callable) -> _OlderLedger | None:
    if not names[stem]:
        return None
    seen = kept_files.OlderFiles()
    try:
        rows, stamps = _iter_validated_stem_rows(space, directory, stem, seen, scope_fn=scope_fn, identity_fn=identity_fn)
        for path, stamp in stamps:
            if file_stamp(path) != stamp:
                raise LegacyUsageConflict("source_changed", stem)
        totals = _totals_of((row.byte_offset, row.scope_key, row.event) for row in rows if row.event is not None)
    except (DataCorruptionError, OSError) as exc:  # keep: 一份读不懂只影响它自己；原因交给写库的线程去登记，原件留着
        return _OlderLedger(stem, seen, [], [], [], exc)
    return _OlderLedger(stem, seen, rows, totals, stamps)


def _rmdir_if_empty(directory: Path) -> None:
    try:
        directory.rmdir()
    except FileNotFoundError:  # absent: directory already removed
        pass
    except OSError as exc:
        if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST, errno.EBUSY, errno.ENOENT):
            raise


def _drop_source_projection(directory: Path) -> None:
    """收走旧的来源投影（sources.sqlite3，pending 和 quarantine 里的待办记号）：它们只指回原账本，账本全部接手以后没有用了。"""
    sources = directory.parent / f".{directory.name}_sources"
    for folder in (sources / "pending", sources / "quarantine", sources):
        if folder.is_symlink() or not folder.is_dir():
            continue
        with os.scandir(folder) as entries:
            files = [entry.path for entry in entries if entry.is_file(follow_symlinks=False)]
        for name in files:
            Path(name).unlink(missing_ok=True)
        _rmdir_if_empty(folder)


def _raise_clear_usage_switch_error(space: str, exc: BaseException) -> None:
    if sqlite_error_details(exc).get("category") in {"busy", "locked"}:
        raise exc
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
    only: tuple[str, ...] | None = None,
) -> dict[str, int]:
    """使用同一事务保存权威原账和标记，提交后只收走确认接手的文件。only 是只接哪几个会话的，别的先记成还没接。"""
    if batch_size <= 0:
        raise ValueError("batch_size must be positive")
    result = {"imported": 0, "removed": 0, "sources_examined": 0}
    ready: list[_OlderLedger | None] = []
    waited: set[str] = set()
    retry = held = False
    unsettled: list[str] = []

    def record_issue(conn, stem, reason, count):
        nonlocal held
        held = True  # 原件留着，下次启动再看；这个进程里不再每句话都去接一遍
        conn.execute(
            "INSERT INTO model_usage_source_issues VALUES (?,?,?,?) "
            "ON CONFLICT(space,stem,reason) DO UPDATE SET source_count=excluded.source_count",
            (space, stem, reason, count),
        )

    def adopt_ledger(conn, ledger, parent):
        stem, observed, rows, totals, stamps, exc = ledger
        if exc is not None:
            if isinstance(exc, OSError) and exc.errno in {errno.ENOSPC, errno.EAGAIN}:
                raise exc
            reason, count = (exc.reason, exc.count) if isinstance(exc, LegacyUsageConflict) else (type(exc).__name__, 1)
            record_issue(conn, stem, reason, count)
            return
        if rows:
            conn.execute("SAVEPOINT usage_stem")
            try:
                added = _merge_legacy_rows(conn, rows, totals, batch_size, _crash_hook)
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
        parent.afterwards(retire_observed, files=observed.file_count())

    def adopt_one(conn, stem, ledger, older):
        conn.execute("DELETE FROM model_usage_source_issues WHERE space=? AND stem=?", (space, stem))
        if ledger is not None:
            adopt_ledger(conn, ledger, older)
        else:
            record_issue(conn, stem, "invalid_source_type", 1)
        result["sources_examined"] += 1

    # 只接几份的，还没占着他的库就先读好，真要写的时候才去拿。
    def found():
        if only is None:
            return _has_legacy_usage_artifacts(directory) or _has_noted_sources(owner_root, space)
        waited.update(_still_waiting_now(owner_root, space, only))
        read = partial(_read_older_ledger, space, directory, {stem: _is_ledger_source(directory, stem) for stem in only},
                       scope_fn=scope_fn, identity_fn=identity_fn)
        ready.extend(chain.from_iterable(kept_files.older_piles(
            only, lambda pile: [read(stem) for stem in pile], size=_USAGE_PILE_LEDGERS_COUNT,
        )))
        return True

    def install(conn, first, older):
        nonlocal retry
        if only is not None:
            older.all_seen = False
            if first:
                conn.executemany(
                    "INSERT OR IGNORE INTO model_usage_source_issues VALUES(?,?,'pending_adoption',1)",
                    ((space, stem) for stem, _regular in _legacy_source_names(directory)),
                )
            # 还记着一笔的不算接好：别的线程没读成的那一份，换了一个原因记着，这里读好了的照样接。
            taken = waited.difference(stem for (stem,) in conn.execute(
                "SELECT stem FROM model_usage_source_issues WHERE space=? AND stem IN (" + ",".join("?" * len(waited)) + ")",
                (space, *waited),
            ))
            for stem, ledger in zip(only, ready, strict=True):
                if stem not in taken:  # 读完到动手写之间，另一个线程已经接好、把原件收走了的，手上读到的不算数
                    adopt_one(conn, stem, ledger, older)
            return
        names = {}
        for stem, regular in _legacy_source_names(directory):
            names[stem] = names.get(stem, True) and regular
        stems = sorted(names)
        # 记着一笔、原件却已经不在的（会话进了回收站，或者别的线程正好收走了），没有东西可接了，那一笔也销掉。
        conn.executemany("DELETE FROM model_usage_source_issues WHERE space=? AND stem=?", [
            (space, stem) for (stem,) in conn.execute(
                "SELECT DISTINCT stem FROM model_usage_source_issues WHERE space=? AND stem<>''", (space,)
            ).fetchall() if stem not in names
        ])
        if limit is not None:
            failures = {r[0] for r in conn.execute(
                "SELECT stem FROM model_usage_source_issues WHERE space=? AND reason!='pending_adoption'", (space,)
            )}
            stems.sort(key=lambda stem: stem in failures)
        read = partial(_read_older_ledger, space, directory, names, scope_fn=scope_fn, identity_fn=identity_fn)
        # 要一次接完的才请几个读者同时读；限了份数、限了时间的一份一份读，到点就停。
        at_once = limit is None and deadline is None
        with closing(kept_files.older_piles(
            stems if at_once else (), lambda pile: [read(stem) for stem in pile], size=_USAGE_PILE_LEDGERS_COUNT,
        )) as piles:
            ledgers = chain.from_iterable(piles) if at_once else map(read, stems)
            for pos, stem in enumerate(stems):
                if (limit is not None and pos >= limit) or (deadline is not None and time.monotonic() >= deadline):
                    retry, older.all_seen = True, False
                    conn.executemany(
                        "INSERT OR IGNORE INTO model_usage_source_issues VALUES(?,?,'pending_adoption',1)",
                        ((space, pending) for pending in stems[pos:]),
                    )
                    break
                adopt_one(conn, stem, next(ledgers), older)
        conn.execute("DELETE FROM model_usage_source_issues WHERE space=? AND stem=''", (space,))
        if not retry and not held:
            older.afterwards(lambda: _drop_source_projection(directory))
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
            older.afterwards(retire_database, files=database.file_count())
        conn.execute("RELEASE usage_retirements")
        older.afterwards(lambda: _rmdir_if_empty(directory / "archive"))
        older.afterwards(publish_coverage)
        if _crash_hook is not None:
            _crash_hook("after_import")
            kept_files.after_commit(owner_root, lambda: _crash_hook("after_marker"), scope="user")
            kept_files.after_commit(owner_root, lambda: _crash_hook("before_unlink"), scope="user")

    # 排在收走原件的最后一步：哪几份没能收走，这时才知道。
    def publish_coverage():
        if retry:
            kept_files._CHECKED_LEGACY_FAMILIES.discard(_family_cache_key(owner_root, space))
        if unsettled:
            with kept_files.transaction(owner_root, scope="user") as conn:
                for stem in unsettled:
                    record_issue(conn, stem, "source_changed", 1)
                kept_files._bump_family_changes_in_tx(conn, family_name_for_space(space))

    try:
        kept_files.adopt_tables(
            owner_root, family_name_for_space(space), found=found, install=install, scope="user", for_write=True,
        )
    except (sqlite3.OperationalError, OSError) as exc:
        _raise_clear_usage_switch_error(space, exc)
    return result


def _merge_legacy_rows(conn, rows, totals, batch_size, hook):
    space, thread_id = rows[0].space, rows[0].thread_id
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
        _write_totals(conn, space, thread_id, totals)
        return inserted
    _prepare_thread_totals(conn, space, thread_id)
    previous = unpack(tail[1])
    offset = tail[0] + len(previous)
    for row in rows:
        existing = conn.execute(
            "SELECT raw_line FROM model_usage_events WHERE space=? AND thread_id=? AND event_id=?",
            (space, thread_id, row.event_id),
        ).fetchone()
        if existing is not None:
            if unpack(existing[0]) != row.raw_line:
                raise LegacyUsageConflict("event_conflict", thread_id)
            continue
        if row.row_kind == 1:
            previous_bad = conn.execute(
                "SELECT event_id,raw_line FROM model_usage_events WHERE space=? AND thread_id=? AND byte_offset=? "
                "AND row_kind IN(-1,1)", (space, thread_id, row.byte_offset)
            ).fetchone()
            if (previous_bad is not None and unpack(previous_bad[1]) == row.raw_line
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
            (space, thread_id, offset, row.event_id, row.scope_key, row.created_at, row.row_kind, row.stored),
        )
        if row.row_kind == 0:
            _project_event(conn, space, row.scope_key, ThreadModelUsageEvent.from_dict(json.loads(row.raw_line)), offset)
        previous, offset = row.raw_line, offset + len(row.raw_line)
        inserted += 1
    return inserted


# 函数用途: 这几份旧账本里，库里还记着“没接”的是哪几份。
def _still_waiting(conn, space: str, stems: Iterable[str]) -> list[str]:
    return [stem for stem in stems if conn.execute(
        "SELECT 1 FROM model_usage_source_issues WHERE space=? AND stem=? AND reason='pending_adoption'", (space, stem),
    ).fetchone() is not None]


# 函数用途: 不在写事务里看同一件事：这个空间还没人动过的，要接的那几份都算没接。
def _still_waiting_now(owner_root: Path, space: str, stems: Iterable[str]) -> Iterable[str]:
    if not is_space_marked(owner_root, space):
        return stems
    with kept_files._borrow_read_connection(owner_root, "user") as conn:
        return _still_waiting(conn, space, stems)


# 函数用途: 库里还有没有记着“没接”或者“读不懂”的账本；全接完的时候要拿文件夹对一遍，原件已经不在的就销掉。
def _has_noted_sources(owner_root: Path, space: str) -> bool:
    if not is_space_marked(owner_root, space):
        return False
    with kept_files._borrow_read_connection(owner_root, "user") as conn:
        return conn.execute("SELECT 1 FROM model_usage_source_issues WHERE space=? LIMIT 1", (space,)).fetchone() is not None


# 函数用途: 这个会话的旧账本是不是普通文件、它的封存段是不是真文件夹；都没有也算是，读出来就是空的。
def _is_ledger_source(directory: Path, stem: str) -> bool:
    hot = directory / f"{stem}.jsonl"
    archive = archive_dir_for(hot)
    return ((not os.path.lexists(hot) or stat.S_ISREG(hot.lstat().st_mode))
            and (not os.path.lexists(archive) or stat.S_ISDIR(archive.lstat().st_mode)))


# LLM: 用得久的人有几万份旧账本、几个 GB，他开口这一句只用得到眼前这个会话的那一份。别的先在库里记成“还没接”，由后台一批一批接：
#   记着的会话，轮到谁用就先接谁的；没记着的，要么已经在库里，要么本来就没有旧账。份数不多的，还是一次接完。
# 函数用途: 确认要用的旧账本已经进库。thread_id 为空的要看全部会话，就全部接完。
def _take_over_ledgers(owner_root, space, directory, thread_id, *, scope_fn, identity_fn) -> None:
    switch = partial(switch_usage_space, owner_root, space, directory, scope_fn=scope_fn, identity_fn=identity_fn)
    few = _USAGE_BATCH_LEDGERS_COUNT
    if thread_id is None or sum(1 for _ in islice(_legacy_source_names(directory), few + 1)) <= few:
        switch()
        return
    stem = safe_file_stem(thread_id)
    if _still_waiting_now(owner_root, space, (stem,)):
        switch(only=(stem,))


# LLM: 每一批先读好、再短短写一次，写的时候才占着他的库；两批之间停在 yield，由调用方让出一会儿。
#   最后照常整个接一遍：收走剩下的旧索引，这时已经没有账本要接了。
# 函数用途: 后台把一个人的旧账本一批一批接完。
def take_over_in_batches(owner_root, space, directory, *, scope_fn, identity_fn) -> Iterator[None]:
    switch = partial(switch_usage_space, owner_root, space, directory, scope_fn=scope_fn, identity_fn=identity_fn)
    for batch in batched(sorted({stem for stem, _regular in _legacy_source_names(directory)}), _USAGE_BATCH_LEDGERS_COUNT):
        switch(only=batch)
        yield
    switch()


def ensure_space_for_read(
    owner_root: Path,
    space: str,
    directory: Path,
    thread_id: str | None,
    *,
    scope_fn: Callable[[dict[str, Any]], tuple[str, ...]],
    identity_fn: Callable[[ThreadModelUsageEvent], dict[str, Any]],
) -> str:
    """返回读模式：'db' 读 runtime.db；'empty' 已证实为空无需查库；'legacy' 只读进程未切换读磁盘旧文件。thread_id 为空的要看全部会话。"""
    fam_key = _family_cache_key(owner_root, space)
    if is_space_marked(owner_root, space):
        if kept_files.is_writable_process() and fam_key not in kept_files._CHECKED_LEGACY_FAMILIES:
            _take_over_ledgers(owner_root, space, directory, thread_id, scope_fn=scope_fn, identity_fn=identity_fn)
        return "db"
    if not kept_files.is_writable_process():
        return "legacy"
    if _has_legacy_usage_artifacts(directory):
        _take_over_ledgers(owner_root, space, directory, thread_id, scope_fn=scope_fn, identity_fn=identity_fn)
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


def _dump_state(state: dict[str, Any]) -> bytes:
    return pack(json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode())


def _load_state(stored: bytes) -> dict[str, Any]:
    return json.loads(unpack(stored))


# 函数用途: 把几行账一次加进一份累计。scope 为空的是整个会话的累计，不为空的是某一种范围的；state 为空表示还没有累计。
def _with_events(scope, state, events):
    from .store_usage import (
        _PURPOSES,
        _accumulate_usage_summary,
        _display_purpose_key,
        _purpose_rows,
        _sum_model_call_summaries,
        _usage_summary_state,
    )
    if scope:
        calls = [event.model_calls for event in events]
        return _sum_model_call_summaries(calls if state is None else [state, *calls], count_unknown=False)
    if state is None:
        state = {**_usage_summary_state(), "unknown": {}}
    _accumulate_usage_summary(state, events)
    for purpose in chain.from_iterable(_purpose_rows(event.model_calls) for event in events):
        if purpose not in _PURPOSES:
            name = _display_purpose_key(purpose)
            state["unknown"][name] = state["unknown"].get(name, 0) + 1
    return state


def _projection_rows(conn, space, thread_id, scope):
    return {key: (offset, state) for key, offset, state in conn.execute(
        "SELECT scope_key,last_offset,state FROM model_usage_totals "
        "WHERE space=? AND thread_id=? AND scope_key IN ('',?)", (space, thread_id, scope),
    )}


def _project_event(conn, space, scope, event, offset, *, previous=None):
    if previous is None:
        previous = _projection_rows(conn, space, event.thread_id, scope)
    for key in ("", scope):
        state = _with_events(key, _load_state(previous[key][1]) if key in previous else None, [event])
        conn.execute(
            "INSERT INTO model_usage_totals VALUES(?,?,?,?,?) ON CONFLICT(space,thread_id,scope_key) "
            "DO UPDATE SET last_offset=excluded.last_offset, state=excluded.state",
            (space, event.thread_id, key, offset, _dump_state(state)),
        )


def _total_position(conn, space, thread_id):
    return conn.execute(
        "SELECT (SELECT byte_offset FROM model_usage_events WHERE space=? AND thread_id=? AND row_kind=0 "
        "ORDER BY byte_offset DESC LIMIT 1), last_offset, state FROM (SELECT 1) AS anchor LEFT JOIN model_usage_totals "
        "ON space=? AND thread_id=? AND scope_key=''", (space, thread_id, space, thread_id),
    ).fetchone()


def _prepare_thread_totals(conn, space, thread_id):
    tail, offset, _ = _total_position(conn, space, thread_id)
    if tail != offset:
        _rebuild_thread_totals(conn, space, thread_id)


def _rebuild_thread_totals(conn, space, thread_id):
    # 累计丢了或者落后了（旧版本搬进来的账、清掉重算的）：从原账算一遍，算完才写。
    def events():
        for offset, scope, raw in conn.execute(
            "SELECT byte_offset,scope_key,raw_line FROM model_usage_events WHERE space=? AND thread_id=? AND row_kind=0 "
            "ORDER BY byte_offset", (space, thread_id),
        ):
            event = ThreadModelUsageEvent.from_dict(json.loads(unpack(raw)))
            if event.thread_id != thread_id:
                raise LegacyUsageConflict("thread_identity_mismatch", thread_id)
            yield offset, scope, event

    _write_totals(conn, space, thread_id, _totals_of(events()))


# 函数用途: 按先后把一个会话的账加成累计：整个会话一份，每种范围一份，各带最后一行的位置。
def _totals_of(events: Iterable[tuple[int, str, ThreadModelUsageEvent]]) -> list[tuple[str, int, bytes]]:
    totals: dict[str, tuple[int, dict[str, Any]]] = {}
    for rows in batched(events, _USAGE_TOTALS_ROWS_COUNT):
        added = {"": list(rows)}
        for row in rows:
            added.setdefault(row[1], []).append(row)
        for key, several in added.items():
            state = totals[key][1] if key in totals else None
            totals[key] = several[-1][0], _with_events(key, state, [event for _offset, _scope, event in several])
    return [(key, offset, _dump_state(state)) for key, (offset, state) in totals.items()]


def _write_totals(conn, space, thread_id, totals):
    conn.execute("DELETE FROM model_usage_totals WHERE space=? AND thread_id=?", (space, thread_id))
    conn.executemany("INSERT INTO model_usage_totals VALUES(?,?,?,?,?)",
                     [(space, thread_id, key, offset, state) for key, offset, state in totals])


def read_thread_total(owner, space, thread_id):
    from .store_usage import _usage_summary_state
    with kept_files._borrow_read_connection(owner, "user") as conn, one_read_snapshot(conn):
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
            return _load_state(state) if state is not None else {**_usage_summary_state(), "unknown": {}}
    if not kept_files.is_writable_process():
        return None
    with kept_files.transaction(owner, scope="user") as conn:
        _prepare_thread_totals(conn, space, thread_id)
        _, _, state = _total_position(conn, space, thread_id)
        return _load_state(state) if state is not None else {**_usage_summary_state(), "unknown": {}}


# 函数用途: 按时间先取涉及的线程。待接管的旧账另列，坏行只影响所属的账，不否定整户的时间索引。
def audit_window_sources(owner_root, space, since):
    with kept_files.readonly_snapshot(owner_root) as conn:
        threads = {row[0] for row in conn.execute(
            "SELECT DISTINCT thread_id FROM model_usage_events INDEXED BY idx_model_usage_events_space_time "
            "WHERE space=? AND row_kind=0 AND created_at>=?", (space, since),
        )}
        # 全是坏行的旧账版本时间为零，只有包含零的窗口才需要查这些线程。
        if since <= 0:
            threads.update(row[0] for row in conn.execute(
                "SELECT DISTINCT thread_id FROM model_usage_events WHERE space=? AND row_kind>0", (space,),
            ))
        if table_exists(conn, "model_usage_source_issues"):
            threads.update(row[0] for row in conn.execute(
                "SELECT stem FROM model_usage_source_issues WHERE space=? AND stem<>''", (space,),
            ))
        return threads


def query_thread_revision(owner_root: Path, space: str, thread_id: str) -> tuple[int, ...]:
    fam_key = _family_cache_key(owner_root, space)
    with kept_files.read_leaf(owner_root, "user") as conn:
        if not step_looks.in_step():
            return _read_revision(conn, fam_key, space, thread_id)
        if isinstance(conn, RuntimeWriteFence) and conn.read_data_version is not None:
            from .observation_index import _physical_conn_version

            schema = conn.execute("SELECT schema_version FROM pragma_schema_version").fetchone()[0]
            version = _physical_conn_version(conn), conn.total_changes, schema
        else:
            version = kept_files.probe_read_version(owner_root, "user", conn)
            if version is None:
                return _read_revision(conn, fam_key, space, thread_id)
        key = fam_key, thread_id, version
        previous = step_looks.known_record(query_thread_revision, key)
        if previous is not None:
            return previous
        revision = _read_revision(conn, fam_key, space, thread_id)
        step_looks.remember_record(query_thread_revision, key, revision)
        return revision


def _read_revision(conn, fam_key, space, thread_id):
    _require_thread_source(conn, space, thread_id)
    if fam_key not in kept_files._ENABLED_FAMILIES and not table_exists(conn, "model_usage_events"):
        return ()
    row = conn.execute(
        f"""SELECT byte_offset, byte_offset + {_LINE_SIZE_SQL},
                   (SELECT created_at FROM model_usage_events
                     WHERE space=? AND thread_id=? AND row_kind=0 ORDER BY created_at DESC LIMIT 1)
              FROM model_usage_events
             WHERE space=? AND thread_id=? ORDER BY byte_offset DESC LIMIT 1""",
        (space, thread_id, space, thread_id),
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
    with kept_files.read_leaf(owner_root, "user") as conn:
        _require_thread_source(conn, space, thread_id)
        if fam_key not in kept_files._ENABLED_FAMILIES and not table_exists(conn, "model_usage_events"):
            return None
        row = conn.execute(
            "SELECT raw_line FROM model_usage_events WHERE space=? AND thread_id=? AND event_id=? AND row_kind=0",
            (space, thread_id, event_id),
        ).fetchone()
    if row is None:
        return None
    return ThreadModelUsageEvent.from_dict(json.loads(unpack(row[0])))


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
    require_thread: Callable[[str], Any],
) -> ThreadModelUsageEvent:
    is_snap = snapshot_request is not None
    checked = _family_cache_key(owner_root, space) in kept_files._CHECKED_LEGACY_FAMILIES
    if checked and kept_files.open_transaction(kept_files.db_path_for_root(owner_root, "user")) is None:
        replayed = find_existing_event_readonly(owner_root, space, snapshot.thread_id, snapshot.event_id)
        if replayed is not None:
            return replay_fn(replayed, snapshot, is_snap)
    scope_key = encode_scope_key(scope_fn(snapshot.to_dict()))
    # 旧账接管仍由 OlderFiles 在收走原件前核对落盘；本轮增量和累计同进同退。
    with kept_files.transaction(owner_root, scope="user", durable=False) as conn:
        require_thread(snapshot.thread_id)  # 会话可能刚被清掉，在同一笔里再看，不给它留下用量
        if not checked:
            _take_over_ledgers(owner_root, space, directory, snapshot.thread_id, scope_fn=scope_fn, identity_fn=identity_fn)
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
            existing_event = ThreadModelUsageEvent.from_dict(json.loads(unpack(existing_row[0])))
            return replay_fn(existing_event, snapshot, is_snap)

        # 同一写事务里的尾行既决定新偏移，也能核对累计。旧账末尾可能还有跳过的行，它不计入累计。
        tail = conn.execute(
            "SELECT byte_offset, raw_line, row_kind FROM model_usage_events "
            "WHERE space=? AND thread_id=? ORDER BY byte_offset DESC LIMIT 1",
            (space, snapshot.thread_id),
        ).fetchone()
        previous = _projection_rows(conn, space, snapshot.thread_id, scope_key)
        last = tail[0] if tail is not None else None
        if tail is not None and tail[2] != 0:
            last, _, _ = _total_position(conn, space, snapshot.thread_id)
        if last != (previous[""][0] if "" in previous else None):
            _rebuild_thread_totals(conn, space, snapshot.thread_id)
            previous = _projection_rows(conn, space, snapshot.thread_id, scope_key)
        prior = [_load_state(previous[scope_key][1])] if is_snap and scope_key in previous else []
        committed = delta_fn(snapshot, snapshot_request, prior)
        raw_line = serialize_usage_event_line(committed)
        if tail is None:
            next_offset = 0
        else:
            tail_offset = int(tail[0])
            tail_raw = unpack(tail[1])
            if not tail_raw.endswith(b"\n"):
                fixed_tail = tail_raw + b"\n"
                conn.execute(
                    "UPDATE model_usage_events SET raw_line=? WHERE space=? AND thread_id=? AND byte_offset=?",
                    (pack(fixed_tail), space, snapshot.thread_id, tail_offset),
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
                pack(raw_line),
            ),
        )
        _project_event(conn, space, scope_key, committed, next_offset, previous=previous)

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
    # 只读探针借出的连接可能尚未开快照。空页和尾行须看同一版，否则刚追加的行会让旧尾游标看似断行。
    with kept_files.read_leaf(owner_root, "user") as conn, one_read_snapshot(conn):
        try:
            _require_thread_source(conn, space, thread_id)
        except LegacyUsageConflict as exc:
            errors.append({"coverage": "partial", "code": exc.reason, "count": exc.count})
        if fam_key not in kept_files._ENABLED_FAMILIES and not table_exists(conn, "model_usage_events"):
            if after > 0:
                raise ValueError("model usage cursor exceeds canonical ledger")
            return [], []
        cursor = conn.execute(
            "SELECT byte_offset, row_kind, raw_line FROM model_usage_events "
            "WHERE space=? AND thread_id=? AND byte_offset>=? ORDER BY byte_offset",
            (space, thread_id, after),
        )
        try:
            line_no = 0
            while rows := cursor.fetchmany(_USAGE_QUERY_PAGE_ROWS):
                # 第一行就是游标边界的证据。只有没读到行时，才需要区分恰好到尾、越界和落在末行中间。
                if after and not line_no and rows[0][0] != after:
                    raise ValueError("model usage cursor is not a complete row boundary")
                for _offset, row_kind, raw_blob in rows:
                    line_no += 1
                    raw = unpack(raw_blob)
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
        if after and not line_no:
            tail = conn.execute(
                f"SELECT byte_offset + {_LINE_SIZE_SQL} FROM model_usage_events "
                "WHERE space=? AND thread_id=? ORDER BY byte_offset DESC LIMIT 1",
                (space, thread_id),
            ).fetchone()
            total_bytes = int(tail[0]) if tail is not None else 0
            if after > total_bytes:
                raise ValueError("model usage cursor exceeds canonical ledger")
            if after < total_bytes:
                raise ValueError("model usage cursor is not a complete row boundary")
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
                        event = ThreadModelUsageEvent.from_dict(json.loads(unpack(raw_blob)))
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
                        event = ThreadModelUsageEvent.from_dict(json.loads(unpack(raw_blob)))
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
    with kept_files.read_leaf(owner_root, "user") as conn:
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


def _usage_generation(conn: sqlite3.Connection, space: str) -> tuple[int, int]:
    """平常追加一行，明细表的行号就往前走；接进旧账、标出坏账和清掉会话另记在变更号上。"""
    row = conn.execute(
        "SELECT changes, (SELECT COALESCE(MAX(rowid), 0) FROM model_usage_events) FROM kept_families "
        "WHERE family=? AND enabled=1", (family_name_for_space(space),)
    ).fetchone()
    if row is None:
        raise UsageSourceChanged("usage source index changed; coverage=unknown")
    return int(row[0]), int(row[1])


class RuntimeUsageWindowPlan:
    """基于 model_usage_events 单表索引的时间窗会话定位计划。"""

    def __init__(self, owner_root: Path, space: str, since: float, until: float, generation: tuple[int, int]) -> None:
        self.owner_root = owner_root
        self.space = space
        self.since = since
        self.until = until
        self.generation = generation

    def _require_unchanged(self, conn: sqlite3.Connection) -> None:
        if _usage_generation(conn, self.space) != self.generation:
            raise UsageSourceChanged("usage source index changed; coverage=unknown")

    def rows(self) -> Iterator[tuple[str, tuple[int, ...]]]:
        # 一次读完再交出去：调用方拿着一行去做别的事时，这里不占着连接和快照。
        with kept_files._borrow_read_connection(self.owner_root, "user") as conn, one_read_snapshot(conn):
            self._require_unchanged(conn)
            corrupt = conn.execute(
                "SELECT 1 FROM model_usage_events WHERE space=? AND row_kind>0 LIMIT 1",
                (self.space,),
            ).fetchone()
            if corrupt is not None:
                raise ValueError("usage source index incomplete; coverage=unknown")
            found = [
                (str(tid), format_usage_revision(int(last), int(end), float(newest) if newest is not None else None))
                for tid, last, end, newest in conn.execute(
                    f"""WITH matching AS (
                           SELECT DISTINCT thread_id FROM model_usage_events INDEXED BY idx_model_usage_events_space_time
                           WHERE space=? AND row_kind=0
                           AND created_at>=? AND created_at<?
                       ) SELECT m.thread_id,t.byte_offset,t.byte_offset+{size_sql("t.raw_line")},
                           (SELECT max(e.created_at) FROM model_usage_events e
                            WHERE e.space=? AND e.thread_id=m.thread_id AND e.row_kind=0) AS last_time
                         FROM matching m JOIN model_usage_events t
                           ON t.space=? AND t.thread_id=m.thread_id AND t.byte_offset=(
                               SELECT max(e.byte_offset) FROM model_usage_events e WHERE e.space=t.space AND e.thread_id=m.thread_id
                           ) ORDER BY last_time,m.thread_id""",
                    (self.space, self.since, self.until, self.space, self.space),
                )
            ]
        yield from found
        with kept_files._borrow_read_connection(self.owner_root, "user") as conn:
            self._require_unchanged(conn)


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
    with kept_files._borrow_read_connection(owner_root, "user") as conn, one_read_snapshot(conn):
        if usage_coverage(conn, space):
            raise ValueError("usage source index incomplete; coverage=unknown")
        generation = _usage_generation(conn, space)
    return RuntimeUsageWindowPlan(owner_root, space, since, until, generation)


class UsageIndex:
    """定位当前用量空间及其旧索引；可恢复回收绝不退役明细行。"""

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
