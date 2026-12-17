"""Dormant K0 publication for one test stream. No family is registered or switched.

One bounded replay frame per physical owner. The existing quota gate spans reservation,
I/O and publication; the K0 write lane is held only for short database transactions.
A day checkpoint is the contiguous *published* sequence, not an inventory of disk bytes.
"""
from __future__ import annotations

import hashlib
import json
import os
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path

from ..common.nofollow_fs import _openat_file, open_directory_beneath, open_readonly_file_beneath
from . import owner_day_volume as volume
from . import owner_state_rows as rows
from .owner_quota import owner_day_volume_writer
from .owner_state import _OWNER_STATE_MAX_BYTES, OwnerStateError

_DOMAIN = "fr_test_day_volume"
_CONTROL = "fr_test_day_volume_replay"
_PREFIX = "fr_test_day_volume_prefix"


def _invalid():
    return OwnerStateError("OWNER_DAY_VOLUME_PROOF_MISMATCH",
                           detail="未采用磁盘尾部；须恢复同一物理户、同代的 K0 见证、准备票和原卷。")


def _ready(ready):
    if ready is not True:
        raise OwnerStateError("OWNER_STATE_FENCED")


def _pack(parts):
    return json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()


def _unpack(raw, n):
    try:
        fields = json.loads(raw)
    except (TypeError, ValueError, UnicodeError) as exc:
        raise _invalid() from exc
    if type(fields) is not list or len(fields) != n + 1 or type(fields[0]) is not int or fields[0] != 1:
        raise _invalid()
    return fields[1:]


def _day(value):
    try:
        result = date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise _invalid() from exc
    if result.isoformat() != value:
        raise _invalid()
    return result


def _int(n, low, high):
    return type(n) is int and low <= n <= high


def _sha(line):
    return hashlib.sha256(line).hexdigest()


def _scope(db, namespace, *, create=False):
    scope = rows._ns(db, namespace, create=create)
    return scope[0] if scope else None


def _control(repo, domain, day=None):
    return replace(repo.namespace, domain=domain, incarnation=day.isoformat() if day else repo.namespace.incarnation)


@dataclass(frozen=True)
class Watermark:
    published: int = 0
    sequence: int = 0
    end: int = 0


@dataclass(frozen=True)
class _Frontier(Watermark):
    dev: int = 0
    ino: int = 0
    floor: int = 1  # irreversible allocation floor; abandoning never advances the published prefix

    def position(self, length):
        if (self.sequence == self.floor and self.end + length <= volume._RECEIPT_MAX_SEGMENT_BYTES):
            return self.sequence, self.end, self.dev, self.ino
        sequence = max(self.floor, self.sequence + 1)
        if sequence >= volume._RECEIPT_PROTOCOL_SEQUENCE_END:
            raise OwnerStateError("OWNER_DAY_VOLUME_SEQUENCE_EXHAUSTED", detail="这一天的段序号已耗尽；须保留旧卷并选择新的归档代。")
        return sequence, 0, 0, 0

    def witness(self):
        return _pack([1, self.sequence, self.end, self.dev, self.ino, self.floor])


def _mark(db, ns):
    # Only this *private day-checkpoint namespace* uses the v1 'export' slot for the
    # verified/exportable span prefix. This is not any business family's export-back cursor.
    if ns is None:
        return _Frontier()
    row = db.execute("SELECT canonical_key,revision,witness FROM fr_watermark WHERE ns=? AND kind='export'", (ns,)).fetchone()
    if row is None:
        return _Frontier()
    if row[0] != "published-prefix":
        raise _invalid()
    w = _Frontier(row[1], *_unpack(row[2], 5))
    if (not _int(w.published, 0, rows._MAX_REV) or not _int(w.sequence, 0, volume._RECEIPT_PROTOCOL_SEQUENCE_END-1)
            or not _int(w.end, 0, volume._RECEIPT_MAX_SEGMENT_BYTES)
            or not _int(w.floor, max(1, w.sequence), volume._RECEIPT_PROTOCOL_SEQUENCE_END)
            or not all(type(x) is int and x >= 0 for x in (w.dev, w.ino))
            or ((w.published == 0) != (w.sequence == 0)) or ((w.sequence == 0) != (w.end == 0))
            or ((w.sequence == 0) != (w.ino == 0))):
        raise _invalid()
    return w


def _store_mark(db, ns, old, new):
    changed = db.execute("""INSERT INTO fr_watermark(ns,kind,canonical_key,revision,witness)
        VALUES(?,'export','published-prefix',?,?) ON CONFLICT(ns,kind) DO UPDATE SET
        revision=excluded.revision,witness=excluded.witness WHERE canonical_key='published-prefix'
        AND fr_watermark.revision=? AND fr_watermark.witness=?""",
                         (ns, new.published, new.witness(), old.published, old.witness()))
    if changed.rowcount != 1:
        raise _invalid()


def _segment_prefix(db, repo, day, sequence, *, create=False):
    # A day may move on to a new segment after abandoning a partial last slot. The old
    # segment keeps its *own* verified byte prefix forever; no max(offset) or file scan.
    namespace = replace(_control(repo, _PREFIX, day), workspace=volume._name(sequence))
    ns = _scope(db, namespace, create=create)
    row = db.execute("SELECT canonical_key,revision,witness FROM fr_watermark WHERE ns=? AND kind='export'",
                     (ns,)).fetchone() if ns is not None else None
    if row is None:
        return ns, (0, 0, 0)
    dev, ino = _unpack(row[2], 2)
    if (row[0] != "verified-bytes" or not _int(row[1], 1, volume._RECEIPT_MAX_SEGMENT_BYTES)
            or type(dev) is not int or dev < 0 or type(ino) is not int or ino <= 0):
        raise _invalid()
    return ns, (row[1], dev, ino)


def _extend_segment(db, repo, slot, dev, ino):
    ns, current = _segment_prefix(db, repo, slot.day, slot.sequence, create=True)
    if current != (slot.offset, slot.dev, slot.ino):
        raise _invalid()
    changed = db.execute("""INSERT INTO fr_watermark(ns,kind,canonical_key,revision,witness)
        VALUES(?,'export','verified-bytes',?,?) ON CONFLICT(ns,kind) DO UPDATE SET
        revision=excluded.revision,witness=excluded.witness WHERE canonical_key='verified-bytes'
        AND fr_watermark.revision=? AND fr_watermark.witness=?""",
                         (ns, slot.offset+slot.length, _pack([1, dev, ino]), slot.offset, _pack([1, slot.dev, slot.ino])))
    if changed.rowcount != 1:
        raise _invalid()


@dataclass(frozen=True)
class _Place:
    day: date
    key: str
    request: str
    sequence: int
    offset: int
    length: int
    sha256: str
    dev: int
    ino: int
    body_digest: str  # exact SHA-256 used by the legacy point-reader locator

    def parts(self):
        return (*volume._directory(volume.PUBLISH_TEST_STREAM, self.day), volume._name(self.sequence))

    def manifest(self):
        return _pack([1, volume.PUBLISH_TEST_STREAM, _DOMAIN, self.day.isoformat(), self.key, self.request,
                      self.sequence, self.offset, self.length, self.sha256, self.dev, self.ino, self.body_digest])

    def checked(self):
        if (not volume._relative_name(self.key) or not volume._request_name(self.request)
                or not _int(self.sequence, 1, volume._RECEIPT_PROTOCOL_SEQUENCE_END-1)
                or not _int(self.length, 1, volume._RECEIPT_MAX_FILE_BYTES)
                or not _int(self.offset, 0, volume._RECEIPT_MAX_SEGMENT_BYTES-self.length)
                or not all(type(h) is str and len(h) == 64 and all(c in "0123456789abcdef" for c in h)
                           for h in (self.sha256, self.body_digest))
                or not all(type(x) is int and x >= 0 for x in (self.dev, self.ino))):
            raise _invalid()
        return self

    def follows(self, mark):
        return mark.position(self.length) == (self.sequence, self.offset, self.dev, self.ino)


@dataclass(frozen=True)
class Publication(_Place):
    revision: int
    token: str


@dataclass(frozen=True)
class _Pending:
    slot: _Place
    expected: int
    token: str
    line: bytes


def _pending(repo):
    # The internal singleton uses the empty key. FileRows' public operations require
    # nonempty logical keys: an ordinary prepare/discard/commit cannot consume this reservation.
    with repo._session() as db:
        ns = _scope(db, _control(repo, _CONTROL))
        row = db.execute("""SELECT expected_rev,token,
            CASE WHEN length(value) BETWEEN 1 AND ? THEN value END,
            CASE WHEN length(source_signature) BETWEEN 1 AND ? THEN source_signature END FROM fr_staging
            WHERE ns=? AND canonical_key=''""",
                         (volume._RECEIPT_MAX_FILE_BYTES, _OWNER_STATE_MAX_BYTES, ns)).fetchone()
    if row is None:
        return None
    expected, token, line, raw = row
    stream, domain, day, *fields = _unpack(raw, 12)
    if (stream, domain) != (volume.PUBLISH_TEST_STREAM, _DOMAIN):
        raise _invalid()
    slot = _Place(_day(day), *fields).checked()
    if (type(line) is not bytes or len(line) != slot.length or _sha(line) != slot.sha256
            or not _int(expected, 0, rows._MAX_REV - 1)):
        raise _invalid()
    frame = volume.decode_receipt_frame(line, day_volume=True)
    if not line.endswith(b"\n") or (frame.path, frame.request_id, frame.digest) != (slot.key, slot.request, slot.body_digest):
        raise _invalid()
    return _Pending(slot, expected, token, line)


def _preflight(root, slot):
    """A new reservation starts at the proven EOF, never at an unowned complete/torn frame."""
    try:
        fd = open_readonly_file_beneath(root, slot.parts())
    except FileNotFoundError:
        if not slot.offset:
            return
        raise _invalid() from None
    try:
        info = os.fstat(fd)
        if not slot.offset or (info.st_size, info.st_dev, info.st_ino) != (slot.offset, slot.dev, slot.ino):
            raise _invalid()
    finally:
        os.close(fd)


def _materialize(root, pending):
    """Use the R1a writer/codec. A retry can only append the missing suffix of exactly this K0 frame."""
    slot, line = pending.slot, pending.line
    *parents, name = slot.parts()
    parents = tuple(parents)
    identities = []
    directory = open_directory_beneath(root, parents, create=not slot.offset, require_dir_fd=True, observations=identities)
    try:
        flags = os.O_RDWR | os.O_APPEND | (0 if slot.offset else os.O_CREAT)
        fd = _openat_file(directory, name, flags, 0o600)
        try:
            info = os.fstat(fd)
            n = info.st_size - slot.offset
            if (slot.offset and (info.st_dev, info.st_ino) != (slot.dev, slot.ino)
                    or not 0 <= n <= slot.length or os.pread(fd, n, slot.offset) != line[:n]):
                raise _invalid()
            identity = volume._flush_verified_frame(fd, directory, name, slot.offset, line, prefix=n)
            if not slot.offset:
                # A previous process may have created these names but crashed before flushing
                # their entries. Repeat even if O_CREAT found a complete file on retry.
                os.fsync(directory)
                for depth in range(len(parents)-1, -1, -1):
                    ancestor = open_directory_beneath(root, parents[:depth], require_dir_fd=True,
                                                      expected_identities=tuple(identities[:depth+1]))
                    try:
                        os.fsync(ancestor)
                    finally:
                        os.close(ancestor)
            current = open_directory_beneath(root, parents, require_dir_fd=True, expected_identities=tuple(identities))
            try:
                named = os.stat(name, dir_fd=current, follow_symlinks=False)
                if named.st_nlink != 1 or (named.st_dev, named.st_ino) != identity or named.st_size != slot.offset+slot.length:
                    raise _invalid()
            finally:
                os.close(current)
            return identity
        finally:
            os.close(fd)
    finally:
        os.close(directory)


def _reserve(repo, day, key, request, line, body_digest, expected):
    with repo._session() as db:
        scope = _scope(db, repo.namespace)
        head = rows._head(db, scope, key)
        _accept(head, expected)
        before = _mark(db, _scope(db, _control(repo, _PREFIX, day)))
        seq, offset, dev, ino = before.position(len(line))
        if _segment_prefix(db, repo, day, seq)[1] != (offset, dev, ino):
            raise _invalid()
    slot = _Place(day, key, request, seq, offset, len(line), _sha(line), dev, ino, body_digest)
    _preflight(repo.root, slot)
    token = uuid.uuid4().hex
    with repo._session(write=True, ready=True) as db:
        _accept(rows._head(db, _scope(db, repo.namespace), key), expected)
        if before != _mark(db, _scope(db, _control(repo, _PREFIX, day))):
            raise _invalid()
        control = _scope(db, _control(repo, _CONTROL), create=True)
        if db.execute("SELECT 1 FROM fr_staging WHERE ns=? AND canonical_key=''", (control,)).fetchone():
            raise _invalid()
        db.execute("""INSERT INTO fr_staging(ns,canonical_key,expected_rev,token,value,source_signature)
                      VALUES(?,'',?,?,?,?)""", (control, expected, token, line, slot.manifest()))
    return _Pending(slot, expected, token, line)


def _accept(head, expected):
    rows._cas(head, expected)
    if head and head[1]:
        raise OwnerStateError("OWNER_STATE_FR_TOMBSTONED", detail="已记录删除；不会恢复这个键的旧准备票。")


def _consume(db, repo, pending):
    ns = _scope(db, _control(repo, _CONTROL))
    deleted = db.execute("""DELETE FROM fr_staging WHERE ns=? AND canonical_key='' AND
        expected_rev=? AND token=? AND source_signature=?""", (ns, pending.expected, pending.token, pending.slot.manifest()))
    if deleted.rowcount != 1:
        raise _invalid()


def _stale(head, expected):
    return (head[0] if head else 0) != expected or bool(head and head[1])


def _commit(repo, pending, identity):
    """One CAS covers removal of the exact live reservation, segment row, head and prefix."""
    slot, expected = pending.slot, pending.expected
    with repo._session(write=True, ready=True) as db:
        ns = _scope(db, repo.namespace, create=True)
        day_ns = _scope(db, _control(repo, _PREFIX, slot.day), create=True)
        mark = _mark(db, day_ns)
        if not slot.follows(mark):
            raise _invalid()
        head = rows._head(db, ns, slot.key)
        _consume(db, repo, pending)
        if _stale(head, expected):
            # A tombstone/newer revision won. Never assign the address to another hash,
            # even if the original writer died before creating a file. Keep its prefix as is.
            _store_mark(db, day_ns, mark, replace(mark, floor=slot.sequence + 1))
            return None
        if identity is None:
            raise _invalid()
        birth = head[2] if head else rows._next_birth(db, ns)
        dev, ino = identity
        verified = replace(slot, dev=dev, ino=ino)
        key = "/".join(slot.parts())
        ordinal = mark.published + 1
        if ordinal > rows._MAX_REV:
            raise OwnerStateError("OWNER_STATE_FR_SEQUENCE_EXHAUSTED")
        db.execute("INSERT INTO fr_segment(ns,canonical_key,revision,ordinal,volume_key,byte_offset,byte_length,sha256) "
                   "VALUES(?,?,?,0,?,?,?,?)", (ns, slot.key, expected+1, key, slot.offset, slot.length, slot.sha256))
        info = _pack([1, slot.request, slot.day.isoformat(), ordinal, dev, ino, slot.body_digest])
        changed = db.execute("""INSERT INTO fr_entity(ns,canonical_key,revision,birth,deleted,source_signature,value,committed_token)
                VALUES(?,?,?,?,0,?,?,?) ON CONFLICT(ns,canonical_key) DO UPDATE SET
                revision=excluded.revision,source_signature=excluded.source_signature,value=excluded.value,
                committed_token=excluded.committed_token WHERE fr_entity.revision=? AND fr_entity.deleted=0""",
                             (ns, slot.key, expected+1, birth, bytes.fromhex(slot.sha256), info, pending.token, expected))
        if changed.rowcount != 1:
            raise _invalid()
        _extend_segment(db, repo, slot, dev, ino)
        _store_mark(db, day_ns, mark, _Frontier(ordinal, slot.sequence, slot.offset+slot.length, dev, ino, slot.sequence))
    return Publication(**vars(verified), revision=expected+1, token=pending.token)


def _finish(repo, pending):
    slot = pending.slot
    with repo._session() as db:
        head = rows._head(db, _scope(db, repo.namespace), slot.key)
        if not slot.follows(_mark(db, _scope(db, _control(repo, _PREFIX, slot.day)))):
            raise _invalid()
    identity = None if _stale(head, pending.expected) else _materialize(repo.root, pending)
    return _commit(repo, pending, identity)


def _lookup(repo, key):
    with repo._session() as db:
        ns = _scope(db, repo.namespace)
        row = db.execute("""SELECT e.revision,e.deleted,e.committed_token,e.value,e.source_signature,
            s.volume_key,s.byte_offset,s.byte_length,s.sha256 FROM fr_entity e LEFT JOIN fr_segment s
            ON (e.ns,e.canonical_key,e.revision,0)=(s.ns,s.canonical_key,s.revision,s.ordinal)
            WHERE e.ns=? AND e.canonical_key=?""", (ns, key)).fetchone()
        if row is None or row[1]:
            return None
        revision, _, token, raw, signature, volume_key, offset, length, digest = row
        request, day, ordinal, dev, ino, body_digest = _unpack(raw, 6)
        day = _day(day)
        name = volume_key.rsplit("/", 1)[-1] if type(volume_key) is str else ""
        match = volume.RECEIPT_SEGMENT_NAME.fullmatch(name)
        if not match:
            raise _invalid()
        slot = _Place(day, key, request, int(match[1]), offset, length, digest, dev, ino, body_digest).checked()
        mark = _mark(db, _scope(db, _control(repo, _PREFIX, day)))
        end, known_dev, known_ino = _segment_prefix(db, repo, day, slot.sequence)[1]
        if ((dev, ino) != (known_dev, known_ino) or offset+length > end or not _int(ordinal, 1, mark.published) or slot.sequence > mark.sequence
                or (slot.sequence == mark.sequence and (offset+length > mark.end or (dev, ino) != (mark.dev, mark.ino)))
                or signature != bytes.fromhex(digest) or not ino or volume_key != "/".join(slot.parts())):
            raise _invalid()
    return Publication(**vars(slot), revision=revision, token=token)


def _read(root, item):
    try:
        fd = open_readonly_file_beneath(root, item.parts())
    except FileNotFoundError as exc:
        raise _invalid() from exc
    try:
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) != (item.dev, item.ino) or info.st_size < item.offset + item.length:
            raise _invalid()
        line = os.pread(fd, item.length, item.offset)
    finally:
        os.close(fd)
    if len(line) != item.length or _sha(line) != item.sha256:
        raise _invalid()
    frame = volume.decode_receipt_frame(line, day_volume=True)
    if (frame.path, frame.request_id, frame.digest) != (item.key, item.request, item.body_digest):
        raise _invalid()
    return frame.body


class DayVolumePublisher:
    """The test stream only. Its caller supplies an admitted physical owner, never an inferred tenant."""
    def __init__(self, root: Path):
        self._rows = rows.FileRows.open(root, workspace="physical-owner", incarnation="test-v1", domain=_DOMAIN)

    @classmethod
    def open(cls, root: Path):
        return cls(root)

    @contextmanager
    def _lane(self):
        # Binding a physical gate can create its fixed anchor. Prove the still-present
        # owner/epoch first; each actual K0 transaction checks the same witness again.
        with self._rows._session():
            pass
        with owner_day_volume_writer(self._rows.root).owner_lane():
            yield

    def put(self, day: date, key: str, request: str, body: bytes, *, expected_rev: int, ready: bool = False):
        """New operation. Another successful write with the same expected revision is a conflict."""
        _ready(ready)
        rows._revision(expected_rev)
        rows._text_bytes(key)
        volume._directory(volume.PUBLISH_TEST_STREAM, day)
        line, body_digest = volume._day_line(key, request, body)
        with self._lane():
            if previous := _pending(self._rows):
                _finish(self._rows, previous)
            pending = _reserve(self._rows, day, key, request, line, body_digest, expected_rev)
            item = _finish(self._rows, pending)
            if item is None:
                raise OwnerStateError("OWNER_STATE_FR_REV_CONFLICT", detail="头已变化；未发表旧准备票，请重读。")
            return item

    def recover(self, *, ready: bool = False):
        """At most one known K0 reservation; no directory discovery or frame adoption."""
        _ready(ready)
        with self._lane():
            p = _pending(self._rows)
            return _finish(self._rows, p) if p else None

    def retry(self, key: str, *, expected_rev: int, token: str, ready: bool = False):
        """An explicit retry cannot bind a different payload; only the original verified frame is used."""
        _ready(ready)
        rows._text_bytes(key)
        rows._revision(expected_rev)
        with self._lane():
            p = _pending(self._rows)
            if p and (p.slot.key, p.expected, p.token) == (key, expected_rev, token):
                item = _finish(self._rows, p)
                if item:
                    return item
            item = _lookup(self._rows, key)
            if item is None or (item.revision, item.token) != (expected_rev+1, token):
                raise OwnerStateError("OWNER_STATE_FR_REV_CONFLICT", detail="该票不是当前已发表修订；未恢复旧内容。")
            _read(self._rows.root, item)
            return item

    def tombstone(self, key: str, *, expected_rev: int, ready: bool = False):
        _ready(ready)
        with self._lane():
            # If we crash after this transaction, the pending ticket is stale; recovery burns it.
            revision = self._rows.tombstone(key, expected_rev=expected_rev, ready=True)
            p = _pending(self._rows)
            if p and p.slot.key == key:
                _finish(self._rows, p)
            return revision

    def get(self, key: str):
        rows._text_bytes(key)
        item = _lookup(self._rows, key)
        return _read(self._rows.root, item) if item else None

    def watermark(self, day: date):
        volume._directory(volume.PUBLISH_TEST_STREAM, day)
        with self._rows._session() as db:
            w = _mark(db, _scope(db, _control(self._rows, _PREFIX, day)))
            return Watermark(w.published, w.sequence, w.end)

    def segment_end(self, day: date, sequence: int) -> int:
        """Last contiguous *published* byte in this segment, as an exclusive offset."""
        volume._directory(volume.PUBLISH_TEST_STREAM, day)
        volume._name(sequence)
        with self._rows._session() as db:
            return _segment_prefix(db, self._rows, day, sequence)[1][0]
