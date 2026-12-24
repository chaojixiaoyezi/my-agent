# LLM: 回执和队列仍是权威；SQLite仅定位，退休事实独立追加，重建必须固定切片并显式报告partial。
# 模块用途: 为插话提供精确送达事实、队列位置和按目标/状态/次序排列的待办投影。
from __future__ import annotations

import hashlib
import itertools
import json
import math
import os
import sqlite3
import stat
import threading
import time
import uuid
from contextlib import closing, contextmanager
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

from ..common.bounded_read import read_at_most
from ..common.cache_freshness import cache_entry_trustworthy
from ..common.json_io import (
    append_private_jsonl_records_unlocked,
    check_io_deadline,
    locked_json_path,
)
from ..common.nofollow_fs import ensure_private_dir
from ..gateway_parts.io import locked_file_transition
from ..io.sqlite_scope import connect_projection_sqlite, scoped_connection
from ..runtime_errors import DataCorruptionError, runtime_error_report
from ..user_space import kept_files
from ..user_space.home_indexes import is_sqlite_busy
from ..user_space.kept_file_families import FAMILIES
from .models import GuidanceEntry
from .observation_index import (
    ObservationIndex,
    _bounded_seconds,
    _ConversationOlderFiles,
    _directory_stamp,
    _forget_schema,
    _identity,
    _interleave_export_lines,
    _ObservationReadSnapshotChanged,
    _older_lines,
    _path_is_absent,
    _quiet_sources_settled,
    _reader,
    _real_dir_stamp,
    _remember_schema,
    _schema_installed,
    _schema_slot,
    _store_legacy_error,
    adopt_conversation_tables,
    conversation_write_wait_ms,
    guidance_table_marker,
    is_conv_table_marked,
    note_conv_db_mutation,
    query_conv_turn_flags,
    resolve_conv_db_scope,
)
from .store_guidance_records import (
    GuidanceOnceReceipt,
    _guidance_queue_entry_matches_receipt,
)
from .store_io import safe_file_stem


# LLM: 无coverage字段的旧列表入口不能把未知退休状态当pending；重试推进同一持久游标。
# 类用途: 表示当前固定切片尚未追平权威来源。
class GuidanceIndexIncomplete(DataCorruptionError):
    pass


def _unlink_legacy_transition_locks(directory: Path) -> None:
    """收走旧版留在回执和回合目录里的过渡锁文件；新版用的是另一套名字，不会有人还拿着它们。"""
    try:
        with os.scandir(directory) as entries:
            names = [entry.path for entry in entries
                     if entry.name.startswith(".") and entry.name.endswith(".transition.lock")
                     and entry.is_file(follow_symlinks=False)]
    except FileNotFoundError:  # absent: no legacy guidance directory, so no lock files were left in it
        return
    for name in names:
        Path(name).unlink(missing_ok=True)


# LLM: 仅复用私有日志字节协议，不使用观察业务的ack/pending/迁移入口；独立路径、表与原锁序。
# 类用途: 管理插话的可丢弃定位投影和不可丢弃退休日志。
class GuidancePendingIndex(ObservationIndex):
    # LLM: 构造不产生IO；ledger提供原回执锁内的规范读取和迁移。
    # 函数用途: 绑定唯一插话存储上下文。
    def __init__(self, storage, ledger):
        self.storage = storage
        self.ledger = ledger
        self.path = storage.root / '.guidance-pending.sqlite3'
        self.journal_path = storage.root / '.guidance-delivered.jsonl'
        self.dirty_dir = storage.root / '.guidance-dirty'
        self.last_work = {}
        self._quiet = None
        self._empty_dirty_stamp: tuple[int, int, int, int] | None = None
        self._state_lock = threading.Lock()
        self._db_scope = resolve_conv_db_scope(storage.root)

    def is_db_marked_readonly(self) -> bool:
        if self._db_scope is None:
            return False
        owner_root, conv_scope = self._db_scope
        return is_conv_table_marked(owner_root, guidance_table_marker(conv_scope))

    def is_completely_empty_readonly(self) -> bool:
        if self._db_scope is None:
            return False
        owner_root, conv_scope = self._db_scope
        if is_conv_table_marked(owner_root, guidance_table_marker(conv_scope)):
            flags = query_conv_turn_flags(owner_root, conv_scope, storage=self.storage)
            return (
                not flags.has_guidance_turn_or_batches
                and not flags.has_pending_guidance
                and not flags.has_guidance_errors
            )
        names = (
            (
                "user_guidance_dedupe",
                "user_guidance_input_index",
                "user_guidance_turn_index",
                "user_guidance_submission_batch",
                "user_guidance_ack_batch",
            )
            if conv_scope == "conversations"
            else (
                "user_ws_guidance_dedupe",
                "user_ws_guidance_input_index",
                "user_ws_guidance_turn_index",
                "user_ws_guidance_submission_batch",
                "user_ws_guidance_ack_batch",
            )
        )
        if any(is_conv_table_marked(owner_root, name) for name in names):
            return False
        if (
            not _path_is_absent(self.path)
            or not _path_is_absent(self.journal_path)
            or not _path_is_absent(self.storage.guidance_delivered_path)
            or not self._dirty_dir_is_empty()
        ):
            return False
        for folder in (
            self.storage.guidance_dir,
            self.storage.guidance_dedupe_dir,
            self.storage.guidance_turn_index_dir,
            self.storage.guidance_submission_batches_dir,
            self.storage.guidance_ack_batches_dir,
        ):
            try:
                with os.scandir(folder) as entries:
                    if any(True for _ in entries):
                        return False
            except FileNotFoundError:  # absent: legacy guidance directory does not exist
                continue
        return True

    def readonly_db_recent_entries(
        self, target_type: str, target_id: str, *, limit: int = 20
    ) -> tuple[list[GuidanceEntry], list[dict[str, Any]]] | None:
        if not self.is_db_marked_readonly():
            return None
        assert self._db_scope is not None
        owner_root, conv_scope = self._db_scope
        queue_path = self.storage.guidance_path(target_type, target_id)
        args: list[object] = [conv_scope, target_type, target_id]
        sql = (
            "SELECT e.guidance_id, e.target_type, e.target_id, e.entry_json, "
            "COALESCE(d.delivered_at, 0.0) "
            "FROM conversation_guidance_entries e "
            "LEFT JOIN conversation_guidance_delivered d "
            "ON d.conv_scope = e.conv_scope AND d.guidance_id = e.guidance_id "
            "WHERE e.conv_scope = ? AND e.target_type = ? AND e.target_id = ? "
            "ORDER BY e.seq DESC"
        )
        if limit > 0:
            sql += " LIMIT ?"
            args.append(limit)
        with kept_files._borrow_read_connection(owner_root, "user") as conn:
            fetched = conn.execute(sql, args).fetchall()
            err_rows = conn.execute(
                "SELECT byte_offset, error_text FROM conversation_guidance_errors "
                "WHERE conv_scope = ? AND queue_name = ? ORDER BY byte_offset",
                (conv_scope, queue_path.name),
            ).fetchall()
        errors: list[dict[str, Any]] = [
            {
                "code": "GUIDANCE_QUEUE_INVALID",
                "context": "conversation.guidance.read",
                "path": str(queue_path),
                "offset": int(erow[0]),
                "message": str(erow[1]),
            }
            for erow in err_rows
        ]
        entries: list[GuidanceEntry] = []
        for gid, ttype, tid, ej, deliv_at in reversed(fetched):
            try:
                parsed = GuidanceEntry.from_dict(json.loads(str(ej)))
                if (parsed.guidance_id, parsed.target_type, parsed.target_id) != (
                    str(gid),
                    str(ttype),
                    str(tid),
                ):
                    raise DataCorruptionError("guidance indexed row identity mismatch")
                entries.append(replace(parsed, delivered_at=float(deliv_at or 0.0)))
            except (ValueError, TypeError, KeyError, DataCorruptionError) as exc:
                err = runtime_error_report(exc, context="conversation.guidance.readonly")
                err["guidance_id"] = str(gid)
                errors.append(err)
        return entries, errors

    def ensure_db_active(self, *, blocking=True, deadline=None) -> tuple[Path, str] | None:
        if self._db_scope is None:
            return None
        if self._adopt_guidance(blocking=blocking, deadline=deadline)[0]:
            return self._db_scope
        return None

    def _switch_json_families(self, owner_root: Path, conv_scope: str, *, blocking, deadline) -> None:
        names = (
            (
                "user_guidance_dedupe",
                "user_guidance_input_index",
                "user_guidance_turn_index",
                "user_guidance_submission_batch",
                "user_guidance_ack_batch",
            )
            if conv_scope == "conversations"
            else (
                "user_ws_guidance_dedupe",
                "user_ws_guidance_input_index",
                "user_ws_guidance_turn_index",
                "user_ws_guidance_submission_batch",
                "user_ws_guidance_ack_batch",
            )
        )
        prepared = []
        for name in names:
            if f"user:{owner_root}:{name}" in kept_files._CHECKED_LEGACY_FAMILIES:
                continue
            family = FAMILIES[name]
            source = _ConversationOlderFiles()
            rows = kept_files._read_legacy_records(kept_files._scan_family_legacy_files(owner_root, family), source)
            prepared.append((family, source, rows))
        if not prepared:
            return
        # 978：旧回执/引用原来由 switch_family 在个人库的写锁内打开；现在同样的读和版本记录均已结束。
        with kept_files.transaction(owner_root, scope="user", durable=True,
                                    wait_ms=conversation_write_wait_ms(blocking, deadline)):
            for family, source, rows in prepared:
                def install(conn, first, older, *, family=family, source=source, rows=rows):
                    if first:
                        kept_files._insert_switched_family_rows(conn, family, rows)
                        # 首批插入会先建立 changes 行；保留通用小文件家族判断旧副本用的切换时刻。
                        conn.execute("UPDATE kept_families SET switched_ns=? WHERE family=?",
                                     (time.time_ns(), family.name))
                    else:
                        kept_files._merge_reappeared_rows_in_tx(conn, family, rows)
                    older.also(source)

                kept_files.adopt_tables(owner_root, family.name, found=lambda rows=rows: bool(rows),
                                        install=install, scope="user", for_write=True)

    def _collect_legacy_delivered_pairs(self, older):
        pairs: list[tuple[str, float]] = []
        journal_errors: list[tuple[str, int, str, bytes]] = []
        legacy_map_path = self.storage.guidance_delivered_path
        raw_map_bytes = older.read(legacy_map_path)
        if raw_map_bytes is not None:
            try:
                raw_map = json.loads(raw_map_bytes.decode("utf-8"))
                if not isinstance(raw_map, dict):
                    raise ValueError("guidance delivered map must be an object")
                for key, val in raw_map.items():
                    gid = str(key or "").strip()
                    ts = float(val or 0.0)
                    if gid and math.isfinite(ts) and ts > 0:
                        pairs.append((gid, ts))
            except (UnicodeDecodeError, ValueError, TypeError) as exc:
                journal_errors.append((legacy_map_path.name, 0, str(exc), raw_map_bytes))
        journal = older.read(self.journal_path)
        if journal is not None:
            for cur_offset, raw in _older_lines(journal):
                try:
                    payload = json.loads(raw.decode("utf-8"))
                    if not isinstance(payload, dict):
                        raise ValueError("guidance delivered journal row must be an object")
                    gid = str(payload["id"] or "").strip()
                    ts = float(payload["at"])
                    if not gid or not math.isfinite(ts):
                        raise ValueError("guidance delivered journal row is invalid")
                except (UnicodeDecodeError, ValueError, TypeError, KeyError) as exc:
                    journal_errors.append((self.journal_path.name, cur_offset, str(exc), raw))
                    continue
                pairs.append((gid, ts))
        return pairs, journal_errors

    def _collect_legacy_queue_files(self) -> list[Path]:
        gdir = self.storage.guidance_dir
        if not gdir.is_dir():
            return []
        found: list[Path] = []
        try:
            with os.scandir(gdir) as entries:
                for item in entries:
                    if item.name.endswith(".jsonl") and not item.name.startswith(".") and item.is_file(follow_symlinks=False):
                        found.append(Path(item.path))
        except FileNotFoundError:  # absent: legacy guidance directory vanished concurrently before scan
            return []
        found.sort(key=lambda p: p.name)
        return found

    def _read_legacy_replies(self, older) -> list[tuple[str, str, str, str, int]]:
        rpath = self.storage.guidance_reply_obligations_path
        if _identity(rpath) is None:
            return []
        with older.database(rpath) as rconn:
            if rconn is None:
                return []
            has_tbl = rconn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='replies' LIMIT 1"
            ).fetchone()
            if has_tbl is None:
                raise GuidanceIndexIncomplete("legacy_reply_schema_missing count=1; database retained")
            cols = {row[1] for row in rconn.execute("PRAGMA table_info(replies)")}
            if "delivery_committed" in cols:
                rows = rconn.execute(
                    "SELECT input_id, thread_id, task_id, dedupe_key, delivery_committed FROM replies ORDER BY rowid"
                ).fetchall()
            else:
                rows = [
                    (*row, 0)
                    for row in rconn.execute(
                        "SELECT input_id, thread_id, task_id, dedupe_key FROM replies ORDER BY rowid"
                    ).fetchall()
                ]
        return [(str(r[0]), str(r[1]), str(r[2]), str(r[3]), int(r[4])) for r in rows]

    def _read_legacy_queue(self, path, older):
        entries, errors = [], []
        for offset, raw in _older_lines(older.read(path) or b""):
            try:
                payload = json.loads(raw.decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("guidance queue row must be an object")
                entry = GuidanceEntry.from_dict(payload)
                if self.storage.guidance_path(entry.target_type, entry.target_id).name != path.name:
                    raise ValueError("guidance queue scope mismatch")
            except (UnicodeDecodeError, ValueError, TypeError, KeyError, DataCorruptionError) as exc:
                errors.append((path.name, offset, str(exc), raw))
            else:
                entries.append(entry)
        return entries, errors

    def _legacy_receipt_status(self, conn, conv_scope: str, dedupe_key: str, entry: GuidanceEntry) -> str:
        """旧队列里这一条的状态以回执为准；回执没有、读不懂或说的不是这一条，记成 unknown，读到它时再核对。"""
        family, prefix = (
            ("user_guidance_dedupe", "") if conv_scope == "conversations"
            else ("user_ws_guidance_dedupe", f"{conv_scope.split('/')[3]}/")
        )
        row = conn.execute("SELECT body FROM kept_files WHERE family=? AND key=?",
                           (family, prefix + self.storage.guidance_dedupe_path(dedupe_key).name)).fetchone()
        if row is None:
            return "unknown"
        try:
            receipt = GuidanceOnceReceipt.from_dict(json.loads(bytes(row[0])))
        except (ValueError, TypeError, KeyError, AttributeError, DataCorruptionError):  # keep: 读不懂的回执按 unknown 登记，读到它时报出来
            return "unknown"
        return receipt.status if _guidance_queue_entry_matches_receipt(entry, receipt.entry) else "unknown"

    def _import_legacy_guidance_in_tx(
        self,
        conn: sqlite3.Connection,
        conv_scope: str,
        delivered_pairs: list[tuple[str, float]],
        entries: list[GuidanceEntry],
        reply_rows: list[tuple[str, str, str, str, int]],
        *,
        journal_errors: list[tuple[str, int, str, bytes]] = (),
    ) -> tuple[int, int]:
        """旧记录搬进库，已经在库里的行不动。返回（搬了几行，和库里对不上几行）。"""
        changed = conflicts = 0
        for qname, boffset, etext, rbytes in journal_errors:
            stored, differs = _store_legacy_error(conn, conv_scope, qname, boffset, etext, rbytes)
            changed, conflicts = changed + stored, conflicts + differs
        for gid, ts in delivered_pairs:
            conn.execute(
                """INSERT INTO conversation_guidance_delivered(conv_scope, guidance_id, delivered_at)
                   VALUES (?, ?, ?)
                   ON CONFLICT(conv_scope, guidance_id) DO UPDATE SET
                       delivered_at = excluded.delivered_at
                   WHERE conversation_guidance_delivered.delivered_at <= 0""",
                (conv_scope, gid, ts),
            )
            changed += 1

        for entry in entries:
            dedupe_key = str((entry.metadata or {}).get("dedupe_key") or "").strip()
            if dedupe_key:
                status = self._legacy_receipt_status(conn, conv_scope, dedupe_key, entry)
            else:
                drow = conn.execute(
                    "SELECT delivered_at FROM conversation_guidance_delivered WHERE conv_scope=? AND guidance_id=?",
                    (conv_scope, entry.guidance_id),
                ).fetchone()
                status = "retired" if drow is not None and float(drow[0]) > 0 else "pending"
            entry_json = json.dumps(entry.to_dict(), ensure_ascii=False, sort_keys=True)
            cur = conn.execute(
                """INSERT OR IGNORE INTO conversation_guidance_entries(
                       conv_scope, guidance_id, target_type, target_id,
                       dedupe_key, status, entry_json, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    conv_scope,
                    entry.guidance_id,
                    entry.target_type,
                    entry.target_id,
                    dedupe_key,
                    status,
                    entry_json,
                    float(entry.created_at or 0.0),
                ),
            )
            if not cur.rowcount:
                old = conn.execute(
                    "SELECT entry_json FROM conversation_guidance_entries WHERE conv_scope=? AND guidance_id=?",
                    (conv_scope, entry.guidance_id),
                ).fetchone()
                conflicts += old is None or not _guidance_queue_entry_matches_receipt(
                    GuidanceEntry.from_dict(json.loads(old[0])), entry)
            changed += cur.rowcount

        for input_id, thread_id, task_id, dkey, committed in reply_rows:
            cur = conn.execute(
                """INSERT OR IGNORE INTO conversation_guidance_replies(
                       conv_scope, input_id, thread_id, task_id, dedupe_key, delivery_committed)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (conv_scope, input_id, thread_id, task_id, dkey, committed),
            )
            if not cur.rowcount:
                old = conn.execute(
                    "SELECT thread_id,task_id,dedupe_key,delivery_committed FROM conversation_guidance_replies "
                    "WHERE conv_scope=? AND input_id=?", (conv_scope, input_id),
                ).fetchone()
                if old is None or tuple(old[:3]) != (thread_id, task_id, dkey):
                    conflicts += 1
                elif committed and not old[3]:
                    changed += conn.execute(
                        "UPDATE conversation_guidance_replies SET delivery_committed=? WHERE conv_scope=? AND input_id=?",
                        (committed, conv_scope, input_id),
                    ).rowcount
            changed += cur.rowcount
        return changed, conflicts

    def switch_to_runtime_db(self) -> dict[str, int]:
        if self._db_scope is None:
            return {"imported": 0}
        return {"imported": self._adopt_guidance()[1]}

    def _read_dirty_marker(self, marker, source):
        payload = json.loads(source.read(marker) or b"{}")
        if not isinstance(payload, dict) or not isinstance(payload.get("receipt"), str):
            raise GuidanceIndexIncomplete("dirty_receipt_reference_invalid")
        path = Path(payload["receipt"])
        if path.parent != self.storage.guidance_dedupe_dir or self.dirty_path(path) != marker:
            raise GuidanceIndexIncomplete("dirty_receipt_scope_mismatch")
        return path

    def _install_dirty_receipt(self, conn, owner_root, conv_scope, receipt_path):
        # 家族已接手：在同一写快照里读取权威回执、回合和入口引用；不在事务里等回执锁。
        ref = kept_files.active_ref(receipt_path)
        if ref is None or ref.root != owner_root:
            raise GuidanceIndexIncomplete("dirty_receipt_family_missing")
        row = conn.execute("SELECT body FROM kept_files WHERE family=? AND key=?",
                           (ref.family.name, ref.key)).fetchone()
        if row is None:  # absent: 回执已经不在了，没有要补的
            return
        payload = json.loads(bytes(row[0]))
        if not isinstance(payload, dict):
            raise GuidanceIndexIncomplete("dirty_receipt_format_invalid")
        receipt = GuidanceOnceReceipt.from_dict(payload)
        entry = receipt.entry
        if self.storage.guidance_dedupe_path(receipt.dedupe_key) != receipt_path:
            raise GuidanceIndexIncomplete("dirty_receipt_identity_mismatch")
        existing = conn.execute(
            "SELECT entry_json FROM conversation_guidance_entries WHERE conv_scope=? AND guidance_id=?",
            (conv_scope, entry.guidance_id),
        ).fetchone()
        if existing is not None and not _guidance_queue_entry_matches_receipt(
                GuidanceEntry.from_dict(json.loads(existing[0])), entry):
            raise GuidanceIndexIncomplete("dirty_queue_identity_conflict")
        self.ledger.ensure_turn_index(receipt)
        self.ledger._ensure_input_index(receipt)
        conn.execute(
            "INSERT INTO conversation_guidance_entries"
            "(conv_scope,guidance_id,target_type,target_id,dedupe_key,status,entry_json,created_at) "
            "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(conv_scope,guidance_id) DO UPDATE SET status=excluded.status",
            (conv_scope, entry.guidance_id, entry.target_type, entry.target_id, receipt.dedupe_key,
             receipt.status, json.dumps(entry.to_dict(), ensure_ascii=False, sort_keys=True), entry.created_at),
        )

    def _adopt_guidance(self, *, blocking=True, deadline=None):
        owner_root, conv_scope = self._db_scope
        marker = guidance_table_marker(conv_scope)
        imported = 0
        prepared: list = []
        dirty: list = []
        index = _ConversationOlderFiles()

        # 送达账、每段对话的队列、待回复账、每个脏标记，各接各的：一份坏了，别的照常。
        def found():
            self._switch_json_families(owner_root, conv_scope, blocking=blocking, deadline=deadline)
            reading = kept_files.OlderFiles()
            with reading.one_source(self.journal_path):
                source = _ConversationOlderFiles()
                pairs, errors = self._collect_legacy_delivered_pairs(source)
                prepared.append((self.journal_path, source, pairs, [], [], errors))
            for path in self._collect_legacy_queue_files():
                with reading.one_source(path):
                    source = _ConversationOlderFiles()
                    entries, errors = self._read_legacy_queue(path, source)
                    prepared.append((path, source, [], entries, [], errors))
            replies = self.storage.guidance_reply_obligations_path
            with reading.one_source(replies):
                source = _ConversationOlderFiles()
                prepared.append((replies, source, [], [], self._read_legacy_replies(source), []))
            if os.path.lexists(self.path):
                index.drop_database(self.path)
            try:
                with os.scandir(self.dirty_dir) as listing:
                    markers = sorted(Path(item.path) for item in listing if item.name.endswith(".json"))
            except FileNotFoundError:  # absent: no dirty-marker directory for this conversation
                markers = []
            for old_marker in markers:
                with reading.one_source(old_marker):
                    source = _ConversationOlderFiles()
                    dirty.append((old_marker, self._read_dirty_marker(old_marker, source), source))
            return bool(index.found or dirty or any(source.found for _path, source, *_rows in prepared))

        def install(conn, _first, older):
            nonlocal imported
            for path, source, pairs, entries, replies, errors in prepared:
                with older.one_source(path, conn):
                    changed, conflicts = self._import_legacy_guidance_in_tx(
                        conn, conv_scope, pairs, entries, replies, journal_errors=errors)
                    imported += changed
                    older.settle(source, path, conflicts)
            for old_marker, path, source in dirty:
                with older.one_source(old_marker, conn):
                    self._install_dirty_receipt(conn, owner_root, conv_scope, path)
                    imported += 1
                    older.also(source)
            older.also(index)
            for folder in (self.storage.guidance_dedupe_dir, self.storage.guidance_turn_index_dir):
                older.afterwards(partial(_unlink_legacy_transition_locks, folder))
            older.afterwards(lambda: note_conv_db_mutation(owner_root, conv_scope))

        active = adopt_conversation_tables(owner_root, marker, found=found, install=install,
                                           blocking=blocking, deadline=deadline)
        return active, imported

    def _dirty_dir_is_empty(self) -> bool:
        is_dir_or_missing, stamp = _real_dir_stamp(self.dirty_dir)
        if not is_dir_or_missing:
            return False
        if stamp is None:
            return True
        with self._state_lock:
            if self._empty_dirty_stamp == stamp:
                return True
        try:
            with os.scandir(self.dirty_dir) as iterator:
                has_entries = any(True for _ in iterator)
        except FileNotFoundError:  # absent: 脏标记目录在列举前被移除等同无未决修复标记
            return True
        if has_entries:
            with self._state_lock:
                if self._empty_dirty_stamp == stamp:
                    self._empty_dirty_stamp = None
            return False
        still_ok, after_stamp = _real_dir_stamp(self.dirty_dir)
        if still_ok and after_stamp == stamp and cache_entry_trustworthy(max(stamp[2], stamp[3])):
            with self._state_lock:
                self._empty_dirty_stamp = stamp
        return True

    def _is_target_empty_without_db(self, target_type, target_id, *, signature=None) -> bool:
        if not _path_is_absent(self.path) or not _path_is_absent(self.journal_path):
            return False
        if signature is not None:
            if signature[0] is not None or signature[1] is not None:
                return False
        elif not _path_is_absent(self.storage.guidance_path(target_type, target_id)):
            return False
        return self._dirty_dir_is_empty()

    # LLM: 所有新增等待共享原blocking/deadline；busy不是损坏，不得截断；每个出口结束借用。S3-11b：工厂只做固定设置，
    #   busy_timeout 与安装核对在 prepare 里按次执行，物理连接在作用域里复用、可跨线程停放（按类区分开启方）。
    # 函数用途: 打开一次私有SQLite事务，必要时仅重建损坏投影。
    @contextmanager
    def _connection(self, *, blocking=True, deadline=None, immediate=True):
        check_io_deadline(deadline)
        ensure_private_dir(self.path.parent)
        with locked_json_path(self.path, blocking=blocking, deadline_s=deadline if blocking else None):
            check_io_deadline(deadline)
            if not self.path.exists():
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0), 0o600)
                os.close(fd)
            _identity(self.path)
            if stat.S_IMODE(self.path.lstat().st_mode) != 0o600:
                os.chmod(self.path, 0o600, follow_symlinks=False)
            for suffix in ('-wal', '-shm', '-journal'):
                _identity(Path(str(self.path) + suffix))
            try:
                with scoped_connection(self.path, False, self._open_bounded,
                                       rebuild_projection=self._projection_rebuild_proof,
                                       admission_wait_seconds=_bounded_seconds(blocking, deadline),
                                       shared=(type(self).__qualname__, 'write'),
                                       prepare=lambda conn: self._prepare_bounded(conn, blocking, deadline)) as conn:
                    try:
                        conn.execute('BEGIN IMMEDIATE' if immediate else 'BEGIN')
                        yield conn
                        check_io_deadline(deadline)
                        conn.commit()
                    except BaseException:
                        conn.rollback()
                        raise
            except sqlite3.DatabaseError as exc:
                if is_sqlite_busy(exc):
                    raise BlockingIOError('guidance projection is busy') from exc
                raise

    def _projection_rebuild_proof(self):
        journal = _identity(self.journal_path)
        directory = _directory_stamp(self.storage.root)
        return (journal, directory[:2]) if directory and journal else None

    # LLM: S3-11b：工厂只开连接、设行工厂（固定设置），不执行 SQL，作用域命中或停放借出时不调用它也不缺任何借用状态；
    #   每次借用的 busy_timeout、synchronous 与安装核对都在 _prepare_bounded。
    # 函数用途: 打开插话投影库的一条物理连接。
    def _open_bounded(self):
        conn = connect_projection_sqlite(self.path, timeout=5, reusable=True)
        conn.row_factory = sqlite3.Row
        return conn

    # LLM: target/status/sequence匹配实际查询；generation不符只丢投影，独立退休日志继续可恢复。S3-11b：每次借用（新开、作用域
    #   命中、停放借出）都在 yield 之前执行，与原工厂同序：先按本次 blocking/期限设 busy_timeout，安装 DDL 照旧沿用它；
    #   generation 每次借用都复核，安装仍由 _INSTALLED 只做一次。结构错误由 scoped_connection 与工厂里的一样恢复重试。
    # 函数用途: 为本次借用设置忙等上限并核对、必要时安装 WAL 投影表结构。首次安装时一次性删掉旧版本遗留的缺失来源 'null' 行。
    def _prepare_bounded(self, conn, blocking, deadline):
        with _schema_slot(self.path, blocking, deadline) as acquired:
            if not acquired:
                raise BlockingIOError('guidance projection schema is busy')
            seconds = _bounded_seconds(blocking, deadline)
            identity = _identity(self.path)
            if identity is None:
                raise _ObservationReadSnapshotChanged("projection disappeared before schema installation")
            key = (str(self.path), *identity[:2])
            conn.execute(f'PRAGMA busy_timeout={int(seconds * 1000)}')
            conn.execute('PRAGMA synchronous=FULL')
            installed = bool(identity[2]) and _schema_installed(key)
            if installed and self._get(conn, 'generation', '') != 'guidance_pending.v1':
                _forget_schema(key)
                installed = False
            if not installed:
                conn.execute('PRAGMA journal_mode=WAL')
                conn.execute('CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT)')
                generation = self._get(conn, 'generation', '')
                if generation != 'guidance_pending.v1':
                    for table in ('acks', 'entries', 'pending', 'sources', 'errors'):
                        conn.execute(f'DROP TABLE IF EXISTS {table}')
                    conn.execute('DELETE FROM meta')
                    self._put(conn, 'generation', 'guidance_pending.v1')
                conn.execute('CREATE TABLE IF NOT EXISTS acks(id TEXT PRIMARY KEY,at REAL NOT NULL)')
                conn.execute('CREATE TABLE IF NOT EXISTS entries(id TEXT PRIMARY KEY,target_type TEXT,target_id TEXT,sequence INTEGER,length INTEGER,dedupe TEXT)')
                conn.execute('CREATE INDEX IF NOT EXISTS entries_recent ON entries(target_type,target_id,sequence DESC)')
                conn.execute('CREATE TABLE IF NOT EXISTS pending(id TEXT PRIMARY KEY,target_type TEXT,target_id TEXT,status TEXT,sequence INTEGER)')
                conn.execute('CREATE INDEX IF NOT EXISTS pending_target ON pending(target_type,target_id,status,sequence DESC)')
                conn.execute('CREATE TABLE IF NOT EXISTS sources(path TEXT PRIMARY KEY,stamp TEXT,offset INTEGER)')
                conn.execute('CREATE TABLE IF NOT EXISTS errors(path TEXT,offset INTEGER,error TEXT,PRIMARY KEY(path,offset))')
                conn.execute("DELETE FROM sources WHERE stamp='null'")
                conn.commit()
                _remember_schema(self.path, key)

    # LLM: 内部无dedupe消息的正退休事实只追加；不能代替幂等回执的provider确认。
    # 函数用途: 安装从日志恢复的精确送达事实并清理内部pending候选。
    def _install(self, conn, pairs):
        conn.executemany('INSERT INTO acks VALUES (?,?) ON CONFLICT(id) DO UPDATE SET at=excluded.at WHERE acks.at<=0', pairs)
        conn.executemany("DELETE FROM pending WHERE id=? AND ? > 0 AND EXISTS (SELECT 1 FROM entries e WHERE e.id=pending.id AND e.dedupe='')", pairs)

    # LLM: 只有独立日志已fsync才移动投影游标；崩溃重放保持幂等。
    # 函数用途: 保存退休日志精确位置和身份。
    def _journal_checkpoint(self, conn, end):
        identity = _identity(self.journal_path)
        self._put(conn, 'journal_offset', end)
        self._put(conn, 'journal_identity', json.dumps(identity[:2]))
        self._put(conn, 'journal_stamp', json.dumps(identity))

    # LLM: 每次最多恢复一个日志切片和一个legacy切片；未知ID只有两源追平才可当未退休。
    # 函数用途: 推进退休事实恢复并返回完整性。
    def _prepare_acks(self, conn, *, deadline=None):
        work = {'bytes_read': 0, 'bytes_written': 0, 'json_decodes': 0}
        complete = self._sync(conn, work)
        check_io_deadline(deadline)
        self.last_work = work
        return complete

    # LLM: 只查给定ID；未迁移区间的缺失不能被解释为未送达。
    # 函数用途: 返回精确送达时间或显式partial。
    def delivered(self, guidance_id, *, blocking=True, deadline=None):
        return self.delivered_many([guidance_id], blocking=blocking, deadline=deadline).get(guidance_id, 0.0)

    # LLM: 同一有限候选批共用一次恢复探针，不对每个ID重复解析日志身份与legacy游标。
    # 函数用途: 批量精确查询请求涉及的退休事实。
    def delivered_many(self, ids, *, blocking=True, deadline=None):
        check_io_deadline(deadline)
        ids = tuple(dict.fromkeys(ids))
        db_scope = self.ensure_db_active()
        if db_scope is not None:
            self.last_work = {'bytes_read': 0, 'bytes_written': 0, 'json_decodes': 0}
            if not ids:
                return {}
            owner_root, conv_scope = db_scope
            found: dict[str, float] = {}
            with kept_files._borrow_read_connection(owner_root, "user") as conn:
                for key in ids:
                    row = conn.execute(
                        "SELECT delivered_at FROM conversation_guidance_delivered WHERE conv_scope=? AND guidance_id=?",
                        (conv_scope, key),
                    ).fetchone()
                    if row is not None:
                        found[key] = float(row[0])
            check_io_deadline(deadline)
            return found
        if _path_is_absent(self.path) and _path_is_absent(self.journal_path):
            self.last_work = {'bytes_read': 0, 'bytes_written': 0, 'json_decodes': 0}
            return {}
        for _ in range(3):
            check_io_deadline(deadline)
            found = None
            try:
                with self._read_connection(blocking=blocking, deadline=deadline) as conn:
                    if conn is not None and self._acks_current(conn):
                        found = self._lookup(conn, ids)
            except _ObservationReadSnapshotChanged:
                continue
            if found is not None:
                self.last_work = {'bytes_read': 0, 'bytes_written': 0, 'json_decodes': 0}
                return found
            break
        check_io_deadline(deadline)
        with self._connection(blocking=blocking, deadline=deadline) as conn:
            complete = self._prepare_acks(conn, deadline=deadline)
            found = self._lookup(conn, ids)
        if not complete and any(key not in found for key in ids):
            raise GuidanceIndexIncomplete('guidance delivered recovery is partial')
        return found

    def _acks_current(self, conn):
        return (self._get(conn, 'generation', '') == 'guidance_pending.v1'
                and self._journal_current(conn))

    # LLM: ack只受新日志恢复约束，不依赖整个legacy map；重复正ack不追加，不重写旧map。
    # 函数用途: 持久退休明确指定的内部消息ID。
    def mark_delivered(self, ids, current):
        value = float(current)
        if not math.isfinite(value):
            raise ValueError('guidance delivered time must be finite')
        db_scope = self.ensure_db_active()
        if db_scope is not None:
            owner_root, conv_scope = db_scope
            unique_ids = tuple(dict.fromkeys(ids))
            self.last_work = {'bytes_read': 0, 'bytes_written': 0, 'json_decodes': 0}
            if not unique_ids:
                return
            marker = guidance_table_marker(conv_scope)
            with kept_files.transaction(owner_root, scope="user", durable=True) as conn:
                changed = 0
                for key in unique_ids:
                    existing = conn.execute(
                        "SELECT delivered_at FROM conversation_guidance_delivered WHERE conv_scope=? AND guidance_id=?",
                        (conv_scope, key),
                    ).fetchone()
                    if existing is not None and float(existing[0]) > 0:
                        continue
                    conn.execute(
                        """INSERT INTO conversation_guidance_delivered(conv_scope, guidance_id, delivered_at)
                           VALUES (?, ?, ?)
                           ON CONFLICT(conv_scope, guidance_id) DO UPDATE SET
                               delivered_at = excluded.delivered_at
                           WHERE conversation_guidance_delivered.delivered_at <= 0""",
                        (conv_scope, key, value),
                    )
                    if value > 0:
                        conn.execute(
                            """UPDATE conversation_guidance_entries
                                  SET status = 'retired'
                                WHERE conv_scope = ? AND guidance_id = ? AND dedupe_key = ''""",
                            (conv_scope, key),
                        )
                    changed += 1
                if changed:
                    kept_files._bump_family_changes_in_tx(conn, marker)
            note_conv_db_mutation(owner_root, conv_scope)
            return
        with self._connection() as conn:
            work = {'bytes_read': 0, 'bytes_written': 0, 'json_decodes': 0}
            complete = self._sync(conn, work)
            if complete:
                known = self._lookup(conn, ids)
                pairs = [(key, value) for key in dict.fromkeys(ids) if known.get(key, 0) <= 0]
                if pairs:
                    end, _written = self._append(pairs)
                    self._install(conn, pairs)
                    self._journal_checkpoint(conn, end)
        if not complete:
            raise GuidanceIndexIncomplete('guidance delivered journal recovery is partial')

    # LLM: 队列仅定位，回执才决定状态；精确偏移复读可发现截断、重复编号和同号异文。
    # 函数用途: 安装一个队列位置，不从其正文推断幂等消息状态。
    def _queue_install(self, conn, entry, offset, length):
        key = str((entry.metadata or {}).get('dedupe_key') or '').strip()
        existing = conn.execute('SELECT * FROM entries WHERE id=?', (entry.guidance_id,)).fetchone()
        if existing and (existing['target_type'], existing['target_id'], existing['sequence']) != (entry.target_type, entry.target_id, offset):
            raise DataCorruptionError('guidance queue contains duplicate identity')
        conn.execute('INSERT OR REPLACE INTO entries VALUES (?,?,?,?,?,?)',
                     (entry.guidance_id, entry.target_type, entry.target_id, offset, length, key))
        if key:
            conn.execute("INSERT OR IGNORE INTO pending VALUES (?,?,?,'unknown',?)",
                         (entry.guidance_id, entry.target_type, entry.target_id, offset))
            conn.execute('UPDATE pending SET sequence=? WHERE id=?', (offset, entry.guidance_id))
        else:
            at = conn.execute('SELECT at FROM acks WHERE id=?', (entry.guidance_id,)).fetchone()
            status = 'retired' if at and at[0] > 0 else 'pending'
            conn.execute('INSERT OR REPLACE INTO pending VALUES (?,?,?,?,?)',
                         (entry.guidance_id, entry.target_type, entry.target_id, status, offset))

    # LLM: 持久字节游标每次最多64条；替换/缩短先清投影，append只读新增后缀，坏行保留load_errors。
    # 函数用途: 回填一个目标队列的有界切片。来源文件不存在时不保留来源行。
    def _queue_slice(self, conn, target_type, target_id, *, deadline=None):
        path = self.storage.guidance_path(target_type, target_id)
        identity = _identity(path)
        old = conn.execute('SELECT stamp,offset FROM sources WHERE path=?', (str(path),)).fetchone()
        previous = json.loads(old[0]) if old else None
        offset = int(old[1]) if old else 0
        stamp = json.dumps(identity)
        if old and old[0] == stamp and (identity is None or offset == identity[2]):
            return True
        append = identity and previous and list(identity[:2]) == previous[:2] and identity[2] > previous[2] and offset <= identity[2]
        if previous != (list(identity) if identity else None) and not append:
            conn.execute('DELETE FROM entries WHERE target_type=? AND target_id=?', (target_type, target_id))
            conn.execute('DELETE FROM pending WHERE target_type=? AND target_id=?', (target_type, target_id))
            conn.execute('DELETE FROM errors WHERE path=?', (str(path),))
            offset = 0
        if identity and offset != identity[2]:
            with _reader(path) as handle:
                handle.seek(offset)
                for _ in range(64):
                    check_io_deadline(deadline)
                    start = handle.tell()
                    raw = handle.readline(1048577)
                    if not raw:
                        break
                    if len(raw) > 1048576 or not raw.endswith(b'\n'):
                        raise DataCorruptionError('guidance queue has oversized or incomplete row')
                    if raw.strip():
                        try:
                            payload = json.loads(raw)
                            if not isinstance(payload, dict):
                                raise ValueError('guidance queue row must be an object')
                            entry = GuidanceEntry.from_dict(payload)
                            if entry.target_type != target_type or entry.target_id != target_id:
                                raise ValueError('guidance queue scope mismatch')
                            self._queue_install(conn, entry, start, len(raw))
                        except (ValueError, TypeError, KeyError) as exc:
                            conn.execute('INSERT OR REPLACE INTO errors VALUES (?,?,?)', (str(path), start, str(exc)))
                    offset = handle.tell()
            if _identity(path) != identity:
                raise GuidanceIndexIncomplete('guidance queue changed during indexing')
        if identity is None:
            if old:
                conn.execute('DELETE FROM sources WHERE path=?', (str(path),))
            return True
        conn.execute('INSERT OR REPLACE INTO sources VALUES (?,?,?)', (str(path), stamp, offset))
        return offset == identity[2]

    # LLM: 只有原receipt锁内的调用方能发布状态；读取候选仍复读回执，不把此表作为授权。
    # 函数用途: 从已提交规范回执维护目标/状态/次序投影。
    def publish(self, receipt, *, blocking=True, deadline=None):
        check_io_deadline(deadline)
        db_scope = self.ensure_db_active(blocking=blocking, deadline=deadline)
        if db_scope is not None:
            owner_root, conv_scope = db_scope
            entry = receipt.entry
            marker = guidance_table_marker(conv_scope)
            with kept_files.transaction(owner_root, scope="user", durable=True,
                                        wait_ms=conversation_write_wait_ms(blocking, deadline)) as conn:
                row = conn.execute(
                    "SELECT target_type, target_id, status FROM conversation_guidance_entries "
                    "WHERE conv_scope=? AND guidance_id=?",
                    (conv_scope, entry.guidance_id),
                ).fetchone()
                if row is not None and (row[0], row[1], row[2]) == (entry.target_type, entry.target_id, receipt.status):
                    return
                if row is not None:
                    conn.execute(
                        "UPDATE conversation_guidance_entries SET target_type=?, target_id=?, status=? "
                        "WHERE conv_scope=? AND guidance_id=?",
                        (entry.target_type, entry.target_id, receipt.status, conv_scope, entry.guidance_id),
                    )
                else:
                    dedupe_key = str((entry.metadata or {}).get("dedupe_key") or "").strip()
                    entry_json = json.dumps(entry.to_dict(), ensure_ascii=False, sort_keys=True)
                    conn.execute(
                        """INSERT INTO conversation_guidance_entries(
                               conv_scope, guidance_id, target_type, target_id,
                               dedupe_key, status, entry_json, created_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            conv_scope,
                            entry.guidance_id,
                            entry.target_type,
                            entry.target_id,
                            dedupe_key,
                            receipt.status,
                            entry_json,
                            float(entry.created_at or 0.0),
                        ),
                    )
                kept_files._bump_family_changes_in_tx(conn, marker)
            note_conv_db_mutation(owner_root, conv_scope)
            return
        entry = receipt.entry
        # 持原索引锁读同一快照，只有投影真变化才升级为写事务；队列追加仍须预先持写锁。
        with self._connection(blocking=blocking, deadline=deadline, immediate=False) as conn:
            row = conn.execute('SELECT sequence FROM entries WHERE id=?', (entry.guidance_id,)).fetchone()
            sequence = row[0] if row else -1
            previous = conn.execute('SELECT target_type,target_id,status,sequence FROM pending WHERE id=?', (entry.guidance_id,)).fetchone()
            if previous and tuple(previous) == (entry.target_type, entry.target_id, receipt.status, sequence):
                return
            conn.execute('INSERT OR REPLACE INTO pending VALUES (?,?,?,?,?)',
                         (entry.guidance_id, entry.target_type, entry.target_id, receipt.status, sequence))

    # LLM: 意图不授权任何状态，只记需复读的canonical路径；先记意图再写canonical，成功后发布投影并清意图。
    # 函数用途: 返回一个回执的持久修复标记路径。
    def dirty_path(self, path):
        return self.dirty_dir / (hashlib.sha256(str(path).encode()).hexdigest() + '.json')

    # LLM: db锁不能包住receipt锁；始终先取原receipt锁后开投影事务，避免与写者交错死锁。
    #   逐标记隔离：失败标记保留并归因到回执目标（改绑只换回合、不换目标），标记或回执读不出时归所有目标；
    #   只在归因命中target或所有目标时重抛首个错误，target=None沿原语义任一失败即抛。
    # 函数用途: 每次最多修复64个跨库提交窗口。
    def _repair_dirty(self, *, target=None):
        if not self.dirty_dir.exists():
            return True
        with os.scandir(self.dirty_dir) as iterator:
            names = [item.path for item in itertools.islice(iterator, 65) if item.name.endswith('.json')]
        failures = []
        for name in names[:64]:
            marker = Path(name)
            receipt = None
            try:
                try:
                    with _reader(marker) as handle:
                        payload = json.loads(read_at_most(handle, 65537))
                except FileNotFoundError:
                    continue
                if not isinstance(payload, dict) or not payload.get('receipt'):
                    raise DataCorruptionError('guidance repair marker is unreadable')
                path = Path(payload['receipt'])
                if path.parent != self.storage.guidance_dedupe_dir:
                    raise DataCorruptionError('guidance repair marker scope mismatch')
                with self.ledger.receipt_guard(path):
                    receipt = self.ledger.read_receipt(path)
                    if receipt is not None:
                        self.ledger.repair_projections(receipt)
                    marker.unlink(missing_ok=True)
            except (OSError, ValueError, TypeError, sqlite3.Error, DataCorruptionError) as exc:
                failures.append((None if receipt is None else (receipt.entry.target_type, receipt.entry.target_id), exc))
        for scope, exc in failures:
            if target is None or scope is None or scope == target:
                raise exc
        return len(names) <= 64

    # LLM: 一次调用只推进一个切片；未知回执在原锁内复读，缺失或损坏只报错，不重放提交未知消息。
    # 函数用途: 恢复一个目标的退休事实和队列状态，返回是否完整。
    def refresh(self, target_type, target_id):
        db_scope = self.ensure_db_active()
        if db_scope is not None:
            owner_root, conv_scope = db_scope
            self.last_work = {'bytes_read': 0, 'bytes_written': 0, 'json_decodes': 0}
            flags = query_conv_turn_flags(owner_root, conv_scope, storage=self.storage)
            if not flags.has_pending_guidance:
                return True
            self._resolve_db_unknown_rows(owner_root, conv_scope, target_type, target_id)
            return True
        if self._is_target_empty_without_db(target_type, target_id):
            self.last_work = {'bytes_read': 0, 'bytes_written': 0, 'json_decodes': 0}
            return True
        return self._refresh(target_type, target_id)[0]

    def _resolve_db_unknown_rows(self, owner_root: Path, conv_scope: str, target_type: str, target_id: str) -> None:
        with kept_files._borrow_read_connection(owner_root, "user") as conn:
            unknown_rows = conn.execute(
                "SELECT guidance_id, dedupe_key FROM conversation_guidance_entries "
                "WHERE conv_scope=? AND target_type=? AND target_id=? AND status='unknown' "
                "ORDER BY seq LIMIT 64",
                (conv_scope, target_type, target_id),
            ).fetchall()
        for gid, dedupe_key in unknown_rows:
            path = self.storage.guidance_dedupe_path(str(dedupe_key))
            with self.ledger.receipt_guard(path):
                receipt = self.ledger.read_receipt(path)
                if receipt is None or receipt.entry.guidance_id != str(gid):
                    raise DataCorruptionError('guidance indexed receipt is missing or mismatched')
                self.publish(receipt)

    # LLM: 同一切片规则；给出 read 且首个事务内已追平、无未知回执时，就在该事务里读出结果并提交，
    #   不再为复核和读取各开一次写事务。否则照原序在事务外发布未知回执、另开事务复核，结果为 None。
    # 函数用途: 推进一个目标的恢复切片，返回(是否完整, 已就地读出的结果或 None)。
    def _refresh(self, target_type, target_id, read=None):
        dirty_complete = self._repair_dirty(target=(target_type, target_id))
        with self._connection(immediate=False) as conn:
            ack_complete = self._prepare_acks(conn)
            queue_complete = self._queue_slice(conn, target_type, target_id)
            rows = conn.execute("SELECT e.* FROM entries e JOIN pending p ON e.id=p.id WHERE p.target_type=? AND p.target_id=? AND p.status='unknown' ORDER BY p.sequence LIMIT 64", (target_type, target_id)).fetchall()
            if (read is not None and not rows and dirty_complete and ack_complete and queue_complete
                    and not conn.execute("SELECT 1 FROM pending WHERE target_type=? AND target_id=? AND status='unknown' LIMIT 1", (target_type, target_id)).fetchone()):
                return True, read(conn)
        for row in rows:
            path = self.storage.guidance_dedupe_path(row['dedupe'])
            with locked_file_transition(path.with_name(f'.{path.name}.transition')):
                receipt = self.ledger.read_receipt(path)
                if receipt is None or receipt.entry.guidance_id != row['id']:
                    raise DataCorruptionError('guidance indexed receipt is missing or mismatched')
                self.publish(receipt)
        with self._connection(immediate=False) as conn:
            unknown = conn.execute("SELECT 1 FROM pending WHERE target_type=? AND target_id=? AND status='unknown' LIMIT 1", (target_type, target_id)).fetchone()
        return bool(dirty_complete and ack_complete and queue_complete and not unknown), None

    # LLM: 原queue锁保留；先有界定位后精确复读，不能为去重扫描全queue；未追平时显式partial。
    # 函数用途: 在原队列中幂等追加一条规范entry。
    def ensure_queue_entry(self, entry, *, blocking=True, deadline=None):
        check_io_deadline(deadline)
        db_scope = self.ensure_db_active(blocking=blocking, deadline=deadline)
        if db_scope is not None:
            owner_root, conv_scope = db_scope
            marker = guidance_table_marker(conv_scope)
            with kept_files.transaction(owner_root, scope="user", durable=True,
                                        wait_ms=conversation_write_wait_ms(blocking, deadline)) as conn:
                existing_row = conn.execute(
                    "SELECT target_type, target_id, entry_json FROM conversation_guidance_entries "
                    "WHERE conv_scope=? AND guidance_id=?",
                    (conv_scope, entry.guidance_id),
                ).fetchone()
                if existing_row is not None:
                    try:
                        existing_entry = GuidanceEntry.from_dict(json.loads(existing_row[2]))
                    except (ValueError, TypeError, KeyError) as exc:
                        raise DataCorruptionError('guidance indexed row is unreadable') from exc
                    if (
                        (existing_row[0], existing_row[1]) != (entry.target_type, entry.target_id)
                        or not _guidance_queue_entry_matches_receipt(existing_entry, entry)
                    ):
                        raise DataCorruptionError('guidance queue identity conflicts')
                    return
                dedupe_key = str((entry.metadata or {}).get('dedupe_key') or '').strip()
                if dedupe_key:
                    status = 'unknown'
                else:
                    drow = conn.execute(
                        "SELECT delivered_at FROM conversation_guidance_delivered WHERE conv_scope=? AND guidance_id=?",
                        (conv_scope, entry.guidance_id),
                    ).fetchone()
                    status = 'retired' if drow is not None and float(drow[0]) > 0 else 'pending'
                entry_json = json.dumps(entry.to_dict(), ensure_ascii=False, sort_keys=True)
                conn.execute(
                    """INSERT INTO conversation_guidance_entries(
                           conv_scope, guidance_id, target_type, target_id,
                           dedupe_key, status, entry_json, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        conv_scope,
                        entry.guidance_id,
                        entry.target_type,
                        entry.target_id,
                        dedupe_key,
                        status,
                        entry_json,
                        float(entry.created_at or 0.0),
                    ),
                )
                kept_files._bump_family_changes_in_tx(conn, marker)
            note_conv_db_mutation(owner_root, conv_scope)
            return
        path = self.storage.guidance_path(entry.target_type, entry.target_id)
        ensure_private_dir(path.parent)
        complete = False
        with locked_json_path(path, blocking=blocking):
            check_io_deadline(deadline)
            with self._connection(blocking=blocking, deadline=deadline) as conn:
                complete = self._queue_slice(conn, entry.target_type, entry.target_id, deadline=deadline)
                if complete:
                    errors = conn.execute('SELECT 1 FROM errors WHERE path=? LIMIT 1', (str(path),)).fetchone()
                    if errors:
                        raise DataCorruptionError('guidance queue is unreadable')
                    row = conn.execute('SELECT * FROM entries WHERE id=?', (entry.guidance_id,)).fetchone()
                    if row:
                        existing = self.read_entry(row)
                        if not _guidance_queue_entry_matches_receipt(existing, entry):
                            raise DataCorruptionError('guidance queue identity conflicts')
                    else:
                        identity = _identity(path)
                        offset = identity[2] if identity else 0
                        check_io_deadline(deadline)
                        append_private_jsonl_records_unlocked(path, [entry.to_dict()], sort_keys=True, deadline=deadline)
                        identity = _identity(path)
                        self._queue_install(conn, entry, offset, identity[2] - offset)
                        conn.execute('INSERT OR REPLACE INTO sources VALUES (?,?,?)', (str(path), json.dumps(identity), identity[2]))
        if not complete:
            raise GuidanceIndexIncomplete('guidance queue backfill is partial')

    # LLM: 有限候选从JSONL精确位置取原字节；索引缓存不提供业务正文或权限。
    # 函数用途: 复读一条队列记录并核对身份与目标。
    def read_entry(self, row):
        if isinstance(row, dict) and 'entry_json' in row:
            try:
                entry = GuidanceEntry.from_dict(json.loads(row['entry_json']))
            except (ValueError, TypeError, KeyError) as exc:
                raise DataCorruptionError('guidance indexed row is unreadable') from exc
            if (entry.guidance_id, entry.target_type, entry.target_id) != (
                row['id'], row['target_type'], row['target_id']
            ):
                raise DataCorruptionError('guidance indexed row identity mismatch')
            return entry
        path = self.storage.guidance_path(row['target_type'], row['target_id'])
        with _reader(path) as handle:
            handle.seek(row['sequence'])
            raw = handle.read(row['length'])
        try:
            entry = GuidanceEntry.from_dict(json.loads(raw))
        except (ValueError, TypeError, KeyError) as exc:
            raise DataCorruptionError('guidance indexed row is unreadable') from exc
        if (entry.guidance_id, entry.target_type, entry.target_id) != (row['id'], row['target_type'], row['target_id']):
            raise DataCorruptionError('guidance indexed row identity mismatch')
        return entry

    # LLM: 完整列表成本随实际返回规模；limit20只取最近匹配状态，历史终态不进入候选扫描。
    # 函数用途: 返回有界队列定位与累计坏行报告。
    def rows(self, target_type, target_id, limit, include_delivered):
        db_scope = self.ensure_db_active()
        if db_scope is not None:
            owner_root, conv_scope = db_scope
            self.last_work = {'bytes_read': 0, 'bytes_written': 0, 'json_decodes': 0}
            flags = query_conv_turn_flags(owner_root, conv_scope, storage=self.storage)
            if not include_delivered and not flags.has_pending_guidance and not flags.has_guidance_errors:
                return [], []
            if not include_delivered and flags.has_pending_guidance:
                self._resolve_db_unknown_rows(owner_root, conv_scope, target_type, target_id)
            queue_path = self.storage.guidance_path(target_type, target_id)
            with kept_files._borrow_read_connection(owner_root, "user") as conn:
                args: list[object] = [conv_scope, target_type, target_id]
                if include_delivered:
                    sql = (
                        "SELECT seq, guidance_id, target_type, target_id, dedupe_key, entry_json "
                        "FROM conversation_guidance_entries "
                        "WHERE conv_scope=? AND target_type=? AND target_id=? "
                        "ORDER BY seq DESC"
                    )
                else:
                    sql = (
                        "SELECT seq, guidance_id, target_type, target_id, dedupe_key, entry_json "
                        "FROM conversation_guidance_entries "
                        "WHERE conv_scope=? AND status='pending' AND target_type=? AND target_id=? "
                        "ORDER BY seq DESC"
                    )
                if limit > 0:
                    sql += " LIMIT ?"
                    args.append(limit)
                fetched = conn.execute(sql, args).fetchall()
                errors = (
                    [
                        {
                            'code': 'GUIDANCE_QUEUE_INVALID',
                            'context': 'conversation.guidance.read',
                            'path': str(queue_path),
                            'offset': int(erow[0]),
                            'message': str(erow[1]),
                        }
                        for erow in conn.execute(
                            "SELECT byte_offset, error_text FROM conversation_guidance_errors "
                            "WHERE conv_scope=? AND queue_name=? ORDER BY byte_offset",
                            (conv_scope, queue_path.name),
                        ).fetchall()
                    ]
                    if flags.has_guidance_errors
                    else []
                )
            mapped = [
                {
                    'id': str(r[1]),
                    'target_type': str(r[2]),
                    'target_id': str(r[3]),
                    'sequence': int(r[0]),
                    'length': len(str(r[5]).encode('utf-8')),
                    'dedupe': str(r[4]),
                    'entry_json': str(r[5]),
                }
                for r in reversed(fetched)
            ]
            return mapped, errors
        scope = (target_type, target_id, limit, include_delivered)
        signature, quiet = self._quiet_lookup(scope)
        if quiet:
            self.last_work = {'bytes_read': 0, 'bytes_written': 0, 'json_decodes': 0}
            return [], []
        if signature is not None and self._is_target_empty_without_db(
            target_type, target_id, signature=signature
        ):
            self.last_work = {'bytes_read': 0, 'bytes_written': 0, 'json_decodes': 0}
            self._remember_quiet(scope, signature, math.inf)
            return [], []

        queue_path = self.storage.guidance_path(target_type, target_id)
        dirty_has_entries = not self._dirty_dir_is_empty()

        # 纯读快速通道：SQLite 索引已就绪且队列无未提交漂移时，通过只读连接查询，避免 exclusive flock
        if self.path.exists() and not dirty_has_entries:
            for _ in range(3):
                fast_payload = None
                try:
                    with self._read_connection(blocking=False, deadline=None) as conn:
                        if conn is not None and self._acks_current(conn):
                            queue_identity = _identity(queue_path)
                            if queue_identity is None:
                                queue_synced = conn.execute(
                                    'SELECT 1 FROM sources WHERE path=? LIMIT 1', (str(queue_path),)
                                ).fetchone() is None
                            else:
                                row = conn.execute(
                                    'SELECT stamp, offset FROM sources WHERE path=?', (str(queue_path),)
                                ).fetchone()
                                queue_synced = (
                                    row is not None
                                    and row['stamp'] == json.dumps(queue_identity)
                                    and row['offset'] == queue_identity[2]
                                )
                            if queue_synced and not include_delivered:
                                if conn.execute(
                                    "SELECT 1 FROM pending WHERE target_type=? AND target_id=? AND status='unknown' LIMIT 1",
                                    (target_type, target_id),
                                ).fetchone() is not None:
                                    queue_synced = False
                            if queue_synced:
                                fast_payload = self._target_rows(
                                    conn, target_type, target_id, limit, include_delivered
                                )
                except _ObservationReadSnapshotChanged:
                    continue
                except Exception:
                    break
                if fast_payload is not None:
                    read_rows, errors = fast_payload
                    self.last_work = {'bytes_read': 0, 'bytes_written': 0, 'json_decodes': 0}
                    if not read_rows and not errors:
                        self._remember_quiet(scope, signature, math.inf)
                    else:
                        self._forget_quiet(scope)
                    return list(reversed(read_rows)), errors
                break

        complete, found = self._refresh(
            target_type, target_id,
            read=lambda conn: self._target_rows(conn, target_type, target_id, limit, include_delivered))
        if not complete:
            raise GuidanceIndexIncomplete('guidance index recovery is partial; retry continues its cursor')
        if found is None:
            with self._connection(immediate=False) as conn:
                found = self._target_rows(conn, target_type, target_id, limit, include_delivered)
        rows, errors = found
        if not rows and not errors:
            # 插话没有延迟 due 状态；任何新队列、退休事实或脏标记都会改变签名。
            self._remember_quiet(scope, signature, math.inf)
        else:
            self._forget_quiet(scope)
        return list(reversed(rows)), errors

    # 函数用途: 在给定事务里读出一个目标的候选行（按次序倒排、有界）与累计坏行报告。
    def _target_rows(self, conn, target_type, target_id, limit, include_delivered):
        args = [target_type, target_id]
        if include_delivered:
            sql = 'SELECT * FROM entries WHERE target_type=? AND target_id=? ORDER BY sequence DESC'
        else:
            sql = "SELECT e.* FROM pending p JOIN entries e ON e.id=p.id WHERE p.target_type=? AND p.target_id=? AND p.status='pending' ORDER BY p.sequence DESC"
        if limit > 0:
            sql += ' LIMIT ?'
            args.append(limit)
        rows = conn.execute(sql, args).fetchall()
        path = self.storage.guidance_path(target_type, target_id)
        errors = [{'code': 'GUIDANCE_QUEUE_INVALID', 'context': 'conversation.guidance.read',
                   'path': str(path), 'offset': row[0], 'message': row[1]}
                  for row in conn.execute('SELECT offset,error FROM errors WHERE path=? ORDER BY offset', (str(path),))]
        return rows, errors

    @staticmethod
    def _presence_schema_ready(conn):
        return conn.execute(
            """SELECT COUNT(*) = 6 FROM sqlite_schema
               WHERE type='table' AND name IN ('meta','acks','entries','pending','sources','errors')"""
        ).fetchone()[0]

    def pending_presence(self, target_type, target_id) -> bool | None:
        """无锁查看已覆盖的当前队列；库或已提交水位尚不可验证时保留未知。"""
        db_scope = self.ensure_db_active()
        if db_scope is not None:
            owner_root, conv_scope = db_scope
            flags = query_conv_turn_flags(owner_root, conv_scope, storage=self.storage)
            if not flags.has_pending_guidance and not flags.has_guidance_errors:
                return False
            queue_name = self.storage.guidance_path(target_type, target_id).name
            with kept_files._borrow_read_connection(owner_root, "user") as conn:
                if flags.has_guidance_errors and conn.execute(
                    "SELECT 1 FROM conversation_guidance_errors WHERE conv_scope=? AND queue_name=? LIMIT 1",
                    (conv_scope, queue_name),
                ).fetchone() is not None:
                    return None
                if conn.execute(
                    "SELECT 1 FROM conversation_guidance_entries "
                    "WHERE conv_scope=? AND status='unknown' AND target_type=? AND target_id=? LIMIT 1",
                    (conv_scope, target_type, target_id),
                ).fetchone() is not None:
                    return None
                present = conn.execute(
                    "SELECT 1 FROM conversation_guidance_entries "
                    "WHERE conv_scope=? AND status='pending' AND target_type=? AND target_id=? LIMIT 1",
                    (conv_scope, target_type, target_id),
                ).fetchone() is not None
            return present
        queue = self.storage.guidance_path(target_type, target_id)

        def dirty():
            try:
                with os.scandir(self.dirty_dir) as names:
                    return next(names, None) is not None
            except FileNotFoundError:
                return False

        try:
            if dirty():
                return None
            queue_stamp = _identity(queue)
            if queue_stamp is None:
                return None if dirty() or _identity(queue) is not None else False
            for _ in range(3):
                present = None
                decided = False
                try:
                    with self._read_connection(
                        blocking=False, confirm_schema=self._presence_schema_ready
                    ) as conn:
                        if conn is None or not self._acks_current(conn):
                            return None
                        source = conn.execute('SELECT stamp,offset FROM sources WHERE path=?', (str(queue),)).fetchone()
                        if source is None or json.loads(source[0]) != list(queue_stamp) or source[1] != queue_stamp[2]:
                            return None
                        if conn.execute('SELECT 1 FROM errors WHERE path=? LIMIT 1', (str(queue),)).fetchone():
                            return None
                        present = conn.execute(
                            "SELECT 1 FROM pending WHERE target_type=? AND target_id=? AND status='pending' LIMIT 1",
                            (target_type, target_id),
                        ).fetchone() is not None
                        if dirty() or _identity(queue) != queue_stamp or not self._acks_current(conn):
                            return None
                        decided = True
                except _ObservationReadSnapshotChanged:
                    continue
                if decided:
                    return present
                return None
            return None
        except (OSError, ValueError, TypeError, sqlite3.Error, DataCorruptionError):
            return None

    def has_pending(self, target_type=None, target_id=None) -> bool:
        """Fast lock-free check for pending guidance entries."""
        db_scope = self.ensure_db_active()
        if db_scope is not None:
            owner_root, conv_scope = db_scope
            flags = query_conv_turn_flags(owner_root, conv_scope, storage=self.storage)
            if not flags.has_pending_guidance:
                return False
            if target_type and target_id:
                self._resolve_db_unknown_rows(owner_root, conv_scope, str(target_type), str(target_id))
            with kept_files._borrow_read_connection(owner_root, "user") as conn:
                if target_type is not None and target_id is not None:
                    row = conn.execute(
                        "SELECT 1 FROM conversation_guidance_entries "
                        "WHERE conv_scope=? AND status='pending' AND target_type=? AND target_id=? LIMIT 1",
                        (conv_scope, target_type, target_id),
                    ).fetchone()
                elif target_type is not None:
                    row = conn.execute(
                        "SELECT 1 FROM conversation_guidance_entries "
                        "WHERE conv_scope=? AND status='pending' AND target_type=? LIMIT 1",
                        (conv_scope, target_type),
                    ).fetchone()
                else:
                    row = conn.execute(
                        "SELECT 1 FROM conversation_guidance_entries WHERE conv_scope=? AND status='pending' LIMIT 1",
                        (conv_scope,),
                    ).fetchone()
            return row is not None
        if not self.path.exists():
            if target_type and target_id:
                queue_path = self.storage.guidance_path(target_type, target_id)
                if not queue_path.exists():
                    return False
            return False
        for _ in range(3):
            found = None
            try:
                with self._read_connection(blocking=False, deadline=None) as conn:
                    if conn is not None:
                        if target_type is not None and target_id is not None:
                            row = conn.execute(
                                "SELECT 1 FROM pending WHERE target_type=? AND target_id=? AND status='pending' LIMIT 1",
                                (target_type, target_id),
                            ).fetchone()
                        elif target_type is not None:
                            row = conn.execute(
                                "SELECT 1 FROM pending WHERE target_type=? AND status='pending' LIMIT 1",
                                (target_type,),
                            ).fetchone()
                        else:
                            row = conn.execute("SELECT 1 FROM pending WHERE status='pending' LIMIT 1").fetchone()
                        found = row is not None
            except _ObservationReadSnapshotChanged:
                continue
            except Exception:
                break
            if found is not None:
                return found
            break
        if target_type and target_id:
            rows, _ = self.rows(target_type, target_id, limit=1, include_delivered=False)
            return len(rows) > 0
        return False

    def list_pending(self, target_type=None, target_id=None, limit=20) -> list[dict]:
        """Fast query for pending guidance entries."""
        db_scope = self.ensure_db_active()
        if db_scope is not None:
            owner_root, conv_scope = db_scope
            flags = query_conv_turn_flags(owner_root, conv_scope, storage=self.storage)
            if not flags.has_pending_guidance:
                return []
            if target_type and target_id:
                self._resolve_db_unknown_rows(owner_root, conv_scope, str(target_type), str(target_id))
            args: list[object] = [conv_scope]
            where = "conv_scope=? AND status='pending'"
            if target_type is not None:
                where += " AND target_type=?"
                args.append(target_type)
            if target_id is not None:
                where += " AND target_id=?"
                args.append(target_id)
            sql = (
                f"SELECT seq, guidance_id, target_type, target_id, dedupe_key, entry_json "
                f"FROM conversation_guidance_entries WHERE {where} ORDER BY seq DESC"
            )
            if limit > 0:
                sql += " LIMIT ?"
                args.append(limit)
            with kept_files._borrow_read_connection(owner_root, "user") as conn:
                fetched = conn.execute(sql, args).fetchall()
            return [
                {
                    'id': str(r[1]),
                    'target_type': str(r[2]),
                    'target_id': str(r[3]),
                    'sequence': int(r[0]),
                    'length': len(str(r[5]).encode('utf-8')),
                    'dedupe': str(r[4]),
                    'entry_json': str(r[5]),
                }
                for r in fetched
            ]
        if not self.path.exists():
            return []
        for _ in range(3):
            found = None
            try:
                with self._read_connection(blocking=False, deadline=None) as conn:
                    if conn is not None:
                        args = []
                        where = "p.status='pending'"
                        if target_type is not None:
                            where += " AND p.target_type=?"
                            args.append(target_type)
                        if target_id is not None:
                            where += " AND p.target_id=?"
                            args.append(target_id)
                        sql = f"SELECT e.* FROM pending p JOIN entries e ON e.id=p.id WHERE {where} ORDER BY p.sequence DESC"
                        if limit > 0:
                            sql += " LIMIT ?"
                            args.append(limit)
                        found = list(conn.execute(sql, args).fetchall())
            except _ObservationReadSnapshotChanged:
                continue
            except Exception:
                break
            if found is not None:
                return found
            break
        if target_type and target_id:
            rows, _ = self.rows(target_type, target_id, limit=limit, include_delivered=False)
            return rows
        return []

    def _quiet_signature(self, scope):
        target_type, target_id, _limit, _include_delivered = scope
        return (_identity(self.journal_path),
                _identity(self.storage.guidance_path(target_type, target_id)),
                _directory_stamp(self.dirty_dir))

    # LLM: 插话签名含目标队列文件身份、送达日志与脏标记，任何追加、退休或脏标记都会改签名；来源都已稳定时空结果按签名长期有效。
    # 函数用途: 允许来源已离开粗粒度窗口的空插话结果超出单片信任期继续命中。
    def _quiet_settled(self, signature):
        return _quiet_sources_settled(signature)


def _atomic_export_bytes(dest: Path, body: bytes) -> None:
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
            except FileNotFoundError:  # absent: temporary export file was never created or already removed
                pass


def export_guidance_to_files(owner_root: Path, *, target_root: Path | None = None) -> list[Path]:
    """退回 1208 导回：把 runtime.db 中的引导队列、送达日志、坏行原始字节及未结回复欠账还原为 1208 原格式文件。"""
    owner_root = Path(owner_root)
    dest_root = owner_root if target_root is None else Path(target_root)
    in_place = target_root is None or dest_root.resolve(strict=False) == owner_root.resolve(strict=False)
    db_path = kept_files.db_path_for_root(owner_root, "user")
    if not os.path.exists(db_path):
        return []
    error_rows: list[tuple[str, str, int, bytes]] = []
    with kept_files._borrow_read_connection(owner_root, "user", writable_hint=False) as conn:
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_guidance_entries' LIMIT 1"
        ).fetchone() is None:
            return []
        entries = conn.execute(
            "SELECT conv_scope, target_type, target_id, entry_json "
            "FROM conversation_guidance_entries ORDER BY conv_scope, seq ASC"
        ).fetchall()
        delivered = conn.execute(
            "SELECT conv_scope, guidance_id, delivered_at "
            "FROM conversation_guidance_delivered ORDER BY conv_scope, rowid ASC"
        ).fetchall()
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_guidance_errors' LIMIT 1"
        ).fetchone() is not None:
            err_cols = {
                row[1] for row in conn.execute("PRAGMA table_info(conversation_guidance_errors)").fetchall()
            }
            if "raw_bytes" in err_cols:
                error_rows = [
                    (str(r[0]), str(r[1]), int(r[2]), bytes(r[3]))
                    for r in conn.execute(
                        "SELECT conv_scope, queue_name, byte_offset, raw_bytes "
                        "FROM conversation_guidance_errors "
                        "WHERE queue_name != 'observation_handled.json' AND queue_name NOT LIKE '.%-observation-acks.jsonl' "
                        "ORDER BY conv_scope, queue_name, byte_offset ASC"
                    ).fetchall()
                    if bytes(r[3])
                ]
        replies = conn.execute(
            "SELECT conv_scope, input_id, thread_id, task_id, dedupe_key, delivery_committed "
            "FROM conversation_guidance_replies ORDER BY conv_scope, rowid ASC"
        ).fetchall()
        has_markers = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_families' LIMIT 1"
        ).fetchone() is not None and conn.execute(
            "SELECT 1 FROM kept_families WHERE family LIKE 'user_guidance_table:%' LIMIT 1"
        ).fetchone() is not None

    if not entries and not delivered and not error_rows and not replies and not (in_place and has_markers):
        return []

    written: list[Path] = []
    by_queue: dict[tuple[str, str], list[bytes]] = {}
    for scope_val, ttype, tid, ej in entries:
        qname = f"{safe_file_stem(str(ttype))}.{safe_file_stem(str(tid))}.jsonl"
        by_queue.setdefault((str(scope_val), qname), []).append((str(ej).rstrip("\n") + "\n").encode("utf-8"))

    by_queue_errs: dict[tuple[str, str], list[tuple[int, bytes]]] = {}
    by_deliv_errs: dict[str, list[tuple[int, bytes]]] = {}
    by_deliv_map_errs: dict[str, bytes] = {}
    for scope_val, qname, boffset, rbytes in error_rows:
        if qname == ".guidance-delivered.jsonl":
            by_deliv_errs.setdefault(scope_val, []).append((boffset, rbytes))
        elif qname == "guidance_delivered.json":
            by_deliv_map_errs[scope_val] = rbytes
        else:
            by_queue_errs.setdefault((scope_val, qname), []).append((boffset, rbytes))

    for key in dict.fromkeys([*by_queue.keys(), *by_queue_errs.keys()]):
        scope_val, qname = key
        conv_dir = dest_root.joinpath(*scope_val.split("/"))
        qdest = conv_dir / "guidance" / qname
        body = _interleave_export_lines(by_queue.get(key, []), by_queue_errs.get(key, []))
        _atomic_export_bytes(qdest, body)
        written.append(qdest)

    by_deliv: dict[str, list[bytes]] = {}
    for scope_val, gid, ts in delivered:
        by_deliv.setdefault(str(scope_val), []).append(
            (json.dumps({"id": str(gid), "at": float(ts)}, ensure_ascii=False) + "\n").encode("utf-8")
        )
    for scope_val in dict.fromkeys([*by_deliv.keys(), *by_deliv_errs.keys()]):
        conv_dir = dest_root.joinpath(*scope_val.split("/"))
        jdest = conv_dir / ".guidance-delivered.jsonl"
        body = _interleave_export_lines(by_deliv.get(scope_val, []), by_deliv_errs.get(scope_val, []))
        _atomic_export_bytes(jdest, body)
        written.append(jdest)
    for scope_val, raw_map in by_deliv_map_errs.items():
        conv_dir = dest_root.joinpath(*scope_val.split("/"))
        mdest = conv_dir / "guidance_delivered.json"
        _atomic_export_bytes(mdest, raw_map)
        written.append(mdest)

    by_replies: dict[str, list[tuple[str, str, str, str, int]]] = {}
    for scope_val, iid, thid, tkid, dkey, comm in replies:
        by_replies.setdefault(str(scope_val), []).append((str(iid), str(thid), str(tkid), str(dkey), int(comm)))
    for scope_val, rrows in by_replies.items():
        from ..io.sqlite_scope import ensure_private_sqlite_birth

        conv_dir = dest_root.joinpath(*scope_val.split("/"))
        ensure_private_dir(conv_dir)
        rdest = conv_dir / "guidance_reply_obligations.sqlite3"
        ensure_private_sqlite_birth(rdest)
        with closing(sqlite3.connect(rdest, timeout=5.0)) as rconn, rconn:
            rconn.execute(
                "CREATE TABLE IF NOT EXISTS replies ("
                "input_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, task_id TEXT NOT NULL, "
                "dedupe_key TEXT NOT NULL, delivery_committed INTEGER NOT NULL DEFAULT 0, "
                "CHECK(length(input_id)>0))"
            )
            rconn.execute(
                "CREATE INDEX IF NOT EXISTS pending_reply_page_scope "
                "ON replies(thread_id, task_id, delivery_committed)"
            )
            rconn.executemany(
                "INSERT OR REPLACE INTO replies(input_id, thread_id, task_id, dedupe_key, delivery_committed) "
                "VALUES (?,?,?,?,?)",
                rrows,
            )
        written.append(rdest)

    if in_place:
        with kept_files.transaction(owner_root, scope="user", durable=True) as conn:
            conn.execute("DELETE FROM conversation_guidance_entries")
            conn.execute("DELETE FROM conversation_guidance_delivered")
            conn.execute(
                "DELETE FROM conversation_guidance_errors "
                "WHERE queue_name != 'observation_handled.json' AND queue_name NOT LIKE '.%-observation-acks.jsonl'"
            )
            conn.execute("DELETE FROM conversation_guidance_replies")
            conn.execute("DELETE FROM kept_families WHERE family LIKE 'user_guidance_table:%'")
        kept_files.close_connections(owner_root, scope="user")
    return written
