"""Gateway 终态的可逆顺序段。一个索引行只引用一条已经 fsync 的完整记录。"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import time
import uuid
from contextlib import ExitStack, closing, contextmanager, nullcontext

from ..common.json_io import (
    check_io_deadline, locked_json_path, locked_rooted_json_path, serialize_private_json_no_newline,
)
from ..common.nofollow_fs import (
    open_directory_beneath, open_readonly_file_beneath, read_bytes_snapshot_beneath,
    write_bytes_atomic_beneath,
)
from ..contracts.storage_lane_budget import cold_segment_bucket
from ..io.readonly_sqlite import (
    _projection_directory, _regular_identity, _verify_sidefiles, readonly_sqlite_connection,
)
from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES
from ..io.sqlite_scope import connect_projection_sqlite, ensure_private_sqlite_birth
from ..runtime_errors import DataCorruptionError
from ..user_space.directory_paging import directory_page
from .io import release_moved_lock_sidecar, retire_gateway_turn_transition, try_gateway_turn_transition
from .paths import GatewayPaths

_DIRECTORIES = ("input_receipts", "responses", "requests/terminal")
_INDEX = "terminal-segments.sqlite3"
_SEGMENTS = ("archive", "segments")
_SEGMENT = re.compile(r"(day|week)-\d{4}-\d{2}-\d{2}-[0-9a-f]{32}\.jsonl\Z")
_COMMIT_PREFIX = b'{"published":'
_DEFAULT_BYTES = 50 * 1024 * 1024
_MAX_BODY = _DEFAULT_BYTES
_MAX_FRAME = 2 * _MAX_BODY
_ROW = ("SELECT segment,offset,length,sha256,original_relpath,packed_at,is_legacy "
        "FROM files WHERE directory=? AND name=?")
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS files(directory TEXT,name TEXT,segment TEXT,offset INTEGER,length INTEGER,"
    "sha256 TEXT,original_relpath TEXT,packed_at REAL,is_legacy INTEGER,PRIMARY KEY(directory,name)) WITHOUT ROWID",
    "CREATE TABLE IF NOT EXISTS tails(bucket TEXT PRIMARY KEY,segment TEXT,size INTEGER)",
    "CREATE TABLE IF NOT EXISTS scan(id INTEGER PRIMARY KEY,state TEXT)",
    "CREATE TABLE IF NOT EXISTS policy(id INTEGER PRIMARY KEY,period TEXT,max_bytes INTEGER)",
)


def _key(directory, name):
    if (directory not in _DIRECTORIES or not isinstance(name, str) or len(name) <= 5
            or not name.endswith(".json") or name.startswith(".")
            or any(char in name for char in ("/", "\\", "\x00"))):
        raise ValueError("invalid_gateway_segment_key")
    return (*directory.split("/"), name)


def _present(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


@contextmanager
def _index(paths, *, write=False, deadline=None):
    index = paths.root / "archive" / _INDEX
    check_io_deadline(deadline)
    if not write:
        if not _present(index):
            if _present(index.parent / "segments"):
                raise DataCorruptionError("gateway_terminal_segment_index_missing")
            yield None
            return
        try:
            with readonly_sqlite_connection(index, blocking=False, deadline=deadline,
                                            require_private_directory=False) as db:
                yield db
        except sqlite3.Error as exc:
            code = getattr(exc, "sqlite_errorcode", 0) & 0xff
            if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise BlockingIOError("gateway_terminal_segment_index_busy") from exc
            raise DataCorruptionError("gateway_terminal_segment_index_unreadable") from exc
        return
    os.close(open_directory_beneath(paths.root, ("archive",), create=True, require_dir_fd=True))
    with _projection_directory(index, read_only=True, require_private_directory=False) as (parent, verify):
        _verify_sidefiles(index, transient_unlinked=True)
        identity = _regular_identity(index, require_owner=True)
        if identity is None:
            if _present(index.parent / "segments"):
                raise DataCorruptionError("gateway_terminal_segment_index_missing")
            ensure_private_sqlite_birth(index, parent_fd=parent)
            identity = _regular_identity(index, require_owner=True)
        timeout = max(0, min(1., deadline - time.monotonic())) if deadline is not None else 1.
        with closing(connect_projection_sqlite(index, timeout=timeout, budgeted=True)) as db:
            verify()
            if not identity or _regular_identity(index, require_owner=True) != identity:
                raise DataCorruptionError("gateway_terminal_segment_index_replaced")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA fullfsync=ON")
            db.execute(f"PRAGMA journal_size_limit={SQLITE_JOURNAL_SIZE_LIMIT_BYTES}")
            if db.execute("PRAGMA user_version").fetchone() == (0,):
                db.execute("PRAGMA auto_vacuum=INCREMENTAL")
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    if db.execute("PRAGMA user_version").fetchone() == (0,):
                        if _present(index.parent / "segments"):
                            raise DataCorruptionError("gateway_terminal_segment_empty_index")
                        for statement in _SCHEMA:
                            db.execute(statement)
                        db.execute("PRAGMA user_version=1")
            if db.execute("PRAGMA user_version").fetchone() != (1,):
                raise DataCorruptionError("gateway_terminal_segment_index_schema")
            yield db
            verify()


def gateway_terminal_packing_policy(paths, *, deadline=None):
    """读取该 owner 最近一次显式发表的分桶与切段参数。"""
    with _index(paths, deadline=deadline) as db:
        return db.execute("SELECT period,max_bytes FROM policy WHERE id=1").fetchone() if db else None


def start_gateway_terminal_packing(paths, *, deadline):
    """在 Gateway 开始受理前初始化新终态写口。重启保留集成维护片已经发表的参数。"""
    if gateway_terminal_packing_policy(paths, deadline=deadline) is None:
        with _index(paths, write=True, deadline=deadline) as db, db:
            db.execute("INSERT OR IGNORE INTO policy VALUES(1,?,?)", ("day", _DEFAULT_BYTES))


def _decode(frame):
    record = json.loads(frame)
    if (not isinstance(record, dict) or record.get("schema_version") != "gateway_terminal_segment.v1"
            or not frame.startswith((_COMMIT_PREFIX + b"0,", _COMMIT_PREFIX + b"1,"))):
        raise ValueError("invalid_gateway_segment_schema")
    relative = record["original_relpath"]
    directory, name = relative.rsplit("/", 1)
    _key(directory, name)
    raw = base64.b64decode(record["body"], validate=True)
    packed = record["packed_at"]
    if (not frame.endswith(b"\n") or len(raw) > _MAX_BODY or type(packed) not in (int, float)
            or not math.isfinite(packed) or type(record["is_legacy"]) is not bool
            or hashlib.sha256(raw).hexdigest() != record["sha256"]):
        raise ValueError("invalid_gateway_segment_record")
    return record, raw


def _read_row(paths, row, relative, *, stamp_only=False):
    segment, offset, length, digest, original, packed, legacy = row
    if (not isinstance(segment, str) or not _SEGMENT.fullmatch(segment) or original != relative
            or type(offset) is not int or offset < 0 or type(length) is not int or not 0 < length <= _MAX_FRAME):
        raise DataCorruptionError("gateway_terminal_segment_locator_invalid")
    try:
        fd = open_readonly_file_beneath(paths.root, (*_SEGMENTS, segment))
    except FileNotFoundError as exc:
        raise DataCorruptionError("gateway_terminal_segment_file_missing") from exc
    with os.fdopen(fd, "rb") as source:
        if os.fstat(fd).st_nlink != 1:
            raise DataCorruptionError("gateway_terminal_segment_multiple_links")
        source.seek(offset)
        frame = source.read(length)
    try:
        record, raw = _decode(frame)
        if (len(frame) != length or record["sha256"] != digest or record["original_relpath"] != relative
                or record["packed_at"] != packed or record["is_legacy"] != legacy):
            raise ValueError("gateway_terminal_segment_locator_mismatch")
        if stamp_only:
            if type(record.get("source_mtime_ns")) is not int:
                raise ValueError("gateway_terminal_segment_source_stamp_invalid")
            return {"size": len(raw), "mtime_ns": record["source_mtime_ns"]}
        return raw
    except (ValueError, TypeError, AttributeError, KeyError) as exc:
        raise DataCorruptionError("gateway_terminal_segment_readback_invalid") from exc


def lookup_gateway_terminal_segment(paths, directory, name, *, deadline=None, stamp_only=False):
    relative = "/".join(_key(directory, name))
    with _index(paths, deadline=deadline) as db:
        row = db.execute(_ROW, (directory, name)).fetchone() if db is not None else None
    check_io_deadline(deadline)
    return _read_row(paths, row, relative, stamp_only=stamp_only) if row is not None else None


def _append(paths, bucket, tail, frame, max_bytes):
    parent = open_directory_beneath(paths.root, _SEGMENTS, create=True, require_dir_fd=True)
    try:
        segment, offset = tail or ("", 0)
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
        if segment:
            if not _SEGMENT.fullmatch(segment) or type(offset) is not int or offset <= 0:
                raise DataCorruptionError("gateway_terminal_segment_tail_invalid")
            fd = os.open(segment, flags, dir_fd=parent)
            with os.fdopen(fd, "r+b") as target:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size < offset:
                    raise DataCorruptionError("gateway_terminal_segment_committed_prefix_missing")
                if info.st_size == offset and (not max_bytes or offset + len(frame) <= max_bytes):
                    target.seek(offset)
                    target.write(frame)
                    target.flush()
                    os.fsync(fd)
                    return segment, offset
        # 中断可能留下未登记的尾部。给下一条记录另开段，永不截断原有段。
        segment = f"{bucket}-{uuid.uuid4().hex}.jsonl"
        fd = os.open(segment, flags | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        with os.fdopen(fd, "wb") as target:
            target.write(frame)
            target.flush()
            os.fsync(fd)
        os.fsync(parent)
        return segment, 0
    finally:
        os.close(parent)


def _frame(directory, name, raw, mtime_ns, legacy, now, max_bytes):
    relative = "/".join(_key(directory, name))
    if len(raw) > _MAX_BODY or max_bytes < 0:
        raise ValueError("gateway_terminal_segment_size_exceeded")
    digest = hashlib.sha256(raw).hexdigest()
    record = dict(published=0, schema_version="gateway_terminal_segment.v1", original_relpath=relative,
                  sha256=digest, packed_at=now, is_legacy=legacy, source_mtime_ns=mtime_ns,
                  body=base64.b64encode(raw).decode("ascii"))
    frame = json.dumps(record, separators=(",", ":")).encode("ascii") + b"\n"
    if max_bytes and len(frame) > max_bytes:
        raise ValueError("gateway_terminal_record_exceeds_segment_limit")
    return directory, relative, digest, raw, frame


def _confirm_frame(paths, row):
    # 只改固定的一字节提交位。它让丢失 SQLite 后的离线展开也能识别事务回滚遗留的完整尾帧。
    segment, offset = row[:2]
    parent = open_directory_beneath(paths.root, _SEGMENTS, require_dir_fd=True)
    try:
        fd = os.open(segment, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise DataCorruptionError("gateway_terminal_segment_identity_invalid")
            header = os.pread(fd, len(_COMMIT_PREFIX) + 2, offset)
            if header == _COMMIT_PREFIX + b"0,":
                if os.pwrite(fd, b"1", offset + len(_COMMIT_PREFIX)) != 1:
                    raise OSError("gateway_terminal_segment_commit_write_incomplete")
            elif header != _COMMIT_PREFIX + b"1,":
                raise DataCorruptionError("gateway_terminal_segment_commit_bit_invalid")
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def _publish(paths, name, members, *, legacy, now, period, max_bytes, deadline=None, database=None):
    """输入单条、请求与响应成对发表。宽限期和索引在同一短事务中可见。"""
    bucket = cold_segment_bucket(period, now)
    frames = [_frame(directory, name, raw, stamp, legacy, now, max_bytes) for directory, raw, stamp in members]
    rows, added = [], []
    connection = nullcontext(database) if database is not None else _index(paths, write=True, deadline=deadline)
    with connection as db:
        # 同 owner、同桶的一次追加最多一对。fsync 完成后才打开 SQLite 写事务。
        with locked_json_path(paths.root / "archive" / bucket, blocking=False):
            check_io_deadline(deadline)
            tail = db.execute("SELECT segment,size FROM tails WHERE bucket=?", (bucket,)).fetchone()
            for directory, relative, digest, raw, frame in frames:
                row = db.execute(_ROW, (directory, name)).fetchone()
                if row is None:
                    segment, offset = _append(paths, bucket, tail, frame, max_bytes)
                    tail = (segment, offset + len(frame))
                    row = segment, offset, len(frame), digest, relative, now, int(legacy)
                    added.append((directory, name, *row))
                if _read_row(paths, row, relative) != raw:
                    raise DataCorruptionError("gateway_terminal_segment_source_changed")
                rows.append(row)
            if added:
                with db:
                    db.executemany("INSERT INTO files VALUES(?,?,?,?,?,?,?,?,?)", added)
                    db.execute("INSERT OR REPLACE INTO tails VALUES(?,?,?)", (bucket, *tail))
            for row in rows:
                _confirm_frame(paths, row)
    return rows, len(added)


def _verify_publication(paths, name, members, rows):
    # 原件回收前重开正式定位器。提交在已被替换或移走的 SQLite inode 上不能作为删原件证明。
    with _index(paths) as db:
        for (directory, raw, _), row in zip(members, rows, strict=True):
            current = db.execute(_ROW, (directory, name)).fetchone() if db is not None else None
            if current != row or _read_row(paths, current, f"{directory}/{name}") != raw:
                raise DataCorruptionError("gateway_terminal_segment_publication_missing")


def _snapshot(paths, parts):
    return read_bytes_snapshot_beneath(paths.root, parts, max_bytes=_MAX_BODY, require_dir_fd=True)


def _remove_verified(paths, parts, before):
    parent = open_directory_beneath(paths.root, parts[:-1], expected_identities=before.parents,
                                    require_dir_fd=True)
    try:
        current = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
        observed = before.stat
        if ((current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns, current.st_ctime_ns,
             current.st_nlink) != (observed.st_dev, observed.st_ino, observed.st_size, observed.st_mtime_ns,
                                   observed.st_ctime_ns, 1)):
            raise DataCorruptionError("gateway_terminal_hot_generation_changed")
        os.unlink(parts[-1], dir_fd=parent)
        os.fsync(parent)
    finally:
        os.close(parent)


def _in_flight(paths, name):
    return any(_present(folder / name) for folder in (paths.inbox, paths.processing))


def _pack_input_locked(paths, name, *, now, period, max_bytes, grace, deadline=None, database=None):
    from .runtime_file_retention import _terminal_timestamp

    parts = _key("input_receipts", name)
    path = paths.root.joinpath(*parts)
    first = _snapshot(paths, parts)
    if first is None:
        return 0, 0
    value = json.loads(first.content)
    if not isinstance(value, dict) or _terminal_timestamp(paths, "input_receipts", path, value) is None:
        return 0, 0
    target = value.get("target_turn_id")
    if target is not None and not isinstance(target, str):
        raise ValueError("gateway_terminal_input_target_invalid")
    with ExitStack() as held:
        if target and target != path.stem:
            _key("input_receipts", target + ".json")
            if not held.enter_context(try_gateway_turn_transition(paths, target)):
                return 0, 0
        held.enter_context(locked_json_path(path, blocking=False))
        before = _snapshot(paths, parts)
        if (before is None or before.content != first.content or _in_flight(paths, name)
                or (target and _in_flight(paths, target + ".json"))):
            return 0, 0
        legacy = value.get("terminal_segment_generation") != value["prepared_payload_digest"]
        members = [("input_receipts", before.content, before.stat.st_mtime_ns)]
        rows, created = _publish(paths, name, members,
                                 legacy=legacy, now=now, period=period, max_bytes=max_bytes, deadline=deadline,
                                 database=database)
        row = rows[0]
        if row[-1] and now - row[-2] < grace:
            return int(created), 0
        _verify_publication(paths, name, members, rows)
        _remove_verified(paths, parts, before)
    release_moved_lock_sidecar(path)
    return int(created), 1


def _pack_pair_locked(paths, name, *, now, period, max_bytes, grace, deadline=None, database=None):
    from .durable_commit import TERMINAL_COMMIT_TOKEN
    from .owner_retention import _aged_archived_terminal
    from .recovery import _same_terminal_response, _terminal_projection_current_marker
    from .response_renderer import validate_gateway_terminal_envelope_report

    canonical = paths.terminal / name
    response = paths.responses / name
    if _in_flight(paths, name) or not (_present(canonical) or _present(response)):
        return 0, 0
    for directory, path in (("requests/terminal", canonical), ("responses", response)):
        if not _present(path) and lookup_gateway_terminal_segment(paths, directory, name, deadline=deadline) is None:
            return 0, 0
    with locked_json_path(canonical, blocking=False), locked_json_path(response, blocking=False):
        items = []
        for directory in ("requests/terminal", "responses"):
            parts = _key(directory, name)
            snapshot = _snapshot(paths, parts)
            raw = (lookup_gateway_terminal_segment(paths, directory, name, deadline=deadline)
                   if snapshot is None else snapshot.content)
            if raw is None:
                return 0, 0
            items.append((directory, parts, snapshot, raw))
        terminal, projected = (json.loads(item[3]) for item in items)
        marker = _terminal_projection_current_marker(paths, canonical)
        if (not marker or marker.get("capability_closeout_pending", False) is not False
                or not _aged_archived_terminal(terminal, canonical.stem, float("inf"))
                or not validate_gateway_terminal_envelope_report(terminal, request_id=canonical.stem).payload
                or not isinstance(projected, dict) or projected.get("id") != canonical.stem
                or marker.get(TERMINAL_COMMIT_TOKEN) != terminal.get(TERMINAL_COMMIT_TOKEN)
                or not _same_terminal_response(paths, canonical.stem, projected, terminal["terminal_response"])):
            return 0, 0
        token = terminal.get(TERMINAL_COMMIT_TOKEN)
        legacy = not (token and terminal.get("terminal_segment_generation") == token)
        hot = [item for item in items if item[2] is not None]
        members = [(directory, raw, snap.stat.st_mtime_ns) for directory, _, snap, raw in hot]
        rows, created = _publish(paths, name, members, legacy=legacy, now=now, period=period,
                                 max_bytes=max_bytes, deadline=deadline, database=database)
        if any(row[-1] and now - row[-2] < grace for row in rows):
            return created, 0
        _verify_publication(paths, name, members, rows)
        if _in_flight(paths, name) or _terminal_projection_current_marker(paths, canonical) != marker:
            return created, 0
        # 先移投影。中断时 canonical 仍可被既有恢复链补出 response。
        for _, parts, snapshot, _ in reversed(hot):
            _remove_verified(paths, parts, snapshot)
    for path in (canonical, response):
        release_moved_lock_sidecar(path)
    retire_gateway_turn_transition(paths, canonical.stem)
    return created, len(hot)


def write_consumed_gateway_input_locked(paths, receipt, *, period, max_bytes):
    """持原输入 T 的结算写者直接发表 consumed；旧热状态仅在段与索引可读后移走。"""
    from dataclasses import replace

    from .input_delivery_service import GatewayInputReceipt, _validate_prepared_request
    from .io import _mark_gateway_request_started, _return_inbox_after_receipt, gateway_cleanup_deadline
    from .recovery_pending_index import record_canonical_change
    from .runtime_file_retention import _terminal_timestamp

    payload = receipt.to_dict()
    name = receipt.request_id + ".json"
    parts = _key("input_receipts", name)
    path = paths.root.joinpath(*parts)
    deadline = gateway_cleanup_deadline()
    if _terminal_timestamp(paths, "input_receipts", path, payload) is None:
        return False
    with ExitStack() as held:
        target = receipt.target_turn_id
        if target and target != receipt.request_id:
            _key("input_receipts", target + ".json")
            if not held.enter_context(try_gateway_turn_transition(paths, target)):
                return False
        held.enter_context(locked_json_path(path, blocking=False))
        if _in_flight(paths, name) or (target and _in_flight(paths, target + ".json")):
            return False
        hot = _snapshot(paths, parts)
        if hot is not None:
            old = GatewayInputReceipt.from_dict(json.loads(hot.content))
            _validate_prepared_request(old)
            if old.request_id != receipt.request_id or old.prepared_payload_digest != receipt.prepared_payload_digest:
                raise DataCorruptionError("gateway_terminal_input_identity_changed")
            if old.state == "consumed":
                # 既存终态可能早于升级，写口重试不得缩短原件的七天保留期。
                if replace(old, updated_at=receipt.updated_at) != receipt:
                    raise DataCorruptionError("gateway_terminal_input_replay_conflict")
                return True
        previous = lookup_gateway_terminal_segment(paths, "input_receipts", name, deadline=deadline)
        if previous is None:
            raw = serialize_private_json_no_newline(payload).encode("utf-8")
            record_canonical_change(path, deadline=deadline)
            _mark_gateway_request_started()
        else:
            # 段已提交、进程在删除旧热前像前退出。用已发表正文判定同一次结算。
            stored = GatewayInputReceipt.from_dict(json.loads(previous))
            if replace(stored, updated_at=receipt.updated_at) != receipt:
                raise DataCorruptionError("gateway_terminal_input_replay_conflict")
            raw = previous
        members = [("input_receipts", raw, time.time_ns())]
        rows, _ = _publish(paths, name, members, legacy=False, now=time.time(),
                           period=period, max_bytes=max_bytes, deadline=deadline)
        _verify_publication(paths, name, members, rows)
        if hot is not None:
            _remove_verified(paths, parts, hot)
    release_moved_lock_sidecar(path)
    _return_inbox_after_receipt(path, payload)
    return True


def pack_completed_gateway_terminal(paths: GatewayPaths, request_id: str, *, period: str = "day",
                                    max_bytes: int = _DEFAULT_BYTES, now: float | None = None) -> tuple[int, int]:
    """供新请求投影结清后的生产者调用。已在维护中登记的老记录保留原冷静期。"""
    name = request_id + ".json"
    _key("requests/terminal", name)
    with try_gateway_turn_transition(paths, request_id) as acquired:
        if not acquired:
            return 0, 0
        return _pack_pair_locked(paths, name, now=time.time() if now is None else now,
                                 period=period, max_bytes=max_bytes, grace=7 * 86400)


def compact_legacy_gateway_terminal_slice(paths: GatewayPaths, *, max_entries: int = 128, max_ms: int = 75,
                                          period: str = "day", max_bytes: int = 50 * 1024 * 1024,
                                          unlink_grace_seconds: float = 7 * 86400,
                                          now: float | None = None) -> dict:
    """每片保存目录续点。首次发表时间决定宽限期，源文件 mtime 不参与计算。"""
    from .standalone_sources import StandaloneSourceUnproven

    timestamp = time.time() if now is None else now
    cold_segment_bucket(period, timestamp)
    if min(max_entries, max_ms, max_bytes, unlink_grace_seconds) < 0 or not math.isfinite(unlink_grace_seconds):
        raise ValueError("invalid_gateway_terminal_slice_budget")
    deadline = time.monotonic() + max_ms / 1000
    result = dict(scanned_entries=0, packed=0, unlinked=0, skipped=0, errors=[], complete=False)
    if not max_entries or not max_ms:
        return result
    # 只有成对终态才合并；孤立 response 始终留给原请求恢复链。
    directories = ("input_receipts", "requests/terminal", "responses")
    if not paths.root.is_dir():
        result["complete"] = True
        return result
    try:
        with _index(paths, write=True, deadline=deadline) as db, locked_json_path(
            paths.root / "archive" / "terminal-segment-scan", blocking=False,
        ):
            with db:
                db.execute("INSERT INTO policy VALUES(1,?,?) ON CONFLICT(id) DO UPDATE SET "
                           "period=excluded.period,max_bytes=excluded.max_bytes WHERE "
                           "period<>excluded.period OR max_bytes<>excluded.max_bytes", (period, max_bytes))
            existing = db.execute("SELECT state FROM scan WHERE id=1").fetchone()
            state = json.loads(existing[0]) if existing else {}
            idx = state.get("directory", 0)
            cursor = state.get("cursor", {})
            pending = state.get("pending", [])
            finished = state.get("finished", False)
            while time.monotonic() < deadline and result["scanned_entries"] < max_entries:
                directory = directories[idx]
                if not pending:
                    if finished:
                        idx += 1
                        cursor, finished = {}, False
                        if idx == len(directories):
                            idx = 0
                            result["complete"] = True
                            break
                        continue
                    pending, cursor, finished = directory_page(
                        paths.root, tuple(directory.split("/")), cursor, min(32, max_entries - result["scanned_entries"]),
                    )
                    if not pending:
                        continue
                name = pending.pop(0)
                result["scanned_entries"] += 1
                if not name.endswith(".json") or name.startswith("."):
                    continue
                try:
                    _key(directory, name)
                    if directory == "responses" and (paths.terminal / name).exists():
                        continue
                    with try_gateway_turn_transition(paths, name[:-5]) as acquired:
                        if not acquired or _in_flight(paths, name):
                            result["skipped"] += 1
                            continue
                        operation = _pack_input_locked if idx == 0 else _pack_pair_locked
                        packed, unlinked = operation(paths, name, now=timestamp, period=period,
                                                     max_bytes=max_bytes, grace=unlink_grace_seconds, deadline=deadline,
                                                     database=db)
                        result["packed"] += packed
                        result["unlinked"] += unlinked
                        result["skipped"] += int(not packed and not unlinked)
                except (ValueError, TypeError, OSError, sqlite3.Error, DataCorruptionError, StandaloneSourceUnproven) as exc:
                    if isinstance(exc, (BlockingIOError, TimeoutError)) and time.monotonic() >= deadline:
                        pending.insert(0, name)
                        break
                    result["skipped"] += 1
                    if not isinstance(exc, (BlockingIOError, TimeoutError)):
                        result["errors"].append({"path": f"{directory}/{name}", "reason": type(exc).__name__})
            state = dict(directory=idx, cursor=cursor, pending=pending, finished=finished)
            with db:
                db.execute("INSERT OR REPLACE INTO scan VALUES(1,?)", (json.dumps(state),))
    except (OSError, ValueError, sqlite3.Error, DataCorruptionError) as exc:
        result["errors"].append({"path": _INDEX, "reason": type(exc).__name__})
    return result


def unpack_segments_to_legacy(paths: GatewayPaths, *, since_ts: float | None = None) -> dict:
    """离线展开。段自身带完整路径和摘要；已有不同内容的热原件始终保留。"""
    if since_ts is not None and not math.isfinite(since_ts):
        raise ValueError("invalid_gateway_unpack_timestamp")
    result = dict(restored=0, unchanged=0, conflicts=0, invalid=0)
    try:
        folder = open_directory_beneath(paths.root, _SEGMENTS, require_dir_fd=True)
    except FileNotFoundError:
        return result
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if not _SEGMENT.fullmatch(entry.name):
                    continue
                try:
                    fd = open_readonly_file_beneath(paths.root, (*_SEGMENTS, entry.name))
                    with os.fdopen(fd, "rb") as source:
                        if os.fstat(fd).st_nlink != 1:
                            raise ValueError("gateway_terminal_segment_multiple_links")
                        while frame := source.readline(_MAX_FRAME + 1):
                            if len(frame) > _MAX_FRAME:
                                result["invalid"] += 1
                                while frame and not frame.endswith(b"\n"):
                                    frame = source.readline(_MAX_FRAME + 1)
                                continue
                            try:
                                record, raw = _decode(frame)
                                if not record["published"] or (since_ts is not None and record["packed_at"] < since_ts):
                                    continue
                                parts = tuple(record["original_relpath"].split("/"))
                                with locked_rooted_json_path(paths.root, parts):
                                    current = _snapshot(paths, parts)
                                    if current is None:
                                        write_bytes_atomic_beneath(paths.root, parts, raw)
                                        result["restored"] += 1
                                    elif current.content == raw:
                                        result["unchanged"] += 1
                                    else:
                                        result["conflicts"] += 1
                            except (OSError, ValueError, AttributeError, KeyError, TypeError):
                                result["invalid"] += 1
                except (OSError, ValueError):
                    result["invalid"] += 1
    finally:
        os.close(folder)
    return result
