"""合成户按真实清单回导再升代；只走存储域，不启动旧运行时或安装器。"""
from __future__ import annotations

import os
import stat
from collections import Counter

import pytest

from agent_py_agent.agent.local_storage import LocalStore, short_body_export
from agent_py_agent.agent.user_space import local_store_short_body as bodies
from agent_py_agent.agent.user_space import storage_activation as activation
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.agent.user_space import storage_export as export
from agent_py_agent.agent.user_space import storage_handoff as batch
from agent_py_agent.agent.user_space.owner_resolver import (
    ensure_owner_home,
    owner_identity_from_owner_id,
)
from agent_py_agent.tests.test_storage_enabled import (
    MAIN,
    SHORT,
    _finish,
    _legacy_short_body,
    _seed,
)
from agent_py_agent.tests.test_storage_enabled import home as home
from agent_py_agent.tests.test_storage_export_back import _toy_fence
from agent_py_agent.tests.test_storage_second_rollback import OWNERS, _write


def _lock(path):
    return path.with_name(path.name + ".lock")


def _files(paths):
    return {item for bucket in {p.parent for p in paths} for item in bucket.iterdir()}


def _switch(home):
    expected = {}
    for owner in OWNERS:
        root = ensure_owner_home(home, owner_identity_from_owner_id(owner)).home_dir
        if owner != MAIN:
            _seed(root)
        store = LocalStore(root / "workspace/runtime/workspaces/ws/local_store/local.db")
        for index in range(3):
            row, _ = _legacy_short_body(store, _write(store, f"item-{index}", f"正文-{index}"))
            expected[store._content_file(row.id)] = row.content.encode()
    assert len(expected) == 3 * len(OWNERS)
    _finish(activation.Activation(home))
    assert all(not p.exists() and not _lock(p).exists() for p in expected)
    return expected


def _restore(home):
    roots, fence = (home,), _toy_fence()
    saved, specs = batch.freeze(roots, fence=fence)
    assert {spec.root for spec in specs} == {home / "owners" / key for key in OWNERS}
    assert export.export_back(specs, sealed=True, fence=fence) == len(OWNERS)
    batch.handoff(roots, saved, fence)
    assert not control.pending(home)


@pytest.mark.parametrize("resume", [False, True])
def test_restore_private_empty_locks(home, monkeypatch, resume):
    expected = _switch(home)
    if resume:
        link = short_body_export._link

        def pause(fd, temp, name):
            link(fd, temp, name)
            raise InterruptedError

        with monkeypatch.context() as step, pytest.raises(InterruptedError):
            step.setattr(short_body_export, "_link", pause)
            _restore(home)
        assert control.pending(home)
        published, = [p for p in expected if p.exists()]
        assert not _lock(published).exists()
    _restore(home)
    for path, raw in expected.items():
        assert path.read_bytes() == raw and path.stat().st_nlink == 1
        info = _lock(path).lstat()
        assert stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600
        assert info.st_uid == path.stat().st_uid == os.geteuid()
        assert info.st_size == 0 and info.st_nlink == 1


def test_reupgrade_retires_the_restored_pairs(home, monkeypatch):
    paths = _switch(home)
    after_switch = _files(paths)
    _restore(home)
    assert all(p.read_bytes() == raw for p, raw in paths.items())
    assert len(_files(paths)) >= len(after_switch) + len(paths)
    retired = Counter()
    retire = bodies.retire_owner_short_bodies

    def observe(root, store, *, now):
        result = retire(root, store, now=now)
        retired[root] += result.get("counts", {}).get("retired", 0)
        return result

    monkeypatch.setattr(bodies, "retire_owner_short_bodies", observe)
    _finish(activation.Activation(home))
    for owner in OWNERS:
        domain = control.status(home, owner=owner)["domains"][SHORT.name]
        assert (domain["state"], domain["reason"]) == ("activated", "ready")
        assert retired[home / "owners" / owner] == 3
    assert _files(paths) == after_switch


@pytest.mark.parametrize("payload", [b"", b"kept"])
def test_existing_lock_is_untouched(home, payload):
    expected = _switch(home)
    path = next(iter(expected))
    lock = _lock(path)
    lock.touch(mode=0o600, exist_ok=False)
    if payload:
        lock.write_bytes(payload)
    before = lock.lstat()
    _restore(home)
    assert path.read_bytes() == expected[path]
    after = lock.lstat()
    assert os.path.samestat(before, after) and after.st_ctime_ns == before.st_ctime_ns
    assert after.st_mode == before.st_mode and lock.read_bytes() == payload
