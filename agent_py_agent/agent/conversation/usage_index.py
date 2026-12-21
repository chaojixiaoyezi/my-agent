"""所有者库中的线程用量定位与数字投影；JSONL 始终是费用事实来源。"""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import sys
from contextlib import contextmanager
from pathlib import Path

from ..common.json_io import locked_json_path
from ..common.nofollow_fs import ensure_private_dir
from ..io.sqlite_scope import (
    connect_projection_sqlite,
    ensure_private_sqlite_birth,
    scoped_connection,
)
from ..runtime_errors import DataCorruptionError
from ..user_space.storage_lanes import STORAGE_LANE_SLICE_BYTES
from .models import ThreadModelUsageEvent
from .observation_index import (
    ObservationIndex,
    ObservationIndexError,
    _identity,
    _ObservationReadSnapshotChanged,
    _reader,
)
from .owner_usage_index import (
    THREAD_PROJECTION_TABLES,
    ensure_owner_usage_schema,
    legacy_thread_usage_db_path,
    owner_usage_db_path,
    usage_write_transaction,
)
from .projection_sqlite import close_failed_factory, readonly_rows
from .store_usage import (
    _PURPOSES,
    _UNKNOWN_PURPOSE_KEY_MAX_COUNT,
    _UNKNOWN_PURPOSE_KEYS,
    _UNKNOWN_PURPOSE_KEYS_LOCK,
    _display_purpose_key,
    _model_usage_identity_payload,
    _model_usage_projection,
    _model_usage_scope,
    _purpose_rows,
    _sum_model_call_summaries,
    _sum_usage_partition,
)
from .thread_ledger_segments import archive_dir_for, archive_stamp, read_manifest


# LLM: 关闭 GIL 时共享库的 SQLite 句柄在跨线程停放后可能仍持有底层 FD。
# 函数用途: 保留请求作用域内复用，仅在已启用 GIL 时允许跨线程停放。
def _usage_connection_sharing(label):
    gil_enabled = getattr(sys, "_is_gil_enabled", None)
    return label if gil_enabled is None or gil_enabled() else None


# LLM: T8-01：只在投影恢复路径上调用。同目录其它线程的活动账本（普通单链接 *.jsonl）或封存清单
#   （archive/<stem>/manifest.json）算原账；链接、特殊文件与其它名字都不算。找到第一份即停。
# 函数用途: 判断用量目录里是否还有别的线程的规范原账。
def _sibling_canonical_usage(source):
    try:
        with os.scandir(source.parent) as entries:
            if any(entry.name != source.name and entry.name.endswith(".jsonl") and _plain_ledger_file(entry.path)
                   for entry in entries):
                return True
        with os.scandir(source.parent / "archive") as entries:
            return any(_plain_ledger_file(os.path.join(entry.path, "manifest.json")) for entry in entries)
    except (FileNotFoundError, NotADirectoryError):
        return False


# 函数用途: 判断路径是普通单链接文件（与 file_stamp 对规范原账的要求一致），读不到按否。
def _plain_ledger_file(path):
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


# LLM: 仅复用已审计的私有连接生命周期；不使用观察领域的ack、pending或journal协议。
# 类用途: 为一个会话提供幂等事件查询、范围累计和精确数字汇总。
class UsageIndex(ObservationIndex):
    # LLM: 延迟打开数据库，路径独立且不影响原JSONL和追加锁。
    # 函数用途: 绑定一个会话用量来源。
    def __init__(self, path, thread_id):
        self.source = path
        self.thread_id = thread_id
        self.path = owner_usage_db_path(path)
        self._schema_lock = self.path.with_suffix(".schema")
        self.legacy_path = legacy_thread_usage_db_path(path)
        self.last_work = {}

    # LLM: Q-08：只看本线程自己的原账（活动叶身份与冷清单戳），两者皆缺失返回 None；旧库退役只认这份证明，
    #   不能拿同目录其它线程的原账代替本线程。
    # 函数用途: 返回本线程原账的身份证明。
    def _thread_canonical_proof(self):
        active, archived = _identity(self.source), archive_stamp(self.source)
        if active is None and archived[1] is None:
            return None
        return {'active': active, 'archive': archived}

    def _projection_rebuild_proof(self):
        """活动叶被删后仍承认canonical冷清单；两者皆缺失时禁止重建为空完整索引。

        T8-01：属主库由同目录全部线程共用，本线程还没有原账（新线程）时看同目录其它线程的原账，不挡整库重建。
        """
        proof = self._thread_canonical_proof()
        if proof is None:
            return {'siblings': True} if _sibling_canonical_usage(self.source) else None
        return proof

    # LLM: 文件读取与 SQL 写事务分开。SQLite 代次门仍保护所有物理连接。
    # 函数用途: 借用所有者投影连接，延迟建库并支持跨线程停放。
    @contextmanager
    def _connection(self):
        try:
            identity = _identity(self.path)
        except ObservationIndexError:
            # 并行首次发布时可能看到临时双链接；仅慢路借建库锁，退出后再核验。
            with locked_json_path(self._schema_lock):
                identity = _identity(self.path)
        if identity is None:
            ensure_private_dir(self.path.parent)
            with locked_json_path(self._schema_lock):
                ensure_private_sqlite_birth(self.path)
                _identity(self.path)
        for suffix in ("-wal", "-shm", "-journal"):
            _identity(Path(str(self.path) + suffix))
        with scoped_connection(self.path, False, self._open, rebuild_projection=self._projection_rebuild_proof,
                               shared=_usage_connection_sharing((type(self).__qualname__, "write"))) as conn:
            yield conn

    # 函数用途: 初始化物理连接与共用表结构，失败时归还物理连接。
    def _open(self):
        conn = connect_projection_sqlite(self.path, timeout=5, reusable=True)
        try:
            conn.row_factory = sqlite3.Row
            conn.isolation_level = None
            if conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
                ensure_owner_usage_schema(conn)
            else:
                # 仅建库或恢复时串行切换 journal_mode；热路径交给 SQLite 的短事务。
                with locked_json_path(self._schema_lock):
                    ensure_owner_usage_schema(conn)
            return conn
        except BaseException as error:
            close_failed_factory(conn, error)
            raise

    # 函数用途: 从当前线程的投影读取一个游标字段。
    def _get(self, conn, key, default="0"):
        row = conn.execute("SELECT value FROM thread_meta WHERE thread_id=? AND key=?", (self.thread_id, key)).fetchone()
        return row[0] if row else default

    # 函数用途: 在调用者的事务内更新当前线程的游标字段。
    def _put(self, conn, key, value):
        conn.execute("INSERT INTO thread_meta VALUES (?,?,?) ON CONFLICT(thread_id,key) "
                     "DO UPDATE SET value=excluded.value WHERE value<>excluded.value",
                     (self.thread_id, key, str(value)))

    # LLM: 规范账本由调用者处理；清空当前线程的派生行后仍可从原账重建。
    # 函数用途: 原子丢弃单个线程的用量投影。
    def drop_thread_projection(self, conn):
        with usage_write_transaction(conn):
            for table in THREAD_PROJECTION_TABLES:
                conn.execute(f"DELETE FROM {table} WHERE thread_id=?", (self.thread_id,))

    # LLM: 不把created_at当重放身份；首次原账时间仍由精确行返回。
    # 函数用途: 生成与原幂等检查等价的稳定载荷。
    def _digest(self, event):
        return json.dumps(_model_usage_identity_payload(event), sort_keys=True, ensure_ascii=False, separators=(",", ":"))

    # LLM: 重建投影由持久字节游标恢复，每次最多128行；正常追加只读新后缀。
    # 函数用途: 追平一个有界批次，返回是否可以使用完整数字投影。
    def prepare(self, conn, *, with_events=True):
        self._prepare_remaining = 128
        try:
            return self._prepare_locations(conn, with_events=with_events)
        finally:
            self.last_work['events_read'] = 128 - self._prepare_remaining

    # LLM: 持原线程账本锁读取快照，每条事件的数字与字节游标分别原子提交。
    # 函数用途: 续跑活动账本与封存段的派生位置。
    def _prepare_locations(self, conn, *, with_events=True):
        archived = json.dumps(archive_stamp(self.source))
        if self._get(conn, "archive_stamp", "") != archived:
            manifest = read_manifest(archive_dir_for(self.source))
            if json.dumps(archive_stamp(self.source)) != archived:
                raise DataCorruptionError("model usage archive changed during indexing")
            with usage_write_transaction(conn):
                self._seed_archives(conn, manifest, archived)
        identity = _identity(self.source)
        stamp = json.dumps(identity)
        old = self._get(conn, "source", "null")
        previous = json.loads(old)
        offset = int(self._get(conn, "offset"))
        if old != stamp and not (identity and previous and list(identity[:2]) == previous[:2]
                                and identity[2] > previous[2] and offset <= identity[2]):
            if previous is not None or offset:
                with usage_write_transaction(conn):
                    self._reset_active(conn)
                    self._put(conn, "source", stamp)
                    self._put(conn, "offset", 0)
            offset = 0
        if identity is not None and offset != identity[2]:
            rows, consumed = self._read_page(self.source, offset)
            if _identity(self.source) != identity:
                raise DataCorruptionError("model usage source changed during indexing")
            for event, start, length in rows:
                offset = start + length
                with usage_write_transaction(conn):
                    if event is not None:
                        self.install(conn, event, start, length)
                    self._put(conn, "source", stamp)
                    self._put(conn, "offset", offset)
            self.last_work = {"bytes_read": consumed}
        if identity is not None and offset != identity[2]:
            return False
        return not with_events or self._prepare_event_locations(conn)

    # LLM: 解析和身份核验先完成，再允许调用者持有写事务。
    # 函数用途: 物化一个原账有界页，空行仍消费字节游标。
    def _read_page(self, path, offset):
        rows, consumed = [], 0
        try:
            with _reader(path) as handle:
                handle.seek(offset)
                for _ in range(self._prepare_remaining):
                    start = handle.tell()
                    raw = handle.readline(1048577)
                    if not raw:
                        break
                    if len(raw) > 1048576:
                        raise DataCorruptionError("model usage row exceeds bounded read limit")
                    event = self._decode_event(raw) if raw.strip() else None
                    rows.append((event, start, len(raw)))
                    self._prepare_remaining -= 1
                    consumed += len(raw)
                    if consumed >= STORAGE_LANE_SLICE_BYTES:
                        break
        except (ValueError, TypeError, KeyError) as exc:
            raise DataCorruptionError("conversation model usage ledger is unreadable") from exc
        return rows, consumed

    # 函数用途: 解码原账事件并核验其线程归属。
    def _decode_event(self, raw):
        event = ThreadModelUsageEvent.from_dict(json.loads(raw))
        if event.thread_id != self.thread_id:
            raise ValueError("thread model usage scope mismatch")
        return event

    # 函数用途: 有界补齐封存段位置与丢失的事件时间索引。
    def _prepare_event_locations(self, conn):
        if not self._prepare_archived_events(conn):
            return False
        missing = conn.execute("SELECT id FROM events WHERE thread_id=? AND created_at IS NULL ORDER BY id LIMIT ?",
                               (self.thread_id, self._prepare_remaining)).fetchall()
        for row in missing:
            self._prepare_remaining -= 1
            event = self.event(conn, row["id"])
            if event is None:
                raise DataCorruptionError("model usage time index source missing; coverage=partial")
            with usage_write_transaction(conn):
                conn.execute("UPDATE events SET created_at=? WHERE thread_id=? AND id=?",
                             (event.created_at, self.thread_id, event.event_id))
        return not self._has_missing_times(conn)

    # 函数用途: 判断当前线程是否仍有不完整的事件时间位置。
    def _has_missing_times(self, conn):
        return conn.execute("SELECT 1 FROM events WHERE thread_id=? AND created_at IS NULL LIMIT 1",
                            (self.thread_id,)).fetchone() is not None

    # 函数用途: 判断当前线程是否仍有待回填的封存段。
    def _has_incomplete_archives(self, conn):
        return conn.execute("SELECT 1 FROM archives WHERE thread_id=? AND complete=0 LIMIT 1",
                            (self.thread_id,)).fetchone() is not None

    def _reset_active(self, conn):
        """活动身份被替换时重放活动段；已结转数字不能被清零。"""
        conn.execute("DELETE FROM events WHERE thread_id=? AND file=''", (self.thread_id,))
        for table in ("active_totals", "active_diagnostics", "totals", "diagnostics"):
            conn.execute(f"DELETE FROM {table} WHERE thread_id=?", (self.thread_id,))
        conn.execute("INSERT INTO totals SELECT * FROM carried_totals WHERE thread_id=?", (self.thread_id,))
        conn.execute("INSERT INTO diagnostics SELECT * FROM carried_diagnostics WHERE thread_id=?", (self.thread_id,))

    def _add_total(self, conn, table, scope, calls, count, known):
        row = conn.execute(f"SELECT * FROM {table} WHERE thread_id=? AND scope=?", (self.thread_id, scope)).fetchone()
        prior = json.loads(row["calls"]) if row else {}
        total = _sum_model_call_summaries([prior, calls], count_unknown=False)
        conn.execute(f"INSERT OR REPLACE INTO {table} VALUES (?,?,?,?,?)",
                     (self.thread_id, scope, json.dumps(total), count + (row["count"] if row else 0),
                      int(known and (row["known"] if row else True))))

    def _seed_archives(self, conn, manifest, stamp):
        """仅冷恢复/布局异常时由 Σcarry 播种；普通封段用 sealed 增量结转。"""
        entries = manifest["segments"]
        complete = manifest["coverage"] == "complete"
        if not entries and int(self._get(conn, "segment_count")):
            complete = False
        old_source = json.loads(self._get(conn, "source", "null"))
        old_offset = int(self._get(conn, "offset"))
        for table in ("carried_totals", "carried_diagnostics"):
            conn.execute(f"DELETE FROM {table} WHERE thread_id=?", (self.thread_id,))
        # T8-15/Q-07：恢复到较旧快照后，清单里已没有、或同名但长度或 SHA-256 不同的段属于另一代；连同它们的事件定位
        #   一并撤下，同名段从头重放，不留指向已消失或已替换段的明细。清单条目必带摘要，没有摘要的旧映射对不上，
        #   按未核验同样重放。
        facts = {entry["file"]: (entry["bytes"], entry.get("sha256")) for entry in entries}
        for file, size, digest in conn.execute("SELECT file,size,sha256 FROM archives WHERE thread_id=?",
                                               (self.thread_id,)).fetchall():
            if facts.get(file) != (size, digest):
                conn.execute("DELETE FROM archives WHERE thread_id=? AND file=?", (self.thread_id, file))
                conn.execute("DELETE FROM events WHERE thread_id=? AND file=?", (self.thread_id, file))
        for entry in entries:
            carry = entry.get("carry")
            if not isinstance(carry, dict) or not isinstance(carry.get("totals"), list):
                complete = False
            else:
                for row in carry["totals"]:
                    self._add_total(conn, "carried_totals", row["scope"], row["calls"], row["count"], row["known"])
                for purpose, count in carry.get("diagnostics", {}).items():
                    conn.execute("INSERT INTO carried_diagnostics VALUES (?,?,?) ON CONFLICT(thread_id,key) DO UPDATE SET count=count+excluded.count",
                                 (self.thread_id, purpose, count))
            # 原事务在 rename 后回滚：已有定位随原 inode 迁入封存，尚未索引的后缀继续有界回填。
            source = entry.get("source_identity")
            offset = 0
            if source and old_source and source[:2] == old_source[:2]:
                conn.execute("UPDATE events SET file=? WHERE thread_id=? AND file=''", (entry["file"], self.thread_id))
                offset = old_offset
            conn.execute("INSERT OR IGNORE INTO archives(thread_id,file,offset,size,complete,sha256) VALUES (?,?,?,?,?,?)",
                         (self.thread_id, entry["file"], offset, entry["bytes"], int(offset == entry["bytes"]),
                          entry.get("sha256")))
        self._reset_active(conn)
        self._put(conn, "source", "null")
        self._put(conn, "offset", 0)
        self._put(conn, "coverage", "complete" if complete else "partial")
        self._put(conn, "segment_count", len(entries))
        self._put(conn, "archive_stamp", stamp)

    def carry(self, conn):
        """只读当前有界活动段的数字，不把先前结转再计进新段。"""
        return {"totals": [{"scope": row["scope"], "calls": json.loads(row["calls"]),
                            "count": row["count"], "known": bool(row["known"])}
                           for row in conn.execute("SELECT * FROM active_totals WHERE thread_id=?", (self.thread_id,))],
                "diagnostics": dict(conn.execute("SELECT key,count FROM active_diagnostics WHERE thread_id=?", (self.thread_id,)))}

    def sealed(self, conn, entry):
        """原锁内完成 canonical 封段后，增量搬移定位并结转本段数字。"""
        stamp = json.dumps(archive_stamp(self.source))
        with usage_write_transaction(conn):
            for row in entry["carry"]["totals"]:
                self._add_total(conn, "carried_totals", row["scope"], row["calls"], row["count"], row["known"])
            for purpose, count in entry["carry"]["diagnostics"].items():
                conn.execute("INSERT INTO carried_diagnostics VALUES (?,?,?) ON CONFLICT(thread_id,key) DO UPDATE SET count=count+excluded.count",
                             (self.thread_id, purpose, count))
            conn.execute("UPDATE events SET file=? WHERE thread_id=? AND file=''", (entry["file"], self.thread_id))
            conn.execute("DELETE FROM active_totals WHERE thread_id=?", (self.thread_id,))
            conn.execute("DELETE FROM active_diagnostics WHERE thread_id=?", (self.thread_id,))
            conn.execute("INSERT OR REPLACE INTO archives(thread_id,file,offset,size,complete,sha256) VALUES (?,?,?,?,1,?)",
                         (self.thread_id, entry["file"], entry["bytes"], entry["bytes"], entry.get("sha256")))
            self._put(conn, "source", "null")
            self._put(conn, "offset", 0)
            self._put(conn, "segment_count", int(self._get(conn, "segment_count")) + 1)
            self._put(conn, "archive_stamp", stamp)

    # LLM: 原账只读在事务外，事件去重键与该封存段的位置同提交。
    # 函数用途: 按字节游标有界回填当前线程的封存位置。
    def _prepare_archived_events(self, conn):
        while self._prepare_remaining:
            row = conn.execute("SELECT * FROM archives WHERE thread_id=? AND complete=0 ORDER BY file LIMIT 1",
                               (self.thread_id,)).fetchone()
            if row is None:
                return True
            self._prepare_remaining -= 1
            path = archive_dir_for(self.source) / row["file"]
            identity = _identity(path)
            if identity is None or identity[2] != row["size"]:
                with usage_write_transaction(conn):
                    self._put(conn, "coverage", "partial")
                    self._advance_archive(conn, row["file"], row["offset"], True)
                continue
            rows, consumed = self._read_page(path, row["offset"])
            if _identity(path) != identity:
                raise DataCorruptionError("model usage archive changed during indexing")
            for event, start, length in rows:
                offset = start + length
                with usage_write_transaction(conn):
                    if event is not None:
                        self._install_event(conn, event, start, length, row["file"])
                    self._advance_archive(conn, row["file"], offset, offset == row["size"])
            if not consumed and self._prepare_remaining:
                with usage_write_transaction(conn):
                    if row["offset"] != row["size"]:
                        self._put(conn, "coverage", "partial")
                    self._advance_archive(conn, row["file"], row["offset"], True)
        return not self._has_incomplete_archives(conn)

    # 函数用途: 保存本线程一个封存段的下一字节位置。
    def _advance_archive(self, conn, file, offset, complete):
        conn.execute("UPDATE archives SET offset=?,complete=? WHERE thread_id=? AND file=?",
                     (offset, int(complete), self.thread_id, file))

    # LLM: 用量原账先追加，定位和数字后在同一个投影事务提交；重放主键不能重复加费。
    # 函数用途: 安装一个规范事件并累计范围与线程数字。
    def install(self, conn, event, offset, length):
        if not self._install_event(conn, event, offset, length, ""):
            return
        for purpose in _purpose_rows(event.model_calls):
            if purpose not in _PURPOSES:
                for table in ("diagnostics", "active_diagnostics"):
                    conn.execute(f"INSERT INTO {table} VALUES (?,?,1) ON CONFLICT(thread_id,key) DO UPDATE SET count=count+1", (self.thread_id, purpose))
        for scope in ("", json.dumps(_model_usage_scope(event.to_dict()))):
            for table in ("totals", "active_totals"):
                self._add_total(conn, table, scope, event.model_calls, 1, "purpose_breakdown" in event.model_calls)

    def _install_event(self, conn, event, offset, length, file):
        digest = self._digest(event)
        existing = conn.execute("SELECT digest,offset,file FROM events WHERE thread_id=? AND id=?", (self.thread_id, event.event_id)).fetchone()
        if existing:
            if existing[0] != digest:
                raise DataCorruptionError("model usage event id reused with different input")
            if existing['offset'] != offset or existing['file'] != file:
                self._put(conn, 'coverage', 'partial')
            conn.execute('UPDATE events SET created_at=? WHERE thread_id=? AND id=? AND created_at IS NULL',
                         (event.created_at, self.thread_id, event.event_id))
            return False
        conn.execute("INSERT INTO events(thread_id,id,offset,length,digest,file,created_at) VALUES (?,?,?,?,?,?,?)",
                     (self.thread_id, event.event_id, offset, length, digest, file, event.created_at))
        return True

    # LLM: 只对当前事件ID读取原账精确行，不返回索引缓存的业务记录。
    # 函数用途: 查询已提交事件以校验重放。
    def event(self, conn, event_id):
        row = conn.execute("SELECT offset,length,file,digest,created_at FROM events WHERE thread_id=? AND id=?", (self.thread_id, event_id)).fetchone()
        if row is None:
            return None
        path = archive_dir_for(self.source) / row["file"] if row["file"] else self.source
        try:
            with _reader(path) as handle:
                handle.seek(row["offset"])
                raw = handle.read(row["length"])
        except FileNotFoundError as exc:
            raise DataCorruptionError("model usage indexed source is unreadable; coverage=partial") from exc
        try:
            event = ThreadModelUsageEvent.from_dict(json.loads(raw))
        except (ValueError, TypeError, KeyError) as exc:
            raise DataCorruptionError("model usage indexed row is unreadable") from exc
        if (event.event_id != event_id or event.thread_id != self.thread_id or self._digest(event) != row['digest']
                or (row['created_at'] is not None and event.created_at != row['created_at'])):
            raise DataCorruptionError("model usage indexed row identity mismatch")
        return event

    # LLM: 只读事务与 PRAGMA 每次借用时设置，作用域缓存命中也核对来源。
    #   读连接与写连接同样有界忙等（5 秒）：最后一条连接关闭时的 checkpoint 与随后的 WAL 索引恢复会短暂独占库，
    #   此时开读事务得到 SQLITE_BUSY(_RECOVERY)；3.14t 上用量连接不停放、每次读写都新开和关闭，这个窗口反复出现。
    #   这里没有兜底读法，瞬时锁冲突不能当成读失败抛给调用方。
    # 函数用途: 借出时间索引的只读快照连接并核对来源一致。
    @staticmethod
    def _usage_schema_ready(conn):
        return conn.execute(
            "SELECT COUNT(*) = 4 FROM sqlite_schema "
            "WHERE type='table' AND name IN ('meta','thread_meta','events','archives')"
        ).fetchone()[0]

    def _verify_range_snapshot(self, conn, before, archive):
        stored = json.loads(self._get(conn, 'source', 'null'))
        offset = int(self._get(conn, 'offset', '0'))
        source_matches = stored == (list(before) if before is not None else None)
        source_matches |= not stored and offset == 0 and (before is None or before[2] == 0)
        if (not source_matches or offset != (before[2] if before else 0)
                or self._get(conn, 'archive_stamp', '') != json.dumps(archive)
                or self._get(conn, 'coverage', 'complete') != 'complete'
                or self._has_incomplete_archives(conn) or self._has_missing_times(conn)):
            raise DataCorruptionError('model usage time index incomplete; coverage=unknown')

    def _check_range_unchanged(self, before, archive, database):
        current = _identity(self.path)
        if (_identity(self.source) != before or archive_stamp(self.source) != archive
                or current is None or current[:2] != database[:2]):
            raise DataCorruptionError('model usage window source changed; coverage=unknown')

    @contextmanager
    def _range_connection(self):
        """只读时间索引定位后核原行；坏/未完成投影明确unknown，绝不读全历史兜底。"""
        before, archive = _identity(self.source), archive_stamp(self.source)
        database = _identity(self.path)
        if database is None:
            raise DataCorruptionError('model usage time index unavailable; coverage=unknown')
        if all(_identity(Path(str(self.path) + suffix)) is None for suffix in ('-wal', '-shm', '-journal')):
            try:
                with self._read_connection(confirm_schema=self._usage_schema_ready) as conn:
                    if conn is not None:
                        conn.execute('PRAGMA temp_store=MEMORY')
                        self._verify_range_snapshot(conn, before, archive)
                        yield conn
                        self._check_range_unchanged(before, archive, database)
                        return
            except _ObservationReadSnapshotChanged as exc:
                raise DataCorruptionError('model usage window source changed; coverage=unknown') from exc

        def connect():
            return readonly_rows(connect_projection_sqlite, self.path, timeout=5, assign=object.__setattr__)

        with scoped_connection(self.path, True, connect,
                               shared=_usage_connection_sharing("usage_index.read")) as conn:
            conn.execute('PRAGMA query_only=ON')
            conn.execute('PRAGMA temp_store=MEMORY')
            conn.execute('BEGIN')
            try:
                self._verify_range_snapshot(conn, before, archive)
                yield conn
                self._check_range_unchanged(before, archive, database)
            finally:
                conn.rollback()

    def source_bounds(self):
        """两次有序定位取得来源时间界，不对全部历史重新MIN/MAX扫描。"""
        with self._range_connection() as conn:
            first = conn.execute('SELECT created_at FROM events WHERE thread_id=? ORDER BY created_at,id LIMIT 1', (self.thread_id,)).fetchone()
            last = conn.execute('SELECT created_at FROM events WHERE thread_id=? ORDER BY created_at DESC,id DESC LIMIT 1', (self.thread_id,)).fetchone()
            return (first[0] if first else None, last[0] if last else None)

    def window_events(self, *, since, until, limit=128):
        """按时间索引流式核原行，limit只限制每批内存，不截断请求窗口。"""
        if type(limit) is not int or not 0 < limit <= 128 or until < since:
            raise ValueError('invalid model usage window')
        with self._range_connection() as conn:
            cursor = conn.execute('SELECT id FROM events WHERE thread_id=? AND created_at>=? AND created_at<? '
                                  'ORDER BY created_at,id', (self.thread_id, since, until))
            while True:
                positions = cursor.fetchmany(limit)
                if not positions:
                    break
                for row in positions:
                    event = self.event(conn, row['id'])
                    if event is None:
                        raise DataCorruptionError('model usage window indexed event disappeared; coverage=unknown')
                    yield event

    # LLM: 原累计delta算法仍使用同一范围数字，不扫描该范围的历史行。
    # 函数用途: 取得一个范围的累计数字。
    def prior(self, conn, event):
        row = conn.execute("SELECT calls FROM totals WHERE thread_id=? AND scope=?", (self.thread_id, json.dumps(_model_usage_scope(event.to_dict())),)).fetchone()
        return [json.loads(row[0])] if row else []

    # LLM: 调用方仍持有原append-once锁，JSONL追加成功后才调用此方法。
    # 函数用途: 发布新事件与账本字节位置，崩溃窗口由prepare重放。
    def committed(self, conn, event, offset):
        identity = _identity(self.source)
        with usage_write_transaction(conn):
            self.install(conn, event, offset, identity[2] - offset)
            self._put(conn, "source", json.dumps(identity))
            self._put(conn, "offset", identity[2])

    # LLM: 只有prepare完整时可调用；用途缺失不反推为零，保留原summary字段合同。
    # 函数用途: 从完整数字投影返回一个会话汇总。
    def summary(self, conn):
        if self._get(conn, "coverage", "complete") != "complete":
            raise DataCorruptionError("conversation model usage ledger is unreadable; coverage=partial")
        # 旧口径是每次summary对每个未知用途的原始行次计数，不计投影维护和写入。
        with _UNKNOWN_PURPOSE_KEYS_LOCK:
            keys = _UNKNOWN_PURPOSE_KEYS["keys"]
            for purpose, count in conn.execute("SELECT key,count FROM diagnostics WHERE thread_id=? ORDER BY rowid", (self.thread_id,)):
                key = _display_purpose_key(purpose)
                if key not in keys and len(keys) >= _UNKNOWN_PURPOSE_KEY_MAX_COUNT:
                    _UNKNOWN_PURPOSE_KEYS["overflow_count"] += count
                else:
                    keys[key] = keys.get(key, 0) + count
        row = conn.execute("SELECT * FROM totals WHERE thread_id=? AND scope=''", (self.thread_id,)).fetchone()
        calls = json.loads(row["calls"]) if row else {}
        provider = dict.fromkeys(("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_write_input_tokens", "call_count"), 0)
        estimated = dict.fromkeys(("input_tokens", "output_tokens", "call_count", "unfinished_input_tokens", "unfinished_call_count"), 0)
        breakdown = calls.get("usage_breakdown") or {}
        _sum_usage_partition(provider, breakdown.get("provider"))
        _sum_usage_partition(estimated, breakdown.get("estimated"))
        purposes = calls.get("purpose_breakdown")
        return {"schema": "thread_model_usage_summary.v1", "thread_id": self.thread_id,
                "event_count": row["count"] if row else 0, "provider": provider, "estimated": estimated,
                **_model_usage_projection(calls),
                **({"purpose_breakdown": purposes, "purpose_totals_known": bool(row["known"])} if purposes else {})}
