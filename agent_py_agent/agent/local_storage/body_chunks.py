"""Read-only source for a current record's original bytes. Publication belongs to a later release."""
from __future__ import annotations

import codecs
import hashlib
import io
import json
import os
import sqlite3
import stat
from contextlib import closing, contextmanager
from dataclasses import dataclass

# 每块上限 64 KiB：限制 SQLite 单行读取峰值，又能避免中等正文需要大量小行。
LS_BODY_CHUNK_BYTES = 64 * 1024

BODY_SCHEMA_SQL = (
    # 64 KiB keeps individual ordered reads small and avoids a separate file/lock per chunk.
    """CREATE TABLE IF NOT EXISTS ls_body_revision (
           record_id TEXT NOT NULL, revision BLOB NOT NULL,
           total_length_bytes INTEGER NOT NULL CHECK(total_length_bytes >= 0),
           total_chars INTEGER NOT NULL CHECK(total_chars >= 0),
           sha256 TEXT NOT NULL, chunk_count INTEGER NOT NULL CHECK(chunk_count >= 0),
           state TEXT NOT NULL, PRIMARY KEY(record_id, revision)
       ) WITHOUT ROWID""",
    f"""CREATE TABLE IF NOT EXISTS ls_body (
           record_id TEXT NOT NULL, revision BLOB NOT NULL,
           chunk_no INTEGER NOT NULL CHECK(chunk_no >= 0),
           bytes BLOB NOT NULL CHECK(typeof(bytes) = 'blob' AND length(bytes) <= {LS_BODY_CHUNK_BYTES}),
           PRIMARY KEY(record_id, revision, chunk_no)
       ) WITHOUT ROWID""",
)
# sqlite_schema retains the CREATE statement without its optional IF NOT EXISTS clause.
_BODY_DDL = tuple(sql.strip().replace("IF NOT EXISTS ", "", 1) for sql in BODY_SCHEMA_SQL)

_VERSION_FIELDS = ("id", "content_path", "content_hash", "created_at", "updated_at")


def row_revision(row):
    """Existing short-inventory version: a rewrite of the same id and text is still a different row."""
    return hashlib.sha256(json.dumps([row[k] for k in _VERSION_FIELDS]).encode()).digest()


# 只展示代码中声明的正文核验原因，不能把异常原文或未知记录字段带到诊断输出。
_BODY_READ_ISSUES = {
    "LS_BODY_SCHEMA_UNSUPPORTED": "系统不支持这份正文的存储格式",
    "LS_BODY_REVISION_MISMATCH": "正文和记录的版本不一致",
    "LS_BODY_CHUNK_MISSING": "正文缺少一部分",
    "LS_BODY_HASH_MISMATCH": "正文与保存的长度或校验值不符",
}


def body_read_issue(reason):
    return _BODY_READ_ISSUES.get(reason) if isinstance(reason, str) else None


class BodyReadError(ValueError):
    def __init__(self, reason):
        self.reason = reason
        why = body_read_issue(reason) or "正文未通过完整性核验"
        super().__init__(f"{reason}: {why}，系统不会用预览代替全文；管理员可决定是否核对原件或备份。")


@dataclass(frozen=True, slots=True)
class SelectedBodyRow:
    """A row and the still-open transaction from which it came. Never stored or returned."""
    values: object
    connection: sqlite3.Connection

    def __getitem__(self, key):
        return self.values[key]

    def keys(self):
        return self.values.keys()


@dataclass(frozen=True, slots=True)
class StoredBody:
    length: int
    raw: bytes | None
    text: str | None
    matches: bool


@contextmanager
def body_read_view(conn):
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


def body_folder_private(folder):
    """For custom POSIX paths, opt out only on positive evidence about the actual directory."""
    # absent: Windows 没有 os.geteuid：返回 None，保留原 Windows/ACL 校验路径
    euid = getattr(os, "geteuid", None)
    if euid is None:
        return None  # Preserve the original Windows/ACL validation path.
    try:
        info = folder.lstat()
    # absent: 目录读不了就没有“私有”的正面证据，返回 None（未核实）；offline_body_tables_allowed 据此报 LS_BODY_FOLDER_UNVERIFIED
    except OSError:
        return None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != euid():
        return None
    return not bool(info.st_mode & 0o077)


def offline_body_tables_allowed(folder):
    private = body_folder_private(folder)
    # absent: Windows 没有 os.geteuid：那里 None 走原 ACL 校验，不报未核实
    if private is None and hasattr(os, "geteuid"):
        raise PermissionError("LS_BODY_FOLDER_UNVERIFIED")
    return private is not False


def body_table_locations(conn):
    # At initialization only. These rowids locate entries, they do not prove schema or contents.
    rows = dict(conn.execute("SELECT name,rowid FROM main.sqlite_schema "
                             "WHERE type='table' AND name IN ('ls_body_revision','ls_body')"))
    return rows.get("ls_body_revision"), rows.get("ls_body")


def empty_body_tables_in(conn, locations):
    """A bounded proof from the live selection snapshot; never a cached absence or a body read."""
    if conn is None or not conn.in_transaction:
        return False
    if locations is None:
        locations = body_table_locations(conn)
    try:
        # Two indexed catalog rowids bind the physical tables and both exact schemas; each
        # WITHOUT ROWID primary tree needs at most its first entry. No blob column is read.
        row = conn.execute("""
            SELECT NOT EXISTS (SELECT 1 FROM main.ls_body_revision LIMIT 1)
               AND NOT EXISTS (SELECT 1 FROM main.ls_body LIMIT 1)
            FROM main.sqlite_schema m, main.sqlite_schema b
            WHERE m.rowid=? AND b.rowid=? AND m.type='table' AND b.type='table'
              AND m.name='ls_body_revision' AND b.name='ls_body' AND m.sql=? AND b.sql=?
            """, (*locations, *_BODY_DDL)).fetchone()
    except sqlite3.OperationalError as exc:
        # absent: Python 里构造的 sqlite3 异常没有 sqlite_errorcode（12-18 本机 3.14t 实测），只有 C 层抛出的才有
        if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_ERROR:
            raise  # Do not turn cancellation, contention or an I/O failure into legacy absence.
        return False  # The validated path distinguishes an old database from an incomplete layout.
    if row is None:
        # A vacuum/rebuild may renumber catalog entries. Refresh the locator in this same
        # snapshot, not by opening a second connection; never use a persistent row-count hint.
        current = body_table_locations(conn)
        if current != locations:
            return empty_body_tables_in(conn, current)
    return row is not None and row[0] == 1


def _tables(conn, writer_hint=None):
    rows = {r[0]: (r[1], r[2]) for r in conn.execute(
        "SELECT name,type,sql FROM main.sqlite_schema WHERE name COLLATE NOCASE IN ('ls_body_revision','ls_body')")}
    if not rows:
        from .body_legacy import known_pre_body

        if known_pre_body(conn, writer_hint=writer_hint):
            return rows
        raise BodyReadError("LS_BODY_SCHEMA_UNSUPPORTED")
    if any(name not in ("ls_body_revision", "ls_body") for name in rows):
        raise BodyReadError("LS_BODY_SCHEMA_UNSUPPORTED")
    if "ls_body_revision" not in rows:
        raise BodyReadError("LS_BODY_REVISION_MISMATCH")
    if "ls_body" not in rows:
        raise BodyReadError("LS_BODY_CHUNK_MISSING")
    if (rows["ls_body_revision"], rows["ls_body"]) != (("table", _BODY_DDL[0]), ("table", _BODY_DDL[1])):
        raise BodyReadError("LS_BODY_SCHEMA_UNSUPPORTED")
    return rows


def _has_record(conn, table, ident):
    # Both table labels are module constants; both lookups use the first column of their primary key.
    return conn.execute(f"SELECT 1 FROM {table} WHERE record_id=? LIMIT 1", (ident,)).fetchone() is not None


def has_body_evidence(conn, ident, *, writer_hint=None):
    """A presence hint, never authority to return bytes, skip a write, or retire a file."""
    with body_read_view(conn):
        return any(_has_record(conn, t, ident) for t in _tables(conn, writer_hint))


def _manifest_in(conn, row, writer_hint=None):
    tables = _tables(conn, writer_hint)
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
    length, chars, digest, count = meta[5:9]
    if type(count) is not int or count < 0:
        raise BodyReadError("LS_BODY_CHUNK_MISSING")
    if (type(length) is not int or length < 0 or type(chars) is not int or not 0 <= chars <= length
            or not isinstance(digest, str) or len(digest) != 64):
        raise BodyReadError("LS_BODY_HASH_MISMATCH")
    return revision, length, chars, digest, count


def _manifest(conn, row, writer_hint=None):
    header = _manifest_in(conn, row, writer_hint)
    if isinstance(row, SelectedBodyRow) and row.connection is not conn:
        # The verified passive view may be newer. Neither its absence nor its header
        # can replace a different source in the snapshot that actually selected the row.
        # Only metadata is compared here. Body bytes still require the verified reader.
        if not row.connection.in_transaction or _manifest_in(row.connection, row) != header:
            raise BlockingIOError("LS_BODY_READ_SNAPSHOT_CHANGED: 正文来源在读取期间发生变化，请重新读取记录。")
    return header


def stored_byte_length(conn, row):
    """Preflight estimate, not content validation. The eventual read verifies every byte."""
    with body_read_view(conn):
        header = _manifest(conn, row)
        return None if header is None else header[1]


def _canonical_chunk(digest, pending, data):
    """Hash CRLF as LF even if CR and LF are in different database chunks."""
    if pending:
        data = b"\r" + data
    pending = data.endswith(b"\r")
    digest.update((data[:-1] if pending else data).replace(b"\r\n", b"\n"))
    return pending


def read_stored_body(conn, row, *, raw=False, text=True, compare_to=None, check=None, writer_hint=None):
    """None means no attached source. Return nothing until the current record and all chunks verify.

    total_chars counts characters after the old text reader's UTF-8 replacement/universal-newline
    decoding. sha256 covers physical bytes. Doctor, sizing and exact comparison need at most one
    chunk plus decoder state; materialize raw/text only for a consumer that actually needs it.
    """
    with body_read_view(conn):
        header = _manifest(conn, row, writer_hint)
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


def delete_stored_body_in(conn: sqlite3.Connection, record_id: str) -> None:
    """在调用方当前 SQLite 写事务内删除指定记录的库内正文块与版本元数据。"""
    tables = _tables(conn)
    if "ls_body" in tables:
        conn.execute("DELETE FROM ls_body WHERE record_id=?", (record_id,))
    if "ls_body_revision" in tables:
        conn.execute("DELETE FROM ls_body_revision WHERE record_id=?", (record_id,))


def write_stored_body_in(
    conn: sqlite3.Connection,
    row: sqlite3.Row | dict[str, object],
    content: str,
) -> None:
    """在调用方同一 SQLite 写事务内写入记录正文版本清单与分块字节。"""
    if not conn.in_transaction:
        raise ValueError("write_stored_body_in requires an active SQLite transaction")
    tables = _tables(conn)
    if "ls_body_revision" not in tables or "ls_body" not in tables:
        raise BodyReadError("LS_BODY_SCHEMA_UNSUPPORTED")
    record_id = str(row["id"])
    conn.execute("DELETE FROM ls_body WHERE record_id=?", (record_id,))
    conn.execute("DELETE FROM ls_body_revision WHERE record_id=?", (record_id,))
    raw = content.encode("utf-8")
    decoded = content.replace("\r\n", "\n").replace("\r", "\n") if "\r" in content else content
    revision = row_revision(row)
    digest = hashlib.sha256(raw).hexdigest()
    chunks = [
        raw[offset:offset + LS_BODY_CHUNK_BYTES]
        for offset in range(0, len(raw), LS_BODY_CHUNK_BYTES)
    ]
    conn.execute(
        """INSERT INTO ls_body_revision(
               record_id, revision, total_length_bytes, total_chars, sha256, chunk_count, state
           ) VALUES (?, ?, ?, ?, ?, ?, 'committed')""",
        (record_id, revision, len(raw), len(decoded), digest, len(chunks)),
    )
    if chunks:
        conn.executemany(
            "INSERT INTO ls_body(record_id, revision, chunk_no, bytes) VALUES (?, ?, ?, ?)",
            ((record_id, revision, index, piece) for index, piece in enumerate(chunks)),
        )
