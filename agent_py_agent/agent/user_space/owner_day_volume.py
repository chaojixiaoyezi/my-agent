"""Legacy receipt wire format and dormant, owner-local day-volume I/O.

Only physical bytes are staged here. A span is not an entitlement, committed
watermark, or authority to retire a source. The caller supplies the authorized
physical owner and logical day; publication/reservation is a separate layer.
"""
from __future__ import annotations

import base64
import errno
import hashlib
import io
import json
import os
import re
import stat
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from datetime import date
from os import write as _write_frame
from pathlib import Path

from ..common.nofollow_fs import (
    _openat_file,
    open_directory_beneath,
    open_readonly_file_beneath,
    read_bytes_snapshot_beneath,
)
from ..common.path_segments import safe_path_segment
from ..contracts.optimization_contracts import require_schema_generation

# 旧回执限制原件字节；新日卷在同一上限以内还须放得下完整编码行。
_RECEIPT_MAX_FILE_BYTES = 1_048_576
# 每个收帧物理段最多容纳的实际编码字节（含换行）。
_RECEIPT_MAX_SEGMENT_BYTES = 8 * 1_048_576
RECEIPT_SEGMENT_NAME = re.compile(r'receipts-seg-([0-9]{12})[.]jsonl')
# 旧段文件名的十二位十进制序号上界（不含）。
_RECEIPT_PROTOCOL_SEQUENCE_END = 10 ** 12


# 仅 R1b 私有试验流；诊断遍历或裸追加不能授权它的未发表字节。
PUBLISH_TEST_STREAM = "fr-publish-test"


class InvalidReceiptFrame(ValueError):
    """Physical receipt frame, sequence or span cannot be verified."""


def receipt_segment_filename(sequence: int) -> str:
    return f'receipts-seg-{sequence:012d}.jsonl'


def encode_receipt_frame(relative: str, key: str, body: bytes) -> tuple[bytes, str]:
    """Use the original field order, compact UTF-8 JSON, base64 and final LF verbatim."""
    digest = hashlib.sha256(body).hexdigest()
    record = {'schema_generation': 1, 'path': relative, 'request_id': key, 'digest': digest,
              'body': base64.b64encode(body).decode('ascii')}
    return (json.dumps(record, ensure_ascii=False, separators=(',', ':')) + '\n').encode(), digest


def _relative_name(value) -> bool:
    if type(value) is not str:
        return False
    path = Path(value)
    return bool(path.parts and not path.is_absolute() and str(path) == value and '..' not in path.parts)


def _request_name(value) -> bool:
    return isinstance(value, str) and bool(value) and Path(value).name == value and value not in ('.', '..')


@dataclass(frozen=True)
class ReceiptFrame:
    path: str
    request_id: object  # Legacy point reads and locator rebuilds did not require this field.
    digest: str
    body: bytes


def receipt_fields(encoded: bytes | bytearray, *, require_body: bool = False) -> dict:
    record = json.loads(encoded)
    if require_body and (not isinstance(record, dict) or not isinstance(record.get('body'), str)):
        raise InvalidReceiptFrame('gateway_archive_record_shape_invalid')
    require_schema_generation(record)
    return record


def receipt_body(record: dict) -> bytes:
    return base64.b64decode(record['body'], validate=True)


def decode_receipt_frame(encoded: bytes | bytearray, *, expected: tuple[str, str] | None = None,
                         day_volume: bool = False) -> ReceiptFrame:
    """Verify the body limit and digest. A legacy point read also pins the locator's path/digest."""
    record = receipt_fields(encoded, require_body=True)
    body = receipt_body(record)
    relative, digest = record.get('path'), record.get('digest')
    # Preserve legacy rebuild's canonical-path check, and old indexed reads' exact path/digest check.
    if (not (_relative_name(relative) if expected is None else (relative, digest) == expected)
            or len(body) > _RECEIPT_MAX_FILE_BYTES or hashlib.sha256(body).hexdigest() != digest):
        raise InvalidReceiptFrame('gateway_archive_record_hash_mismatch')
    key = record.get('request_id')
    if day_volume and (record.get('schema_generation') != 1 or not _request_name(key)):
        raise InvalidReceiptFrame('owner_day_volume_record_invalid')
    return ReceiptFrame(relative, key, digest, body)


def _require_physical_stream(stream):
    if stream == PUBLISH_TEST_STREAM:
        raise InvalidReceiptFrame("owner_day_volume_publication_required")


def _directory(stream: str, day: date) -> tuple[str, ...]:
    # Physical namespaces must not alias on a case-insensitive or Unicode-normalizing owner filesystem.
    if (not isinstance(stream, str) or not stream or not stream.isascii() or stream.lower() != stream
            or len(stream) > 255 or safe_path_segment(stream) != stream):
        raise ValueError('owner day volume needs a canonical lower-case ASCII stream segment')
    if type(day) is not date:
        raise ValueError('owner day volume needs a logical date')
    return ('data', 'day-volumes', stream, day.isoformat())


def _name(sequence: int) -> str:
    if type(sequence) is not int or not 1 <= sequence < _RECEIPT_PROTOCOL_SEQUENCE_END:
        raise ValueError('owner day volume sequence outside receipt segment range')
    return receipt_segment_filename(sequence)


def _latest(directory: int) -> int:
    """Volumes born under this owner gate form a contiguous prefix; logarithmic probes, no directory walk."""
    def exists(sequence):
        try:
            info = os.stat(_name(sequence), dir_fd=directory, follow_symlinks=False)
        # absent: 这一卷不存在：连续前缀到此为止
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise InvalidReceiptFrame('owner_day_volume_leaf_invalid')
        return True

    low, high = 0, 1
    while high < _RECEIPT_PROTOCOL_SEQUENCE_END and exists(high):
        low, high = high, min(2 * high, _RECEIPT_PROTOCOL_SEQUENCE_END)
    while low + 1 < high:
        middle = (low + high) // 2
        if exists(middle):
            low = middle
        else:
            high = middle
    return low


def _complete_end(fd: int) -> int:
    """Only an unterminated bounded suffix may be removed, under the physical owner gate."""
    size = os.fstat(fd).st_size
    if size > _RECEIPT_MAX_SEGMENT_BYTES:
        raise InvalidReceiptFrame('owner_day_volume_size_invalid')
    if not size or os.pread(fd, 1, size - 1) == b'\n':
        return size
    # A valid torn frame has at most limit-1 bytes; include one byte for the preceding LF.
    start = max(0, size - _RECEIPT_MAX_FILE_BYTES)
    tail = os.pread(fd, size - start, start)
    last = tail.rfind(b'\n')
    if len(tail) != size - start or (last < 0 and size >= _RECEIPT_MAX_FILE_BYTES):
        raise InvalidReceiptFrame('owner_day_volume_unbounded_tail')
    end = start + last + 1
    os.ftruncate(fd, end)
    os.fsync(fd)  # The repaired tail may be sealed rather than appended to below.
    return end


@dataclass(frozen=True)
class DayFrameSpan:
    stream: str
    day: date
    sequence: int
    offset: int
    length: int
    digest: str
    opened: str | None  # first segment of a logical day / capacity rollover / ordinary append

    def _parts(self):
        return (*_directory(self.stream, self.day), _name(self.sequence))

    def file(self, owner: Path) -> Path:
        return owner.joinpath(*self._parts())

    def read(self, owner: Path, relative: str, key: str) -> bytes:
        """Read precisely the supplied physical span, never scan or grant visibility from disk contents."""
        _require_physical_stream(self.stream)
        if (type(self.offset) is not int or type(self.length) is not int or self.offset < 0
                or not 0 < self.length <= _RECEIPT_MAX_FILE_BYTES
                or self.offset + self.length > _RECEIPT_MAX_SEGMENT_BYTES):
            raise InvalidReceiptFrame('owner_day_volume_span_invalid')
        fd = open_readonly_file_beneath(owner, self._parts())
        try:
            raw = os.pread(fd, self.length, self.offset)
        finally:
            os.close(fd)
        if len(raw) != self.length or not raw.endswith(b'\n'):
            raise InvalidReceiptFrame('owner_day_volume_span_incomplete')
        record = decode_receipt_frame(raw, expected=(relative, self.digest), day_volume=True)
        if key != record.request_id:
            raise InvalidReceiptFrame('owner_day_volume_key_mismatch')
        return record.body


@dataclass(frozen=True)
class OwnerDayVolumeWriter:
    """Bound by owner_quota.owner_day_volume_writer to its existing, cross-process owner gate."""
    owner: Path
    _lane: Callable[..., AbstractContextManager]

    def append(self, stream: str, day: date, relative: str, key: str, body: bytes,
               *, blocking: bool = True) -> DayFrameSpan:
        """Return only a fully verified physical span, not a committed logical record."""
        return _append(self, stream, day, relative, key, body, blocking=blocking)

    @contextmanager
    def owner_lane(self, *, blocking: bool = True):
        """Same physical-owner gate for raw append and two-phase K0 publication."""
        owner = self.owner
        if not owner.is_absolute() or '..' in owner.parts:
            raise ValueError('owner day volume needs an existing physical owner root')
        # The quota gate may create its own anchor. Never let it create a missing owner root.
        root_fd = open_directory_beneath(owner, (), require_dir_fd=True)
        try:
            root_info = os.fstat(root_fd)
        finally:
            os.close(root_fd)
        # Same cross-process owner write lane even for an unlimited owner. No lock per frame, day or stream.
        with self._lane(blocking=blocking):
            if not os.path.samestat(root_info, os.stat(owner, follow_symlinks=False)):
                raise InvalidReceiptFrame('owner_day_volume_owner_changed')
            yield


def _day_line(relative, key, body):
    if not isinstance(body, bytes) or not _relative_name(relative) or not _request_name(key):
        raise ValueError('owner day volume needs receipt path, request id and bytes')
    if max(len(body), len(relative), len(key)) > _RECEIPT_MAX_FILE_BYTES:
        raise ValueError('owner day volume encoded item exceeds limit')
    line, digest = encode_receipt_frame(relative, key, body)
    if len(line) > min(_RECEIPT_MAX_FILE_BYTES, _RECEIPT_MAX_SEGMENT_BYTES):
        raise ValueError('owner day volume encoded item exceeds limit')
    return line, digest


def _flush_verified_frame(fd, directory, name, offset, line, *, prefix=0):
    """Append only the missing suffix; verify the named inode and entire line after fsync."""
    if prefix < len(line) and _write_frame(fd, line[prefix:]) != len(line) - prefix:
        raise OSError(errno.EIO, 'owner day volume short write; retry the same staged frame')
    os.fsync(fd)
    info = os.fstat(fd)
    if (info.st_size != offset + len(line) or info.st_nlink != 1
            or not os.path.samestat(info, os.stat(name, dir_fd=directory, follow_symlinks=False))
            or os.pread(fd, len(line), offset) != line):
        raise InvalidReceiptFrame('owner_day_volume_append_readback_mismatch')
    return info.st_dev, info.st_ino


def _append(writer: OwnerDayVolumeWriter, stream: str, day: date, relative: str, key: str, body: bytes,
            *, blocking: bool) -> DayFrameSpan:
    owner = writer.owner
    parts = _directory(stream, day)
    _require_physical_stream(stream)
    line, digest = _day_line(relative, key, body)
    with writer.owner_lane(blocking=blocking):
        directory = open_directory_beneath(owner, parts, create=True, require_dir_fd=True)
        fd = -1
        try:
            sequence = _latest(directory)
            opened, offset = None, 0
            if sequence:
                fd = _openat_file(directory, _name(sequence), os.O_RDWR | os.O_APPEND, 0o600)
                offset = _complete_end(fd)
            if not sequence or offset + len(line) > _RECEIPT_MAX_SEGMENT_BYTES:
                if fd >= 0:
                    os.close(fd)
                    fd = -1
                opened = 'capacity' if sequence else 'day'
                sequence, offset = sequence + 1, 0
                fd = _openat_file(directory, _name(sequence), os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_EXCL, 0o600)
            _flush_verified_frame(fd, directory, _name(sequence), offset, line)
            if opened:
                os.fsync(directory)
            return DayFrameSpan(stream, day, sequence, offset, len(line), digest, opened)
        finally:
            if fd >= 0:
                os.close(fd)
            os.close(directory)


def read_day_item(owner: Path, stream: str, day: date, relative: str, key: str,
                  *, sequences: Iterable[int] | None = None) -> bytes | None:
    """Inspect physical frames, coalescing equal copies only; never a publication/restore fallback.

    Diagnostic full-day traversal if no sequences are supplied. A positioned
    consumer with an authorized locator uses DayFrameSpan.read instead (O(item)).
    """
    _require_physical_stream(stream)
    parts = _directory(stream, day)
    if not _relative_name(relative) or not _request_name(key):
        raise ValueError('owner day volume needs receipt path and request id')
    if sequences is None:
        try:
            directory = open_directory_beneath(owner, parts, require_dir_fd=True)
        # absent: 这一天的卷目录不存在：没有这一项
        except FileNotFoundError:
            return None
        try:
            sequences = range(1, _latest(directory) + 1)
        finally:
            os.close(directory)
    result = None
    for sequence in sequences:
        snapshot = read_bytes_snapshot_beneath(owner, (*parts, _name(sequence)), max_bytes=_RECEIPT_MAX_SEGMENT_BYTES,
                                               require_dir_fd=True)
        if snapshot is None:
            raise InvalidReceiptFrame('owner_day_volume_missing_segment')
        with io.BytesIO(snapshot.content) as source:
            while line := source.readline(_RECEIPT_MAX_FILE_BYTES + 1):
                if len(line) > _RECEIPT_MAX_FILE_BYTES:
                    raise InvalidReceiptFrame('owner_day_volume_size_invalid')
                if not line.endswith(b'\n'):
                    break  # physically incomplete tail, not a record
                record = decode_receipt_frame(line, day_volume=True)
                if (record.path, record.request_id) == (relative, key):
                    if result is not None and result != record.body:
                        raise InvalidReceiptFrame('owner_day_volume_key_conflict')
                    result = record.body
    return result
