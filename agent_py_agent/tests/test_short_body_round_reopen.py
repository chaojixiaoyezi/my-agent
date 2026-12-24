"""单库同代日复查。只用合成户、模拟盘点与时钟，回导沿用真实清单和停写替身。"""
from __future__ import annotations

import json
import os
import stat
import time
from datetime import datetime
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.local_storage import LocalStore, records
from agent_py_agent.agent.local_storage.schema import _read_local_state
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space import local_store_short_body as bodies
from agent_py_agent.agent.user_space import storage_activation as activation
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.agent.user_space.local_store_short_body import retire_owner_short_bodies
from agent_py_agent.agent.user_space.owner_resolver import (
    ensure_owner_home,
    owner_identity_from_owner_id,
)
from agent_py_agent.tests import test_local_short_body_domain as local
from agent_py_agent.tests import test_short_body_rollback as rollback
from agent_py_agent.tests.test_storage_enabled import MAIN, SHORT, _finish, _seed, _store
from agent_py_agent.tests.test_storage_enabled import home as home
from agent_py_agent.tests.test_storage_export_lock_restore import _lock, _restore
from agent_py_agent.tests.test_storage_second_rollback import OWNERS, _write


def _cursor(store):
    with store._connection() as db:
        cursor = json.loads(_read_local_state(db, records.SHORT_BODY_CURSOR))
        assert db.execute("SELECT count(*) FROM maintenance_short_bodies").fetchone()[0] == cursor["entries"]
        return cursor


def _progress(home):
    with control.snapshot(home) as db:
        return control.read(db, "progress")


def test_daily_repass_revisits_ready_owners_and_exports_both_rounds(home, monkeypatch):
    with kept_files.writable_process_scope(False):
        _run_daily_repass_test(home, monkeypatch)


def _run_daily_repass_test(home, monkeypatch):
    day = 86400
    clock = SimpleNamespace(now=int(time.time()) + 8 * day, monotonic=time.monotonic)
    clock.time = lambda: clock.now
    monkeypatch.setattr(activation, "time", clock)
    monkeypatch.setattr(bodies, "datetime", SimpleNamespace(now=lambda tz: datetime.fromtimestamp(clock.now, tz)))
    # home 默认固定在第八天。让引用核验和正文退件一起按以上时钟推进。
    monkeypatch.setattr(bodies, "retire_owner_short_bodies", retire_owner_short_bodies)
    cutoff = clock.now - 7 * day
    stores, expected, first = {}, {}, {}
    for owner in OWNERS:
        root = ensure_owner_home(home, owner_identity_from_owner_id(owner)).home_dir
        if owner != MAIN:
            _seed(root)
        store, old, old_id = _store(root, "single")
        rollback._materialize_legacy_short(store, store.get_record(old_id))
        expected[old] = old.read_bytes()
        # 行和文件分别恰好七天，首轮均不能退。
        with monkeypatch.context() as step:
            step.setattr(records, "time", SimpleNamespace(time=lambda: cutoff))
            recent = rollback._materialize_legacy_short(store, _write(store, "recent", "行在边界"))
        fresh = rollback._materialize_legacy_short(store, _write(store, "file", "文件在边界"))
        path = store._content_file(fresh.id)
        os.utime(path, (cutoff, cutoff))
        for row in (recent, fresh):
            expected[store._content_file(row.id)] = row.content.encode()
        stores[owner] = store, old

    runner = activation.Activation(home)
    _finish(runner)
    for owner, (store, old) in stores.items():
        assert control.status(home, owner=owner)["domains"][SHORT.name]["reason"] == "ready"
        cursor = first[owner] = _cursor(store)
        assert cursor["complete"] and cursor["entries"] == 1 and "cycle_generation" not in cursor
        assert not old.exists() and not _lock(old).exists()
        # 前台沿用本来的无票句柄，新增行在首轮上界外。
        prior = rollback._snapshot_inventory(store)
        late = rollback._materialize_legacy_short(store, _write(store, "late", "界外新增"), prior_inventory=prior)
        path = store._content_file(late.id)
        expected[path] = late.content.encode()
        with store._connection() as db:
            assert db.execute("SELECT rowid FROM records WHERE id=?", (late.id,)).fetchone()[0] > cursor["through"]

    clock.now += day - 1
    runner.notify(MAIN)
    runner.notify(MAIN)
    _finish(activation.Activation(home))
    assert _progress(home).get("cycle_generation", 0) == 0
    assert all(_cursor(store) == first[key] for key, (store, _) in stores.items())
    assert sum(p.is_file() and _lock(p).is_file() for p in expected) == 3 * len(stores)

    clock.now += 1
    _finish(activation.Activation(home))
    assert _progress(home)["cycle_generation"] == 1
    for key, (store, _) in stores.items():
        cursor = _cursor(store)
        assert cursor["epoch"] == first[key]["epoch"] and cursor["inventory"] == 1
        assert cursor["cycle_generation"] == 1 and cursor["complete"] and cursor["entries"] == 4
        assert cursor["after"] == cursor["through"] > first[key]["through"]
    assert all(not path.exists() and not _lock(path).exists() for path in expected)
    _restore(home)
    for path, raw in expected.items():
        assert path.read_bytes() == raw
        info = _lock(path).lstat()
        assert stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600
        assert info.st_nlink == 1 and info.st_size == 0


def test_pending_finishes_before_reopen_and_replays_do_not_restart(tmp_path, monkeypatch):
    env = local._fixture(tmp_path, monkeypatch)
    rollback._write_legacy(env.store, "first")
    assert local._activate(env)["state"] == "active"

    def pause(fd, name):
        raise local._Pause

    with monkeypatch.context() as step, pytest.raises(local._Pause):
        step.setattr(bodies, "_unlink", pause)
        local._complete(env)
    pending = _cursor(env.store)
    assert pending["pending"] and pending["pending_version"]
    assert not bodies._cursor_complete(dict(pending, complete=True))
    env.store = LocalStore(env.store.db_path)
    rollback._write_legacy(env.store, "next")

    def bind():
        assert bodies.activate_workspace(env.root, env.store, layout=env.layout, cycle_generation=1)["state"] == "active"
        return _cursor(env.store)

    assert bind() == pending and not env.store._short_body_ticket.done
    assert local._complete(env)["retired"] == 1
    settled = _cursor(env.store)
    assert settled["complete"] and settled["pending"] is None and "pending_version" not in settled
    assert local._activate(env)["state"] == "active" and _cursor(env.store) == settled
    restarted = bind()
    assert restarted["after"] is None and restarted["through"] > settled["through"]
    assert restarted["entries"] == 1 and restarted["cycle_generation"] == 1
    assert local._complete(env)["retired"] == 1
    last = _cursor(env.store)
    assert last["complete"] and last["entries"] == 2
    assert bind() == last and env.store._short_body_ticket.done
