"""双户暂存拒绝：只改变类型化观测，磁盘上的暂存始终是已核验的完整原件。"""
from dataclasses import replace

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.tests.test_owner_state_import import STATE, A, _query, _rows
from agent_py_agent.tests.test_owner_state_retire import (
    KINDS,
    MOVED,
    _make,
    _pause_retire,
    _phase,
    _physical,
    _proof,
    _run,
)


def _pending(tmp_path, kind, monkeypatch, *, unversioned):
    home = _make(tmp_path.resolve() / "owners" / kind)
    domain = MOVED
    if unversioned:
        def reject_delta(*_):
            pytest.fail("未核实的暂存不得作为无版本增量")

        domain = replace(MOVED, unversioned_delta=reject_delta)
        json_io.write_private_json_file_atomic(home / A, [["alpha", 0, "value1"]])
    assert state.activate(home, domain, ready=True).changed
    proof = _proof(home)
    _pause_retire(monkeypatch, proof, "_rename_aside", domain)
    return domain, proof, home / f"{A}.retiring-{proof.epoch}"


def _evidence(proof, aside):
    home = proof.root
    return (_physical(aside), aside.read_bytes(), _physical(home / (A + ".lock")),
            _query(home / STATE, "SELECT * FROM retire_intents"),
            _query(home / STATE, "SELECT * FROM domain_sources"))


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(("case", "code"), [
    ("foreign", "RETIRE_ASIDE_FOREIGN"),
    ("empty", "RETIRE_ASIDE_INVALID"),
    ("unstable", "RETIRE_ASIDE_UNVERIFIED"),
    ("changed", "RETIRE_ASIDE_UNVERIFIED"),
    ("unversioned", "RETIRE_ASIDE_UNVERSIONED"),
])
def test_held_metadata_never_opens_unconfirmed_content(tmp_path, kind, case, code, monkeypatch):
    unversioned = case == "unversioned"
    domain, proof, aside = _pending(tmp_path, kind, monkeypatch, unversioned=unversioned)
    home = proof.root
    before = _evidence(proof, aside)
    leaf = state._private_leaf
    read = state.read_bytes_snapshot_beneath
    generation = 0

    def observation(fd, name):
        nonlocal generation
        current = leaf(fd, name)
        if name != aside.name:
            return current
        dev, ino, size, mtime = current
        if case == "foreign":
            return dev, ino + 1, size, mtime
        if case == "unstable":
            generation += 1
            return dev, ino, 0, mtime + generation
        return dev, ino, 0 if case == "empty" else size, mtime + 1

    def original_only(root, parts, **kwargs):
        assert parts[-1] != aside.name
        return read(root, parts, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(state, "_private_leaf", observation)
        patch.setattr(state, "read_bytes_snapshot_beneath", original_only)
        assert _run(proof, domain) == state.RetireResult(code)
        assert _evidence(proof, aside) == before
        if not unversioned:
            json_io.write_private_json_file_atomic(home / A, [["alpha", 3, "later"]])
            fresh = _proof(home)
            assert _run(fresh, domain) == state.RetireResult(code)
            assert state.activate(home, domain, ready=True) == state.Result("imported", 2, True, 1)
            assert _rows(home) == [("alpha", 3, b"later")]
            assert state.activate(home, domain, ready=True) == state.Result("imported", 2, False, 1)
            assert _evidence(proof, aside) == before and _proof(home) == fresh

    if unversioned:
        assert _run(proof, domain) == state.RetireResult("retired", 2)
        assert _rows(home) == [("alpha", 0, b"value1")]
    else:
        assert _run(proof, domain) == state.RetireResult("RETIRE_SOURCE_REAPPEARED", 1)
        assert state.activate(home, domain, ready=True).changed
        assert _run(fresh, domain) == state.RetireResult("retired", 2)
    assert not aside.exists() and _phase(home) == "retired"


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("unversioned", [False, True])
@pytest.mark.parametrize("when", [1, 2])
def test_same_identity_does_not_authorize_different_bytes(tmp_path, kind, unversioned, when, monkeypatch):
    domain, proof, aside = _pending(tmp_path, kind, monkeypatch, unversioned=unversioned)
    read = state.read_bytes_snapshot_beneath
    calls = 0

    def observe(root, parts, **kwargs):
        nonlocal calls
        snap = read(root, parts, **kwargs)
        if parts[-1] == aside.name:
            calls += 1
            if calls == when:
                assert b"value1" in snap.content
                return replace(snap, content=snap.content.replace(b"value1", b"value2"))
        return snap

    with monkeypatch.context() as patch:
        patch.setattr(state, "read_bytes_snapshot_beneath", observe)
        code = "RETIRE_ASIDE_UNVERSIONED" if unversioned else "RETIRE_ASIDE_UNVERIFIED"
        assert _run(proof, domain) == state.RetireResult(code)

    assert calls == when and _phase(proof.root) == ("retiring" if when == 1 else "verified")
    assert _rows(proof.root) == [("alpha", 0 if unversioned else 1, b"value1")]
    assert _query(proof.root / STATE, "SELECT proof FROM retire_intents") == [(proof.binding(),)]
    assert _physical(aside) == proof.stamp[:4] and _physical(proof.root / (A + ".lock")) == proof.sidecar
    assert _run(proof, domain) == state.RetireResult("retired", 2)
