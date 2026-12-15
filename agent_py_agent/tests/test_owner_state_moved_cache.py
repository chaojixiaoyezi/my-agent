"""正向读提示与封口导回。只有自建玩具户；发布观测仅模拟，绝不查询宿主清单。"""

from __future__ import annotations

import os
import select
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.agent.user_space import storage_export as export
from agent_py_agent.agent.user_space import storage_rebind as binding
from agent_py_agent.tests.test_owner_state_import import STATE
from agent_py_agent.tests.test_storage_export_back import (
    OWNERS,
    _check,
    _domain,
    _metadata,
    _prepare,
    _toy_fence,
)


def _probe_count(monkeypatch):
    original = state._moved_epoch
    calls = []

    def counted(root, domain):
        calls.append(domain.name)
        return original(root, domain)

    monkeypatch.setattr(state, "_moved_epoch", counted)
    return calls


@pytest.mark.parametrize("kind", OWNERS)
def test_only_complete_positive_and_separate_writer(tmp_path, kind, monkeypatch):
    spec, _ = _prepare(tmp_path, kind, names=("a", "b"))
    home = spec.root
    a, b = (g.domain for g in spec.grants)
    other = replace(a, name="absent")
    calls = _probe_count(monkeypatch)
    for _ in range(2):
        assert state.domain_moved(home, a)
        assert state.domain_moved(home, b)
        assert not state.domain_moved(home, other)
    assert calls == ["a", "b", "absent", "absent"]
    epoch, values = state._MOVED[state._observe_moved(home)]
    assert epoch == spec.epoch and values == frozenset({("a", 1), ("b", 1)})
    with pytest.raises(state.OwnerStateError, match="LAYOUT_OR_EPOCH"):
        state.domain_moved(home, replace(a, layout_version=2))
    with locked_json_path(home / "a/state.json"):
        assert state.domain_moved_exact(home, a)
        assert not state.domain_moved_exact(home, other)
    assert calls[-3:] == ["a", "a", "absent"]


def test_pure_file_stamps_and_capacity(monkeypatch):
    cache = {}
    monkeypatch.setattr(state, "_MOVED", cache)
    root = Path("/owners/local/main")

    def key(root_ino=4, runtime_ino=5, dev=1, ino=6, when=7):
        directory = SimpleNamespace(st_dev=1, st_ino=root_ino)
        runtime = SimpleNamespace(st_dev=1, st_ino=runtime_ino)
        main = SimpleNamespace(st_dev=dev, st_ino=ino, st_ctime_ns=when)
        return state._moved_key(root, directory, runtime, main)

    state._remember_moved(key(), "toy", ("a", 1))
    for changed in (key(root_ino=2), key(runtime_ino=2), key(dev=2), key(ino=2), key(when=8)):
        assert changed not in cache
    state._remember_moved(key(), "different", ("b", 1))
    assert cache[key()] == ("different", frozenset({("b", 1)}))
    for i in range(4095):
        state._remember_moved(key(ino=i + 10), "toy", ("a", 1))
    assert len(cache) == 4096
    state._remember_moved(key(ino=9999), "toy", ("a", 1))
    assert list(cache) == [key(ino=9999)]


def test_busy_followed_by_exact_success(tmp_path, monkeypatch):
    spec, _ = _prepare(tmp_path)
    domain = spec.grants[0].domain
    calls = _probe_count(monkeypatch)

    def defer(_):
        raise state._ReadBusy()

    with monkeypatch.context() as patch:
        patch.setattr(state, "_read_ticket", defer)
        with pytest.raises(state.OwnerStateError, match="READ_BUSY"):
            state.domain_moved(spec.root, domain)
        assert state._observe_moved(spec.root) not in state._MOVED
    assert state.domain_moved(spec.root, domain)
    assert state.domain_moved(spec.root, domain)
    assert calls == ["toy", "toy"]


def _reader(home):
    domain = _domain("toy")
    with pytest.MonkeyPatch.context() as patch:
        calls = _probe_count(patch)
        for action in sys.stdin:
            if action.strip() == "finish":
                return
            try:
                result = str(state.domain_moved(home, domain))
            except state.OwnerStateError as exc:
                result = exc.code
            print(result, len(calls), flush=True)


def _child(home):
    command = [sys.executable, "-X", "gil=0", "-c",
               "import sys; from pathlib import Path; "
               "from agent_py_agent.tests.test_owner_state_moved_cache import _reader; "
               "_reader(Path(sys.argv[1]))", str(home)]
    return subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)


def _ask(child, expected):
    child.stdin.write(b"observe\n")
    assert select.select([child.stdout], [], [], 30)[0]
    assert child.stdout.readline().strip() == expected.encode()


def _finish(child):
    child.stdin.write(b"finish\n")
    assert child.wait(timeout=30) == 0


@pytest.mark.parametrize("kind", OWNERS)
def test_normal_child_denies_export_until_exit(tmp_path, kind):
    spec, before = _prepare(tmp_path, kind)
    home = spec.root
    old = (home / STATE).lstat()
    fence = _toy_fence()
    with _child(home) as child:
        _ask(child, "True 1")
        _ask(child, "True 1")
        other = replace(fence.exporter, pid=child.pid, start_ns=456)

        def two():
            return export.ExportObservation(export.FenceResult("ready", targets=(fence.exporter, other)),
                                            True, time.monotonic_ns())

        with pytest.raises(state.OwnerStateError, match="FENCE_NOT_ALONE"):
            export.export_back((spec,), sealed=True, fence=replace(fence, publish=two))
        assert (home / STATE).lstat().st_ino == old.st_ino
        assert _metadata(home)["owner_state_epoch"] == spec.epoch
        _ask(child, "True 1")
        _finish(child)
    assert export.export_back((spec,), sealed=True, fence=fence) == 1
    fresh = (home / STATE).lstat()
    assert fresh.st_ino != old.st_ino and fresh.st_ctime_ns != old.st_ctime_ns
    _check(spec, before)
    with _child(home) as child:
        _ask(child, "False 1")
        _ask(child, "False 2")
        _finish(child)
    assert export.export_back((spec,), sealed=True, fence=fence) == 1
    assert (home / STATE).lstat().st_ino == fresh.st_ino


@pytest.mark.parametrize("kind", OWNERS)
def test_dormant_file_aside_and_restored(tmp_path, kind):
    spec, _ = _prepare(tmp_path, kind)
    path = spec.root / STATE
    saved = spec.root / "saved"
    with _child(spec.root) as child:
        _ask(child, "True 1")
        _ask(child, "True 1")
        before = path.lstat()
        path.rename(saved)
        try:
            _ask(child, "OWNER_STATE_MISSING_WITH_WITNESS 2")
        finally:
            saved.rename(path)
        assert path.lstat().st_ctime_ns != before.st_ctime_ns
        _ask(child, "True 3")
        _finish(child)


@pytest.mark.parametrize("case", ["missing", "partial", "stale", "future", "unknown", "empty",
                                  "old", "unattributed", "birth", "duplicate", "foreign_conflict"])
def test_no_implicit_export_authority(tmp_path, case):
    spec, _ = _prepare(tmp_path)
    fence = _toy_fence()
    me = fence.exporter

    def observed():
        result = replace(fence.publish().result, **{
            "empty": {"targets": ()}, "unknown": {"status": "inventory_gap"},
            "old": {"old": (replace(me, kind="old_runtime"),)},
            "unattributed": {"unattributed": ((me.pid, me.start_ns),)},
            "birth": {"targets": (replace(me, start_ns=789),)},
            "duplicate": {"targets": (me, me)},
            "foreign_conflict": {"foreign_python": ((me.pid, me.start_ns),)},
        }.get(case, {}))
        stamp = {"stale": 0, "future": 2**63}.get(case, time.monotonic_ns())
        return export.ExportObservation(result, case != "partial", stamp)

    original = _metadata(spec.root)
    with pytest.raises(state.OwnerStateError, match="FENCE_"):
        export.export_back((spec,), sealed=True, fence=None if case == "missing" else replace(fence, publish=observed))
    assert _metadata(spec.root) == original
    assert state.domain_moved_exact(spec.root, spec.grants[0].domain)


@pytest.mark.parametrize("kind", OWNERS)
@pytest.mark.parametrize("point", ["intent", "registered", "renamed", "cas"])
def test_resume_only_with_same_grant(tmp_path, monkeypatch, kind, point):
    spec, before = _prepare(tmp_path, kind, names=("a", "b"))
    domain = spec.grants[0].domain
    path = spec.root / STATE
    previous = path.lstat().st_ino
    assert state.domain_moved(spec.root, domain)
    original_ticket = state._ticket

    def stop(*args):
        raise InterruptedError

    def interrupt_cas(db, owner):
        ticket = original_ticket(db, owner)
        if ticket and ticket.epoch != spec.epoch:
            assert db.in_transaction
            assert not db.execute("SELECT 1 FROM metadata WHERE key=?", (binding._PENDING,)).fetchone()
            raise InterruptedError
        return ticket

    with monkeypatch.context() as patch:
        if point == "cas":
            patch.setattr(state, "_ticket", interrupt_cas)
        else:
            patch.setattr(binding, {"intent": "_backup", "registered": "_install", "renamed": "_commit"}[point], stop)
        with pytest.raises(InterruptedError):
            export.export_back((spec,), sealed=True, fence=_toy_fence())
    marks = _metadata(spec.root)
    assert marks["schema_generation"] == "3" and marks["owner_state_epoch"] == spec.epoch
    assert binding._PENDING in marks and state.EXPORT_TOKEN_KEY in marks
    switched = point in ("renamed", "cas")
    assert (path.lstat().st_ino != previous) == switched
    reason = "MISSING_WITH_WITNESS" if switched else "EXPORT_PENDING"
    for probe in (state.domain_moved, state.domain_moved_exact):
        with pytest.raises(state.OwnerStateError, match=reason):
            probe(spec.root, domain)
    with pytest.raises(state.OwnerStateError, match="BINDING_CHANGED"):
        export.export_back((replace(spec, grants=spec.grants[:1]),), sealed=True, fence=_toy_fence())
    assert _metadata(spec.root) == marks
    assert export.export_back((spec,), sealed=True, fence=_toy_fence()) == 1
    _check(spec, before)
    assert not state.domain_moved(spec.root, domain)
    assert not list(spec.root.glob(".export-owner-*"))
