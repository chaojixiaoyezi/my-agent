"""封口小域的真实退源、回导与重入；只使用临时合成户。"""
from __future__ import annotations

import json
import stat
import subprocess
import sys
import time
from dataclasses import replace

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.io.sqlite_scope import ensure_private_sqlite_birth
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.storage_generation import raise_storage_generation
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.agent.user_space import storage_export as export
from agent_py_agent.tests.test_owner_state_retire import KINDS, A, _phase, _proof, _rows
from agent_py_agent.tests.test_storage_export_back import _metadata, _query, _toy_fence

DATA = {"alpha": [1, "one"]}


def _decode(name, data):
    return (state.Row(k, r, v.encode()) for k, (r, v) in json.loads(data).items())


def _verify(name, data):
    entries = json.loads(data.decode())
    return state.canonical_digest(state.Row(k, entries[k][0], entries[k][1].encode()) for k in sorted(entries))


def _encode(rows):
    values = {r.key: [r.revision, r.value.decode()] for r in rows}
    yield A, (json.dumps(values, indent=2, sort_keys=True) + "\n").encode()


DOMAIN = state.Domain("toy", 1, (state.Source(A, writer_lock="json_io"),),
                      _decode, _verify, _encode, lambda rows: ())


class _Stopped(Exception):
    pass


def _stop(*args, **kwargs):
    raise _Stopped


def _prepare(base, kind, phase, monkeypatch):
    home = base.resolve() / "owners" / kind
    home.mkdir(mode=0o700, parents=True)
    ensure_private_sqlite_birth(home / "runtime.db")
    RuntimeRepository(home / "runtime.db")
    assert raise_storage_generation(home / "runtime.db")
    target = home / A
    json_io.write_private_json_file_atomic(target, DATA)
    original = target.read_bytes()
    result = state.activate(home, DOMAIN, ready=True)
    proof = _proof(home)
    if phase == "absent":
        target.rename(home / "saved")
        (home / (A + ".lock")).rename(home / "saved_lock")
        result = state.activate(home, DOMAIN, ready=True)
    elif phase != "retained":
        def retire():
            return state.retire_source(home, DOMAIN, proof=proof, ready=True, deadline_s=time.monotonic() + 10)

        if phase == "retired":
            assert retire() == state.RetireResult("retired", 2)
        else:
            boundary = "_rename_aside" if phase == "retiring" else "_retire_step"
            action = getattr(state, boundary)

            def interrupt(*args):
                action(*args)
                raise _Stopped

            with monkeypatch.context() as patch:
                patch.setattr(state, boundary, interrupt)
                with pytest.raises(_Stopped):
                    retire()
    assert _phase(home) == phase
    grant = export.Grant(DOMAIN, result.rev, (A,))
    if phase in ("retiring", "verified"):
        grant = replace(grant, retire_proofs=(proof,))
    return export.OwnerExport(home, proof.epoch, (grant,)), original


def _export(spec):
    assert export.export_back((spec,), sealed=True, fence=_toy_fence()) == 1
    assert _phase(spec.root) == "exported"
    assert "schema_generation" not in _metadata(spec.root)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("phase", ["retired", "retained", "absent", "retiring", "verified"])
def test_each_source_phase(tmp_path, kind, phase, monkeypatch):
    spec, original = _prepare(tmp_path, kind, phase, monkeypatch)
    root = spec.root
    lock, target = root / (A + ".lock"), root / A
    retained_lock = lock.stat().st_ino if phase == "retained" else None
    _export(spec)
    identity = target.stat().st_ino
    _export(spec)
    assert target.stat().st_ino == identity
    assert target.read_bytes() == original and stat.S_IMODE(target.stat().st_mode) == 0o600
    assert (lock.stat().st_ino if lock.exists() else None) == retained_lock
    assert set(target.parent.iterdir()) == ({target, lock} if retained_lock else {target})
    assert raise_storage_generation(root / "runtime.db")
    assert state.activate(root, DOMAIN, ready=True).state == "imported"
    assert _rows(root) == [("alpha", 1, b"one")]


@pytest.mark.parametrize("reason", ["busy", "no_authority"])
def test_retire_cannot_finish(tmp_path, monkeypatch, reason):
    spec, _ = _prepare(tmp_path, KINDS[0], "verified", monkeypatch)
    attempt = spec
    with monkeypatch.context() as patch:
        if reason == "busy":
            patch.setattr(state, "retire_source", lambda *a, **kw: state.RetireResult("RETIRE_LOCK_BUSY"))
        else:
            attempt = replace(spec, grants=(replace(spec.grants[0], retire_proofs=()),))
        with pytest.raises(state.OwnerStateError, match="EXPORT_RETIRE_IN_PROGRESS"):
            export.export_back((attempt,), sealed=True, fence=_toy_fence())
    assert _phase(spec.root) == "verified" and _metadata(spec.root)["schema_generation"] == "3"
    _export(spec)


@pytest.mark.parametrize("point", ["_stage", "_publish_new", "_finish_link", "_sync_directory"])
def test_durable_boundaries(tmp_path, point, monkeypatch):
    for i in range(20):
        spec, expected = _prepare(tmp_path / str(i), KINDS[i % 2], "retired", monkeypatch)
        with monkeypatch.context() as patch:
            patch.setattr(export, point, _stop)
            with pytest.raises(_Stopped):
                export.export_back((spec,), sealed=True, fence=_toy_fence())
        target = spec.root / A
        [(name, candidate)] = _query(spec.root / "owner_state.sqlite3", "SELECT temp_name,candidate FROM export_targets")
        assert name and "/" not in name and name.startswith(".export-")
        temp = target.with_name(name)
        assert temp.exists() == (point in ("_publish_new", "_finish_link"))
        assert target.exists() == (point in ("_finish_link", "_sync_directory"))
        assert (candidate is None) == (point == "_stage")
        if point == "_finish_link":
            assert target.samefile(temp) and temp.stat().st_nlink == 2
        assert _metadata(spec.root)["schema_generation"] == "3"
        _export(spec)
        assert target.read_bytes() == expected and target.stat().st_nlink == 1
        assert set(target.parent.iterdir()) == {target}


@pytest.mark.parametrize("kind", KINDS)
def test_writer_revision_after_retire(tmp_path, kind, monkeypatch):
    spec, _ = _prepare(tmp_path, kind, "retired", monkeypatch)
    target = spec.root / A
    subprocess.run([sys.executable, "-X", "gil=0", "-c",
                    "import sys; from pathlib import Path; "
                    "from agent_py_agent.agent.common import json_io; "
                    "json_io.write_private_json_file_atomic(Path(sys.argv[1]), {'alpha':[2,'two']})",
                    str(target)], check=True)
    version = target.stat().st_ino, target.read_bytes()
    _export(spec)
    _export(spec)
    assert version == (target.stat().st_ino, target.read_bytes())
    assert _rows(spec.root) == [("alpha", 2, b"two")]


def test_later_revision_needs_new_seal(tmp_path, monkeypatch):
    spec, _ = _prepare(tmp_path, KINDS[0], "absent", monkeypatch)
    target = spec.root / A
    json_io.write_private_json_file_atomic(target, {"alpha": [2, "two"]})
    with monkeypatch.context() as patch:
        patch.setattr(export, "_install", _stop)
        with pytest.raises(_Stopped):
            export.export_back((spec,), sealed=True, fence=_toy_fence())
    assert _rows(spec.root) == [("alpha", 2, b"two")]
    json_io.write_private_json_file_atomic(target, {"alpha": [3, "three"]})
    with pytest.raises(state.OwnerStateError, match="EXPORT_TARGET_REAPPEARED"):
        export.export_back((spec,), sealed=True, fence=_toy_fence())
    assert _rows(spec.root) == [("alpha", 2, b"two")]
    assert _metadata(spec.root)["schema_generation"] == "3"
    assert json_io.read_json_object(target) == {"alpha": [3, "three"]}
