"""仅供离线封口回导：主库换件和运行库见证不跨库提交，靠完整意图和后像续做。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import uuid
from contextlib import closing

from ..common.strict_json import load_strict_json
from ..io.sqlite_pool import open_budgeted_sqlite
from ..runtime_db.storage_generation import EXPORT_TOKEN_KEY, storage_headers
from . import owner_state as state

_PENDING = "owner_state_export_rebind.v1"


def _check(ok):
    if not ok:
        raise state.OwnerStateError("OWNER_STATE_EXPORT_BINDING_CHANGED")


def _grant_id(spec):
    # 临时名、权限和摘要均由本次冻结清单独立复算，不能由数据库里的一段路径授权。
    grants = [(g.domain.name, g.domain.layout_version, g.rev, g.targets,
               [(s.pattern, s.sqlite, s.writer_lock) for s in g.domain.sources],
               [p.binding() for p in g.retire_proofs]) for g in spec.grants]
    if spec.file_domains:
        grants.append(("fr_export_all.v1", spec.file_domains))
    return hashlib.sha256(json.dumps([spec.epoch, grants]).encode()).hexdigest()


def _private(info):
    _check(stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600
           and info.st_uid == os.geteuid() and info.st_nlink == 1)


def _stat(owner, name):
    owner.check()
    info = os.stat(name, dir_fd=owner.parent_fd, follow_symlinks=False)
    _private(info)
    return info


def _drained(owner, name):
    for suffix in ("-journal", "-wal", "-shm"):
        try:
            os.stat(name + suffix, dir_fd=owner.parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        raise state.OwnerStateError("OWNER_STATE_EXPORT_SQLITE_NOT_DRAINED")


def _stamp(owner, name, *, sync=False):
    # 此时车道和所有 SQLite 句柄都已关闭，不能在 SQLite 租约内另开/关相同 inode。
    before = _stat(owner, name)
    _drained(owner, name)
    digest = hashlib.sha256()
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
    with os.fdopen(os.open(name, flags, dir_fd=owner.parent_fd), "rb") as src:
        _check(os.fstat(src.fileno()) == before)
        while block := src.read(1024 * 1024):
            digest.update(block)
        if sync:
            os.fsync(src.fileno())
    after = _stat(owner, name)
    _drained(owner, name)
    _check((before.st_size, before.st_mtime_ns, before.st_ctime_ns, state._identity(before))
           == (after.st_size, after.st_mtime_ns, after.st_ctime_ns, state._identity(after)))
    return [*state._identity(after), after.st_size, after.st_mtime_ns, digest.hexdigest()]


def _epoch(original, stamp):
    logical, _dev, _ino = original.rsplit(":", 2)
    return f"{logical}:{stamp[0]}:{stamp[1]}"


def _temp(token, nonce):
    return ".export-owner-" + hashlib.sha256((token + nonce).encode()).hexdigest()


def _valid_stamp(value):
    return (type(value) is list and len(value) == 5 and all(type(n) is int for n in value[:4])
            and value[2] > 0 and type(value[4]) is str and re.fullmatch("[0-9a-f]{64}", value[4]))


def _pending(db, owner, spec):
    rows = dict(db.execute("SELECT key,value FROM metadata WHERE key IN (?,?,?,?)",
                           (_PENDING, state._WITNESS, state._PREPARE, EXPORT_TOKEN_KEY)))
    if _PENDING not in rows:
        return None
    data = load_strict_json(rows[_PENDING])
    token = rows.get(EXPORT_TOKEN_KEY)
    _check(type(data) is dict and data.keys() == {
        "old", "grant", "prior", "token", "nonce", "name", "source", "candidate"})
    _check(type(token) is str and re.fullmatch("[0-9a-f]{64}", token) and token == data["token"]
           and state._PREPARE not in rows and storage_headers(db) == (data["prior"], True)
           and rows.get(state._WITNESS) == spec.epoch == data["old"]
           and re.fullmatch(owner.key + r":[0-9a-f]{32}:[0-9]+:[0-9]+", spec.epoch)
           and data["grant"] == _grant_id(spec)
           and type(data["nonce"]) is str and re.fullmatch("[0-9a-f]{32}", data["nonce"])
           and data["name"] == _temp(token, data["nonce"])
           and _valid_stamp(data["source"]) and _epoch(spec.epoch, data["source"]) == spec.epoch)
    candidate = data["candidate"]
    _check(candidate is None or (_valid_stamp(candidate) and candidate[0] == data["source"][0]
                                 and candidate[1] != data["source"][1]))
    return data


def export_ticket(db, owner, spec):
    pending = _pending(db, owner, spec)
    if pending:
        candidate = pending["candidate"]
        if candidate and _stamp(owner, state._FILE) == candidate:
            # 仅原始清单+原始令牌+已登记的完整后像可走换件续做。此处不提交见证；
            # 仍须全量核对副本头、域水位、原始清单令牌、导出回执和磁盘旧件。
            return state._Ticket(_epoch(spec.epoch, candidate), True)
    ticket = state._ticket(db, owner)
    _check(ticket and ticket.published)
    return ticket


def check_receipt(db, ticket, spec, phase):
    if ticket.epoch == spec.epoch:
        return None
    _check(phase == "exported" and db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='export_binding'").fetchone())
    rows = db.execute("SELECT original,current,grant_id,batch FROM export_binding").fetchall()
    _check(len(rows) == 1 and rows[0][:3] == (spec.epoch, ticket.epoch, _grant_id(spec)))
    return rows[0][3]


def _record(owner, spec, previous, data):
    with state._runtime(owner) as db:
        _check(_pending(db, owner, spec) == previous)
        _check(state._ticket(db, owner) == state._Ticket(spec.epoch, True))
        db.execute("INSERT INTO metadata VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (_PENDING, json.dumps(data, sort_keys=True)))
        _check(_pending(db, owner, spec) == data)


def _backup(owner, spec, data):
    """以前退回时留下的记录按代号认，代号里有库文件的编号；文件系统会把用过的编号再发出来，撞上就返回 None，换一个文件。"""
    from .fr_export_state import has_rows

    name = data["name"]
    path = owner.path.with_name(name)
    _drained(owner, name)
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with os.fdopen(os.open(name, flags, 0o600, dir_fd=owner.parent_fd), "wb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        born = os.fstat(stream.fileno())
        _private(born)
    identity = state._identity(born)
    new = _epoch(spec.epoch, identity)

    def check_birth():
        _check(state._identity(_stat(owner, name)) == identity)
        _drained(owner, name)

    ticket = state._Ticket(spec.epoch, True)
    with state._state(owner, ticket) as (src, _):
        if has_rows(src) and src.execute("SELECT 1 FROM fr_namespace WHERE epoch=?", (new,)).fetchone():
            return None
    with state._state(owner, ticket) as (src, _), closing(open_budgeted_sqlite(
            path, path.as_uri() + "?mode=rw", uri=True, before_connect=check_birth)) as dest:
        src.backup(dest)
        dest.execute("PRAGMA trusted_schema=OFF")
        state._configure(dest, False)
        dest.execute("BEGIN IMMEDIATE")
        _check(dest.execute("UPDATE owner_header SET epoch=? WHERE id=1 AND epoch=?",
                            (new, spec.epoch)).rowcount == 1)
        _check(dest.execute("UPDATE meta SET epoch=? WHERE state='exported' AND epoch=?",
                            (new, spec.epoch)).rowcount == len(spec.grants))
        _check(dest.execute("SELECT COUNT(*) FROM meta").fetchone() == (len(spec.grants),))
        dest.execute("CREATE TABLE IF NOT EXISTS export_binding(original TEXT, current TEXT, grant_id TEXT, batch TEXT)")
        dest.execute("DELETE FROM export_binding")
        dest.execute("INSERT INTO export_binding VALUES(?,?,?,?)",
                     (spec.epoch, new, data["grant"], data["token"]))
        dest.commit()
        _check(dest.execute("PRAGMA quick_check").fetchall() == [("ok",)]
               and dest.execute("PRAGMA foreign_key_check").fetchone() is None
               and dest.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0)
    stamp = _stamp(owner, name, sync=True)
    _check(stamp[:2] == list(identity))
    os.fsync(owner.parent_fd)
    return stamp


def _install(owner, data):
    _check(_stamp(owner, data["name"]) == data["candidate"])
    _check(_stamp(owner, state._FILE) == data["source"])
    os.replace(data["name"], state._FILE, src_dir_fd=owner.parent_fd, dst_dir_fd=owner.parent_fd)


def _commit(owner, spec, data):
    os.fsync(owner.parent_fd)
    _check(_stamp(owner, state._FILE) == data["candidate"])
    _check(not os.path.lexists(owner.path.with_name(data["name"])))
    new = _epoch(spec.epoch, data["candidate"])
    with state._runtime(owner) as db:
        _check(_pending(db, owner, spec) == data)
        _check(db.execute("UPDATE metadata SET value=? WHERE key=? AND value=?",
                          (new, state._WITNESS, spec.epoch)).rowcount == 1)
        _check(db.execute("DELETE FROM metadata WHERE key=? AND value=?",
                          (_PENDING, json.dumps(data, sort_keys=True))).rowcount == 1)
        _check(state._ticket(db, owner) == state._Ticket(new, True))


def rotate(owner, ticket, spec, prior, token, fence):
    with state._runtime(owner) as db:
        data = _pending(db, owner, spec)
        if data is None and ticket.epoch != spec.epoch:
            # 上一轮已经提交见证。本轮已经独立复核了回执和整户清单。
            _check(state._ticket(db, owner) == ticket)
            return
        _check(storage_headers(db) == (prior, True))
        _check(tuple(db.execute("SELECT value FROM metadata WHERE key=?", (EXPORT_TOKEN_KEY,)).fetchone()) == (token,))
    if data is None or data["candidate"] is None:
        source = _stamp(owner, state._FILE)
        _check(data is None or data["source"] == source)
        candidate, taken = None, []
        while candidate is None:
            # 出生与登记之间若中断，旧名下的件不能按名字认领或清理。换独立新名重做。
            nonce = uuid.uuid4().hex
            intent = dict(old=spec.epoch, grant=_grant_id(spec), prior=prior, token=token, nonce=nonce,
                          name=_temp(token, nonce), source=source, candidate=None)
            _record(owner, spec, data, intent)
            data, candidate = intent, _backup(owner, spec, intent)
            taken.append(intent["name"])  # 没用上的先留着占住编号，下一个文件就不会再拿到它
        data = dict(intent, candidate=candidate)
        _record(owner, spec, intent, data)
        for name in taken[:-1]:
            os.unlink(name, dir_fd=owner.parent_fd)
    fence.check()
    if ticket.epoch == spec.epoch:
        _install(owner, data)
    _commit(owner, spec, data)
