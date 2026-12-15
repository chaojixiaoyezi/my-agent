"""仅使用本进程或自有子进程创建的临时旧库、旧 JSON、旧旁锁和惰性交接回执。"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.runtime_process_discovery import FenceResult, RuntimeProcess
from agent_py_agent.agent.io.sqlite_scope import ensure_private_sqlite_birth
from agent_py_agent.agent.runtime_db import schema
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.storage_generation import (
    raise_storage_generation,
    restore_storage_generation,
)
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.agent.user_space import storage_export as export
from agent_py_agent.cli.storage_export import Rehearsal
from agent_py_agent.cli.update import cmd_update

OWNERS = ("local/main", "providers/feishu/users/synthetic")
HEADERS = ("schema_generation", schema.TOOL_RESULT_BLOB_GENERATION_OWNER_KEY, schema.TOOL_RESULT_BLOB_PRIOR_GENERATION_KEY)
UPDATED = (state.Row("open", 2, b"active"), state.Row("state", 3, b"changed"), state.Row("tiny", 4, b"saved"))


def _toy_fence():
    # 仅限这个临时清单：出生标识为合成值，不盘点机器。
    me = RuntimeProcess(os.getpid(), 123, Path("runtime-toy"), "target", "exec_path")

    def observe():
        return export.ExportObservation(FenceResult("ready", targets=(me,)), True, time.monotonic_ns())

    return export.ExportFence(me, observe)


def _json(rows):
    return json.dumps([[r.key, r.revision, r.value.decode()] for r in rows], separators=(",", ":")).encode() + b"\n"


def _tiny(rows):
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE toy(k TEXT PRIMARY KEY, n INTEGER, v BLOB)")
        db.executemany("INSERT INTO toy VALUES(?,?,?)", ((r.key, r.revision, r.value) for r in rows))
        db.commit()
        return db.serialize()


def _import(name, src):
    if name.endswith(".db"):
        return (state.Row(*row) for row in src.execute("SELECT k,n,v FROM toy"))
    return (state.Row(k, n, v.encode()) for k, n, v in json.loads(src))


def _verify(name, src):
    if name.endswith(".db"):
        return state.canonical_digest(state.Row(*r) for r in src.execute("SELECT * FROM toy ORDER BY k"))
    data = json.loads(src.decode())
    return state.canonical_digest(state.Row(k, n, v.encode()) for k, n, v in data)


def _domain(prefix):
    def ordinary(rows):
        yield prefix + "/state.json", _json(r for r in rows if r.key == "state")
        yield prefix + "/tiny.db", _tiny(r for r in rows if r.key == "tiny")

    def active(rows):
        yield prefix + "/active.json", _json(r for r in rows if r.key == "open")

    return state.Domain(prefix, 1, (state.Source(prefix + "/state.json"), state.Source(prefix + "/tiny.db", sqlite=True),
                                    state.Source(prefix + "/active.json")), _import, _verify, ordinary, active)


def _query(path, sql):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(sql).fetchall()


def _metadata(root):
    return dict(_query(root / "runtime.db", "SELECT key,value FROM metadata"))


def _rows(root, domain):
    return tuple(state.Row(*r) for r in _query(root / "owner_state.sqlite3",
                                              f"SELECT key,revision,value FROM {domain.name}_rows ORDER BY key"))


def _grant(domain, rev):
    return export.Grant(domain, rev, tuple(domain.name + "/" + name for name in ("state.json", "tiny.db", "active.json")))


def _prepare(base, owner=OWNERS[0], generation="1", names=("toy",)):
    root = base.resolve() / "owners" / owner
    root.mkdir(mode=0o700, parents=True)
    db = root / "runtime.db"
    ensure_private_sqlite_birth(db)
    with RuntimeRepository(db).transaction() as conn:
        if generation is not None:
            conn.execute("INSERT INTO metadata VALUES('schema_generation',?)", (generation,))
        if generation == "2":
            conn.executemany("INSERT INTO metadata VALUES (?,?)", (
                (HEADERS[1], schema.TOOL_RESULT_BLOB_GENERATION_OWNER), (HEADERS[2], "absent")))
    before = _metadata(root)
    assert raise_storage_generation(db)
    grants = []
    for name in names:
        domain = _domain(name)
        (root / name).mkdir(mode=0o700)
        for filename, old in (("state.json", b'[["state",1,"old"]]\n'),
                              ("tiny.db", _tiny([state.Row("tiny", 1, b"old")])), ("active.json", None)):
            path = root / name / filename
            if old is not None:
                path.write_bytes(old)
                path.chmod(0o600)
            path.with_name(path.name + ".lock").touch(mode=0o600)
        imported = state.activate(root, domain, ready=True)
        rev = state.write_rows(root, domain, UPDATED, expected_rev=imported.rev, ready=True)
        grants.append(_grant(domain, rev))
    return export.OwnerExport(root, _metadata(root)["owner_state_epoch"], tuple(grants)), before


def _check(spec, before):
    restored = _metadata(spec.root)
    assert {k: restored[k] for k in HEADERS if k in restored} == {k: before[k] for k in HEADERS if k in before}
    path = spec.root / "owner_state.sqlite3"
    info = path.lstat()
    epoch = f"{spec.epoch.rsplit(':', 2)[0]}:{info.st_dev}:{info.st_ino}"
    assert epoch != spec.epoch and restored == {**before, "owner_state_epoch": epoch}
    assert _query(path, "SELECT epoch FROM owner_header") == [(epoch,)]
    assert _query(path, "SELECT DISTINCT epoch FROM meta") == [(epoch,)]
    assert _query(path, "SELECT original,current FROM export_binding") == [(spec.epoch, epoch)]
    for grant in spec.grants:
        root = spec.root / grant.domain.name
        assert (root / "state.json").read_bytes() == b'[["state",3,"changed"]]\n'
        assert (root / "active.json").read_bytes() == b'[["open",2,"active"]]\n'
        assert (root / "tiny.db").read_bytes() == _tiny([UPDATED[-1]])
        assert _query(root / "tiny.db", "SELECT * FROM toy") == [("tiny", 4, b"saved")]
        assert _rows(spec.root, grant.domain) == UPDATED
    assert _query(spec.root / "owner_state.sqlite3", "SELECT DISTINCT state FROM meta") == [("exported",)]
    assert _query(spec.root / "owner_state.sqlite3", "SELECT DISTINCT phase FROM domain_sources") == [("exported",)]


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("generation", [None, "1", "2"])
def test_exact_bytes_generation_and_second_upgrade(tmp_path, owner, generation):
    spec, before = _prepare(tmp_path, owner, generation)
    root = spec.root
    grant, = spec.grants
    initial = {p: p.stat().st_ino for p in (root / "toy").iterdir()}
    assert export.export_back((spec,), sealed=True, fence=_toy_fence()) == 1
    _check(spec, before)
    final = {p: p.stat().st_ino for p in (root / "toy").iterdir()}
    assert final.keys() - initial.keys() == {root / "toy/active.json"}
    assert all((final[p] == i) == p.name.endswith(".lock") for p, i in initial.items())
    assert export.export_back((spec,), sealed=True, fence=_toy_fence()) == 1
    assert all(p.stat().st_ino == i for p, i in final.items())
    with pytest.raises(state.OwnerStateError, match="REUPGRADE_REQUIRED"):
        state.activate(root, grant.domain, ready=True)
    assert raise_storage_generation(root / "runtime.db")
    assert state.activate(root, grant.domain, ready=True).state == "imported"
    assert _rows(root, grant.domain) == UPDATED


def test_old_writer_restarts_revision_and_missing_key_needs_evidence(tmp_path):
    spec, _ = _prepare(tmp_path)
    grant, = spec.grants
    root = spec.root
    export.export_back((spec,), sealed=True, fence=_toy_fence())
    path = root / "toy/state.json"
    path.write_bytes(b"[]\n")
    assert raise_storage_generation(root / "runtime.db")
    with pytest.raises(state.OwnerStateError, match="DELETE_UNCONFIRMED"):
        state.activate(root, grant.domain, ready=True)
    assert _rows(root, grant.domain) == UPDATED
    path.write_bytes(b'[["state",1,"old-version-write"]]\n')
    fresh = state.activate(root, grant.domain, ready=True)
    assert _rows(root, grant.domain)[1] == state.Row("state", 1, b"old-version-write")
    assert export.export_back((replace(spec, epoch=_metadata(root)["owner_state_epoch"], grants=(_grant(grant.domain, fresh.rev),)),), sealed=True, fence=_toy_fence()) == 1
    assert path.read_bytes() == b'[["state",1,"old-version-write"]]\n'


@pytest.mark.parametrize("case", ["unsealed", "epoch", "rev", "missing_domain", "target", "hook",
                                  "omitted_active", "digest", "independent", "changed_source", "missing_lock"])
def test_unverified_plan_keeps_originals(tmp_path, case):
    spec, _ = _prepare(tmp_path, names=("a", "b"))
    grant, other = spec.grants
    domain = grant.domain
    root = spec.root
    if case == "epoch":
        spec = replace(spec, epoch="old")
    if case == "rev":
        grant = replace(grant, rev=grant.rev - 1)
    if case == "target":
        grant = replace(grant, targets=grant.targets[:2])
    if case == "hook":
        domain = replace(domain, export_live=None)
    if case == "omitted_active":
        domain = replace(domain, export_live=lambda rows: ())
    if case == "digest":
        domain = replace(domain, export_live=lambda rows: (("a/active.json", b"[]"),))
    if case == "independent":
        domain = replace(domain, verifier=lambda name, src: (1, "other"))
    if case == "changed_source":
        (root / "a/state.json").write_bytes(b'[["state",5,"later"]]\n')
    if case == "missing_lock":
        (root / "b/tiny.db.lock").rename(root / "b/held")
    files = {p: p.read_bytes() for folder in ("a", "b") for p in (root / folder).iterdir()}
    gs = (replace(grant, domain=domain),) if case == "missing_domain" else (replace(grant, domain=domain), other)
    with pytest.raises(state.OwnerStateError, match="EXPORT_"):
        export.export_back((replace(spec, grants=gs),), sealed=case != "unsealed", fence=_toy_fence())
    assert all(p.read_bytes() == data for p, data in files.items())
    assert _metadata(root)["schema_generation"] == "3"
    assert _query(root / "owner_state.sqlite3", "SELECT DISTINCT state FROM meta") == [("imported",)]


def _simulate(specs, record, events):
    def event(name):
        events.append(name)
        return True

    def accept():
        assert all(_metadata(s.root).get("schema_generation") != "3" for s in specs)
        record.write_text("stub only")
        return event("handoff")

    package = Path("inert.run")
    controls = Rehearsal(package, lambda: event("stop"), lambda: event("discover"),
                         lambda: specs, accept, lambda: event("restart"), export_fence=_toy_fence())
    return cmd_update(SimpleNamespace(package=package), rehearsal=controls)


def _interrupt(root, record, point):
    # 仅子进程自己在指定边界退出，无外部信号。交接替身只是写入私有临时回执。
    spec = export.OwnerExport(root, _metadata(root)["owner_state_epoch"],
                              tuple(_grant(_domain(name), 2) for name in ("a", "b")))
    original = export._install
    calls = 0

    def install(*args):
        nonlocal calls
        result = original(*args)
        calls += 1
        if (point == "first" and calls == 1) or (point == "between" and calls == 3):
            os._exit(71)
        return result

    export._install = install
    if point == "restore":
        export.restore_storage_generation = lambda *args, **kwargs: os._exit(71)
    _simulate((spec,), record, [])


@pytest.mark.parametrize("point", ["first", "between", "restore"])
def test_own_child_stops_and_replays(tmp_path, point):
    spec, before = _prepare(tmp_path, names=("a", "b"))
    record = tmp_path / "stub"
    result = subprocess.run([sys.executable, "-X", "gil=0", "-c",
                             "from agent_py_agent.tests.test_storage_export_back import _interrupt; "
                             "from pathlib import Path; import sys; "
                             "_interrupt(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])",
                             str(spec.root), str(record), point], timeout=45)
    assert result.returncode == 71 and not record.exists()
    assert _metadata(spec.root)["schema_generation"] == "3"
    phase = "exported" if point == "restore" else "exporting"
    assert _query(spec.root / "owner_state.sqlite3", "SELECT DISTINCT state FROM meta") == [(phase,)]
    with pytest.raises(RuntimeError, match="EXPORT_CONFLICT"):
        restore_storage_generation(spec.root / "runtime.db")
    with pytest.raises(state.OwnerStateError, match="EXPORT_PENDING"):
        state.activate(spec.root, spec.grants[0].domain, ready=True)
    events = []
    assert _simulate((spec,), record, events) == 0
    assert events == ["stop", "discover", "discover", "handoff"] and record.read_text() == "stub only"
    _check(spec, before)


def test_all_owner_barrier_one_notice_and_recovery(tmp_path, capsys):
    first, one = _prepare(tmp_path)
    second, two = _prepare(tmp_path, OWNERS[1], "2")
    record, events = tmp_path / "stub", []
    bad, = second.grants
    second_bad = replace(second, grants=(replace(bad, rev=99),))
    assert _simulate((first, second_bad), record, events) == 1
    assert events == ["stop", "discover", "restart"] and not record.exists()
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1 and "核验未通过" in lines[0]
    assert all(_metadata(s.root)["schema_generation"] == "3" for s in (first, second))
    assert _simulate((first, second), record, events) == 0
    _check(first, one)
    _check(second, two)


def test_verified_before_restore_and_partial_restoration_resumable(tmp_path, monkeypatch):
    one, first = _prepare(tmp_path, generation=None)
    two, second = _prepare(tmp_path, owner=OWNERS[1], generation="2")
    original = export.restore_storage_generation

    def pause(db, **kwargs):
        if db.parent == two.root:
            raise InterruptedError
        assert all(_query(spec.root / "owner_state.sqlite3", "SELECT DISTINCT state FROM meta") == [("exported",)]
                   for spec in (one, two))
        return original(db, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(export, "restore_storage_generation", pause)
        with pytest.raises(InterruptedError):
            export.export_back((one, two), sealed=True, fence=_toy_fence())
    _check(one, first)
    assert _metadata(two.root)["schema_generation"] == "3"
    assert export.export_back((one, two), sealed=True, fence=_toy_fence()) == 2
    _check(one, first)
    _check(two, second)


def test_independent_disk_verification_prevents_restore(tmp_path):
    spec, before = _prepare(tmp_path)
    grant, = spec.grants
    calls = []

    def verifier(name, src):
        calls.append(name)
        if len(calls) > 3:
            return 0, "readback mismatch"
        return _verify(name, src)

    bad = replace(grant, domain=replace(grant.domain, verifier=verifier))
    with pytest.raises(state.OwnerStateError, match="DIGEST_MISMATCH"):
        export.export_back((replace(spec, grants=(bad,)),), sealed=True, fence=_toy_fence())
    assert _metadata(spec.root)["schema_generation"] == "3"
    assert _query(spec.root / "owner_state.sqlite3", "SELECT DISTINCT state FROM meta") == [("exporting",)]
    assert export.export_back((spec,), sealed=True, fence=_toy_fence()) == 1
    _check(spec, before)
