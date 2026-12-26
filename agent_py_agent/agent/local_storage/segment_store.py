"""新流：先用短事务预约，片外刷盘回查，再原子发表定位和已提交前缀。

一个实例归一个写入口/连接；不是进程单例。新入口（新实例或重启）只续写本期
最新一片已发表的尾部：先按已提交前缀重算摘要、核对物理身份，再以目录 CAS 取得；
任何不符或争用都另开新片，原片不动。未发表尾（writing）永不接管。调用者负责
根目录及库的归属、同连接不重入、保留策略和 pin 权威。此处没有业务迁移或后台任务。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import sys
import time
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

from ..contracts.storage_lane_budget import stream_segment_bucket
from .cold_segment_engine import sha256_hex
from .stream_frames import (
    STREAM_POLICIES,
    SegmentError,
    SegmentRecord,
    append_frame,
    committed_frames,
    decode_frame,
    part_stamp,
    read_frame,
    remove_verified_part,
)

# 同一键后发表的修订至少比前一次的 packed_at 大这么多秒：读者按 packed_at 取“最近发表”，时钟回拨也不倒序。
_PUBLISH_ORDER_STEP_SECONDS = 0.001

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS segment_catalog(
        segment INTEGER PRIMARY KEY AUTOINCREMENT,
        scope TEXT NOT NULL, stream TEXT NOT NULL, bucket TEXT NOT NULL, part INTEGER NOT NULL,
        first_day TEXT NOT NULL, format TEXT NOT NULL, epoch INTEGER NOT NULL,
        committed_end INTEGER NOT NULL DEFAULT 0, count INTEGER NOT NULL DEFAULT 0,
        min_time REAL, max_time REAL, digest TEXT, stamp TEXT, state TEXT NOT NULL, retire_after REAL,
        UNIQUE(stream,bucket,part))""",
    """CREATE TABLE IF NOT EXISTS segment_lookup(
        scope TEXT NOT NULL, kind TEXT NOT NULL, id TEXT NOT NULL, revision TEXT NOT NULL,
        segment INTEGER NOT NULL REFERENCES segment_catalog(segment),
        offset INTEGER NOT NULL, length INTEGER NOT NULL, hash TEXT NOT NULL,
        source_stamp TEXT NOT NULL, packed_at REAL NOT NULL,
        PRIMARY KEY(scope,kind,id,revision)) WITHOUT ROWID""",
    "CREATE INDEX IF NOT EXISTS segment_by_part ON segment_lookup(segment)",
)


@contextmanager
def _transaction(db):
    if db.in_transaction:
        raise SegmentError("segment_transaction_active: supply an idle connection")
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise


def initialize_segments(db: sqlite3.Connection) -> None:
    """由宿主显式安装，不从读、inspect 或模块导入路径建表。"""
    with _transaction(db):
        for statement in _SCHEMA:
            db.execute(statement)


def _one(db, query, params):
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    return cursor.execute(query, params).fetchone()


def _cas(db, row, assignments, args=()):
    changed = db.execute(
        f"UPDATE segment_catalog SET epoch=epoch+1,{assignments}"
        " WHERE segment=? AND state=? AND epoch=? AND committed_end=?",
        (*args, row["segment"], row["state"], row["epoch"], row["committed_end"]),
    )
    if changed.rowcount != 1:
        raise SegmentError("segment_reservation_lost: recheck the original key before retrying")


def _verify_part(root, row):
    """返回已提交前缀的摘要对象；物理身份或摘要不符即拒绝。"""
    stamp = tuple(json.loads(row["stamp"]))
    digest, size, count = hashlib.sha256(), 0, 0
    if part_stamp(root, row) != stamp:
        raise SegmentError("segment_changed: keep this part for verification")
    for frame in committed_frames(root, row):
        digest.update(frame)
        size += len(frame)
        count += 1
    if ((size, count, digest.hexdigest()) != (row["committed_end"], row["count"], row["digest"])
            or part_stamp(root, row) != stamp):
        raise SegmentError("segment_digest_mismatch: keep this part for verification")
    return digest


class SegmentStore:
    def __init__(self, root: Path, db: sqlite3.Connection, *, scope: str, stream: str,
                 retention_seconds: float = 0, strong_erase: bool = False):
        if strong_erase or stream not in STREAM_POLICIES:
            raise ValueError("segment_ineligible: use the original non-segment storage")
        if not isinstance(scope, str) or not scope:
            raise ValueError("segment_scope_invalid: supply the authorized scope")
        if (type(retention_seconds) not in (int, float)
                or not math.isfinite(retention_seconds) or retention_seconds < 0):
            raise ValueError("segment_retention_invalid: use nonnegative seconds; zero means keep")
        self.root, self.db = Path(root).absolute(), db
        self.scope, self.stream = scope, stream
        self.policy, self.retention = STREAM_POLICIES[stream], retention_seconds
        self._tail = None

    def _part(self, segment):
        return _one(self.db, "SELECT * FROM segment_catalog WHERE segment=? AND scope=? AND stream=?",
                    (segment, self.scope, self.stream))

    def _lookup(self, key, revision):
        row = _one(self.db, """
            SELECT c.*,l.offset,l.length,l.hash,l.source_stamp
            FROM segment_lookup l LEFT JOIN segment_catalog c
              ON c.segment=l.segment AND c.stream=l.kind AND c.scope=l.scope
            WHERE l.scope=? AND l.kind=? AND l.id=? AND l.revision=?
        """, (self.scope, self.stream, key, revision))
        if row is None or row["state"] == "retiring":
            return None
        if row["state"] not in ("open", "writing", "closed"):
            raise SegmentError("segment_catalog_invalid: verify the entry for this key")
        return row

    def _resume(self, bucket, source_time, length):
        # 新入口续写本期最新一片已发表的尾部，免得每个维护拍或重启各开一片。
        # 只认 open（已发表）片，重读已提交前缀得到摘要；任何不符都返回 None，另开新片。
        old = _one(self.db, "SELECT * FROM segment_catalog WHERE scope=? AND stream=? AND bucket=?"
                   " AND state='open' ORDER BY part DESC LIMIT 1", (self.scope, self.stream, bucket))
        if (old is None or old["max_time"] is None or old["max_time"] > source_time
                or old["committed_end"] + length > self.policy.cap_bytes):
            return None
        try:
            return old, _verify_part(self.root, old)
        # absent: 最新已发表片核不了（变了、摘要不符或读不了）就没有已证实可续写的尾部；新数据另开新片，旧片原样留待核对
        except (OSError, sqlite3.Error, ValueError, SegmentError):
            return None

    def _reserve(self, bucket, day, source_time, length):
        # 句柄只在成功发表后产生。异常、进程重启或 fork 都不把未发表的尾当可续写前缀。
        tail, self._tail = self._tail, None
        prior = None
        if tail is not None and tail[0] == os.getpid():
            _, segment, epoch, digest = tail
            old = self._part(segment)
            if old is not None and old["state"] == "open" and old["epoch"] == epoch:
                if (old["bucket"] == bucket and old["max_time"] <= source_time
                        and old["committed_end"] + length <= self.policy.cap_bytes):
                    prior = old
                else:
                    try:
                        _verify_part(self.root, old)
                        with _transaction(self.db):
                            _cas(self.db, old, "state='closed'")
                    except SegmentError:
                        # 另一入口已按 _resume 接手这片（状态或代次已变）：不再归本入口收尾，照常另开或续写。
                        now = self._part(segment)
                        if now is None or (now["state"], now["epoch"]) == (old["state"], old["epoch"]):
                            raise
        if prior is None:
            resumed = self._resume(bucket, source_time, length)
            if resumed is not None:
                prior, digest = resumed
        with _transaction(self.db):
            if prior is not None:
                try:
                    _cas(self.db, prior, "state='writing'")
                # absent: CAS 落空说明这片已被另一入口取走：没有可续写的片，另开新片，已提交前缀不动
                except SegmentError:
                    pass  # 另一入口先取得了这片：本次另开新片，已提交前缀不动。
                else:
                    return self._part(prior["segment"]), digest
            # 同库多写者在短事务内分配互斥的片号；永远不靠文件长度决定追加点。
            part = self.db.execute(
                "SELECT COALESCE(MAX(part),0)+1 FROM segment_catalog WHERE stream=? AND bucket=?",
                (self.stream, bucket),
            ).fetchone()[0]
            if part > 999999:
                raise SegmentError("segment_bucket_full: preserve the original until capacity is available")
            cursor = self.db.execute("""
                INSERT INTO segment_catalog(scope,stream,bucket,part,first_day,format,epoch,state)
                VALUES(?,?,?,?,?,?,1,'writing')
            """, (self.scope, self.stream, bucket, part, day, self.policy.format))
            return self._part(cursor.lastrowid), hashlib.sha256()

    def latest_revision(self, key: str) -> str | None:
        """读者按键取最近发表的修订；退役中的片不算。没有返回 None，调用方据此认定无打包副本。"""
        if not isinstance(key, str) or not key:
            raise ValueError("segment_key_invalid: specify exact key")
        row = _one(self.db, """
            SELECT l.revision FROM segment_lookup l JOIN segment_catalog c
              ON c.segment=l.segment AND c.stream=l.kind AND c.scope=l.scope
            WHERE l.scope=? AND l.kind=? AND l.id=? AND c.state IN ('open','writing','closed')
            ORDER BY l.packed_at DESC, l.revision DESC LIMIT 1
        """, (self.scope, self.stream, key))
        return None if row is None else row["revision"]

    def append(self, record: SegmentRecord, *, source_stamp: str = "") -> int:
        """返回片 ID。相同键、修订、原来源戳和内容幂等，绝不覆盖冲突版本。"""
        if not isinstance(source_stamp, str):
            raise ValueError("segment_stamp_invalid: supply a text source stamp")
        bucket = stream_segment_bucket(self.policy.period, record.source_time)
        day = stream_segment_bucket("day", record.source_time)[4:]
        frame = record.encode(self.scope, self.stream)
        if len(frame) > self.policy.cap_bytes:
            raise SegmentError("segment_frame_too_large: keep the original; nothing appended")
        existing = self._lookup(record.key, record.revision)
        if existing is not None:
            if existing["source_stamp"] != source_stamp or existing["hash"] != sha256_hex(frame):
                raise SegmentError("segment_revision_conflict: supply a distinct revision")
            self.read(record.key, record.revision)
            return existing["segment"]
        row, digest = self._reserve(bucket, day, record.source_time, len(frame))
        stamp = append_frame(self.root, row, record, frame)
        digest.update(frame)
        self._publish(row, record, source_stamp, frame, stamp, digest.hexdigest())
        self._tail = os.getpid(), row["segment"], row["epoch"] + 1, digest
        return row["segment"]

    def _publish(self, row, record, source_stamp, frame, stamp, digest):
        frame_hash = sha256_hex(frame)
        with _transaction(self.db):
            if part_stamp(self.root, row) != stamp:
                raise SegmentError("segment_changed: publication withheld; keep original")
            _cas(self.db, row, """
                state='open', committed_end=committed_end+?, count=count+1,
                min_time=COALESCE(min_time,?), max_time=?, digest=?, stamp=?, retire_after=?
            """, (len(frame), record.source_time, record.source_time, digest, json.dumps(stamp),
                  record.source_time + self.retention if self.retention else None))
            # packed_at 在同一发表事务里按键单调推进：它就是本键的提交次序，不随组件时钟回拨倒退。
            prior = self.db.execute("SELECT MAX(packed_at) FROM segment_lookup WHERE scope=? AND kind=? AND id=?",
                                    (self.scope, self.stream, record.key)).fetchone()[0]
            packed_at = time.time()
            if prior is not None and packed_at < prior + _PUBLISH_ORDER_STEP_SECONDS:
                packed_at = prior + _PUBLISH_ORDER_STEP_SECONDS
            try:
                self.db.execute("INSERT INTO segment_lookup VALUES(?,?,?,?,?,?,?,?,?,?)",
                                (self.scope, self.stream, record.key, record.revision, row["segment"],
                                 row["committed_end"], len(frame), frame_hash, source_stamp, packed_at))
            except sqlite3.IntegrityError as exc:
                raise SegmentError("segment_revision_conflict: reread original key before retry") from exc

    # 函数用途: 正文和长度探测都只能读取已发表的帧。
    def _bounds(self, row):
        offset, length, end = row["offset"], row["length"], row["committed_end"]
        if (not all(type(n) is int for n in (offset, length, end))
                or not 0 <= offset < offset + length <= end <= self.policy.cap_bytes):
            raise SegmentError("segment_bounds_invalid: verify the published prefix")
        return offset, length

    # 函数用途: 旧定位表只有帧长度，靠近门槛时只查规范帧头和末尾填充，按原始字节决定能否取正文。
    def jsonl_payload_below(self, key: str, revision: str, limit: int) -> bool:
        row = self._lookup(key, revision)
        if row is None:
            raise KeyError("segment_record_not_found")
        if self.policy.format != "jsonl" or row["format"] != "jsonl":
            raise SegmentError("segment_format_invalid: expected a JSONL stream")
        offset, length = self._bounds(row)
        encoded = 4 * ((limit + 2) // 3)
        if length < encoded:
            return True
        # 空载荷帧里只有浮点时间的宽度可变，按最长的有限双精度表示取上界。
        header = SegmentRecord(key, revision, -sys.float_info.max, b"").encode(self.scope, self.stream)
        if length > len(header) + encoded:
            return False
        prefix = read_frame(self.root, row, offset, min(len(header), length))
        before, marker, _ = prefix.partition(b',"payload":"')
        tail = read_frame(self.root, row, offset + length - 5, 5) if length >= 5 else b""
        body = length - len(before) - len(marker) - 3
        if not marker or not tail.endswith(b'"}\n') or body < 0 or body % 4:
            raise SegmentError("segment_payload_invalid: verify the JSONL frame boundaries")
        return body // 4 * 3 - tail[:2].count(b"=") < limit

    def read(self, key: str, revision: str) -> SegmentRecord:
        if not all(isinstance(s, str) and s for s in (key, revision)):
            raise ValueError("segment_key_invalid: specify exact key and revision")
        expected = None
        for attempt in range(2):
            row = self._lookup(key, revision)
            if row is None:
                raise KeyError("segment_record_not_found")
            signature = row["hash"], row["source_stamp"]
            if expected is not None and expected != signature:
                raise SegmentError("segment_revision_conflict: the rechecked source or digest differs")
            expected = signature
            offset, length = self._bounds(row)
            try:
                frame = read_frame(self.root, row, offset, length)
                record = decode_frame(frame, row, key, revision)
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, SegmentError) as exc:
                failure = exc
            else:
                failure = None
            # 物理读取前后都检查同一定位；并发追加不失效旧前缀，退役或换片只重查一次。
            current = self._part(row["segment"])
            if current is None or current["state"] not in ("open", "writing", "closed"):
                if attempt == 0:
                    continue
                raise SegmentError("segment_retired_during_read: retry the same revision")
            if failure is None:
                return record
            if isinstance(failure, SegmentError):
                raise failure
            raise SegmentError("segment_frame_unreadable: verify the original part") from failure

    def retire(self, segment: int, *, now: float, pinned: Callable[[int], bool]) -> bool:
        """一次只回收一片。pin 回调在目录事务内读同库权威，须明确无引用才可回收。

        未知写者、未发表尾和永久留存片不自动删。退役意图先于物理删除，
        中断后只清理同一物理版本或已确认缺失的同一片；片号墓碑防止名称复用。
        """
        if type(now) not in (float, int) or not math.isfinite(now):
            raise ValueError("segment_retire_time_invalid: use finite UTC time")
        row = self._part(segment)
        if row is None or row["state"] not in ("open", "closed", "retiring"):
            return False
        if (not self.retention or row["retire_after"] is None
                or max(row["retire_after"], row["max_time"] + self.retention) > now):
            return False
        if row["state"] != "retiring":
            _verify_part(self.root, row)
            with _transaction(self.db):
                if pinned(segment) is not False:
                    return False
                _cas(self.db, row, "state='retiring'")
            row = self._part(segment)
        # 新增 pin 也须在同一目录事务检查 state；退役中不再接收新引用。
        with _transaction(self.db):
            if pinned(segment) is not False:
                return False
            _cas(self.db, row, "state='retired'")
            try:
                remove_verified_part(self.root, row)
            except FileNotFoundError:
                pass
            self.db.execute("DELETE FROM segment_lookup WHERE segment=?", (segment,))
        return True
