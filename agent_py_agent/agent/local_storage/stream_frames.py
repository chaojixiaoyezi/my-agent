"""新流的规范字节及两种物理载体。SQLite 偏移也是编码字节位置，不计页头和索引。"""
from __future__ import annotations

import base64
import json
import os
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from ..common.nofollow_fs import _openat_file, open_directory_beneath, open_readonly_file_beneath
from ..contracts.storage_lane_budget import StreamPeriod
from ..io.sqlite_pool import open_budgeted_sqlite
from ..io.sqlite_probe import require_plain_sqlite_files
from .cold_segment_engine import (
    append_chunks,
    encode_json_frame,
    file_stamp,
    segment_name,
    sha256_hex,
    sync_directory,
)

# 新流策略表 STREAM_POLICIES：上下文快照、运行事实、子代理结果和检索事件的月段编码上限。
STREAM_OWNER_LARGE_MAX_BYTES = 32 * 1024 * 1024
# 新流策略表 STREAM_POLICIES：用量、审计、原始记忆事件、记忆钩子和 compact 归档的月段编码上限。
STREAM_OWNER_SMALL_MAX_BYTES = 16 * 1024 * 1024
# 新流策略表 STREAM_POLICIES：网关共享终态、响应、流、输入等日段编码上限。
STREAM_GATEWAY_MAX_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class StreamPolicy:
    period: StreamPeriod
    cap_bytes: int
    format: str = "jsonl"


# 不接受动态文件名或未注册类别；旧任务遥测等入口完全不经过此表。
STREAM_POLICIES = MappingProxyType({
    "snapshots": StreamPolicy("month", STREAM_OWNER_LARGE_MAX_BYTES, "sqlite3"),
    "run_facts": StreamPolicy("month", STREAM_OWNER_LARGE_MAX_BYTES, "sqlite3"),
    "subagent_results": StreamPolicy("month", STREAM_OWNER_LARGE_MAX_BYTES, "sqlite3"),
    "search_events": StreamPolicy("month", STREAM_OWNER_LARGE_MAX_BYTES),
    # 结算后打包的每轮上下文包（JSON/MD）与运行事实 task.json：原相对路径、权限、mtime 都在修订号里。
    "context_bundle": StreamPolicy("month", STREAM_OWNER_LARGE_MAX_BYTES),
    "runtime_fact": StreamPolicy("month", STREAM_OWNER_LARGE_MAX_BYTES),
    # 结算后成对打包的监控运行任务记录（conversations/tasks/<id>.json）与它的历史成员；键为 owner 下原相对路径。
    "task_record": StreamPolicy("month", STREAM_OWNER_SMALL_MAX_BYTES),
    "task_member": StreamPolicy("month", STREAM_OWNER_SMALL_MAX_BYTES),
    # 本版新建、已结算的纯骨架运行目录整目录：键为 owner 下相对路径，整目录清单键加 units/ 前缀。
    "run_workspace": StreamPolicy("month", STREAM_OWNER_LARGE_MAX_BYTES),
    "usage": StreamPolicy("month", STREAM_OWNER_SMALL_MAX_BYTES),
    "audit": StreamPolicy("month", STREAM_OWNER_SMALL_MAX_BYTES),
    "raw_memory_events": StreamPolicy("month", STREAM_OWNER_SMALL_MAX_BYTES),
    "memory_hooks": StreamPolicy("month", STREAM_OWNER_SMALL_MAX_BYTES),
    # 已结算的 compact 冷副本与轮转代段原字节；键为 compact 根下相对路径，修订含摘要、权限与 mtime。
    "compact": StreamPolicy("month", STREAM_OWNER_SMALL_MAX_BYTES),
    # 已结算的新版调度轮次唤醒两份账（已处理信封与去重发布记录）原字节；键为 owner 根下相对路径，修订含摘要、权限与 mtime。
    "wake_ledger": StreamPolicy("month", STREAM_OWNER_SMALL_MAX_BYTES),
    "gateway_terminal": StreamPolicy("day", STREAM_GATEWAY_MAX_BYTES, "sqlite3"),
    "gateway_response": StreamPolicy("day", STREAM_GATEWAY_MAX_BYTES),
    "gateway_stream": StreamPolicy("day", STREAM_GATEWAY_MAX_BYTES),
    "gateway_input": StreamPolicy("day", STREAM_GATEWAY_MAX_BYTES),
})


class SegmentError(RuntimeError):
    """异常消息的第一项是可识别原因，不含记录内容。"""


@dataclass(frozen=True)
class SegmentRecord:
    key: str
    revision: str
    source_time: float
    payload: bytes
    pieces: tuple[bytes, ...] = ()
    refs: tuple[str, ...] = ()

    def encode(self, scope: str, stream: str) -> bytes:
        if not all(isinstance(s, str) and s for s in (self.key, self.revision, *self.refs)):
            raise ValueError("segment_key_invalid: supply nonempty text keys, revision and refs")
        if not isinstance(self.payload, bytes) or any(not isinstance(p, bytes) for p in self.pieces):
            raise ValueError("segment_payload_invalid: supply the original bytes")
        fields = {
            "version": 1, "scope": scope, "stream": stream, "key": self.key,
            "revision": self.revision, "source_time": float(self.source_time),
            "digest": sha256_hex(self.payload),
        }
        if self.pieces or self.refs:
            if STREAM_POLICIES[stream].format != "sqlite3":
                raise ValueError("segment_composite_required: choose a composite stream")
            fields.update(pieces=[base64.b64encode(p).decode("ascii") for p in self.pieces],
                          refs=self.refs)
        return encode_json_frame(fields, raw=self.payload, body_key="payload", allow_nan=False)


def part_name(row) -> str:
    return segment_name(row["bucket"], "." + row["format"],
                        token=f"part-{row['part']:06d}-from-{row['first_day']}")


def part_parts(row) -> tuple[str, str, str]:
    name = part_name(row)
    if (row["stream"] not in STREAM_POLICIES or Path(name).name != name
            or row["format"] != STREAM_POLICIES[row["stream"]].format):
        raise SegmentError("segment_catalog_invalid: verify the stream and part")
    return "segments", row["stream"], name


@contextmanager
def _parent(root, parts, *, create=False):
    directory = open_directory_beneath(root, parts[:-1], create=create, require_dir_fd=True)
    try:
        yield directory
    finally:
        os.close(directory)


def part_stamp(root: Path, row) -> tuple:
    parts = part_parts(row)
    with _parent(root, parts) as parent:
        return file_stamp(os.stat(parts[-1], dir_fd=parent, follow_symlinks=False))


def _assert_stamp(actual, expected):
    if actual != expected or actual[-1] != 1:
        raise SegmentError("segment_changed: keep the original and verify part identity")


@contextmanager
def _composite(root, parts, *, writing=False):
    path = root.joinpath(*parts)
    require_plain_sqlite_files(path, beneath=root)
    target = path.as_uri() + ("?mode=rw" if writing else "?mode=ro")
    with closing(open_budgeted_sqlite(path, target, uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        if writing:
            db.execute("PRAGMA synchronous=FULL")
        else:
            db.execute("PRAGMA query_only=ON")
        yield db


def _insert(db, record, offset):
    if not offset:
        db.execute("CREATE TABLE records(pos INTEGER PRIMARY KEY, key TEXT, revision TEXT, source_time REAL, payload BLOB)")
        db.execute("CREATE TABLE pieces(pos INTEGER, n INTEGER, piece BLOB, PRIMARY KEY(pos,n)) WITHOUT ROWID")
        db.execute("CREATE TABLE refs(pos INTEGER, n INTEGER, ref TEXT, PRIMARY KEY(pos,n)) WITHOUT ROWID")
    db.execute("INSERT INTO records VALUES (?,?,?,?,?)",
               (offset, record.key, record.revision, record.source_time, record.payload))
    db.executemany("INSERT INTO pieces VALUES (?,?,?)",
                   ((offset, n, p) for n, p in enumerate(record.pieces)))
    db.executemany("INSERT INTO refs VALUES (?,?,?)",
                   ((offset, n, r) for n, r in enumerate(record.refs)))


def _fetch(db, offset):
    fields = db.execute("SELECT key,revision,source_time,payload FROM records WHERE pos=?", (offset,)).fetchone()
    if fields is None:
        raise SegmentError("segment_record_missing: verify the composite object")
    pieces = db.execute("SELECT piece FROM pieces WHERE pos=? ORDER BY n", (offset,))
    refs = db.execute("SELECT ref FROM refs WHERE pos=? ORDER BY n", (offset,))
    return SegmentRecord(*fields, tuple(p[0] for p in pieces), tuple(r[0] for r in refs))


def append_frame(root, row, record: SegmentRecord, frame: bytes) -> tuple:
    """独占新文件，续写须匹配上次发表的物理身份；写后刷盘并从介质回读。"""
    parts, offset = part_parts(row), row["committed_end"]
    composite = row["format"] == "sqlite3"
    with _parent(root, parts, create=not offset) as parent:
        if offset:
            before = tuple(json.loads(row["stamp"]))
            _assert_stamp(part_stamp(root, row), before)
        if not composite or not offset:
            flags = os.O_RDWR | (os.O_APPEND if offset else os.O_EXCL | os.O_CREAT)
            fd = _openat_file(parent, parts[-1], flags, 0o600)
            try:
                if offset:
                    _assert_stamp(file_stamp(os.fstat(fd)), before)
                if not composite:
                    if os.fstat(fd).st_size != offset:
                        raise SegmentError("segment_unpublished_tail: start a new part")
                    append_chunks(fd, offset, (frame,), short_write_error=OSError("segment short write"))
                    os.fsync(fd)
                stamp = file_stamp(os.fstat(fd))
            finally:
                os.close(fd)
        if composite:
            initial = before if offset else stamp
            with _composite(root, parts, writing=True) as db:
                _assert_stamp(part_stamp(root, row), initial)
                with db:
                    _insert(db, record, offset)
            stamp = part_stamp(root, row)
            if stamp[:2] != initial[:2]:
                raise SegmentError("segment_changed: verify composite identity")
        if not offset:
            os.fsync(parent)
            sync_directory(root, parts[:1], require_dir_fd=True)
            sync_directory(root, (), require_dir_fd=True)
    _assert_stamp(part_stamp(root, row), stamp)
    actual = read_frame(root, row, offset, len(frame))
    if actual != frame:
        raise SegmentError("segment_readback_failed: publication withheld; preserve original")
    _assert_stamp(part_stamp(root, row), stamp)
    return stamp


def read_frame(root, row, offset: int, length: int) -> bytes:
    parts = part_parts(row)
    if row["format"] == "sqlite3":
        with _composite(root, parts) as db:
            return _fetch(db, offset).encode(row["scope"], row["stream"])
    fd = open_readonly_file_beneath(root, parts)
    try:
        return os.pread(fd, length, offset)
    finally:
        os.close(fd)


def decode_frame(frame, row, key, revision) -> SegmentRecord:
    """定位表校验完整帧；原始负载独立摘要，禁止用其它版本补读。"""
    if len(frame) != row["length"] or sha256_hex(frame) != row["hash"]:
        raise SegmentError("segment_digest_mismatch: verify the published frame")
    body = json.loads(frame)
    if (body["version"], body["scope"], body["stream"], body["key"], body["revision"]) != (
            1, row["scope"], row["stream"], key, revision):
        raise SegmentError("segment_key_mismatch: verify the lookup")
    payload = base64.b64decode(body["payload"], validate=True)
    if sha256_hex(payload) != body["digest"]:
        raise SegmentError("segment_payload_mismatch: verify the original bytes")
    return SegmentRecord(key, revision, body["source_time"], payload,
                         tuple(base64.b64decode(p, validate=True) for p in body.get("pieces", ())),
                         tuple(body.get("refs", ())))


def committed_frames(root, row) -> Iterator[bytes]:
    """仅封片或回收时完整回查一片，追加路径不重读历史。"""
    parts = part_parts(row)
    end = row["committed_end"]
    if row["format"] == "sqlite3":
        with _composite(root, parts) as db:
            pos = 0
            for (offset,) in db.execute("SELECT pos FROM records ORDER BY pos"):
                if offset != pos:
                    raise SegmentError("segment_gap: verify composite offsets")
                frame = _fetch(db, offset).encode(row["scope"], row["stream"])
                pos += len(frame)
                yield frame
        return
    with os.fdopen(open_readonly_file_beneath(root, parts), "rb") as source:
        if os.fstat(source.fileno()).st_size != end:
            raise SegmentError("segment_size_mismatch: verify committed length")
        yield from source


def remove_verified_part(root, row):
    parts = part_parts(row)
    expected = tuple(json.loads(row["stamp"]))
    with _parent(root, parts) as parent:
        _assert_stamp(file_stamp(os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)), expected)
        os.unlink(parts[-1], dir_fd=parent)
        os.fsync(parent)
