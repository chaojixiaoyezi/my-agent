"""仅在临时户中使用受同一旁锁保护的合成小域。"""
from __future__ import annotations

import errno
import hashlib
import os
import select
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.io.sqlite_scope import ensure_private_sqlite_birth
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.tests.test_owner_state_import import (
    RUNTIME,
    STATE,
    TOY,
    A,
    _marks,
    _query,
    _rows,
)

MOVED = replace(TOY, sources=(state.Source(A, writer_lock="json_io"),))
KINDS = ("local/main", "providers/feishu/users/toy_visitor")


def test_writer_probe_idle(tmp_path):
    home = tmp_path.resolve() / "owners/local/main"
    home.mkdir(mode=0o700, parents=True)
    assert state.domain_moved(home, TOY) is False
    assert not list(home.iterdir())


def _make(root):
    root.mkdir(mode=0o700, parents=True)
    (root / "old").mkdir(mode=0o700)
    ensure_private_sqlite_birth(root / RUNTIME)
    RuntimeRepository(root / RUNTIME)
    json_io.write_private_json_file_atomic(root / A, [["alpha", 1, "value1"]])
    return root


def _home(base, index):
    return base / str(index) / "owners" / KINDS[index % 2]


def _physical(path):
    info = path.lstat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _proof(home):
    # 仅为本夹具自己出生、写者已交回的固定叶签发，不在生产端从扫描结果推断。
    source, lock = home / A, home / (A + ".lock")
    stamp = (*_physical(source), hashlib.sha256(source.read_bytes()).hexdigest())
    parents = (_physical(home)[:2], _physical(source.parent)[:2])
    return state.RetireProof(home, MOVED.name, 1, _marks(home)["owner_state_epoch"], A, parents, stamp, _physical(lock))


def _prepare(home):
    _make(home)
    assert state.activate(home, MOVED, ready=True) == state.Result("imported", 1, True, 1)
    return _proof(home)


def _run(proof, domain=MOVED):
    return state.retire_source(proof.root, domain, proof=proof, ready=True, deadline_s=time.monotonic() + 30)


def _phase(home):
    return _query(home / STATE, "SELECT phase FROM domain_sources")[0][0]


@pytest.mark.parametrize("kind", KINDS)
def test_scope_and_fence(tmp_path, kind):
    home = _make(tmp_path.resolve() / "owners" / kind)
    before = set(home.iterdir())
    assert not state.domain_moved(home, MOVED)
    assert before == set(home.iterdir())
    state.activate(home, MOVED, ready=True)
    proof = _proof(home)
    assert state.retire_source(home, MOVED, proof=proof, deadline_s=time.monotonic() + 1).state == "fenced"
    assert state.retire_source(home, MOVED, ready=True, deadline_s=time.monotonic() + 1).state == "RETIRE_PROOF_MISSING"
    assert _run(proof, TOY).state == "RETIRE_WRITER_UNPROVEN"
    assert _run(replace(proof, epoch="unconfirmed")).state == "RETIRE_PROOF_CHANGED"
    assert _run(replace(proof, source="old/b.json")).state == "RETIRE_PROOF_MISSING"
    assert _run(proof, replace(MOVED, sources=(state.Source("old/*.json", writer_lock="json_io"),))).state == "RETIRE_UNSUPPORTED_SOURCE"
    assert state.retire_slice(MOVED, (proof,), limit=1, deadline_s=time.monotonic(), ready=True) == ()
    assert state.retire_slice(MOVED, (proof,), limit=1, deadline_s=time.monotonic() + 30) == ()
    assert state.domain_moved(home, MOVED)
    assert not state.domain_moved(home, replace(MOVED, name="another"))
    with pytest.raises(state.OwnerStateError, match="LAYOUT_OR_EPOCH"):
        state.domain_moved(home, replace(MOVED, layout_version=2))
    assert _proof(home) == proof and _phase(home) == "retained"
    assert _run(proof) == state.RetireResult("retired", 2)
    assert not list((home / "old").iterdir())
    assert _run(proof) == state.RetireResult("retired")
    assert state.activate(home, MOVED, ready=True) == state.Result("imported", 1)
    assert state.domain_moved(home, MOVED) and _phase(home) == "retired"


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("raw", [False, True])
def test_transient_witness_read_defers_without_birth(tmp_path, monkeypatch, kind, raw):
    home = _make(tmp_path.resolve() / "owners" / kind)
    assert not _marks(home)
    files = set(home.iterdir())
    contents = (home / A).read_bytes()

    def defer(repo):
        assert repo.read_only and repo.existing_only
        if raw:
            raise BlockingIOError(errno.EAGAIN, "WAL not stable")
        raise state.ProjectionReadUnavailableError(
            "WAL not stable", reason="projection_generation_changed", retryable=True,
            effect_outcome="not_started", database=RUNTIME, operation="open",
        )

    with monkeypatch.context() as patch:
        patch.setattr(RuntimeRepository, "_runtime_connection", defer)
        assert state.activate(home, MOVED, ready=True) == state.Result("busy")
        with pytest.raises(state.OwnerStateError, match="OWNER_STATE_READ_BUSY"):
            state.domain_moved(home, MOVED)
    assert files == set(home.iterdir()) and not _marks(home)
    assert (home / A).read_bytes() == contents and not (home / STATE).exists()
    assert state.activate(home, MOVED, ready=True) == state.Result("imported", 1, True, 1)
    assert state.domain_moved(home, MOVED) and _rows(home) == [("alpha", 1, b"value1")]


def test_nonretryable_projection_error_is_not_busy(tmp_path, monkeypatch):
    home = _make(_home(tmp_path.resolve(), 0))

    def refuse(repo):
        raise state.ProjectionReadUnavailableError("unverified", reason="projection_path_unverified")

    with monkeypatch.context() as patch:
        patch.setattr(RuntimeRepository, "_runtime_connection", refuse)
        with pytest.raises(state.ProjectionReadUnavailableError):
            state.activate(home, MOVED, ready=True)
    assert not (home / STATE).exists() and not _marks(home)


def test_lockless_declaration_blocks_entire_domain(tmp_path):
    mixed = replace(MOVED, sources=(*MOVED.sources, state.Source("old/other.json", writer_lock="none")))
    for index in range(20):
        proof = _prepare(_home(tmp_path.resolve(), index))
        assert _run(proof, mixed) == state.RetireResult("RETIRE_LOCKLESS_WRITER")
        assert proof == _proof(proof.root) and _phase(proof.root) == "retained"


@pytest.mark.parametrize("kind", KINDS)
def test_shared_ownership_retains(tmp_path, kind):
    home = tmp_path.resolve() / "owners" / kind
    proof = _prepare(home)
    state.activate(home, replace(MOVED, name="another"), ready=True)
    assert _run(proof).state == "RETIRE_SHARED_SOURCE"
    assert _proof(home) == proof


class _Interrupted(Exception):
    pass


@pytest.mark.parametrize("checkpoint", ["_rename_aside", "_retire_step", "_unlink_aside"])
def test_interrupted_pass_resumes(tmp_path, monkeypatch, checkpoint):
    # 自身测试调用的确定性异常；不向任何进程发信号。
    original = getattr(state, checkpoint)

    def interrupted(*args):
        original(*args)
        raise _Interrupted

    for index in range(20):
        home = _home(tmp_path.resolve(), index)
        proof = _prepare(home)
        with monkeypatch.context() as patch:
            patch.setattr(state, checkpoint, interrupted)
            with pytest.raises(_Interrupted):
                _run(proof)
        phase = "retiring" if checkpoint == "_rename_aside" else "verified"
        assert _phase(home) == phase and _rows(home) == [("alpha", 1, b"value1")]
        assert not (home / A).exists() and (home / (A + ".lock")).exists()
        aside = home / f"{A}.retiring-{proof.epoch}"
        assert aside.exists() == (checkpoint != "_unlink_aside")
        assert not state.activate(home, MOVED, ready=True).changed
        assert _phase(home) == phase
        assert _run(proof) == state.RetireResult("retired", 1 + int(checkpoint != "_unlink_aside"))
        assert _phase(home) == "retired" and not list((home / "old").iterdir())
        assert _run(proof) == state.RetireResult("retired")
        assert _rows(home) == [("alpha", 1, b"value1")]


def _say(stream, word):
    stream.write(word.encode() + b"\n")
    stream.flush()


def _expect(stream, word):
    assert select.select([stream], [], [], 30)[0], word
    assert stream.readline().strip() == word.encode()


def _writer(base):
    # 真实写者的两个正常发布：首笔在布局变化前已准入，第二笔在等锁后重读。
    send, receive = sys.stdout.buffer, sys.stdin.buffer
    for index in range(20):
        home = _home(base, index)
        path = home / A
        _expect(receive, "start")
        with json_io.locked_json_path(path, deadline_s=time.monotonic() + 30):
            assert not state.domain_moved_exact(home, MOVED)
            _say(send, "admitted")
            _expect(receive, "finish")
            json_io.write_private_json_file_atomic_unlocked(path, [["alpha", 2, "value2"]])
        _say(send, "revised")
        _expect(receive, "next")
        opens = []
        waiting = False

        @contextmanager
        def busy():
            nonlocal waiting
            waiting = True
            yield

        def observe(create):
            # 回调只观测 json_io 的原生打开，不操作旁锁本身。
            fd = create()
            opens.append(True)
            if waiting and len(opens) == 2:
                _say(send, "queued")
            return fd

        with json_io.locked_json_path(path, deadline_s=time.monotonic() + 30, on_file_busy=busy, birth_commit=observe):
            assert waiting and len(opens) == 3
            assert state.domain_moved_exact(home, MOVED)
            assert _rows(home) == [("alpha", 2, b"value2")]
            assert state.write_rows(home, MOVED, [state.Row("alpha", 3, b"value3")], expected_rev=2, ready=True) == 3
        _say(send, "committed")


def test_compliant_writer_normal_handoff(tmp_path, monkeypatch, capsys):
    base = tmp_path.resolve()
    homes = [_make(_home(base, i)) for i in range(20)]
    command = [sys.executable, "-X", "gil=0", "-c",
               "import sys; from pathlib import Path; "
               "from agent_py_agent.tests.test_owner_state_retire import _writer; _writer(Path(sys.argv[1]))", str(base)]
    original = state._prepare_retire

    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0) as child:
        def rendezvous(*args):
            original(*args)
            _say(child.stdin, "next")
            _expect(child.stdout, "queued")

        for home in homes:
            _say(child.stdin, "start")
            _expect(child.stdout, "admitted")
            assert state.activate(home, MOVED, ready=True) == state.Result("imported", 1, True, 1)
            first = _proof(home)
            busy = state.retire_source(home, MOVED, proof=first, ready=True, deadline_s=time.monotonic() + 0.15)
            assert busy == state.RetireResult("RETIRE_LOCK_BUSY")
            _say(child.stdin, "finish")
            _expect(child.stdout, "revised")
            final = _proof(home)
            assert final.stamp != first.stamp and final.sidecar == first.sidecar
            assert _run(first) == state.RetireResult("RETIRE_SOURCE_CHANGED")
            assert final == _proof(home)
            with monkeypatch.context() as patch:
                patch.setattr(state, "_prepare_retire", rendezvous)
                assert _run(final) == state.RetireResult("retired", 2)
            _expect(child.stdout, "committed")
            assert _rows(home) == [("alpha", 3, b"value3")]
            assert not (home / A).exists() and _phase(home) == "retired"
            # 迟到者按原协议新开的旁锁属于下一代，旧授权不允许删它。
            assert [p.name for p in (home / "old").iterdir()] == ["a.json.lock"]
            assert _run(final) == state.RetireResult("retired")
            assert (home / (A + ".lock")).exists()
        assert child.wait(timeout=30) == 0
    with capsys.disabled():
        print("writer admission, busy, revision, stale proof held, queued reopen, moved CAS: 20/20 each")


def test_toy_drain_and_writer_cost(tmp_path, capsys):
    owners = tmp_path.resolve() / "owners"
    roots = [owners / "local/main", *(owners / f"providers/feishu/users/toy_{i}" for i in range(999))]
    proposals = [_prepare(home) for home in roots]
    costs = []
    for home in roots[:2]:
        before = set(home.iterdir())
        with json_io.locked_json_path(home / A):
            started = time.monotonic_ns()
            for _ in range(100):
                assert state.domain_moved(home, MOVED)
            costs.append(round((time.monotonic_ns() - started) / 100 / 1e3, 2))
        assert before == set(home.iterdir())
    counts, times, removed = [], [], 0
    queue = iter(proposals)
    load = os.getloadavg()
    while sum(counts) < len(roots):
        started = time.monotonic_ns()
        results = state.retire_slice(MOVED, queue, limit=64, deadline_s=time.monotonic() + 30, ready=True)
        times.append(round((time.monotonic_ns() - started) / 1e6, 3))
        counts.append(len(results))
        assert 0 < len(results) <= 64 and all(r == state.RetireResult("retired", 2) for r in results)
        removed += sum(r.removed for r in results)
    assert removed == 2000
    for home in roots:
        assert _rows(home) == [("alpha", 1, b"value1")]
        assert not list((home / "old").iterdir())
        assert _phase(home) == "retired"
    with capsys.disabled():
        print("load", load, "moved_us_per_call", costs, "removed", removed, "counts", counts, "ms", times)
