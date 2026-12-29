"""按请求号寻址的历史投影；canonical terminal 仍是完成权威。

旧 JSONL 只分批迁入。新记录写一行 SQLite 并按天追加导出，导出未完成意图
先提交，可在下一次调用重放；不在完成路径物化全部历史。
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import sqlite3
import stat
import time
from collections import deque
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import date
from itertools import groupby
from pathlib import Path
from threading import Condition, Lock
from weakref import WeakValueDictionary

from ..common.host_path_safety import is_real_directory_within
from ..common.json_io import (
    append_private_jsonl_records,
    locked_json_path,
    write_private_text_file_atomic,
)
from ..common.nofollow_fs import (
    open_directory_beneath,
    open_readonly_file_beneath,
    unlink_file_beneath,
)
from ..memory_archive._storage_dates import _date_key as _day_key
from ..user_space import kept_files
from .gateway_history_restore import history_restore_supported
from .io import gateway_cleanup_deadline, locked_file_transition, read_json_file_report
from .recovery_pending_index import maintain_private_projection, private_projection_connection
from .request_audit_records import _outcome_entry, _record_owner

_LOG = logging.getLogger(__name__)
_SCHEMA_VERSION = 1
# 历史索引单批可包含的索引记录数。
_BATCH_LIMIT = 32
# 攒够这么多行再把给旧版和人看的 JSONL 副本写一次盘；不够的由例行维护补上。
# measured: 2026-12-24 每问单独写一行副本要多 1 次提交和 9 次文件调用
_EXPORT_GROUP_ROWS = 32
# 历史索引写入一个批次所收集的来源数据字节预算。
_BATCH_BYTES = 1024 * 1024
# 历史索引写者单次运行可从队列连续取走的批次数。
_BURST_GROUPS = 4
# 历史索引写者等候收齐一个批次所用的最长时间。
_BATCH_WAIT = .002


@dataclass
class _Append:
    request_id: str
    payload: dict
    body: str
    size: int
    digest: str
    result: Future[bool] = field(default_factory=Future)


class _HistoryWriter:
    """同一路径同步调用者轮值写入；无常驻线程，无空闲连接。"""

    def __init__(self):
        self.ready = Condition()
        self.pending: deque[_Append] = deque()
        self.active = False

    def submit(self, index: GatewayHistoryIndex, item: _Append, *, deadline: float | None = None) -> bool:
        with self.ready:
            if deadline is None:
                self.ready.wait_for(lambda: len(self.pending) < _BATCH_LIMIT)
            else:
                while len(self.pending) >= _BATCH_LIMIT:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not self.ready.wait_for(
                        lambda: len(self.pending) < _BATCH_LIMIT, timeout=remaining,
                    ):
                        raise BlockingIOError("gateway history writer queue busy")
            self.pending.append(item)
            self.ready.notify_all()
            if deadline is None:
                self.ready.wait_for(
                    lambda: item.result.done() or (not self.active and self.pending[0] is item)
                )
            else:
                def _turn_ready() -> bool:
                    return item.result.done() or (not self.active and self.pending[0] is item)

                while not _turn_ready():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not self.ready.wait_for(_turn_ready, timeout=remaining):
                        if item in self.pending:
                            self.pending.remove(item)
                            self.ready.notify_all()
                            raise BlockingIOError("gateway history writer busy")
                        if not item.result.done():
                            raise BlockingIOError("gateway history writer busy")
                        break
            if item.result.done():
                return item.result.result()
            self.active = True

        admitted = []
        settled_count = 0

        def settle(entries):
            nonlocal settled_count
            if not entries:
                return
            with self.ready:
                for entry, changed in entries:
                    entry.result.set_result(changed)
                settled_count += len(entries)
                self.ready.notify_all()

        try:
            with self.ready:
                batch_wait = _BATCH_WAIT if deadline is None else min(_BATCH_WAIT, deadline - time.monotonic())
                if batch_wait > 0:
                    self.ready.wait_for(lambda: len(self.pending) == _BATCH_LIMIT, timeout=batch_wait)
                batch = self._take_batch(admitted)
            remaining = _BURST_GROUPS - 1

            def take_next():
                nonlocal remaining
                with self.ready:
                    if not remaining or not self.pending or (deadline is not None and time.monotonic() >= deadline):
                        return []
                    remaining -= 1
                    return self._take_batch(admitted)

            with index._writer_connection(deadline=deadline) as conn:
                index._write_appends(conn, batch, take_next, settle)
        except BaseException as exc:
            # 没提交的行由调用方重试；已提交、只差发表 JSONL 的行留着，由后面的写入或例行维护补上。
            if not admitted:
                with self.ready:
                    self.pending.popleft()
                raise
            for entry in admitted[settled_count:]:
                entry.result.set_exception(exc)
            if not isinstance(exc, Exception):
                raise
        finally:
            with self.ready:
                self.active = False
                self.ready.notify_all()
        return item.result.result()

    def _take_batch(self, admitted: list[_Append]) -> list[_Append]:
        batch = []
        size = 0
        while self.pending:
            entry = self.pending[0]
            if batch and size + entry.size > _BATCH_BYTES:
                break
            batch.append(self.pending.popleft())
            size += entry.size
        admitted.extend(batch)
        self.ready.notify_all()
        return batch


_WRITERS: WeakValueDictionary[str, _HistoryWriter] = WeakValueDictionary()
_WRITERS_LOCK = Lock()


def _reset_writers_after_fork():
    # daemon 子进程不能沿用父进程的等待队列或线程锁。
    global _WRITERS, _WRITERS_LOCK
    _WRITERS, _WRITERS_LOCK = WeakValueDictionary(), Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_writers_after_fork)


def _history_writer(path: Path) -> _HistoryWriter:
    key = str(path.absolute())
    with _WRITERS_LOCK:
        writer = _WRITERS.get(key)
        if writer is None:
            writer = _HistoryWriter()
            _WRITERS[key] = writer
        return writer


def _entry(payload: dict) -> _Append:
    request_id = str(payload.get("id") or payload.get("request_id") or "").strip()
    if not request_id:
        raise ValueError("gateway history projection requires request_id")
    body = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    encoded = body.encode("utf-8")
    return _Append(request_id, payload, body, len(encoded) + 1, hashlib.sha256(encoded).hexdigest())


def _export_file_size(path):
    try:
        return path.stat().st_size
    except FileNotFoundError:  # absent: the first export starts at byte zero
        return 0


# LLM: 单根投影只负责历史检索与导出，不产生请求完成事实；调用方仍核canonical。
# 类用途: 用唯一请求键维护历史，分批接收旧JSONL并恢复未完成导出。
class GatewayHistoryIndex:
    # LLM: 路径只从原Gateway根和history字段派生，不读取其它owner。
    # 函数用途: 定位历史数据库、共享转换锁与导出段目录。
    def __init__(self, paths):
        self.paths = paths
        self.path = paths.root / "history_index.sqlite3"
        self.transition = paths.root / "history_transitions" / "history.transition"

    @contextmanager
    def _writer_connection(self, *, deadline: float | None = None):
        with ExitStack() as resources:
            if deadline is None:
                resources.enter_context(locked_file_transition(self.transition))
                conn = resources.enter_context(private_projection_connection(self.path))
            else:
                resources.enter_context(locked_json_path(self.transition, deadline_s=deadline))
                conn = resources.enter_context(private_projection_connection(self.path, deadline=deadline))
            conn.row_factory = sqlite3.Row
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version not in {0, _SCHEMA_VERSION}:
                raise ValueError(f"unsupported gateway history schema version: {version}")
            conn.execute("PRAGMA journal_mode=WAL")
            # 该库仅为已确认终态和规范导出的投影。未支持有界重建的平台保留 FULL。
            if history_restore_supported():
                conn.execute("PRAGMA synchronous=NORMAL")
            if version != _SCHEMA_VERSION:
                with self._transaction(conn):
                    self._prepare_schema(conn)
            yield conn

    @contextmanager
    def _transaction(self, conn):
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            yield

    @contextmanager
    def connection(self):
        with self._writer_connection() as conn, self._transaction(conn):
            yield conn

    def _prepare_schema(self, conn):
        conn.execute("CREATE TABLE IF NOT EXISTS history (request_id TEXT PRIMARY KEY, body TEXT NOT NULL, digest TEXT NOT NULL, origin TEXT NOT NULL, conflict INTEGER NOT NULL DEFAULT 0, export_pending INTEGER NOT NULL DEFAULT 0, export_path TEXT NOT NULL DEFAULT '', export_offset INTEGER NOT NULL DEFAULT 0, export_mode TEXT NOT NULL DEFAULT '')")
        conn.execute("DROP INDEX IF EXISTS history_export_pending")
        conn.execute("CREATE INDEX IF NOT EXISTS history_export_order ON history(export_path,export_offset,request_id) WHERE export_pending=1")
        conn.execute("CREATE INDEX IF NOT EXISTS history_export_path ON history(export_path)")
        conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS migration_errors (line_number INTEGER PRIMARY KEY, context TEXT NOT NULL, reason TEXT NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS migration_fragment (singleton INTEGER PRIMARY KEY, body BLOB NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS audit_keys (request_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, thread_id TEXT NOT NULL, recorded_at REAL NOT NULL, status TEXT NOT NULL, error_code TEXT NOT NULL, channel TEXT NOT NULL)")
        conn.execute("CREATE INDEX IF NOT EXISTS audit_owner ON audit_keys(owner_id,request_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS audit_time_seek ON audit_keys(recorded_at DESC,request_id DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS audit_error_seek ON audit_keys(error_code,recorded_at DESC,request_id DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS audit_channel_seek ON audit_keys(channel,recorded_at DESC,request_id DESC)")
        conn.execute("CREATE TABLE IF NOT EXISTS history_publish (request_id TEXT PRIMARY KEY, publish_seq INTEGER NOT NULL)")
        conn.execute("CREATE INDEX IF NOT EXISTS history_publish_seq ON history_publish(publish_seq,request_id)")
        if self._meta(conn, "initialized") != "1":
            self._initialize(conn)
        if not self._meta(conn, "append_seq"):
            self._initialize_publish(conn)
        conn.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")

    # LLM: 只取一个元数据键，默认值不代表记录已迁完。
    # 函数用途: 点读持久游标字段。
    def _meta(self, conn, key, default=""):
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    # LLM: 游标与同批投影在同一个SQLite事务内发表。
    # 函数用途: 更新单个迁移或导出元数据键。
    def _set_meta(self, conn, key, value):
        conn.execute("INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value WHERE meta.value != excluded.value", (key, str(value)))

    # LLM: 首次只stat旧来源，不等待全文回填；新根的小热段上限固定而非历史快照。
    # 函数用途: 固定旧来源身份并初始化字节游标和小段导出状态。
    def _initialize(self, conn):
        identity, size, stamp = self._legacy_source()
        for key, value in {"initialized": 1, "legacy_identity": identity, "legacy_limit": size,
                           "cursor": 0, "line": 0, "discard": 0,
                           "compat": int(size == 0), "compat_count": 0, "audit_complete": int(size == 0),
                           "legacy_observed_stamp": f"{size}:{stamp}"}.items():
            self._set_meta(conn, key, value)

    def _initialize_publish(self, conn):
        # 为升级前行预留序号。新追加可立即入库，旧行由既有有界维护补齐。
        upper = conn.execute("SELECT COALESCE(MAX(rowid),0) FROM history").fetchone()[0]
        for key, value in (("append_seq", upper), ("source_generation", 0), ("publish_legacy_upper", upper),
                           ("publish_backfill_complete", int(upper == 0)), ("publish_cursor", 0),
                           ("publish_rebuilt_at", time.time())):
            self._set_meta(conn, key, value)
        # 旧版位置写入仍有效；有缺项时唤醒原回填，包括 SQLite 复用尾部 rowid 的情况。
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS history_publish_legacy_insert AFTER INSERT ON history
            WHEN NOT EXISTS (SELECT 1 FROM history_publish WHERE request_id=NEW.request_id)
            BEGIN
                UPDATE meta SET value=CASE
                    WHEN key='publish_cursor' AND
                        (SELECT value FROM meta WHERE key='publish_backfill_complete')='1' THEN NEW.rowid-1
                    ELSE MIN(CAST(value AS INTEGER),NEW.rowid-1) END
                WHERE key IN ('audit_cursor','publish_cursor');
                UPDATE meta SET value='0' WHERE key IN ('publish_backfill_complete','audit_complete');
            END
        """)
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS history_publish_remove AFTER DELETE ON history
            BEGIN
                DELETE FROM history_publish WHERE request_id=OLD.request_id;
                UPDATE meta SET value=CAST(value AS INTEGER)+1 WHERE key='source_generation';
            END
        """)
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS history_publish_key_repair BEFORE INSERT ON audit_keys
            WHEN EXISTS (
                SELECT 1 FROM audit_keys WHERE request_id=NEW.request_id
                AND (owner_id,thread_id,recorded_at,status,error_code,channel)
                    != (NEW.owner_id,NEW.thread_id,NEW.recorded_at,NEW.status,NEW.error_code,NEW.channel)
            )
            BEGIN
                UPDATE meta SET value=CAST(value AS INTEGER)+1 WHERE key='source_generation';
            END
        """)

    def _publish(self, conn, request_id, *, existing_rowid=None, upgrade_upper=0):
        if conn.execute("SELECT 1 FROM history_publish WHERE request_id=?", (request_id,)).fetchone():
            return
        if existing_rowid is not None and 0 < existing_rowid <= upgrade_upper:
            sequence = existing_rowid
        else:
            sequence = int(self._meta(conn, "append_seq")) + 1
            self._set_meta(conn, "append_seq", sequence)
        conn.execute("INSERT INTO history_publish(request_id,publish_seq) VALUES (?,?)", (request_id, sequence))

    def _upgrade_upper(self, conn):
        return int(self._meta(conn, "publish_legacy_upper")) if self._meta(conn, "publish_upgrade_done") != "1" else 0

    # LLM: 历史库只是副本。请求号和完成标记在网关库的同一笔提交里，进程被杀也不漏；正文就在规范终态里，抄的时候再取。
    # 函数用途: 把一个已经封口的请求排进队，返回这次该不该把队里的一起抄进历史库。
    def hold(self, request_id: str) -> bool:
        with kept_files.transaction(self.paths.root, scope="gateway") as conn:
            held = conn.execute("INSERT INTO gateway_history_waiting(request_id) VALUES (?)", (request_id,)).lastrowid
        return held % _EXPORT_GROUP_ROWS == 0

    # LLM: 先抄进历史库再从队里去掉；中间被杀，下次同一批再抄一遍，内容相同的不会重复。
    #   终态这一次没读出来（磁盘抖了一下、锁正忙）的请求留在队里，下次收队再读；每次收队对每条只读一遍，不在这里等它。
    # 函数用途: 把排着的请求全部抄进历史库。
    def take(self) -> None:
        if not kept_files.is_enabled(self.paths.root, scope="gateway"):
            return
        after = 0
        while True:
            with kept_files.read_connection(self.paths.root) as conn:
                waiting = conn.execute("SELECT seq, request_id FROM gateway_history_waiting WHERE seq>? ORDER BY seq LIMIT ?",
                                       (after, _BATCH_LIMIT)).fetchall()
            if not waiting:
                return
            after = waiting[-1][0]
            answers = [(seq, request_id, *self._answer_of(request_id)) for seq, request_id in waiting]
            with self._writer_connection() as conn:
                self._write_appends(conn, [_entry(response) for _seq, _rid, response, _again in answers if response], list,
                                    lambda _staged: None)
            with kept_files.transaction(self.paths.root, scope="gateway", durable=False) as conn:
                # 队空后行号可被复用，只确认自己刚抄过的请求。
                conn.executemany("DELETE FROM gateway_history_waiting WHERE seq=? AND request_id=?",
                                 [(seq, rid) for seq, rid, _response, again in answers if not again])

    # 函数用途: 取一个请求的规范答复；读不出来时给 None，并说明下次还值不值得再读。
    def _answer_of(self, request_id: str) -> tuple[dict | None, bool]:
        report = read_json_file_report(self.paths.terminal / f"{request_id}.json", context="gateway.history.waiting")
        response = report.payload.get("terminal_response")
        if report.load_error is None and isinstance(response, dict):
            return response, False
        # 规范终态坏了或没了，恢复车道自己会报；这一条不抄，别的照抄。
        again = report.transient or report.lock_busy
        _LOG.warning("GATEWAY_HISTORY_SOURCE_UNREADABLE request_id=%s retry=%s", request_id, again)
        return None, again

    # LLM: 每个查历史的入口先走这里，刚结束的请求也查得到。
    # 函数用途: 查之前，把排着的抄进来。
    def _take_before_reading(self) -> None:
        if not kept_files.is_writable_process():
            return
        try:
            self.take()
        except (OSError, ValueError, sqlite3.Error) as exc:  # keep: 历史库写不进去时照样能查已有的；排着的还在，下次再抄
            _LOG.warning("GATEWAY_HISTORY_STILL_WAITING root=%s error=%s", self.paths.root, type(exc).__name__)

    def append(self, payload: dict, *, deadline: float | None = None) -> bool:
        entry = _entry(payload)
        if deadline is None:
            deadline = gateway_cleanup_deadline()
        return _history_writer(self.path).submit(self, entry, deadline=deadline)

    def _write_appends(self, conn, batch, take_next, settle):
        while batch:
            with self._transaction(conn):
                staged = self._stage_appends(conn, batch)
            # 行已提交就是记成了，马上唤醒调用方。给旧版和人看的 JSONL 是副本，攒够一组再发表。
            settle(staged)
            batch = batch[len(staged):] or take_next()
        waiting = self._waiting_lines(conn)
        while waiting >= _EXPORT_GROUP_ROWS:
            with self._transaction(conn):
                waiting -= self._flush_pending(conn)

    def _waiting_lines(self, conn) -> int:
        return conn.execute("SELECT COUNT(*) FROM history INDEXED BY history_export_order "
                            "WHERE export_pending=1").fetchone()[0]

    def _stage_appends(self, conn, batch):
        offsets = {}
        staged = []
        seen = set()
        migrated = False
        for entry in batch:
            request_id = entry.request_id
            if request_id in seen:
                break
            row = self._history_row(conn, request_id)
            if row is not None and row["origin"] == "live" and row["digest"] == entry.digest and not row["conflict"]:
                staged.append((entry, False))
                seen.add(request_id)
                continue
            if row is not None and self._waiting_lines(conn):
                # 同键更新和兼容段整段替换必须先发表还在等的行，避免覆盖未决责任或移动已预留字节。
                if offsets:
                    break
                while self._flush_pending(conn):
                    pass
                row = self._history_row(conn, request_id)
            if not migrated:
                self._migrate_batch(conn)
                migrated = True
                row = self._history_row(conn, request_id)
            if row is not None and row["digest"] == entry.digest and not row["conflict"]:
                staged.append((entry, False))
                seen.add(request_id)
                continue
            if offsets and row is not None and row["export_path"] == "@history":
                break
            export_path, offset, mode = self._export_location(conn, row, entry.size, offsets)
            self._stage_export(conn, entry, row, export_path, offset, mode)
            staged.append((entry, True))
            seen.add(request_id)
            if mode == "replace":
                break
            offsets[export_path] = offset + entry.size
        # 本批请求号互异，审计索引在同一事务内按原顺序写一次，避免逐行生成语句日志。
        self._audit_keys(conn, [(entry.request_id, entry.payload) for entry, changed in staged if changed])
        return staged

    def _history_row(self, conn, request_id):
        return conn.execute("SELECT rowid,* FROM history WHERE request_id=?", (request_id,)).fetchone()

    def _stage_export(self, conn, entry, row, export_path, offset, mode):
        self._publish(conn, entry.request_id, existing_rowid=row["rowid"] if row is not None else None,
                      upgrade_upper=self._upgrade_upper(conn) if row is not None else 0)
        conn.execute("INSERT INTO history VALUES (?,?,?,'live',0,1,?,?,?) ON CONFLICT(request_id) DO UPDATE SET body=excluded.body,digest=excluded.digest,origin='live',conflict=0,export_pending=1,export_path=excluded.export_path,export_offset=excluded.export_offset,export_mode=excluded.export_mode",
                     (entry.request_id, entry.body, entry.digest, export_path, offset, mode))

    def _export_location(self, conn, row, size, offsets):
        if (row is None or row["export_path"] == "@history") and self._meta(conn, "compat") == "1":
            current = offsets.get("@history")
            if current is None:
                current = self._export_end(conn, "@history", self.paths.history)
            if current + size <= 256 * 1024:
                if row is not None and row["export_path"] == "@history":
                    return "@history", 0, "replace"
                if row is None:
                    count = int(self._meta(conn, "compat_count", "0"))
                    if count < 128:
                        self._set_meta(conn, "compat_count", count + 1)
                        return "@history", current, "append"
        export_path = f"history_segments/{_day_key(time.time())}.jsonl"
        offset = offsets.get(export_path)
        if offset is None:
            offset = self._export_end(conn, export_path, self.paths.root / export_path)
        return export_path, offset, "append"

    def _export_end(self, conn, export_path, target) -> int:
        """下一行的起点：前面还有行在等时排在它们后面，否则就是文件末尾。"""
        waiting = conn.execute(
            "SELECT export_offset+octet_length(body)+1 FROM history INDEXED BY history_export_order "
            "WHERE export_pending=1 AND export_path=? ORDER BY export_offset DESC LIMIT 1", (export_path,)).fetchone()
        return waiting[0] if waiting is not None else _export_file_size(target)

    def _append_daily_export(self, row, payload):
        """只重放原意图拥有的日段尾部；文件被人删短时接着它现有的末尾写，不补造缺掉的前缀，也不挡住后面的行。"""
        parts = Path(row["export_path"]).parts
        data = (row["body"] + "\n").encode("utf-8")
        offset = row["export_offset"]
        try:
            descriptor = open_readonly_file_beneath(self.paths.root, parts)
        except FileNotFoundError:
            info, existing = None, b""
        else:
            with os.fdopen(descriptor, "rb") as handle:
                info = os.fstat(handle.fileno())
                handle.seek(offset)
                existing = handle.read(len(data))
        if existing == data:
            return
        current_size = info.st_size if info is not None else 0
        if current_size > offset:
            parent = open_directory_beneath(self.paths.root, parts[:-1], require_dir_fd=True)
            try:
                descriptor = os.open(parts[-1], os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), dir_fd=parent)
                try:
                    current = os.fstat(descriptor)
                    if (not stat.S_ISREG(current.st_mode) or current.st_nlink != 1
                            or (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns)
                            != (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)):
                        raise ValueError("daily history export changed during replay")
                    os.ftruncate(descriptor, offset)
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
            finally:
                os.close(parent)
        append_private_jsonl_records(self.paths.root / row["export_path"], [payload], sort_keys=True)

    def _flush_pending(self, conn) -> int:
        # 顺序沿持久位置，确保同一文件的前缀先于后续意图发表。返回这次发表的行数。
        rows = conn.execute("SELECT rowid,* FROM history WHERE export_pending=1 "
                            "ORDER BY export_path,export_offset,request_id LIMIT ?", (_BATCH_LIMIT,)).fetchall()
        for path, pending in groupby(rows, key=lambda row: row["export_path"]):
            group = list(pending)
            if len(group) > 1 and self._append_export_group(path, group):
                if path == "@history":
                    self._record_legacy_export(conn)
                for row in group:
                    self._clear_export(conn, row)
            else:
                for row in group:
                    self._flush_export(conn, row)
        return len(rows)

    def _append_export_group(self, path, rows):
        # 只有连续、尚未写入的尾部可在一次 fsync 中发表。已有前缀或半行仍走精确重放。
        offset = start = rows[0]["export_offset"]
        for row in rows:
            if row["export_mode"] != "append" or row["export_offset"] != offset:
                return False
            offset += len(row["body"].encode("utf-8")) + 1
        target = self.paths.history if path == "@history" else self.paths.root / path
        try:
            descriptor = open_readonly_file_beneath(self.paths.root, target.relative_to(self.paths.root).parts)
        except FileNotFoundError:
            if start:
                return False
        else:
            with os.fdopen(descriptor, "rb") as handle:
                if os.fstat(handle.fileno()).st_size != start:
                    return False
                if start:
                    handle.seek(-1, os.SEEK_END)
                    if handle.read(1) != b"\n":
                        return False
        append_private_jsonl_records(target, [json.loads(row["body"]) for row in rows], sort_keys=True)
        return True

    def _flush_export(self, conn, row):
        payload = json.loads(row["body"])
        if row["export_path"] != "@history":
            target = self.paths.root / row["export_path"]
            if row["export_mode"] == "append":
                self._append_daily_export(row, payload)
            else:
                write_private_text_file_atomic(target, row["body"] + "\n")
        elif row["export_mode"] == "append":
            data = (row["body"] + "\n").encode("utf-8")
            try:
                with self.paths.history.open("rb") as handle:
                    handle.seek(row["export_offset"])
                    existing = handle.read(len(data))
            except FileNotFoundError:
                existing = b""
            if existing != data:
                current_size = _export_file_size(self.paths.history)
                if existing and data.startswith(existing) and current_size == row["export_offset"] + len(existing):
                    # 原意图只拥有它自己的准确尾部前缀；不截断别的记录或任意损坏历史。
                    descriptor = os.open(self.paths.history, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
                    try:
                        os.ftruncate(descriptor, row["export_offset"])
                        os.fsync(descriptor)
                    finally:
                        os.close(descriptor)
                    current_size = row["export_offset"]
                if current_size != row["export_offset"]:
                    target = self.paths.root / "history_segments" / (hashlib.sha256(row["request_id"].encode()).hexdigest() + ".jsonl")
                    write_private_text_file_atomic(target, row["body"] + "\n")
                    self._set_meta(conn, "compat", 0)
                    conn.execute("UPDATE history SET export_path=?, export_pending=0 WHERE request_id=? AND digest=?", (str(target.relative_to(self.paths.root)), row["request_id"], row["digest"]))
                    return
                append_private_jsonl_records(self.paths.history, [payload], sort_keys=True)
        else:
            with self.paths.history.open("rb") as handle:
                raw = handle.read(256 * 1024 + 1)
            if len(raw) > 256 * 1024:
                raise ValueError("history export segment exceeds bounded repair")
            retained = []
            for line in raw.decode("utf-8").split("\n"):
                if not line:
                    continue
                item = json.loads(line)
                item_id = str(item.get("id") or item.get("request_id") or "").strip()
                if item_id != row["request_id"]:
                    retained.append(line)
            retained.append(row["body"])
            write_private_text_file_atomic(self.paths.history, "\n".join(retained) + "\n")
        if row["export_path"] == "@history":
            self._record_legacy_export(conn)
        self._clear_export(conn, row)

    def _record_legacy_export(self, conn):
        identity, size, stamp = self._legacy_source()
        # 自己完整发表的小段已在唯一键表中；别让下一次重放再迁自己。
        self._set_meta(conn, "legacy_identity", identity)
        self._set_meta(conn, "legacy_limit", size)
        self._set_meta(conn, "legacy_observed_stamp", f"{size}:{stamp}")
        self._set_meta(conn, "legacy_prefix_digest", "")
        self._set_meta(conn, "cursor", size)

    def _clear_export(self, conn, row):
        conn.execute("UPDATE history SET export_pending=0 WHERE rowid=? AND request_id=? AND digest=?",
                     (row["rowid"], row["request_id"], row["digest"]))

    # LLM: 固定预算持久化游标，重开对象/进程仍继续；只迁移原文件，不阻塞新请求。
    # 函数用途: 对旧JSONL执行一次可恢复的有界迁移。
    def migrate_batch(self) -> dict:
        self._take_before_reading()
        with self.connection() as conn:
            self._flush_pending(conn)
            report = self._migrate_batch(conn)
            if not report["complete"]:
                return report
            restored = self._restore_history_slice(conn)
            return {**report, "complete": restored["complete"], "restored": restored}

    def _restore_history_slice(self, conn, *, cutoff=None):
        from .gateway_history_restore import restore_history_slice

        return restore_history_slice(self, conn, cutoff=cutoff)

    def _restore_export_row(self, conn, name, offset, payload, *, cutoff):
        request_id = str(payload.get("id") or payload.get("request_id") or "").strip()
        if not request_id or self._restoration_expired(payload, cutoff):
            return
        row = self._history_row(conn, request_id)
        export_path = f"history_segments/{name}"
        if row is not None and row["origin"] != "legacy":
            if row["origin"] != "export" or (row["export_path"], row["export_offset"]) >= (export_path, offset):
                return
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        self._publish(conn, request_id, existing_rowid=row["rowid"] if row is not None else None,
                      upgrade_upper=self._upgrade_upper(conn))
        conn.execute(
            "INSERT INTO history(request_id,body,digest,origin,export_path,export_offset) VALUES (?,?,?,'export',?,?) "
            "ON CONFLICT(request_id) DO UPDATE SET body=excluded.body,digest=excluded.digest,origin='export',"
            "conflict=0,export_path=excluded.export_path,export_offset=excluded.export_offset",
            (request_id, body, digest, export_path, offset),
        )
        self._audit_keys(conn, [(request_id, payload)])

    def _restore_terminal_row(self, conn, payload, offsets, *, cutoff):
        request_id = str(payload.get("id") or payload.get("request_id") or "").strip()
        if not request_id or self._restoration_expired(payload, cutoff):
            return
        row = self._history_row(conn, request_id)
        if row is not None and row["origin"] == "live":
            return
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        encoded = body.encode("utf-8")
        digest = hashlib.sha256(encoded).hexdigest()
        if row is not None and row["digest"] == digest and not row["conflict"]:
            return
        entry = _Append(request_id, payload, body, len(encoded) + 1, digest)
        export_path, offset, mode = self._export_location(conn, row, entry.size, offsets)
        self._stage_export(conn, entry, row, export_path, offset, mode)
        self._audit_keys(conn, [(request_id, payload)])
        offsets[export_path] = offset + entry.size

    @staticmethod
    def _restoration_expired(payload, cutoff) -> bool:
        stamp = payload.get("ended_at") or payload.get("created_at")
        return cutoff is not None and type(stamp) in (int, float) and 0 < stamp < cutoff

    # LLM: 每次来源读取最多128行/256KiB；跨拍大行片段与游标同事务保存，到完整行才解析，不凭预算判坏。
    # 函数用途: 推进旧文件字节游标并处理源换代，不覆盖新写者正文。
    def _legacy_source(self):
        try:
            info = self.paths.history.lstat()
        except FileNotFoundError:
            return "", 0, 0
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("legacy history must be a regular file")
        return f"{info.st_dev}:{info.st_ino}", info.st_size, info.st_mtime_ns

    def _legacy_source_changed(self, conn, *, identity, size, stamp, offset, previous):
        observed = self._meta(conn, "legacy_observed_stamp")
        if size < offset or observed.startswith(f"{size}:") and observed != f"{size}:{stamp}":
            return True
        if identity == previous:
            return False
        device, _, inode = identity.partition(":")
        previous_device, _, previous_inode = previous.partition(":")
        observed_size, _, _ = observed.partition(":")
        if not inode or inode != previous_inode or device == previous_device or not observed_size.isdecimal():
            return True
        old_size = int(observed_size)
        if size < old_size or size == old_size and observed != f"{size}:{stamp}":
            return True
        digest = self._meta(conn, "legacy_prefix_digest")
        if size > old_size > 0 and not digest:
            return True
        # 同长旧库可用原元数据证明；追加必须证明此前完整前缀未变。
        current = self._legacy_prefix_digest(identity, size, stamp, old_size if digest else 0)
        return current != (digest or hashlib.sha256(b"").hexdigest())

    def _legacy_prefix_digest(self, identity, size, stamp, prefix_size):
        if prefix_size > 256 * 1024 or not history_restore_supported():
            return ""
        observations = []
        descriptor = open_readonly_file_beneath(
            self.paths.root, self.paths.history.relative_to(self.paths.root).parts,
            directory_observations=observations,
        )
        try:
            info = os.fstat(descriptor)
            if (f"{info.st_dev}:{info.st_ino}" != identity or info.st_dev != observations[-1][0]
                    or info.st_size != size or info.st_mtime_ns != stamp):
                return ""
            raw = os.pread(descriptor, prefix_size, 0) if prefix_size else b""
            after = os.fstat(descriptor)
            if (len(raw) != prefix_size or after.st_size != size or after.st_mtime_ns != stamp
                    or after.st_ctime_ns != info.st_ctime_ns or after.st_nlink != 1):
                return ""
            return hashlib.sha256(raw).hexdigest()
        finally:
            os.close(descriptor)

    def _migrate_batch(self, conn):
        offset = int(self._meta(conn, "cursor", "0"))
        limit = int(self._meta(conn, "legacy_limit", "0"))
        line_number = int(self._meta(conn, "line", "0"))
        used, lines = 0, 0
        identity, size, stamp = self._legacy_source()
        previous = self._meta(conn, "legacy_identity")
        if self._legacy_source_changed(conn, identity=identity, size=size, stamp=stamp, offset=offset, previous=previous):
            # 自己的正常导出会一并发表身份。外部轮替及截断撤销旧查询窗口。
            offset, line_number = 0, 0
            conn.execute("DELETE FROM migration_fragment")
            self._set_meta(conn, "source_generation", int(self._meta(conn, "source_generation")) + 1)
        if identity != previous:
            self._set_meta(conn, "legacy_identity", identity)
        if size != limit:
            self._set_meta(conn, "compat", 0)
        limit = size
        self._set_meta(conn, "legacy_limit", limit)
        if (self._meta(conn, "legacy_observed_stamp") != f"{size}:{stamp}"
                or self._meta(conn, "legacy_prefix_digest", None) is None):
            digest = self._legacy_prefix_digest(identity, size, stamp, size) if 0 < size <= 256 * 1024 else ""
            self._set_meta(conn, "legacy_prefix_digest", digest)
        self._set_meta(conn, "legacy_observed_stamp", f"{size}:{stamp}")
        if offset < limit:
            with self.paths.history.open("rb") as handle:
                handle.seek(offset)
                while offset < limit and used < 256 * 1024 and lines < 128:
                    start = offset
                    raw = handle.readline(min(256 * 1024 - used, limit - offset))
                    if not raw:
                        break
                    used += len(raw)
                    complete = raw.endswith(b"\n") or start + len(raw) == limit
                    partial = conn.execute("SELECT body FROM migration_fragment WHERE singleton=1").fetchone()
                    if not complete and partial is None and lines:
                        break
                    offset += len(raw)
                    if not complete:
                        conn.execute("INSERT INTO migration_fragment VALUES (1,?) ON CONFLICT(singleton) DO UPDATE SET body=CAST(body || excluded.body AS BLOB)", (raw,))
                        continue
                    if partial is not None:
                        raw = bytes(partial[0]) + raw
                        conn.execute("DELETE FROM migration_fragment WHERE singleton=1")
                    line_number += 1
                    lines += 1
                    try:
                        payload = json.loads(raw.decode("utf-8")) if raw.strip() else None
                        if payload is not None and not isinstance(payload, dict):
                            raise ValueError("history row must be an object")
                    except (UnicodeDecodeError, ValueError) as error:
                        self._migration_error(conn, line_number, type(error).__name__)
                        continue
                    if isinstance(payload, dict):
                        self._migrate_row(conn, payload)
        for key, value in (("cursor", offset), ("line", line_number)):
            self._set_meta(conn, key, value)
        return {"cursor": offset, "bytes_read": used, "lines_read": lines, "complete": offset >= limit}

    # LLM: 旧重复行只标记需修复；live行在迁移与并发append交错中始终优先。
    # 函数用途: 将一条旧记录迁入唯一键投影。
    def _migrate_row(self, conn, payload):
        request_id = str(payload.get("id") or payload.get("request_id") or "").strip()
        if not request_id:
            return
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        row = conn.execute("SELECT rowid,origin FROM history WHERE request_id=?", (request_id,)).fetchone()
        if row is not None and row["origin"] != "legacy":
            return
        self._publish(conn, request_id, existing_rowid=row["rowid"] if row is not None else None,
                      upgrade_upper=self._upgrade_upper(conn))
        conn.execute("INSERT INTO history(request_id,body,digest,origin) VALUES (?,?,?,'legacy') ON CONFLICT(request_id) DO UPDATE SET body=excluded.body,digest=excluded.digest,conflict=1 WHERE history.origin='legacy'", (request_id, body, digest))
        self._audit_keys(conn, [(request_id, payload)])

    def _audit_keys(self, conn, records):
        """白名单键与原历史同事务更新；不形成第二终态权威。"""
        if not records:
            return
        write = "INSERT OR REPLACE"
        if len(records) > 1:
            # 写事务内只查这一批键。全新时整笔失败就回滚，SQLite 不必为替换再留语句日志。
            marks = ",".join("?" * len(records))
            prior = conn.execute(f"SELECT 1 FROM audit_keys WHERE request_id IN ({marks}) LIMIT 1",
                                 tuple(key for key, _ in records)).fetchone()
            if prior is None:
                write = "INSERT OR ROLLBACK"
        groups = ",".join(["(?,?,?,?,?,?,?)"] * len(records))
        conn.execute(f"{write} INTO audit_keys VALUES " + groups,
                     tuple(value for key, payload in records for value in self._audit_values(key, payload)))

    @staticmethod
    def _audit_values(request_id, payload):
        owner = _record_owner(payload, {})
        entry = _outcome_entry(payload, 0, owner)
        terminal = payload.get("terminal_response") if isinstance(payload.get("terminal_response"), dict) else {}
        stamp = terminal.get("ended_at", payload.get("ended_at", payload.get("created_at", 0)))
        try:
            stamp = stamp if type(stamp) in (int, float) and math.isfinite(stamp) else 0
        except OverflowError:
            stamp = 0
        claim = payload.get("conversation_claim") if isinstance(payload.get("conversation_claim"), dict) else {}
        return (request_id, owner, str(claim.get("thread_id") or payload.get("thread_id") or ""),
                stamp, entry["status"], entry["error_code"], entry["channel"])

    def _backfill_audit_step(self, conn, *, limit):
        # 旧版可自行推进 audit_cursor，发布序号覆盖需要独立记账。
        after = min(int(self._meta(conn, key, "0")) for key in ("audit_cursor", "publish_cursor"))
        upgrade_upper = self._upgrade_upper(conn)
        used, visited, complete = 0, 0, False
        deadline = time.monotonic() + .05
        while visited < min(128, max(1, limit)) and used < 1024 * 1024 and time.monotonic() < deadline:
            row = conn.execute("SELECT rowid,request_id,substr(body,1,262145) AS body FROM history WHERE rowid>? ORDER BY rowid LIMIT 1",
                               (after,)).fetchone()
            if row is None:
                complete = True
                break
            visited += 1
            used += len(row["body"].encode())
            self._publish(conn, row["request_id"], existing_rowid=row["rowid"], upgrade_upper=upgrade_upper)
            try:
                if len(row["body"]) >= 262145:
                    raise ValueError("audit_projection_source_exceeds_slice")
                self._audit_keys(conn, [(row["request_id"], json.loads(row["body"]))])
            except (ValueError, TypeError, AttributeError, OverflowError):
                self._set_meta(conn, "audit_error_rowid", row["rowid"])
                self._set_meta(conn, "audit_error_code", "audit_projection_row_invalid_or_oversized")
                self._set_meta(conn, "audit_invalid", 1)
            after = row["rowid"]
        self._set_meta(conn, "audit_cursor", after)
        self._set_meta(conn, "publish_cursor", after)
        self._set_meta(conn, "audit_complete", int(complete))
        self._set_meta(conn, "publish_backfill_complete", int(complete))
        if complete:
            self._set_meta(conn, "publish_upgrade_done", 1)
        return {"items": visited, "bytes": used, "complete": complete, "cursor": after}

    def maintenance_step(self, *, cutoff):
        """原lane的一次写门：先补缺失键，再沿原retention游标执行。"""
        self.take()
        with self._writer_connection() as conn:
            with self._transaction(conn):
                self._flush_pending(conn)
                migrated = self._migrate_batch(conn)
                if not migrated["complete"]:
                    return {"items": migrated["lines_read"], "bytes": migrated["bytes_read"], "complete": False}
                restored = self._restore_history_slice(conn, cutoff=cutoff)
                if not restored["complete"]:
                    return restored
                if self._meta(conn, "audit_complete") != "1" or self._meta(conn, "publish_backfill_complete") != "1":
                    report = self._backfill_audit_step(conn, limit=1)
                    return {**report, "complete": False}
                if cutoff is None:
                    report = {"items": 0, "bytes": 0, "complete": True, "cursor": 0}
                else:
                    report = self._prune_history_step(conn, cutoff=cutoff, max_rows=1)
            if report["complete"]:
                report["sqlite_maintenance"] = maintain_private_projection(conn)
            return report

    def audit_page(self, query, *, window_only=False):
        """有界 keyset 只读；游标绑定来源身份、过滤和投影代次。"""
        from .request_audit_records import _index_audit_page
        self._take_before_reading()
        return _index_audit_page(self, query, window_only=window_only)

    # LLM: 错误保留位置和类别，不保留可能敏感的坏正文。
    # 函数用途: 为一条坏旧行登记可诊断迁移错误。
    def _migration_error(self, conn, line_number, reason):
        conn.execute("INSERT OR REPLACE INTO migration_errors VALUES (?,'gateway.index.history.read',?)", (line_number, reason))

    # LLM: 诊断读取不推进迁移，不将投影提升为终态权威。
    # 函数用途: 点读一个历史摘要。
    def get(self, request_id: str) -> dict | None:
        self._take_before_reading()
        with self.connection() as conn:
            row = conn.execute("SELECT body FROM history WHERE request_id=?", (request_id,)).fetchone()
            return json.loads(row[0]) if row else None

    # LLM: keyset只返回固定批次，不用OFFSET也不物化全历史。
    # 函数用途: 为离线重建按请求号读取有界页。
    def page(self, *, after: str, limit: int = 128) -> list[dict]:
        self._take_before_reading()
        with self.connection() as conn:
            rows = conn.execute("SELECT body FROM history WHERE request_id>? ORDER BY request_id LIMIT ?", (after, min(128, max(1, limit)))).fetchall()
            return [json.loads(row[0]) for row in rows]

    # LLM: 离线诊断按固定批次取错误，前台append不读全表。
    # 函数用途: 返回迁移错误的一页，保留来源路径与行号。
    def migration_errors(self, *, after: int = 0) -> list[dict]:
        with self.connection() as conn:
            rows = conn.execute("SELECT * FROM migration_errors WHERE line_number>? ORDER BY line_number LIMIT 128", (after,)).fetchall()
            return [{"context": row["context"], "line_number": row["line_number"], "message": row["reason"], "path": str(self.paths.history)} for row in rows]

    def _prune_history_step(self, conn, *, cutoff, max_rows):
        cursor = int(self._meta(conn, "retention_cursor", "0"))
        rows = conn.execute("SELECT rowid,* FROM history WHERE rowid>? ORDER BY rowid LIMIT ?",
                            (cursor, max(0, max_rows))).fetchall()
        paths, removed, size = set(), [], 0
        for row in rows:
            size += len(row["body"].encode("utf-8"))
            if row["export_pending"] or not _expired_history_body(row["body"], cutoff):
                continue
            removed.append((row["rowid"],))
            paths.add(row["export_path"])
        for rowid, in removed:
            conn.execute("DELETE FROM audit_keys WHERE request_id=(SELECT request_id FROM history WHERE rowid=?)", (rowid,))
        conn.executemany("DELETE FROM history WHERE rowid=?", removed)
        today = _day_key(time.time())
        for export_path in paths:
            parts = _retention_export_parts(export_path, today)
            if parts is not None and conn.execute(
                    "SELECT 1 FROM history WHERE export_path=? LIMIT 1", (export_path,)).fetchone() is None:
                # 共用历史锁防止并发append；安全unlink拒绝目录链接，也不触碰JSON锁侧车。
                unlink_file_beneath(self.paths.root, parts)
        if rows:
            cursor = rows[-1]["rowid"]
        complete = conn.execute("SELECT 1 FROM history WHERE rowid>? LIMIT 1", (cursor,)).fetchone() is None
        if complete:
            cursor = 0
        self._set_meta(conn, "retention_cursor", cursor)
        return {"cursor": cursor, "complete": complete, "items": len(rows), "bytes": size}


def _expired_history_body(body: str, cutoff: float) -> bool:
    """历史writer传入response：只认精确终态与有限正数ended_at，不猜别名或创建时间。"""
    try:
        payload = json.loads(body)
    except (ValueError, TypeError, RecursionError):
        return False
    if not isinstance(payload, dict) or payload.get("status") not in ("done", "work_pending", "failed", "cancelled", "interrupted"):
        return False
    if payload["status"] == "work_pending" and payload.get("turn_phase") != "closed":
        return False
    ended = payload.get("ended_at")
    try:
        return type(ended) in (int, float) and math.isfinite(ended) and 0 < ended < cutoff
    except OverflowError:
        return False


def _retention_export_parts(export_path: str, today: str) -> tuple[str, ...] | None:
    """删除范围仅限已知日段及旧请求hash叶；兼容热段和未知路径均保留。"""
    parts = Path(export_path).parts
    if len(parts) != 2 or parts[0] != "history_segments" or export_path != "/".join(parts):
        return None
    name = parts[1]
    if not name.endswith(".jsonl"):
        return None
    stem = name[:-6]
    if len(stem) == 64 and all(char in "0123456789abcdef" for char in stem):
        return parts
    try:
        day = date.fromisoformat(stem).isoformat()
    except ValueError:
        return None
    return parts if day == stem and day != today else None


def maintain_gateway_history_lane(request) -> dict:
    """复用owner路径与原写门，在条数及毫秒预算内逐条推进唯一数据库游标。"""
    from ..common.json_io import read_json_object_report
    from ..memory_store.retention_models import MemoryRetentionPolicy
    from ..user_space.runtime_paths import runtime_paths_for_agent
    from ..user_space.storage_lanes import (
        OWNER_RETENTION_OVERRIDE_MAX_DAYS,
        STORAGE_LANE_SLICE_BYTES,
        STORAGE_LANE_SLICE_ENTRIES,
        STORAGE_LANE_SLICE_MS,
    )
    from .paths import gateway_paths_from_root

    receipt = {"cursor": dict(request.cursor), "complete": True, "items": 0, "bytes": 0}
    if request.legal_hold:
        return {**receipt, "deferred_reason": "legal_hold"}
    root = runtime_paths_for_agent(None, request.home.owner_home_dir, request.home)["gateway_workspace"]
    if not is_real_directory_within(request.home.owner_home_dir, root):
        return receipt
    index = GatewayHistoryIndex(gateway_paths_from_root(root))
    if not index.path.exists():
        return receipt
    # 与owner_retention_override读取同一策略；audit_days的0关闭语义不能被正整数覆盖器吞掉。
    policy = read_json_object_report(Path(request.home.owner_retention_json), context="storage_lanes.override")
    days = MemoryRetentionPolicy().audit_days
    override = policy.payload.get("audit_days")
    if policy.load_error is None and type(override) is int and override <= OWNER_RETENTION_OVERRIDE_MAX_DAYS:
        days = override
    budget = request.budget.capped(items=STORAGE_LANE_SLICE_ENTRIES, size=STORAGE_LANE_SLICE_BYTES,
                                   ms=STORAGE_LANE_SLICE_MS)
    receipt["complete"] = False
    while (not request.budget.exhausted(receipt["items"], receipt["bytes"])
           and not budget.exhausted(receipt["items"], receipt["bytes"])):
        report = request.run_write(lambda: index.maintenance_step(cutoff=request.now - days * 86400 if days > 0 else None))
        if "cursor" in report:  # 补旧历史的片只报做了多少，清理的位置还没有动
            receipt["cursor"] = {"retention_cursor": report["cursor"]}
        receipt["items"] += report["items"]
        receipt["bytes"] += report["bytes"]
        if report["complete"]:
            receipt["complete"] = True
            break
    return receipt
