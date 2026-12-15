"""已封口的小域回导。未接真实域、服务或安装器。

发布方必须冻结写者并交付完整清单；车道、版本和旁锁都不能代替该前提。
先在户库记录计划，再在运行库绑定令牌；仅全员验证后消费令牌并复原代际。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass
from itertools import chain
from pathlib import Path

from ..common.json_io import locked_json_path
from ..io.readonly_sqlite import _projection_directory, _regular_file_stat
from ..io.sqlite_scope import sqlite_owner_lane
from ..runtime_db.schema import runtime_db_path
from ..runtime_db.storage_generation import (
    EXPORT_TOKEN_KEY,
    restore_storage_generation,
    storage_headers,
)
from . import owner_state as state
from .owner_state import Domain, OwnerStateError, Row, canonical_digest


@dataclass(frozen=True)
class Grant:
    """冻结清单的域版号及本次允许落回的旧路径（含未结项）。"""
    domain: Domain
    rev: int
    targets: tuple[str, ...]


@dataclass(frozen=True)
class OwnerExport:
    root: Path
    epoch: str
    grants: tuple[Grant, ...]


@dataclass(frozen=True)
class _File:
    name: str
    payload: bytes
    sqlite: bool
    lock_id: tuple[int, int]
    sha: str


@dataclass(frozen=True)
class _Plan:
    grant: Grant
    digest: tuple[int, str]
    files: tuple[_File, ...]
    retained: dict


def _require(ok, why):
    if not ok:
        raise OwnerStateError("OWNER_STATE_EXPORT_" + why)


@contextmanager
def _scratch(item):
    if not item.sqlite:
        yield item.payload
        return
    # 仅接收完整、独立、无需 WAL 的旧库页像，不回放日志或执行导出器提供的 SQL。
    _require(item.payload[:16] == b"SQLite format 3\x00" and item.payload[18:20] == b"\x01\x01", "SQLITE_FORMAT")
    with closing(sqlite3.connect(":memory:")) as db:
        db.deserialize(item.payload)
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        _require(db.execute("PRAGMA quick_check").fetchall() == [("ok",)]
                 and db.execute("PRAGMA foreign_key_check").fetchone() is None, "SQLITE_CHECK")
        yield db


def _lock_id(path):
    lock = _regular_file_stat(path.with_name(path.name + ".lock"), require_owner=True)
    _require(lock and stat.S_IMODE(lock.st_mode) == 0o600, "SIDECAR_REQUIRED")
    return state._identity(lock)


def _check_db(path):
    _require(not any(os.path.lexists(f"{path}{ext}") for ext in ("-wal", "-shm", "-journal")), "SQLITE_NOT_DRAINED")


def _encode(root, grant, rows, retained):
    domain = grant.domain
    _require(domain.export_live is not None, "LIVE_HOOK_REQUIRED")
    allowed = state._names(root, domain)
    names = set(grant.targets)
    _require(names and len(names) == len(grant.targets) and retained.keys() <= names <= allowed.keys(),
             "TARGET_SET")
    remaining = state._OWNER_STATE_MAX_BYTES
    files, imported = [], []
    for name, payload in chain(domain.exporter(rows), domain.export_live(rows)):
        _require(name in names and isinstance(payload, bytes), "TARGET_UNAPPROVED")
        names.remove(name)
        remaining -= len(payload)
        _require(remaining >= 0, "BYTE_LIMIT")
        path = root / name
        with _projection_directory(path, read_only=True):
            if allowed[name]:
                _check_db(path)
            item = _File(name, payload, allowed[name], _lock_id(path), hashlib.sha256(payload).hexdigest())
        with _scratch(item) as scratch:
            batch = state._checked_rows(domain.importer(name, scratch), state._OWNER_STATE_MAX_ROWS - len(imported))
            _require(domain.verifier(name, scratch) == canonical_digest(batch), "SOURCE_VERIFY")
            imported.extend(batch)
        files.append(item)
    _require(not names, "TARGET_MISSING")
    digest = canonical_digest(rows)
    _require(canonical_digest(state._checked_rows(imported)) == digest, "DIGEST_MISMATCH")
    return _Plan(grant, digest, tuple(files), retained)


def _waterline(db, ticket, grants):
    names = {g.domain.name for g in grants}
    _require(names and len(names) == len(grants)
             and names == {r[0] for r in db.execute("SELECT domain FROM meta")}, "INCOMPLETE_DOMAINS")
    statuses = [state._status(db, grant.domain, ticket) for grant in grants]
    phase = statuses[0].state
    shift = {"imported": 0, "exporting": 1, "exported": 2}.get(phase)
    _require(shift is not None and all(s.state == phase and type(g.rev) is int and g.rev > 0
                                      and s.rev == g.rev + shift for g, s in zip(grants, statuses)), "STALE_WATERLINE")
    return phase


def _retained(db, domain, phase):
    sources = {}
    for name, *stamp, status in db.execute(
            "SELECT source,dev,ino,size,mtime_ns,sha256,phase FROM domain_sources WHERE domain=?", (domain.name,)):
        _require(status == ("exported" if phase == "exported" else "retained"), "SOURCE_UNCERTAIN")
        sources[name] = tuple(stamp)
    _require(sources, "SOURCE_UNCERTAIN")
    return sources


def _header(owner, ticket, *, claim=None):
    with state._runtime(owner) as db:
        _require(state._ticket(db, owner) == ticket, "WITNESS_CHANGED")
        prior, raised = storage_headers(db)
        marker = db.execute("SELECT value FROM metadata WHERE key=?", (EXPORT_TOKEN_KEY,)).fetchone()
        marker = tuple(marker) if marker is not None else None
        if claim is not None:
            _require(raised and prior == claim[0] and marker in (None, (claim[1],)), "HEADER_CHANGED")
            if marker is None:
                db.execute("INSERT INTO metadata VALUES (?,?)", (EXPORT_TOKEN_KEY, claim[1]))
        return prior, raised, marker


def _plans(owner, ticket, spec, prior):
    inputs = []
    with state._state(owner, ticket) as (db, _):
        phase = _waterline(db, ticket, spec.grants)
        for grant in spec.grants:
            rows = state._checked_rows(Row(*r) for r in db.execute(
                f"SELECT key,revision,value FROM {grant.domain.name}_rows ORDER BY key"))
            inputs.append((grant, rows, _retained(db, grant.domain, phase)))
    plans, used = [], set()
    for grant, rows, retained in inputs:
        plan = _encode(spec.root, grant, rows, retained)
        for item in plan.files:
            _require(item.lock_id not in used, "OVERLAPPING_TARGETS")
            used.add(item.lock_id)
        if phase == "imported":
            _require(state._snapshots(spec.root, grant.domain, check_only=True) == retained, "SOURCE_CHANGED")
        plans.append(plan)
    vector = [(p.grant.domain.name, p.grant.domain.layout_version, p.grant.rev, p.digest,
               [(f.name, f.sqlite, f.lock_id, f.sha) for f in p.files]) for p in plans]
    token = hashlib.sha256(json.dumps((ticket.epoch, prior, vector), sort_keys=True).encode()).hexdigest()
    return phase, plans, token


def _intent(owner, ticket, spec, plans, token, phase):
    with state._state(owner, ticket, write=True) as (db, _):
        _require(_waterline(db, ticket, spec.grants) == phase, "STALE_WATERLINE")
        if phase == "imported":
            db.execute("""CREATE TABLE IF NOT EXISTS export_targets(
                domain TEXT REFERENCES meta(domain),source TEXT,token TEXT NOT NULL,sha256 TEXT NOT NULL,
                candidate TEXT,PRIMARY KEY(domain,source)) WITHOUT ROWID""")
            for plan in plans:
                grant = plan.grant
                db.executemany("INSERT INTO export_targets VALUES(?,?,?,?,NULL)",
                               ((grant.domain.name, f.name, token, f.sha) for f in plan.files))
                state._bump(db, grant.domain, grant.rev, "exporting")
        actual = {(r[0], r[1]): r[2:] for r in db.execute("SELECT domain,source,token,sha256,candidate FROM export_targets")}
        targets = {(p.grant.domain.name, f.name): (token, f.sha) for p in plans for f in p.files}
        _require({k: v[:2] for k, v in actual.items()} == targets, "MANIFEST_CHANGED")
        return {k: tuple(json.loads(v[2])) if v[2] is not None else None for k, v in actual.items()}


def _observe(root, item):
    if item.sqlite:
        _check_db(root / item.name)
    with state._read_source(root, item.name, item.sqlite, state._OWNER_STATE_MAX_BYTES) as current:
        return current[0] if current else None


@contextmanager
def _existing_sidecar(path, item):
    # 沿用 json_io 的线程锁与文件锁及身份重试；开叶时不允许临时新建旁锁。
    with _projection_directory(path, read_only=True) as (fd, verify):
        def existing(_create):
            verify()
            _require(_lock_id(path) == item.lock_id, "SIDECAR_CHANGED")
            return os.open(path.name + ".lock", os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)

        with locked_json_path(path, blocking=False, birth_commit=existing):
            verify()
            _require(_lock_id(path) == item.lock_id, "SIDECAR_CHANGED")
            yield fd, verify


def _install(owner, ticket, plan, item, token, candidate):
    root = owner.path.parent
    path = root / item.name
    with _existing_sidecar(path, item) as (fd, verify):
        before = _observe(root, item)
        if candidate is not None and before == candidate:
            os.fsync(fd)
            return candidate
        _require(before == plan.retained.get(item.name), "SOURCE_CHANGED")
        tmp = ".export-" + uuid.uuid4().hex
        handle = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        created = state._identity(os.fstat(handle))
        installed = False
        try:
            with os.fdopen(handle, "wb") as writer:
                writer.write(item.payload)
                writer.flush()
                os.fsync(writer.fileno())
                stamp = state._stamp(os.fstat(writer.fileno()), item.payload)
            # 先登记候选 inode；重启只认原件或同一次登记的候选，不靠内容相同猜归属。
            with state._state(owner, ticket, write=True) as (db, _):
                _require(db.execute("UPDATE export_targets SET candidate=? WHERE domain=? AND source=? AND token=?",
                                    (json.dumps(stamp), plan.grant.domain.name, item.name, token)).rowcount == 1,
                         "MANIFEST_CHANGED")
            verify()
            owner.check()
            _require(_lock_id(path) == item.lock_id and _observe(root, item) == before, "SOURCE_CHANGED")
            info = os.stat(tmp, dir_fd=fd, follow_symlinks=False)
            _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                     and state._stamp(info, item.payload) == stamp, "CANDIDATE_CHANGED")
            os.replace(tmp, path.name, src_dir_fd=fd, dst_dir_fd=fd)
            installed = True
            os.fsync(fd)
            verify()
            return stamp
        finally:
            if not installed:
                try:
                    if state._identity(os.stat(tmp, dir_fd=fd, follow_symlinks=False)) == created:
                        os.unlink(tmp, dir_fd=fd)
                except FileNotFoundError:
                    pass


def _verify(root, plan, candidates):
    snaps = state._snapshots(root, plan.grant.domain)
    _require(set(snaps) == set(plan.grant.targets), "OUTPUT_SET")
    for f in plan.files:
        stamp = snaps[f.name].stamp
        _require(stamp == candidates[(plan.grant.domain.name, f.name)] and stamp[-1] == f.sha, "OUTPUT_CHANGED")
        _require(_lock_id(root / f.name) == f.lock_id, "SIDECAR_CHANGED")
    rows = state._checked_rows(row for snap in snaps.values() for row in snap.rows)
    _require(canonical_digest(rows) == plan.digest, "DIGEST_MISMATCH")
    return snaps


def _publish(owner, ticket, spec, plans, snapshots):
    with state._state(owner, ticket, write=True) as (db, _):
        _require(_waterline(db, ticket, spec.grants) == "exporting", "STALE_WATERLINE")
        for plan, snaps in zip(plans, snapshots):
            grant = plan.grant
            for name, snap in snaps.items():
                db.execute("""INSERT OR REPLACE INTO domain_sources VALUES (?,?,?,?,?,?,?,?,?,?)""",
                           (grant.domain.name, name, *snap.stamp, len(snap.rows), snap.digest, "exported"))
            state._bump(db, grant.domain, grant.rev + 1, "exported")


def _process(spec, *, restore):
    with sqlite_owner_lane(spec.root), state._owner(spec.root) as owner:
        ticket = state._admit(owner)
        _require(ticket and ticket.published and ticket.epoch == spec.epoch, "WITNESS_CHANGED")
        prior, raised, marker = _header(owner, ticket)
        phase, plans, token = _plans(owner, ticket, spec, prior)
        _require((raised or phase == "exported") and (not restore or phase == "exported"), "PHASE")
        if phase == "exported":
            _require(marker == ((token,) if raised else None), "HEADER_CHANGED")
        else:
            _require(marker in (None, (token,)), "HEADER_CHANGED")
        candidates = _intent(owner, ticket, spec, plans, token, phase)
        if phase != "exported":
            _header(owner, ticket, claim=(prior, token))
            for plan in plans:
                for item in plan.files:
                    key = (plan.grant.domain.name, item.name)
                    candidates[key] = _install(owner, ticket, plan, item, token, candidates[key])
        snapshots = [_verify(spec.root, plan, candidates) for plan in plans]
        if phase == "exported":
            _require(all({name: snap.stamp for name, snap in snaps.items()} == plan.retained
                         for plan, snaps in zip(plans, snapshots)), "MANIFEST_CHANGED")
        else:
            _publish(owner, ticket, spec, plans, snapshots)
        if restore and raised:
            owner.check()
            _require(restore_storage_generation(runtime_db_path(spec.root), export_token=token,
                                                expected_prior=prior), "RESTORE_FAILED")
            owner.check()


def export_back(owners: tuple[OwnerExport, ...], *, sealed: bool = False) -> int:
    """仅适用已静置、无旁件、已有旧旁锁的小域；分两遍串行，重试须使用同一冻结清单。"""
    _require(sealed is True and isinstance(owners, tuple) and owners, "NOT_SEALED")
    _require(len({spec.epoch for spec in owners}) == len(owners), "DUPLICATE_OWNER")
    for restore in (False, True):
        for spec in owners:
            _process(spec, restore=restore)
    return len(owners)
