"""Gateway 延迟消息队列及 canonical 请求定位；旧历史按固定切片重建，未追平不猜测缺失。"""
from __future__ import annotations

import atexit
import json
import logging
import os
import sqlite3
import stat
import threading
import time
from collections import OrderedDict
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path

from ..common.json_io import locked_json_path
from ..common.nofollow_fs import ensure_private_dir
from ..concurrency.retry import jittered_backoff
from ..conversation.message_scan import (
    TRANSCRIPT_MAX_SEGMENT_BYTES,
    TranscriptReader,
    is_verified_transcript_rotation_predecessor,
    transcript_coverage_generation,
    transcript_manifest,
)
from ..conversation.models import MessageLogEntry
from ..io.sqlite_pool import open_budgeted_sqlite
from ..io.sqlite_scope import (
    connect_projection_sqlite,
    retire_borrowed_connection,
    scoped_connection,
    sqlite_connection_factory,
)
from ..runtime_db.recovery_guard import (
    RuntimeDatabaseDeferred,
    runtime_db_corruption_recovery_pending,
)
from ..runtime_errors import DataCorruptionError
from ..turn_end import normalize_turn_end_reason


class HistoryIndexPending(DataCorruptionError):
    """本轮已推进有界重建，但还不能裁决请求是否存在。"""


class HistoryLedgerChanged(BlockingIOError):
    """同一安全账本的并发发表使原仅读快照须重取。"""

    error_code = "GATEWAY_HISTORY_LEDGER_VERSION_BUSY"


_LEDGER_CORE_TABLES = frozenset({"coverage", "facts", "repairs"})
_LEDGER_SCHEMA_LOCK = threading.Lock()
_LEDGER_SCHEMA_INSTALLED: OrderedDict[tuple[str, int, int], int] = OrderedDict()
_LEDGER_SCHEMA_MAX_ENTRIES = 2048


def _ledger_schema_key(path: Path, info: os.stat_result) -> tuple[str, int, int]:
    return (str(path.absolute()), info.st_dev, info.st_ino)


def _ledger_schema_cached(path: Path, info: os.stat_result) -> int | None:
    if not info.st_size and not Path(str(path.absolute()) + "-wal").exists():
        return None
    key = _ledger_schema_key(path, info)
    with _LEDGER_SCHEMA_LOCK:
        version = _LEDGER_SCHEMA_INSTALLED.get(key)
        if version is not None:
            _LEDGER_SCHEMA_INSTALLED.move_to_end(key)
        return version


def _remember_ledger_schema(path: Path, info: os.stat_result, schema_version: int) -> None:
    key = _ledger_schema_key(path, info)
    with _LEDGER_SCHEMA_LOCK:
        _LEDGER_SCHEMA_INSTALLED[key] = schema_version
        _LEDGER_SCHEMA_INSTALLED.move_to_end(key)
        while len(_LEDGER_SCHEMA_INSTALLED) > _LEDGER_SCHEMA_MAX_ENTRIES:
            _LEDGER_SCHEMA_INSTALLED.popitem(last=False)


def _forget_ledger_schema(path: Path, info: os.stat_result | None = None) -> None:
    abs_path = str(path.absolute())
    with _LEDGER_SCHEMA_LOCK:
        if info is not None:
            _LEDGER_SCHEMA_INSTALLED.pop((abs_path, info.st_dev, info.st_ino), None)
        else:
            for key in [k for k in _LEDGER_SCHEMA_INSTALLED if k[0] == abs_path]:
                del _LEDGER_SCHEMA_INSTALLED[key]


def _prepare_history_schema(conn, *, empty_birth):
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    if tables >= _LEDGER_CORE_TABLES:
        if "coverage_revision" not in tables:
            conn.execute('CREATE TABLE IF NOT EXISTS coverage_revision(thread TEXT PRIMARY KEY, revision TEXT NOT NULL)')
        return
    if tables or not empty_birth:
        raise DataCorruptionError("GATEWAY_HISTORY_REPAIR_SCHEMA_MISSING: preserve original ledger for repair")
    conn.execute('PRAGMA auto_vacuum=INCREMENTAL')
    conn.execute('PRAGMA journal_mode=WAL')
    conn.executescript('''
        BEGIN IMMEDIATE;
        CREATE TABLE coverage(thread TEXT PRIMARY KEY, identity TEXT, cursor INTEGER, stamp TEXT);
        CREATE TABLE coverage_revision(thread TEXT PRIMARY KEY, revision TEXT NOT NULL);
        CREATE TABLE facts(thread TEXT, request TEXT, role TEXT, part TEXT,
            attempt TEXT, reason TEXT, channel_message TEXT,
            PRIMARY KEY(thread,request,role,part,attempt,reason,channel_message));
        CREATE INDEX completed_lookup ON facts(thread,request,role,part,reason,attempt);
        CREATE INDEX channel_lookup ON facts(thread,role,channel_message);
        CREATE TABLE repairs(id INTEGER PRIMARY KEY, source TEXT UNIQUE,
            thread TEXT NOT NULL, request TEXT NOT NULL, final INTEGER NOT NULL,
            queued INTEGER NOT NULL, payload TEXT NOT NULL);
        CREATE INDEX repair_order ON repairs(thread,queued,id);
        COMMIT;
    ''')


def _is_transient_sqlite_lock_error(exc: BaseException) -> bool:
    """只匹配瞬时 SQLITE_BUSY / SQLITE_LOCKED，绝不掩盖损坏或结构异常。"""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, "sqlite_errorcode", 0)
    if code:
        return (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    msg = str(exc).lower()
    return "database is locked" in msg or "database table is locked" in msg


class GatewayHistoryLedger:
    def __init__(self, store):
        self.store = store
        self.path = Path(store.storage.root) / '.gateway-history.sqlite3'

    @contextmanager
    def read_connection(self, *, blocking=True, sqlite_timeout=5.0):
        """无文件锁借用只读 WAL 快照连接；库未建好或 WAL 过渡中时返回 None，不写盘、不提交。"""
        abs_path = self.path.absolute()
        wait_s = 0.0 if not blocking else max(0.0, float(sqlite_timeout))

        def _sidecar(suffix: str):
            try:
                s_info = Path(str(abs_path) + suffix).lstat()
            except FileNotFoundError:
                return None
            if not stat.S_ISREG(s_info.st_mode):
                raise DataCorruptionError("GATEWAY_LEDGER_PATH_UNSAFE: expected private regular file")
            # SQLite 关闭最后一条连接摘除 WAL/SHM 时，lstat 可能短暂看到 st_nlink==0 的过渡态；按不存在处理。
            if s_info.st_nlink == 0 and suffix in ("-wal", "-shm"):
                return None
            if s_info.st_nlink != 1:
                raise DataCorruptionError("GATEWAY_LEDGER_PATH_UNSAFE: expected private regular file")
            return s_info

        for _attempt in range(3):
            try:
                info = abs_path.lstat()
            except FileNotFoundError:
                yield None
                return
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise DataCorruptionError("GATEWAY_LEDGER_PATH_UNSAFE: expected private regular file")
            wal_info = _sidecar("-wal")
            shm_info = _sidecar("-shm")
            journal_info = _sidecar("-journal")
            if not info.st_size and wal_info is None:
                yield None
                return

            def _verify_schema_ro(ro_conn, *, db_info=info) -> bool:
                cached_version = _ledger_schema_cached(abs_path, db_info)
                current_version = ro_conn.execute("PRAGMA schema_version").fetchone()[0]
                if cached_version is not None and cached_version == current_version:
                    return True
                tables = {row[0] for row in ro_conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
                if not (tables >= _LEDGER_CORE_TABLES and "coverage_revision" in tables):
                    return False
                _remember_ledger_schema(abs_path, db_info, current_version)
                return True

            if wal_info is None and shm_info is None and journal_info is None:
                if runtime_db_corruption_recovery_pending(abs_path):
                    yield None
                    return
                uri = abs_path.as_uri() + "?mode=ro&immutable=1"
                conn = None
                retry = False
                data_version = None

                def _cold_snapshot_intact(*, ro_conn=None, expected_data_version=None) -> bool:
                    try:
                        current = abs_path.lstat()
                    except FileNotFoundError:
                        return False
                    if (
                        (current.st_dev, current.st_ino, current.st_size,
                         current.st_mtime_ns, current.st_ctime_ns, current.st_nlink)
                        != (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, 1)
                        or any(_sidecar(s) is not None for s in ("-wal", "-shm", "-journal"))
                        or runtime_db_corruption_recovery_pending(abs_path)
                    ):
                        return False
                    if ro_conn is not None and expected_data_version is not None:
                        return ro_conn.execute("PRAGMA data_version").fetchone()[0] == expected_data_version
                    return True

                try:
                    conn = open_budgeted_sqlite(
                        abs_path, uri, uri=True, timeout=wait_s, factory=sqlite_connection_factory()
                    )
                    try:
                        conn.execute("PRAGMA query_only=ON")
                        conn.execute("BEGIN")
                        if not _verify_schema_ro(conn):
                            conn.rollback()
                            conn.close()
                            conn = None
                        else:
                            data_version = conn.execute("PRAGMA data_version").fetchone()[0]
                            if not _cold_snapshot_intact(ro_conn=conn, expected_data_version=data_version):
                                conn.rollback()
                                conn.close()
                                conn = None
                                retry = not runtime_db_corruption_recovery_pending(abs_path)
                    except BaseException:
                        if conn is not None:
                            conn.close()
                            conn = None
                        raise
                except RuntimeDatabaseDeferred:
                    if not runtime_db_corruption_recovery_pending(abs_path):
                        raise
                    conn = None
                except sqlite3.DatabaseError as exc:
                    if getattr(exc, "sqlite_errorcode", 0) & 255 not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
                        raise
                    _forget_ledger_schema(abs_path, info)
                    conn = None
                if retry:
                    continue
                caller_exc = None
                try:
                    yield conn
                except BaseException as exc:
                    caller_exc = exc
                    if conn is not None and isinstance(exc, sqlite3.DatabaseError):
                        if not _cold_snapshot_intact():
                            raise HistoryLedgerChanged("history version changed during immutable read") from exc
                    raise
                finally:
                    try:
                        if conn is not None and caller_exc is None:
                            if not _cold_snapshot_intact(ro_conn=conn, expected_data_version=data_version):
                                raise HistoryLedgerChanged("history version changed during immutable verification")
                    finally:
                        if conn is not None:
                            try:
                                if conn.in_transaction:
                                    conn.rollback()
                            finally:
                                conn.close()
                return

            if wal_info is None or shm_info is None:
                if _attempt < 2:
                    time.sleep(0.001)
                    continue
                yield None
                return

            conn = None
            with ExitStack() as stack:
                def connect_ro():
                    return connect_projection_sqlite(
                        abs_path, read_only=True, timeout=max(0.0, float(sqlite_timeout)), reusable=True
                    )

                def begin(ro_conn):
                    ro_conn.execute(f"PRAGMA busy_timeout={int(wait_s * 1000)}")
                    ro_conn.execute("PRAGMA query_only=ON")
                    ro_conn.execute("BEGIN")
                    if not _verify_schema_ro(ro_conn):
                        raise DataCorruptionError("GATEWAY_HISTORY_REPAIR_SCHEMA_MISSING: preserve original ledger for repair")

                try:
                    conn = stack.enter_context(
                        scoped_connection(
                            abs_path, True, connect_ro, admission_wait_seconds=wait_s,
                            shared=(type(self).__qualname__, "read"), prepare=begin,
                        )
                    )
                    current = abs_path.lstat()
                    if (current.st_dev, current.st_ino, current.st_nlink) != (info.st_dev, info.st_ino, 1):
                        retire_borrowed_connection(conn, DataCorruptionError("GATEWAY_LEDGER_PATH_REPLACED: read retired"))
                        stack.close()
                        conn = None
                except RuntimeDatabaseDeferred:
                    if not runtime_db_corruption_recovery_pending(abs_path):
                        raise
                    conn = None
                except DataCorruptionError:
                    _forget_ledger_schema(abs_path, info)
                    conn = None
                except sqlite3.DatabaseError as exc:
                    code = getattr(exc, "sqlite_errorcode", 0) & 255
                    if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
                        _forget_ledger_schema(abs_path, info)
                        conn = None
                    elif code in (sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_READONLY) and _attempt < 2:
                        continue
                    else:
                        raise
                caller_exc = None
                try:
                    yield conn
                except BaseException as exc:
                    caller_exc = exc
                    raise
                finally:
                    if conn is not None and caller_exc is None:
                        try:
                            current = abs_path.lstat()
                        except FileNotFoundError:
                            current = None
                        if current is None or (current.st_dev, current.st_ino, current.st_nlink) != (info.st_dev, info.st_ino, 1):
                            err = DataCorruptionError("GATEWAY_LEDGER_PATH_REPLACED: read retired")
                            retire_borrowed_connection(conn, err)
                            raise err
                return
        yield None

    @contextmanager
    def connection(self, *, blocking=True, sqlite_timeout=5.0, repair_thread=None, read_only=False, durable=False):
        if read_only:
            with self.read_connection(blocking=blocking, sqlite_timeout=sqlite_timeout) as conn:
                yield conn
            return
        ensure_private_dir(self.path.parent)
        abs_path = self.path.absolute()
        needs_birth_lock = False
        if repair_thread is None:
            try:
                pre_info = abs_path.lstat()
            except FileNotFoundError:
                needs_birth_lock = True
            else:
                if (not stat.S_ISREG(pre_info.st_mode) or pre_info.st_nlink != 1
                        or (not pre_info.st_size and not Path(str(abs_path) + "-wal").exists())
                        or stat.S_IMODE(pre_info.st_mode) != 0o600
                        or _ledger_schema_cached(abs_path, pre_info) is None):
                    needs_birth_lock = True
        # 仅在建库出生/权限修复/表结构升级时取文件锁；稳态调用跳过路径锁，由 SQLite WAL 短事务仲裁。
        scope = locked_json_path(self.path, blocking=blocking) if needs_birth_lock else nullcontext()
        with scope:
            if repair_thread is None:
                try:
                    fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY |
                                 getattr(os, 'O_NOFOLLOW', 0), 0o600)
                except FileExistsError:
                    pass
                else:
                    os.close(fd)
            info = self.path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise DataCorruptionError("GATEWAY_LEDGER_PATH_UNSAFE: expected private regular file")
            if repair_thread is None and stat.S_IMODE(info.st_mode) != 0o600:
                os.chmod(self.path, 0o600, follow_symlinks=False)

            def connect():
                uri = abs_path.as_uri() + "?mode=rw"
                conn = (connect_projection_sqlite(abs_path, timeout=sqlite_timeout, reusable=True)
                        if os.name == "posix" else
                        sqlite3.connect(uri, uri=True, timeout=sqlite_timeout, factory=sqlite_connection_factory()))
                try:
                    conn.execute('PRAGMA synchronous=NORMAL')
                    conn.execute('PRAGMA journal_size_limit=1048576')
                    return conn
                except BaseException:
                    conn.close()
                    raise

            def prepare(conn):
                busy_ms = 0 if not blocking else int(max(0.0, float(sqlite_timeout)) * 1000)
                conn.execute(f'PRAGMA busy_timeout={busy_ms}')
                conn.execute('PRAGMA synchronous=FULL' if durable else 'PRAGMA synchronous=NORMAL')
                if repair_thread is None:
                    cached_version = _ledger_schema_cached(abs_path, info)
                    current_version = conn.execute('PRAGMA schema_version').fetchone()[0]
                    if cached_version is None or cached_version != current_version:
                        _forget_ledger_schema(abs_path, info)
                        _prepare_history_schema(conn, empty_birth=not info.st_size)
                        post_info = self.path.lstat()
                        post_version = conn.execute('PRAGMA schema_version').fetchone()[0]
                        _remember_ledger_schema(abs_path, post_info, post_version)

            max_retries = 3 if (blocking and float(sqlite_timeout) > 0) else 0
            retry_attempt = 0
            while True:
                cm = scoped_connection(
                    self.path, False, connect, admission_wait_seconds=sqlite_timeout,
                    scope_tag=(type(self).__qualname__, "write") if os.name == "posix" else None,
                    prepare=prepare,
                )
                conn = None
                entered = False
                try:
                    conn = cm.__enter__()
                    entered = True
                    current = self.path.lstat()
                    if (current.st_dev, current.st_ino, current.st_nlink) != (info.st_dev, info.st_ino, 1):
                        raise DataCorruptionError("GATEWAY_LEDGER_PATH_REPLACED: index transaction not_started")
                    conn.execute('BEGIN' if repair_thread is not None else 'BEGIN IMMEDIATE')
                except BaseException as exc:
                    if entered:
                        try:
                            if conn.in_transaction:
                                conn.rollback()
                        finally:
                            cm.__exit__(type(exc), exc, exc.__traceback__)
                    if retry_attempt < max_retries and _is_transient_sqlite_lock_error(exc):
                        retry_attempt += 1
                        time.sleep(jittered_backoff(retry_attempt, base_delay=0.01, max_delay=0.08))
                        continue
                    raise
                break
            try:
                yield conn
                current = self.path.lstat()
                if (current.st_dev, current.st_ino, current.st_nlink) != (info.st_dev, info.st_ino, 1):
                    raise DataCorruptionError("GATEWAY_LEDGER_PATH_REPLACED: inspect original effects before retry")
                conn.commit()
            except BaseException as exc:
                try:
                    conn.rollback()
                finally:
                    cm.__exit__(type(exc), exc, exc.__traceback__)
                raise
            else:
                cm.__exit__(None, None, None)

    def _snapshot(self, thread):
        path = self.store.storage.message_path(thread)
        if not path.exists() and transcript_manifest(path) is None:
            return 'missing', 0, 'missing'
        with TranscriptReader(path) as reader:
            stat = os.fstat(reader.hot.fileno())
            identity = json.dumps([stat.st_dev, stat.st_ino, reader.base,
                                   (reader.manifest or {}).get('chain_sha256', '')])
            return identity, reader.end, json.dumps([stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns])

    @staticmethod
    def _coverage_proof(conn, thread, coverage):
        row = conn.execute('SELECT revision FROM coverage_revision WHERE thread=?', (thread,)).fetchone()
        if row is None or coverage is None:
            return None
        proof = json.loads(row[0])
        if not isinstance(proof, dict) or proof.get("coverage") != list(coverage):
            return None
        return proof

    @staticmethod
    def covered_revision(conn, thread, coverage):
        proof = GatewayHistoryLedger._coverage_proof(conn, thread, coverage)
        return json.dumps(proof.get("revision")) if proof is not None else None

    def append_index_ready(self, conn, thread, *, progress=None, read_only: bool = False):
        """提交者只追加已经覆盖的账本及紧随原正常提交的小尾段。"""
        identity, end, stamp = self._snapshot(thread)
        row = conn.execute('SELECT identity,cursor,stamp FROM coverage WHERE thread=?', (thread,)).fetchone()
        if row is not None and tuple(row) == (identity, end, stamp):
            revision = self.store.messages.history_revision(thread)
            if self.covered_revision(conn, thread, row) == json.dumps(revision):
                if progress is not None:
                    progress["verified_revision"] = revision
                return True
            if progress is not None:
                progress.pop("verified_revision", None)
            return False if read_only else self.catch_up(conn, thread, progress=progress)
        if progress is not None:
            progress.pop("verified_revision", None)
        if read_only:
            return False
        if end == 0:
            return self.catch_up(conn, thread, progress=progress)
        if row is not None and type(row[1]) is int and 0 <= row[1] <= end and end - row[1] <= 256 * 1024:
            # 空账本的首条原文才有 inode；用原空修订证明区分首次创建和既有原文被替换。
            if row[1] < end and (
                row[0] == identity or (tuple(row) == ('missing', 0, 'missing')
                                       and self.covered_revision(conn, thread, row) == json.dumps((None, None)))
            ):
                return self.catch_up(conn, thread, progress=progress)
            if row[0] != identity:
                return self.catch_up(conn, thread, progress=progress, rotation_rebind_only=True)
        return False

    def catch_up(self, conn, thread, *, progress=None, rotation_rebind_only: bool = False):
        revision = self.store.messages.history_revision(thread)
        identity, end, stamp = self._snapshot(thread)
        removed = 0
        previous = conn.execute('SELECT identity,cursor,stamp FROM coverage WHERE thread=?', (thread,)).fetchone()
        source_path = self.store.storage.message_path(thread)
        try:
            previous_proof = self._coverage_proof(conn, thread, previous) if previous is not None else None
        except (TypeError, ValueError, RecursionError):
            previous_proof = None
        previous_generation = previous_proof.get('rotation_generation') if previous_proof is not None else None
        valid = False
        rebound = False
        if previous is not None and type(previous[1]) is int and 0 <= previous[1] <= end:
            if previous[0] == identity:
                valid = previous[1] != end or previous[2] == stamp
            else:
                rebound = is_verified_transcript_rotation_predecessor(
                    source_path, previous[0], identity, old_stamp=previous[2], old_generation=previous_generation
                )
                valid = rebound
        cursor = previous[1] if valid else 0
        if rotation_rebind_only and (not valid or end - cursor > 256 * 1024):
            # 在线提交只消费已验证的轮转和有界尾部，重置仍由后台逐片推进。
            return False
        reset_batch = ('DELETE FROM facts WHERE rowid IN '
                       '(SELECT rowid FROM facts WHERE thread=? LIMIT 500)')
        if not valid and conn.execute(
            'SELECT 1 FROM facts WHERE thread=? LIMIT 1 OFFSET 500', (thread,)
        ).fetchone():
            removed = conn.execute(reset_batch, (thread,)).rowcount
            conn.execute('DELETE FROM coverage_revision WHERE thread=?', (thread,))
            conn.execute('INSERT OR REPLACE INTO coverage VALUES(?,?,?,?)', (thread, 'reset', 0, ''))
            if progress is not None:
                progress.update(cursor_before=0, cursor_after=0, source_end=end, reset_removed=removed)
                progress.pop("verified_revision", None)
            return False
        cursor_before = cursor
        rows = []
        if cursor < end:
            start = cursor
            with TranscriptReader(source_path) as reader:
                reader.seek(cursor)
                for _ in range(500):
                    remaining = min(end - cursor, 1024 * 1024 - (cursor - start))
                    if remaining <= 0:
                        break
                    raw = reader.readline(remaining + 1)
                    if len(raw) > remaining:
                        if cursor != start:
                            break
                        # 原canonical允许单条大消息；只对首条借用现有64MiB上限，随后结束此片。
                        reader.seek(cursor)
                        raw = reader.readline(TRANSCRIPT_MAX_SEGMENT_BYTES + 1)
                        if len(raw) > TRANSCRIPT_MAX_SEGMENT_BYTES:
                            raise HistoryIndexPending("GATEWAY_HISTORY_ROW_EXCEEDS_BUDGET: unchanged cursor, no append")
                    if not raw.endswith(b"\n"):
                        raise DataCorruptionError("GATEWAY_HISTORY_TRUNCATED: no complete canonical row")
                    cursor = reader.tell()
                    try:
                        value = json.loads(raw)
                    except (ValueError, UnicodeError):
                        if reader.manifest is not None:
                            raise DataCorruptionError("GATEWAY_HISTORY_COLD_ROW_INVALID: index not complete") from None
                        logging.getLogger(__name__).warning("JSONL_ROW_SKIPPED context=gateway.dedupe offset=%s", cursor - len(raw))
                        continue
                    if not isinstance(value, dict):
                        if reader.manifest is not None:
                            raise DataCorruptionError("GATEWAY_HISTORY_COLD_ROW_INVALID: index not complete")
                        logging.getLogger(__name__).warning("JSONL_ROW_SKIPPED context=gateway.dedupe offset=%s", cursor - len(raw))
                        continue
                    rows.append(MessageLogEntry.from_dict(value))
        # BEGIN 保留原覆盖快照，解析原文时不占 SQLite 写锁；如果另一线程
        # 已先提交，由 SQLITE_BUSY_SNAPSHOT 退回维护队列。
        if not valid:
            removed = conn.execute(reset_batch, (thread,)).rowcount
        for row in rows:
            metadata = row.metadata if isinstance(row.metadata, dict) else {}
            conn.execute('INSERT OR IGNORE INTO facts VALUES(?,?,?,?,?,?,?)', (
                thread, str(metadata.get('gateway_request_id') or ''), row.role,
                str(metadata.get('assistant_part_id') or 'final').strip() or 'final',
                str(metadata.get('gateway_execution_attempt_id') or ''),
                normalize_turn_end_reason(metadata.get('turn_end_reason')), row.channel_message_id))
        current_identity, current_end, current_stamp = self._snapshot(thread)
        if identity != current_identity or current_end < end or (current_end == end and current_stamp != stamp):
            raise DataCorruptionError('GATEWAY_HISTORY_SOURCE_CHANGED: canonical changed during indexing')
        current_revision = self.store.messages.history_revision(thread)
        covered = cursor == current_end and current_revision == revision
        if (valid and not rows and covered and previous == (identity, cursor, current_stamp)
                and self.covered_revision(conn, thread, previous) == json.dumps(revision)):
            if progress is not None:
                progress.update(cursor_before=cursor_before, cursor_after=cursor, source_end=current_end,
                                reset_removed=removed, source_advanced=current_end > end or current_revision != revision,
                                verified_revision=revision)
            return True
        conn.execute('INSERT OR REPLACE INTO coverage VALUES(?,?,?,?)', (thread, identity, cursor, current_stamp))
        if covered:
            proof = {"revision": revision, "coverage": (identity, cursor, current_stamp)}
            generation = transcript_coverage_generation(source_path, identity, current_stamp)
            if generation is not None:
                token, origin_stamp = generation
                if (not cursor_before or rebound or previous_generation == token
                        or (previous[0] == identity and previous[2] in {origin_stamp, current_stamp})):
                    # 记录本次完整覆盖观察到的追加代次，后续合法追加保持该代次。
                    proof['rotation_generation'] = token
            conn.execute('INSERT OR REPLACE INTO coverage_revision VALUES(?,?)', (thread, json.dumps(proof)))
        else:
            conn.execute('DELETE FROM coverage_revision WHERE thread=?', (thread,))
        if progress is not None:
            progress.update(cursor_before=cursor_before, cursor_after=cursor, source_end=current_end,
                            reset_removed=removed, source_advanced=current_end > end or current_revision != revision)
            if covered:
                progress["verified_revision"] = revision
            else:
                progress.pop("verified_revision", None)
        return covered

    def matches(self, conn, thread, *, role, request_id, channel_message_id,
                assistant_part_id, execution_attempt_id='', turn_end_reason=''):
        base = (thread, request_id, role)
        if role != 'assistant':
            if conn.execute('SELECT 1 FROM facts WHERE thread=? AND request=? AND role=? LIMIT 1', base).fetchone():
                return True
            return bool(channel_message_id and conn.execute(
                'SELECT 1 FROM facts WHERE thread=? AND role=? AND channel_message=? LIMIT 1',
                (thread, role, channel_message_id)).fetchone())
        # 每个分支使用精确复合索引，不随当前请求的历史尝试数线性扫描。
        completed_sql = "SELECT 1 FROM facts WHERE thread=? AND request=? AND role=? AND part='final' AND reason='completed'"
        completed_params = list(base)
        if assistant_part_id != 'final':
            completed_sql += ' AND attempt != ?'
            completed_params.append(execution_attempt_id)
        if conn.execute(completed_sql + ' LIMIT 1', completed_params).fetchone():
            return True
        query = 'SELECT 1 FROM facts WHERE thread=? AND request=? AND role=? AND part=?'
        params = [*base, assistant_part_id]
        if execution_attempt_id:
            query += " AND attempt IN ('',?)"
            params.append(execution_attempt_id)
        if assistant_part_id == 'final' and normalize_turn_end_reason(turn_end_reason) == 'completed':
            query += " AND reason IN ('','completed')"
        return conn.execute(query + ' LIMIT 1', params).fetchone() is not None

    def import_repair(self, conn, source, payload, queued):
        metadata = payload.get('metadata') if isinstance(payload.get('metadata'), dict) else {}
        when = metadata.get('gateway_repair_queued_at_ns')
        conn.execute('INSERT OR IGNORE INTO repairs(source,thread,request,final,queued,payload) VALUES(?,?,?,?,?,?)', (
            source, str(payload.get('thread_id') or ''), str(metadata.get('gateway_request_id') or ''),
            int(str(metadata.get('assistant_part_id') or 'final') == 'final'),
            when if type(when) is int else queued, json.dumps(payload, ensure_ascii=False)))


# 旧平铺目录没有可持久化的分页索引；有限、可关闭的目录游标只负责迁移发现。
# 进程重启可重扫，已提交的队列按source去重；未遍历完整前不消费候选。
_DISCOVERY = OrderedDict()
_DISCOVERY_LOCK = threading.Lock()


def legacy_repair_page(directory, limit=1000, *, progress=None):
    key = str(directory)
    stamp = directory.stat()
    identity = (stamp.st_dev, stamp.st_ino, stamp.st_mtime_ns, stamp.st_ctime_ns)
    now = time.monotonic()
    with _DISCOVERY_LOCK:
        for stale_key, item in list(_DISCOVERY.items()):
            if now - item[3] > 300 or (stale_key == key and item[0] != identity):
                item[1].close()
                del _DISCOVERY[stale_key]
        item = _DISCOVERY.pop(key, None)
        if item is None:
            while len(_DISCOVERY) >= 64:
                _, old = _DISCOVERY.popitem(last=False)
                old[1].close()
            stack = ExitStack()
            try:
                iterator = stack.enter_context(os.scandir(directory))
            except BaseException:
                stack.close()
                raise
            item = (identity, stack, iterator, now)
        rows = []
        try:
            for _ in range(limit):
                rows.append(next(item[2]))
        except StopIteration:
            item[1].close()
            rows.sort(key=lambda entry: entry.name)
            if progress is not None:
                progress.update(legacy_entries_advanced=len(rows), legacy_source_stamp=identity)
            return rows, True
        except BaseException:
            item[1].close()
            raise
        rows.sort(key=lambda entry: entry.name)
        _DISCOVERY[key] = (item[0], item[1], item[2], now)
        if progress is not None:
            progress.update(legacy_entries_advanced=len(rows), legacy_source_stamp=identity)
        return rows, False


def acknowledge_legacy_repair_page(directory, *, succeeded):
    """原账锁内确认本轮删除；失败必须从头重验，不能丢掉失败页。"""
    key = str(directory)
    with _DISCOVERY_LOCK:
        item = _DISCOVERY.pop(key, None)
        if item is None:
            return
        if not succeeded or not directory.exists():
            item[1].close()
            return
        stamp = directory.stat()
        identity = (stamp.st_dev, stamp.st_ino, stamp.st_mtime_ns, stamp.st_ctime_ns)
        _DISCOVERY[key] = (identity, item[1], item[2], item[3])


def _close_discovery():
    with _DISCOVERY_LOCK:
        while _DISCOVERY:
            _, item = _DISCOVERY.popitem()
            item[1].close()


atexit.register(_close_discovery)
