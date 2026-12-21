"""Private, incremental SQLite container for one immutable memory-migration backup.

One row names each relative member; content is stored in offset-keyed chunks. A file is
sealed only after a separate source/archive read compares the namespace, size and SHA-256
of *every* member. Work state lives inside the temporary archive, not in per-member files.
"""
from __future__ import annotations

import contextlib
import ctypes
import errno
import hashlib
import json
import os
import sqlite3
import stat
import sys
import threading

from ..common.bounded_walk import directory_page
from ..common.nofollow_fs import open_directory_beneath, open_readonly_file_beneath
from ..io.sqlite_pool import open_budgeted_sqlite

ROOT = ("system", "backups", "memory-migration")

# 归档读写的一次数据块大小；仍受本轮实际剩余字节与墙钟预算限制。
MIGRATION_BACKUP_CHUNK_BYTES = 128 * 1024
FORMAT = "memory-migration-pack.v1"


# Only the SHA states for an unfinished big member are volatile. Restart re-verifies
# that member from byte zero; previously verified members are durable in the archive.
class _HashLocal(threading.local):
    """Each thread starts with its own empty map of running page hashes."""

    def __init__(self):
        self.state = {}


_hash_local = _HashLocal()


def require(condition):
    if not condition:
        raise ValueError("MEMORY_MIGRATION_BACKUP_UNVERIFIED")


def parts(name):
    if name == "":
        return ()
    values = tuple(name.split("/"))
    require(all(p not in ("", ".", "..") and "\\" not in p and "\0" not in p for p in values))
    return values


@contextlib.contextmanager
def directory(root, rel):
    fd = open_directory_beneath(root, tuple(rel), require_dir_fd=True)
    try:
        checked(os.fstat(fd))
        yield fd
    finally:
        os.close(fd)


def checked(info, *, private=False):
    require(info is not None)
    is_dir = stat.S_ISDIR(info.st_mode)
    require(info.st_uid == os.geteuid() and not info.st_mode & 0o022)
    require(is_dir or stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    if private:
        require(not is_dir and stat.S_IMODE(info.st_mode) == 0o600)
    return info


def stamp(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def leaf(root, rel):
    with directory(root, rel[:-1]) as fd:
        return checked(os.stat(rel[-1], dir_fd=fd, follow_symlinks=False))


@contextlib.contextmanager
def source(root, rel):
    fd = open_readonly_file_beneath(root, tuple(rel))
    with os.fdopen(fd, "rb") as handle:
        checked(os.fstat(fd))
        yield handle


def renamed(fd, origin, dest):
    # POSIX rename can silently overwrite another entry. Refuse on platforms that
    # don't implement an exclusive directory rename, including offline recovery.
    api, flag = {"darwin": ("renameatx_np", 4), "linux": ("renameat2", 1)}.get(sys.platform, ("", 0))
    move = getattr(ctypes.CDLL(None, use_errno=True), api, None) if api else None  # absent: a libc without renameatx_np/renameat2 has no exclusive rename; refused below
    if move is None:
        raise OSError(errno.ENOTSUP, "exclusive rename unavailable")
    move.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    move.restype = ctypes.c_int
    if move(fd, os.fsencode(origin), fd, os.fsencode(dest), flag):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
    os.fsync(fd)


def get(db, key):
    row = db.execute("SELECT val FROM meta WHERE key=?", (key,)).fetchone()
    require(row is not None)
    return json.loads(row[0])


def put(db, key, value):
    db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, json.dumps(value, separators=(",", ":"))))


@contextlib.contextmanager
def database(root, name, *, writable=False, create=False):
    # The archive's parent is host-owned and not writable by any other principal.
    # Never open an unbound/shared leaf (including a SQLite recovery sidecar).
    with directory(root, ROOT) as fd:
        path = root.joinpath(*ROOT, name)
        parent = checked(os.fstat(fd))
        require(os.path.samestat(parent, path.parent.stat(follow_symlinks=False)))
        before: os.stat_result

        def prepare_file():
            # 普查实测直连占用额度时仍创建 stage；由预算入口准入后再做原文件检查及创建。
            nonlocal before
            if create:
                new = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=fd)
                os.close(new)
            before = checked(os.stat(name, dir_fd=fd, follow_symlinks=False), private=True)
            for suffix in ("-journal", "-wal", "-shm"):
                try:
                    extra = os.stat(name + suffix, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:  # absent: no -journal/-wal/-shm beside this database
                    continue
                require(writable and suffix == "-journal")
                checked(extra, private=True)

        uri = path.as_uri() + ("?mode=rw" if writable else "?mode=ro&immutable=1")
        with contextlib.closing(open_budgeted_sqlite(path, uri, uri=True, timeout=0, before_connect=prepare_file)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            require(os.path.samestat(before, os.stat(name, dir_fd=fd, follow_symlinks=False)))
            if writable:
                require(db.execute("PRAGMA journal_mode").fetchone() == ("delete",))
                db.execute("PRAGMA synchronous=FULL")
            else:
                db.execute("PRAGMA query_only=ON")
            db.row_factory = sqlite3.Row
            with db:
                yield db
            require(os.path.samestat(before, os.stat(name, dir_fd=fd, follow_symlinks=False)))


def _member(db, name, parent, info):
    kind = "d" if stat.S_ISDIR(info.st_mode) else "f"
    db.execute("INSERT INTO members(path,parent,kind,stamp) VALUES(?,?,?,?)",
               (name, parent, kind, json.dumps(stamp(info))))


def init(db, authority, info, token):
    db.execute("CREATE TABLE meta(key TEXT PRIMARY KEY,val TEXT NOT NULL)")
    db.execute("CREATE TABLE members(id INTEGER PRIMARY KEY,path TEXT NOT NULL UNIQUE,parent INTEGER NOT NULL,"
               "kind TEXT NOT NULL,stamp TEXT NOT NULL,sha TEXT)")
    db.execute("CREATE INDEX scan_kind ON members(kind,id)")
    db.execute("CREATE INDEX children ON members(parent)")
    db.execute("CREATE TABLE chunks(member INTEGER,off INTEGER,data BLOB NOT NULL,PRIMARY KEY(member,off)) WITHOUT ROWID")
    put(db, "format", FORMAT)
    put(db, "authority", authority)
    put(db, "token", token)
    put(db, "work", {"phase": "scan", "id": 1})
    _member(db, "", 0, info)


def _dir_page(db, root, run, state, row, budget, verify):
    rel = ROOT + (run,) + parts(row["path"])
    expected = json.loads(row["stamp"])
    require(stamp(leaf(root, rel)) == expected)
    names, cursor, done = directory_page(root, rel, state.get("cursor", {}), min(16, budget.max_entries-budget.entries))
    require(cursor.get("last_scanned", len(names)) == len(names))
    with directory(root, rel) as fd:
        require(stamp(os.fstat(fd)) == expected)
        for name in names:
            info = checked(os.stat(name, dir_fd=fd, follow_symlinks=False))
            path = row["path"] + "/" + name if row["path"] else name
            if verify:
                existing = db.execute("SELECT stamp FROM members WHERE path=? AND parent=?", (path, row["id"])).fetchone()
                require(existing is not None and json.loads(existing[0]) == stamp(info))
            else:
                _member(db, path, row["id"], info)
        require(stamp(os.fstat(fd)) == expected)
    count = state.get("count", 0) + len(names)
    budget.charge(entries=max(1, len(names)))
    if done:
        if verify:
            require(count == db.execute("SELECT count(*) FROM members WHERE parent=?", (row["id"],)).fetchone()[0])
        state.update(id=row["id"]+1, cursor={}, count=0)
    else:
        state.update(cursor=cursor, count=count)


def _file_page(db, root, run, state, row, budget, verify, token):
    fid, off = row["id"], state.get("off", 0)
    sig = json.loads(row["stamp"])
    length = sig[2]
    key = str(root), run, token, fid
    if verify:
        _hash_page = _hash_local.state
        if key not in _hash_page or _hash_page[key][0] != off:
            off = 0
            _hash_page.clear()
            _hash_page[key] = (off, hashlib.sha256(), hashlib.sha256())
        _, original, packed = _hash_page[key]
    available = budget.max_bytes-budget.size
    with source(root, ROOT + (run,) + parts(row["path"])) as handle:
        require(stamp(os.fstat(handle.fileno())) == sig)
        handle.seek(off)
        if verify:
            # Source reads and archive reads share the byte budget. Stored chunk
            # boundaries need not coincide with the next runtime's configured slice.
            if available < 2 and off < length:
                budget.charge(size=available)
                return
            n = min(MIGRATION_BACKUP_CHUNK_BYTES, available//2, length-off)
            if n:
                blob = _piece(db, fid, off, n, length)
                n = len(blob)
                data = handle.read(n)
                require(blob == data)
                original.update(data)
                packed.update(blob)
            off += n
            _hash_page[key] = (off, original, packed)
            if off == length:
                require(original.digest() == packed.digest())
                if not length:
                    require(db.execute("SELECT 1 FROM chunks WHERE member=? LIMIT 1", (fid,)).fetchone() is None)
                db.execute("UPDATE members SET sha=? WHERE id=?", (original.hexdigest(), fid))
                _hash_page.pop(key, None)
        else:
            n = min(MIGRATION_BACKUP_CHUNK_BYTES, available, length-off)
            data = handle.read(n)
            require(len(data) == n)
            if n:
                db.execute("INSERT INTO chunks VALUES(?,?,?)", (fid, off, data))
            off += n
        require(stamp(os.fstat(handle.fileno())) == sig)
    budget.charge(entries=1, size=n*(2 if verify else 1))
    state.update(off=0 if off == length else off, id=fid+1 if off == length else fid)


def build(db, root, run, token, budget):
    require(get(db, "format") == FORMAT and get(db, "token") == token)
    state = get(db, "work")
    phases = ("scan", "copy", "list", "verify", "sealed")
    while not budget.exhausted() and state["phase"] != "sealed":
        phase = state["phase"]
        require(phase in phases)
        is_dir = phase in ("scan", "list")
        row = db.execute("SELECT * FROM members WHERE kind=? AND id>=? ORDER BY id LIMIT 1",
                         ("d" if is_dir else "f", state["id"])).fetchone()
        if row is None:
            state = {"phase": phases[phases.index(phase)+1], "id": 1}
        elif is_dir:
            _dir_page(db, root, run, state, row, budget, phase == "list")
        else:
            _file_page(db, root, run, state, row, budget, phase == "verify", token)
    put(db, "work", state)
    return state["phase"] == "sealed"


def retire(db, root, aside, start, budget):
    """Only unlink members already proved in the sealed archive; no recursive deletion."""
    highest = db.execute("SELECT max(id) FROM members").fetchone()[0]
    position = highest if start is None else min(start, highest)
    while position and not budget.exhausted():
        row = db.execute("SELECT * FROM members WHERE id<=? ORDER BY id DESC LIMIT 1", (position,)).fetchone()
        require(row is not None)
        rel = ROOT + (aside,) + parts(row["path"])
        try:
            with directory(root, rel[:-1]) as fd:
                try:
                    info = checked(os.stat(rel[-1], dir_fd=fd, follow_symlinks=False))
                except FileNotFoundError:  # absent: a previous page unlinked this member before its cursor was saved
                    pass  # a previous page can have completed the unlink before its cursor was saved
                else:
                    saved = json.loads(row["stamp"])
                    if row["kind"] == "d":
                        require(stat.S_ISDIR(info.st_mode) and stamp(info)[:2] == saved[:2])
                        os.rmdir(rel[-1], dir_fd=fd)  # retains all unexpected, unverified entries
                    else:
                        require(row["sha"] and stamp(info) == saved)
                        os.unlink(rel[-1], dir_fd=fd)
        except FileNotFoundError:  # absent: a previous page already retired this whole parent
            pass  # the preceding page may already have retired this whole parent
        position = row["id"]-1
        budget.charge(entries=1)
    return position


def _piece(db, member, offset, limit, total):
    hit = db.execute("SELECT off,length(data) FROM chunks WHERE member=? AND off<=? ORDER BY off DESC LIMIT 1",
                     (member, offset)).fetchone()
    require(hit is not None and 0 <= hit[0] <= offset < hit[0]+hit[1] <= total)
    edge = hit[0]+hit[1]
    following = db.execute("SELECT off FROM chunks WHERE member=? AND off>? ORDER BY off LIMIT 1",
                           (member, hit[0])).fetchone()
    require(following is None and edge == total or following is not None and following[0] == edge)
    length = min(limit, edge-offset)
    data = db.execute("SELECT substr(data,?,?) FROM chunks WHERE member=? AND off=?",
                      (offset-hit[0]+1, length, member, hit[0])).fetchone()[0]
    require(data and len(data) == length)
    return data


def verify_existing(prior, fresh, state, budget):
    """Adopt an older sealed archive only if its complete namespace and bytes equal this freshly verified source."""
    for db in (prior, fresh):
        require(get(db, "format") == FORMAT and get(db, "work")["phase"] == "sealed")
    original, candidate = (get(db, "authority") for db in (prior, fresh))
    require(all(original[key] == candidate[key] for key in ("owner", "origin", "run")))
    # Walk both UNIQUE path indexes together: no cardinality scan, and no missing or extra entry.
    while not budget.exhausted():
        floor, offset = state.get("floor", ""), state.get("offset", 0)
        rows = [db.execute("SELECT * FROM members WHERE path>=? ORDER BY path LIMIT 1", (floor,)).fetchone()
                for db in (prior, fresh)]
        if any(row is None for row in rows):
            require(all(row is None for row in rows))
            return True
        a, b = rows
        require(a["path"] == b["path"] and a["kind"] == b["kind"] and a["sha"] == b["sha"])
        parts(a["path"])
        size, read = 0, 0
        if a["kind"] == "f":
            size = json.loads(a["stamp"])[2]
            require(size == json.loads(b["stamp"])[2] and isinstance(a["sha"], str) and 0 <= offset <= size)
            if offset < size:
                n = min(MIGRATION_BACKUP_CHUNK_BYTES, size-offset, (budget.max_bytes-budget.size)//2)
                if n == 0:
                    budget.charge(size=1)
                    return False
                x, y = (_piece(db, row["id"], offset, n, size) for db, row in zip((prior, fresh), rows, strict=True))
                read = min(len(x), len(y))
                require(x[:read] == y[:read])
                offset += read
            if not size:
                require(prior.execute("SELECT 1 FROM chunks WHERE member=? LIMIT 1", (a["id"],)).fetchone() is None)
        else:
            require(a["kind"] == "d")
        budget.charge(entries=1, size=0 if not read else len(x)+len(y))
        state.update(floor=a["path"] if offset < size else a["path"]+"\0", offset=offset if offset < size else 0)
    return False
