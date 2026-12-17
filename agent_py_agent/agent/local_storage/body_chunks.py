"""Read-only source for a current record's original bytes. Publication belongs to a later release."""
from __future__ import annotations

import codecs
import hashlib
import io
import json
from contextlib import closing, contextmanager
from dataclasses import dataclass

# 每块上限 64 KiB：限制 SQLite 单行读取峰值，又能避免中等正文需要大量小行。
LS_BODY_CHUNK_BYTES = 64 * 1024

_VERSION_FIELDS = ("id", "content_path", "content_hash", "created_at", "updated_at")


def row_revision(row):
    """Existing short-inventory version: a rewrite of the same id and text is still a different row."""
    return hashlib.sha256(json.dumps([row[k] for k in _VERSION_FIELDS]).encode()).digest()


class BodyReadError(ValueError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(f"{reason}: 数据库正文未通过一致性核验，不能用预览替代；请从原始文件或备份恢复该记录。")


@dataclass(frozen=True, slots=True)
class StoredBody:
    length: int
    raw: bytes | None
    text: str | None
    matches: bool


@contextmanager
def _view(conn):
    # Ordinary online readers, cold pre-schema databases and offline shadow/export snapshots use
    # the caller's own connection. Never commit, replace, or roll back a transaction we did not start.
    started = not conn.in_transaction
    if started:
        conn.execute("BEGIN")
    try:
        yield
    finally:
        if started:
            conn.rollback()


def _tables(conn):
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_schema WHERE type='table' "
                                       "AND name IN ('ls_body_revision','ls_body')")}


def _has_record(conn, table, ident):
    # Both table labels are module constants; both lookups use the first column of their primary key.
    return conn.execute(f"SELECT 1 FROM {table} WHERE record_id=? LIMIT 1", (ident,)).fetchone() is not None


def has_body_evidence(conn, ident):
    """A presence hint, never authority to return bytes, skip a write, or retire a file."""
    return any(_has_record(conn, t, ident) for t in _tables(conn))


def _manifest(conn, row):
    tables = _tables(conn)
    ident = row["id"]
    if "ls_body_revision" not in tables or not _has_record(conn, "ls_body_revision", ident):
        if "ls_body" in tables and _has_record(conn, "ls_body", ident):
            raise BodyReadError("LS_BODY_REVISION_MISMATCH")
        return None
    revision = row_revision(row)
    meta = conn.execute(
        "SELECT r.id,r.content_path,r.content_hash,r.created_at,r.updated_at,"
        "v.total_length_bytes,v.total_chars,v.sha256,v.chunk_count,v.state "
        "FROM ls_body_revision v JOIN records r ON r.id=v.record_id WHERE v.record_id=? AND v.revision=?",
        (ident, revision)).fetchone()
    if (meta is None or tuple(meta[:5]) != tuple(row[k] for k in _VERSION_FIELDS)
            or meta[9] != "committed"):
        raise BodyReadError("LS_BODY_REVISION_MISMATCH")
    if "ls_body" not in tables:
        raise BodyReadError("LS_BODY_CHUNK_MISSING")
    length, chars, digest, count = meta[5:9]
    if type(count) is not int or count < 0:
        raise BodyReadError("LS_BODY_CHUNK_MISSING")
    if (type(length) is not int or length < 0 or type(chars) is not int or not 0 <= chars <= length
            or not isinstance(digest, str) or len(digest) != 64):
        raise BodyReadError("LS_BODY_HASH_MISMATCH")
    return revision, length, chars, digest, count


def stored_byte_length(conn, row):
    """Preflight estimate, not content validation. The eventual read verifies every byte."""
    with _view(conn):
        header = _manifest(conn, row)
        return None if header is None else header[1]


def _canonical_chunk(digest, pending, data):
    """Hash CRLF as LF even if CR and LF are in different database chunks."""
    if pending:
        data = b"\r" + data
    pending = data.endswith(b"\r")
    digest.update((data[:-1] if pending else data).replace(b"\r\n", b"\n"))
    return pending


def read_stored_body(conn, row, *, raw=False, text=True, compare_to=None, check=None):
    """None means no attached source. Return nothing until the current record and all chunks verify.

    total_chars counts characters after the old text reader's UTF-8 replacement/universal-newline
    decoding. sha256 covers physical bytes. Doctor, sizing and exact comparison need at most one
    chunk plus decoder state; materialize raw/text only for a consumer that actually needs it.
    """
    with _view(conn):
        header = _manifest(conn, row)
        if header is None:
            return None
        revision, length, chars, digest, count = header
        physical = hashlib.sha256()
        canonical = hashlib.sha256() if digest != row["content_hash"] else None
        pending_cr = False
        decoder = io.IncrementalNewlineDecoder(codecs.getincrementaldecoder("utf-8")("replace"), translate=True)
        binary, strings = [], []
        seen = size = num_chars = 0
        matches = True

        def accept(piece):
            nonlocal num_chars, matches
            if text and piece:
                strings.append(piece)
            if compare_to is not None and matches and not compare_to.startswith(piece, num_chars):
                matches = False
            num_chars += len(piece)

        sql = "SELECT chunk_no,bytes FROM ls_body WHERE record_id=? AND revision=? ORDER BY chunk_no"
        with closing(conn.execute(sql, (row["id"], revision))) as pieces:
            for index, data in pieces:
                if check is not None:
                    check()
                if type(index) is not int or index != seen or index >= count:
                    raise BodyReadError("LS_BODY_CHUNK_MISSING")
                if type(data) is not bytes or len(data) > LS_BODY_CHUNK_BYTES or size + len(data) > length:
                    raise BodyReadError("LS_BODY_HASH_MISMATCH")
                seen += 1
                size += len(data)
                physical.update(data)
                if raw:
                    binary.append(data)
                if canonical is not None:
                    pending_cr = _canonical_chunk(canonical, pending_cr, data)
                accept(decoder.decode(data))
        if seen != count:
            raise BodyReadError("LS_BODY_CHUNK_MISSING")
        accept(decoder.decode(b"", final=True))
        if canonical is not None and pending_cr:
            canonical.update(b"\r")
        if (size != length or num_chars != chars or physical.hexdigest() != digest
                or (canonical is not None and canonical.hexdigest() != row["content_hash"])):
            raise BodyReadError("LS_BODY_HASH_MISMATCH")
        return StoredBody(
            size, b"".join(binary) if raw else None, "".join(strings) if text else None,
            compare_to is not None and matches and num_chars == len(compare_to),
        )
