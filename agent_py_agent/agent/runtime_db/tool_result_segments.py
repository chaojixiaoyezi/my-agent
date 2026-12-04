"""工具结果的不可变自描述段、可恢复迁移游标及离线展开。"""

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import re
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

from ..common.directory_lock import fcntl, locked_private_directory, msvcrt
from ..common.nofollow_fs import (
    file_identity_snapshot,
    open_directory_beneath,
    open_private_lock_beneath,
    open_readonly_file_beneath,
    read_bytes_beneath,
    write_bytes_atomic_beneath,
)
from ..contracts.storage_lane_budget import cold_segment_bucket
from ..io.readonly_sqlite import (
    _portable_read_directory,
    _projection_directory,
    _regular_identity,
    _verify_sidefiles,
)
from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES
from ..io.sqlite_scope import ensure_private_sqlite_birth
from ..user_space.directory_paging import directory_page

ROOT = ("data", "tool_operation_results")
SEGMENTS = (*ROOT, "segments")
MAX_BYTES = 50 * 1024 * 1024
_DIGEST = re.compile(r"[0-9a-f]{64}")
_SEGMENT = re.compile(r"(?:day|week)-[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9a-f]{32}\.pack")
_SCHEMA = """
CREATE TABLE segments(segment TEXT PRIMARY KEY, bucket TEXT NOT NULL, end_pos INTEGER NOT NULL,
                      last_use REAL NOT NULL, scan_offset INTEGER NOT NULL DEFAULT -1, retiring INTEGER NOT NULL DEFAULT 0);
CREATE INDEX segment_bucket ON segments(bucket);
CREATE INDEX segment_expiry ON segments(last_use);
CREATE TABLE blobs(sha256 TEXT PRIMARY KEY, original_relpath TEXT NOT NULL, segment TEXT NOT NULL,
                   frame_start INTEGER NOT NULL, offset INTEGER NOT NULL, length INTEGER NOT NULL,
                   packed_at REAL NOT NULL, legacy_at REAL);
CREATE INDEX blob_location ON blobs(segment,offset);
CREATE INDEX legacy_due ON blobs(legacy_at,sha256) WHERE legacy_at IS NOT NULL;
CREATE TABLE sweep(shard INTEGER PRIMARY KEY, cursor TEXT NOT NULL);
CREATE TABLE migration(id INTEGER PRIMARY KEY CHECK(id=1), shard INTEGER NOT NULL, cursor TEXT NOT NULL,
                       grace REAL NOT NULL);
PRAGMA user_version=1;
"""
_ERRORS = (OSError, ValueError, sqlite3.Error)


class DamagedFrame(ValueError):
    """段中有不可完整校验的记录。"""


def legacy_parts(digest):
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise ValueError("工具结果 SHA-256 无效")
    return (*ROOT, digest[:2], digest + ".json")


def segment_lock(home, wait_check=None):
    return locked_private_directory(home, relative_parts=SEGMENTS, lock_name="writer.lock", wait_check=wait_check)


def legacy_lock(home, shard, wait_check=None):
    return locked_private_directory(home, relative_parts=(*ROOT, ".locks"), lock_name=shard + ".lock",
                                    wait_check=wait_check)


@contextmanager
def _index(home, *, write=False):
    path = home.absolute().joinpath(*SEGMENTS, "index.sqlite3")
    with _projection_directory(path, read_only=True) as (parent, verify):
        _verify_sidefiles(path, transient_unlinked=True)
        if _regular_identity(path, require_owner=True) is None:
            with os.scandir(path.parent if parent is None else parent) as entries:
                if any(_SEGMENT.fullmatch(entry.name) for entry in entries):
                    raise DamagedFrame("工具结果索引缺失，请从段展开并恢复索引")
            if write:
                ensure_private_sqlite_birth(path, parent_fd=parent)
        identity = _regular_identity(path, require_owner=True)
        if identity is None:
            raise FileNotFoundError(path)
        mode = "rw" if write else "ro"
        with closing(sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=1)) as db:
            verify()
            if _regular_identity(path, require_owner=True) != identity:
                raise OSError("工具结果索引已被替换")
            db.row_factory = sqlite3.Row
            if write:
                db.execute(f"PRAGMA journal_size_limit={SQLITE_JOURNAL_SIZE_LIMIT_BYTES}")
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version == 0:
                    with os.scandir(path.parent if parent is None else parent) as entries:
                        if any(_SEGMENT.fullmatch(entry.name) for entry in entries):
                            raise DamagedFrame("工具结果段已有正文但索引未初始化，请从段展开")
                    db.execute("PRAGMA auto_vacuum=INCREMENTAL")
                    db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA + "COMMIT;")
                elif version != 1:
                    raise ValueError("工具结果段索引版本不受支持")
            yield db


def _header(digest, length, now):
    return {"original_relpath": "/".join(legacy_parts(digest)), "sha256": digest, "length": length,
            "packed_at": now}


def _read_header(stream):
    raw = stream.readline(1025)
    if not raw:
        return None
    try:
        hdr = json.loads(raw)
        if not raw.endswith(b"\n") or len(raw) > 1024 or not isinstance(hdr, dict):
            raise ValueError
        if type(hdr["length"]) is not int or hdr["length"] < 0 or type(hdr["packed_at"]) not in (int, float):
            raise ValueError
        if not math.isfinite(hdr["packed_at"]) or hdr != _header(hdr["sha256"], hdr["length"], hdr["packed_at"]):
            raise ValueError
        if hdr["length"] > os.fstat(stream.fileno()).st_size - stream.tell():
            raise ValueError
    except (ValueError, TypeError, KeyError, OverflowError) as exc:
        raise DamagedFrame("工具结果段头或正文长度损坏") from exc
    return hdr


def _segment_parts(name):
    if not isinstance(name, str) or not _SEGMENT.fullmatch(name):
        raise DamagedFrame("工具结果段名无效")
    return (*SEGMENTS, name)


def _open_read(home, parts):
    if os.name != "nt":
        return open_readonly_file_beneath(home, parts)
    path = home.absolute().joinpath(*parts)
    with _portable_read_directory(path) as (_, verify):
        identity = _regular_identity(path)
        if identity is None:
            raise FileNotFoundError(path)
        fd = os.open(path, os.O_RDONLY | os.O_BINARY)
        try:
            info = os.fstat(fd)
            verify()
            if info.st_nlink != 1 or identity != (info.st_dev, info.st_ino) or _regular_identity(path) != identity:
                raise OSError("工具结果正文在打开期间被更改")
            return fd
        except BaseException:
            os.close(fd)
            raise


def _unlink_checked(home, parts, stamp):
    if os.name == "nt":
        path = home.absolute().joinpath(*parts)
        with _portable_read_directory(path) as (_, verify):
            if _stamp(file_identity_snapshot(path)[0]) != stamp:
                raise OSError("工具结果在删除前被更改")
            verify()
            path.unlink()
        return
    parent = open_directory_beneath(home, parts[:-1])
    try:
        if _stamp(os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)) != stamp:
            raise OSError("工具结果在删除前被更改")
        os.unlink(parts[-1], dir_fd=parent)
        os.fsync(parent)
    finally:
        os.close(parent)


def _read_row(home, row):
    with os.fdopen(_open_read(home, _segment_parts(row["segment"])), "rb") as stream:
        stream.seek(row["frame_start"])
        hdr = _read_header(stream)
        if (hdr != _header(row["sha256"], row["length"], row["packed_at"]) or stream.tell() != row["offset"]
                or hdr["original_relpath"] != row["original_relpath"]):
            raise DamagedFrame("工具结果索引与段头不一致")
        data = stream.read(row["length"])
        if len(data) != row["length"] or hashlib.sha256(data).hexdigest() != row["sha256"]:
            raise DamagedFrame("工具结果段正文摘要不一致")
        return data


def read_packed(home, digest):
    try:
        with _index(home) as db:
            row = db.execute("SELECT * FROM blobs WHERE sha256=?", (digest,)).fetchone()
    except FileNotFoundError:
        return None
    if row is None:
        return None
    try:
        return _read_row(home, row)
    except FileNotFoundError as exc:
        raise DamagedFrame("工具结果索引指向缺失的段") from exc


def indexed_or_uncertain(home, digest):
    """已接管的老副本只由迁移器复核后删除；索引异常时保留。"""
    try:
        with _index(home) as db:
            return db.execute("SELECT 1 FROM blobs WHERE sha256=?", (digest,)).fetchone() is not None
    except FileNotFoundError:
        return False
    except _ERRORS:
        return True


def _append(home, db, digest, data, now, bucket, max_bytes, legacy):
    hdr = _header(digest, len(data), now)
    prefix = json.dumps(hdr, separators=(",", ":")).encode("ascii") + b"\n"
    size = len(prefix) + len(data)
    last = db.execute("SELECT segment,end_pos FROM segments WHERE bucket=? AND retiring=0 ORDER BY rowid DESC LIMIT 1",
                      (bucket,)).fetchone()
    # 单条大于上限时独占一段，保持原始正文连续可独立展开。
    # 崩溃可能留下未发表的完整帧或半帧。保留原段供离线恢复，后续写入从独立新段开始。
    fd = None
    if last and last["end_pos"] + size <= max_bytes:
        name = last["segment"]
        parts = _segment_parts(name)
        try:
            read_fd = _open_read(home, parts)
        except FileNotFoundError:
            pass
        else:
            os.close(read_fd)
            fd = open_private_lock_beneath(home, parts)
            if os.fstat(fd).st_size != last["end_pos"]:
                os.close(fd)
                fd = None
    new = fd is None
    if new:
        name = f"{bucket}-{uuid.uuid4().hex}.pack"
        fd = open_private_lock_beneath(home, _segment_parts(name), exclusive=True)
    with os.fdopen(fd, "r+b") as stream:
        start = stream.seek(0, os.SEEK_END)
        stream.write(prefix)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    if new and os.name != "nt":
        parent = open_directory_beneath(home, SEGMENTS)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    with db:
        if new:
            db.execute("INSERT INTO segments(segment,bucket,end_pos,last_use) VALUES(?,?,?,?)",
                       (name, bucket, size, now))
        else:
            db.execute("UPDATE segments SET end_pos=?,last_use=MAX(last_use,?),scan_offset=-1 WHERE segment=?",
                       (start + size, now, name))
        db.execute("INSERT OR REPLACE INTO blobs VALUES(?,?,?,?,?,?,?,?)",
                   (digest, hdr["original_relpath"], name, start, start + len(prefix), len(data), now,
                    now if legacy else None))


def _store(home, db, digest, data, now, bucket, max_bytes, *, legacy):
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("工具结果源文件摘要不一致")
    row = db.execute("SELECT b.* FROM blobs b JOIN segments s USING(segment) WHERE b.sha256=? AND s.retiring=0",
                     (digest,)).fetchone()
    if row is not None:
        try:
            _read_row(home, row)
        except (FileNotFoundError, DamagedFrame):
            pass
        else:
            with db:
                if legacy:
                    if row["legacy_at"] is None:
                        db.execute("UPDATE blobs SET legacy_at=? WHERE sha256=?", (now, digest))
                        db.execute("UPDATE segments SET last_use=MAX(last_use,?),scan_offset=-1 WHERE segment=?",
                                   (now, row["segment"]))
                    return False
                db.execute("UPDATE segments SET last_use=MAX(last_use,?),scan_offset=-1 WHERE segment=?",
                           (now, row["segment"]))
            return False
    _append(home, db, digest, data, now, bucket, max_bytes, legacy)
    return True


def store_under_segment_lock(home, digest, data, *, period, max_bytes):
    now = time.time()
    bucket = cold_segment_bucket(period, now)
    if max_bytes <= 0:
        raise ValueError("段大小应为正数")
    with _index(home, write=True) as db:
        _store(home, db, digest, data, now, bucket, max_bytes, legacy=False)


def pin_prepared(home, digest):
    """已持 runtime 写事务的旧直调方仅续期已发表位置，不反向获取文件锁。"""
    with _index(home, write=True) as db, db:
        changed = db.execute("UPDATE segments SET last_use=MAX(last_use,?),scan_offset=-1 WHERE retiring=0 AND segment="
                             "(SELECT segment FROM blobs WHERE sha256=?)", (time.time(), digest)).rowcount
        if not changed:
            raise ValueError("请先在 runtime 写事务外写入工具结果正文，再登记引用")


def _stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink


class _WriterBusy(TimeoutError):
    """让出前台段写，保留本条游标供下一片继续。"""


@contextmanager
def _try_file_lock(home, parts, busy=BlockingIOError):
    # 和前台/旧版使用同一个永久锁 inode。只把内核实际报告的争用当作忙，
    # 避免线程被抢占或打开锁文件耗时导致把本可处理的条目误报为活跃。
    fd = open_private_lock_beneath(home, parts)
    try:
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            raise busy("工具结果文件锁忙碌") from exc
        yield
    finally:
        os.close(fd)


@contextmanager
def _locked_source(home, digest):
    with (_try_file_lock(home, (*ROOT, ".locks", digest[:2] + ".lock")),
          os.fdopen(_open_read(home, legacy_parts(digest)), "rb") as source):
        if fcntl is not None:
            fcntl.flock(source, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield source


def _discover(home, db, shard, cursor, now, bucket, max_bytes, facts):
    label = f"{shard:02x}"
    try:
        names, cursor, done = directory_page(home, (*ROOT, label), cursor, 1, require_dir_fd=False)
    except OSError:
        facts["skipped"] += 1
        return shard + 1, {}
    for name in names:
        facts["scanned"] += 1
        digest = name.removesuffix(".json")
        if name != digest + ".json" or not digest.startswith(label) or not _DIGEST.fullmatch(digest):
            continue
        try:
            with _locked_source(home, digest) as source:
                data = source.read()
                with _try_file_lock(home, (*SEGMENTS, "writer.lock"), _WriterBusy):
                    fresh = _store(home, db, digest, data, now, bucket, max_bytes, legacy=True)
            facts["packed"] += fresh
        except _WriterBusy:
            raise
        except _ERRORS:
            facts["skipped"] += 1
    return (shard + 1, {}) if done else (shard, cursor)


def _unlink_verified_copy(home, row, source):
    digest = row["sha256"]
    before = _stamp(os.fstat(source.fileno()))
    if hashlib.file_digest(source, "sha256").hexdigest() != digest:
        raise DamagedFrame("老正文摘要不符，保留原件")
    _read_row(home, row)
    if os.name == "nt":
        source.close()
    _unlink_checked(home, legacy_parts(digest), before)
    return before[2]


def _remove_due(home, row):
    with _locked_source(home, row["sha256"]) as source, _try_file_lock(home, (*SEGMENTS, "writer.lock"), _WriterBusy):
        _unlink_verified_copy(home, row, source)


def _expire(home, db, cursor, cutoff, facts):
    # 删除改变目录枚举偏移。发现阶段只追加，删除阶段按已提交的稳定索引键推进。
    row = db.execute("SELECT * FROM blobs WHERE legacy_at<=? AND (legacy_at,sha256)>(?,?) "
                     "ORDER BY legacy_at,sha256 LIMIT 1", (cutoff, cursor.get("at", -1e100),
                                                          cursor.get("digest", ""))).fetchone()
    if row is None:
        return None
    facts["scanned"] += 1
    try:
        _remove_due(home, row)
    except _WriterBusy:
        raise
    except FileNotFoundError:
        # unlink 成功后、清除索引标记前断电，下一轮确认原件已消失即可收尾。
        if os.path.lexists(home.joinpath(*legacy_parts(row["sha256"]))):
            facts["skipped"] += 1
            return {"at": row["legacy_at"], "digest": row["sha256"]}
    except _ERRORS:
        facts["skipped"] += 1
        return {"at": row["legacy_at"], "digest": row["sha256"]}
    else:
        facts["unlinked"] += 1
    with db:
        db.execute("UPDATE blobs SET legacy_at=NULL WHERE sha256=?", (row["sha256"],))
    return {"at": row["legacy_at"], "digest": row["sha256"]}


def compact_legacy_tool_result_blobs_slice(owner_home: Path, *, max_entries: int = 128, max_ms: int = 75,
                                          period: str = "day", max_bytes: int = 50 * 1024 * 1024,
                                          unlink_grace_seconds: float = 7 * 86400, now: float | None = None) -> dict:
    home = Path(owner_home)
    now = time.time() if now is None else float(now)
    bucket = cold_segment_bucket(period, now)
    if max_bytes <= 0 or not math.isfinite(unlink_grace_seconds) or unlink_grace_seconds < 0:
        raise ValueError("请指定正段大小和有限非负冷静期")
    facts = dict(scanned=0, packed=0, unlinked=0, skipped=0, complete=False)
    deadline = time.monotonic() + max_ms / 1000

    def check():
        if time.monotonic() >= deadline:
            raise TimeoutError("工具结果合包切片额度已用完")

    if not home.joinpath(*ROOT).is_dir():
        return {**facts, "complete": True}
    if max_entries <= 0 or max_ms <= 0:
        return facts
    try:
        with locked_private_directory(home, relative_parts=SEGMENTS, lock_name="migration.lock", wait_check=check):
            with segment_lock(home, check), _index(home, write=True) as db:
                with db:
                    db.execute("INSERT INTO migration VALUES(1,0,'{}',?) ON CONFLICT(id) DO UPDATE "
                               "SET grace=excluded.grace WHERE grace!=excluded.grace", (unlink_grace_seconds,))
                row = db.execute("SELECT shard,cursor FROM migration WHERE id=1").fetchone()
            shard, cursor = (row[0], json.loads(row[1])) if row else (0, {})
            with _index(home, write=True) as db:
                while facts["scanned"] < max_entries and time.monotonic() < deadline:
                    try:
                        if shard < 256:
                            shard, cursor = _discover(home, db, shard, cursor, now, bucket, max_bytes, facts)
                        else:
                            cursor = _expire(home, db, cursor, now - unlink_grace_seconds, facts)
                            if cursor is None:
                                shard, cursor = 0, {}
                                facts["complete"] = True
                                break
                    except _WriterBusy:
                        break
                with db:
                    db.execute("UPDATE migration SET shard=?,cursor=? WHERE id=1", (shard, json.dumps(cursor)))
    except TimeoutError:
        pass
    except _ERRORS as exc:
        facts["error"] = {"code": "TOOL_RESULT_PACK_INDEX_UNAVAILABLE", "reason": str(exc),
                          "next_action": "检查段索引及目录权限后重试；需要恢复旧布局时从段展开正文"}
    return facts


def unpack_segments_to_legacy(owner_home: Path, *, since_ts: float | None = None) -> dict:
    home = Path(owner_home)
    if since_ts is not None and not math.isfinite(since_ts):
        raise ValueError("展开起点应为有限时间戳")
    facts = dict(restored=0, existing=0, skipped=0, conflicts=0)
    try:
        directory = (home.joinpath(*SEGMENTS) if os.name == "nt" else open_directory_beneath(home, SEGMENTS))
        if os.name == "nt" and not directory.is_dir():
            return facts
    except FileNotFoundError:
        return facts
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if not _SEGMENT.fullmatch(entry.name):
                    continue
                try:
                    with os.fdopen(_open_read(home, _segment_parts(entry.name)), "rb") as stream:
                        while (hdr := _read_header(stream)) is not None:
                            if since_ts is not None and hdr["packed_at"] < since_ts:
                                stream.seek(hdr["length"], os.SEEK_CUR)
                                continue
                            data = stream.read(hdr["length"])
                            digest = hdr["sha256"]
                            if hashlib.sha256(data).hexdigest() != digest:
                                facts["skipped"] += 1
                                continue
                            parts = tuple(hdr["original_relpath"].split("/"))
                            try:
                                with legacy_lock(home, digest[:2]):
                                    old = read_bytes_beneath(home, parts)
                                    if old is None:
                                        write_bytes_atomic_beneath(home, parts, data)
                                        facts["restored"] += 1
                                    else:
                                        facts["existing" if old == data else "conflicts"] += 1
                            except OSError:
                                facts["skipped"] += 1
                except (OSError, DamagedFrame):
                    facts["skipped"] += 1
    finally:
        if isinstance(directory, int):
            os.close(directory)
    return facts


def legacy_sweep_page(home, shard, budget):
    parts = (*ROOT, f"{shard:02x}")
    if not home.joinpath(*parts).is_dir():
        return []
    with segment_lock(home), _index(home, write=True) as db:
        row = db.execute("SELECT cursor FROM sweep WHERE shard=?", (shard,)).fetchone()
        names, cursor, done = directory_page(home, parts, json.loads(row[0]) if row else {}, budget,
                                             require_dir_fd=False)
        with db:
            if done:
                db.execute("DELETE FROM sweep WHERE shard=?", (shard,))
            else:
                db.execute("INSERT OR REPLACE INTO sweep VALUES(?,?)", (shard, json.dumps(cursor)))
    return [name for name in names if name.startswith(parts[-1]) and name.endswith(".json")
            and _DIGEST.fullmatch(name[:-5])]


def validate_unlink_grace(seconds: float | None) -> None:
    if seconds is not None and (not math.isfinite(seconds) or seconds < 0):
        raise ValueError("工具结果冷静期须为有限非负秒数")


def unlink_expired_legacy(home, digest, cutoff, now, *, unlink_grace_seconds: float | None = None):
    validate_unlink_grace(unlink_grace_seconds)
    # 保留通道也必须遵守迁移冷静期。即使 runtime.db 无引用，尚未合包的旧正文仍可回滚。
    try:
        with os.fdopen(_open_read(home, legacy_parts(digest)), "rb") as stream:
            info = os.fstat(stream.fileno())
            if info.st_mtime >= cutoff:
                return False, 0, info.st_mtime
            if fcntl is not None:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with _try_file_lock(home, (*SEGMENTS, "writer.lock")), _index(home, write=True) as db:
                grace = unlink_grace_seconds
                if grace is None:
                    policy = db.execute("SELECT grace FROM migration WHERE id=1").fetchone()
                    if policy is None:
                        return False, 0, None
                    grace = policy["grace"]
                row = db.execute("SELECT * FROM blobs WHERE sha256=? AND ? - legacy_at >= ?",
                                 (digest, now, grace)).fetchone()
                if row is None:
                    return False, 0, None
                size = _unlink_verified_copy(home, row, stream)
                with db:
                    db.execute("UPDATE blobs SET legacy_at=NULL WHERE sha256=?", (digest,))
                return True, size, None
    except _ERRORS:
        return False, 0, None


def sweep_segment(runtime, home, cutoff, now, budget):
    """按段内偏移分片复核。写入、复用和引用登记会使正在扫描的段从头复查。"""
    if budget <= 0 or runtime.in_transaction or not home.joinpath(*SEGMENTS, "index.sqlite3").is_file():
        return 0, 0, 0
    with segment_lock(home), _index(home, write=True) as db:
        candidate = db.execute("SELECT * FROM segments WHERE last_use<? ORDER BY last_use LIMIT 1",
                               (cutoff,)).fetchone()
        if not candidate:
            return 0, 0, 0
        name = candidate["segment"]
        if candidate["retiring"]:
            return _retire_segment(home, db, candidate, now, budget)
        rows = db.execute("SELECT sha256,offset,legacy_at FROM blobs WHERE segment=? AND offset>? "
                          "ORDER BY offset LIMIT ?", (name, candidate["scan_offset"], min(400, budget))).fetchall()
        if rows:
            refs = tuple("sha256:" + row["sha256"] for row in rows)
            slots = ",".join("?" for _ in refs)
            live = (any(row["legacy_at"] is not None and os.path.lexists(home.joinpath(*legacy_parts(row["sha256"])))
                        for row in rows)
                    or runtime.execute(f"SELECT 1 FROM tool_operation_result_blobs WHERE blob_ref IN ({slots}) LIMIT 1",
                                       refs).fetchone()
                    or runtime.execute(f"SELECT 1 FROM tool_operation_result_blob_orphans WHERE blob_ref IN ({slots}) "
                                       "AND orphaned_at>=? LIMIT 1", (*refs, cutoff)).fetchone())
            with db:
                # 兼容旧事务里的 pin_prepared。复用若先提交，此处条件失败，不能覆盖其续期。
                db.execute("UPDATE segments SET last_use=?,scan_offset=? WHERE segment=? AND last_use=? "
                           "AND scan_offset=?", (now if live else candidate["last_use"], -1 if live else rows[-1]["offset"],
                                                name, candidate["last_use"], candidate["scan_offset"]))
            return len(rows), 0, 0
        return _retire_segment(home, db, candidate, now, budget)


def _retire_segment(home, db, candidate, now, budget):
    name = candidate["segment"]
    parts = _segment_parts(name)
    if not candidate["retiring"]:
        with db:
            claimed = db.execute("UPDATE segments SET retiring=1 WHERE segment=? AND last_use=? AND scan_offset=?",
                                 (name, candidate["last_use"], candidate["scan_offset"])).rowcount
            if not claimed:
                return 0, 0, 0
    # 退役意图先提交；前台复用会写新段。文件 I/O 在事务外，异常退出可从意图重试。
    try:
        with os.fdopen(_open_read(home, parts), "rb") as stream:
            info = os.fstat(stream.fileno())
        if info.st_size != candidate["end_pos"]:
            with db:
                db.execute("UPDATE segments SET retiring=0,scan_offset=-1,last_use=? WHERE segment=?",
                           (now, name))
            return 1, 0, 0
        _unlink_checked(home, parts, _stamp(info))
        size = info.st_size
    except FileNotFoundError:
        size = 0
    with db:
        count = db.execute("DELETE FROM blobs WHERE rowid IN (SELECT rowid FROM blobs WHERE segment=? LIMIT ?)",
                           (name, budget)).rowcount
        if not db.execute("SELECT 1 FROM blobs WHERE segment=? LIMIT 1", (name,)).fetchone():
            db.execute("DELETE FROM segments WHERE segment=?", (name,))
    db.execute("PRAGMA incremental_vacuum(8)")
    return max(1, count), int(size > 0), size
