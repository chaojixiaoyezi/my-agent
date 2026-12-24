"""仅临时双户，停服、安装和盘点沿用 wiring 的合成替身；中断均为普通异常。"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.local_storage import LocalStore, records, short_body_export
from agent_py_agent.agent.local_storage.schema import _read_local_state, _write_local_state
from agent_py_agent.agent.runtime_db.storage_generation import raise_storage_generation
from agent_py_agent.agent.user_space import local_store_short_body as domain
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.agent.user_space import storage_export as export
from agent_py_agent.agent.user_space.owner_resolver import (
    ensure_owner_home,
    owner_identity_from_owner_id,
)
from agent_py_agent.cli.parser import main
from agent_py_agent.tests import test_local_short_body_domain as local
from agent_py_agent.tests import test_storage_wiring as wiring


def _stamp(path):
    st = path.lstat()
    return st.st_ino, st.st_mode, st.st_ctime_ns, path.read_bytes()


def _snapshot_inventory(store):
    with store._connection() as conn:
        raw_cursor = _read_local_state(conn, records.SHORT_BODY_CURSOR)
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='maintenance_short_bodies'"
        ).fetchone() is not None
        rows = conn.execute("SELECT rid, version, present FROM maintenance_short_bodies").fetchall() if has_table else None
    return raw_cursor, rows


def _materialize_legacy_short(store, row, *, prior_inventory=None):
    from agent_py_agent.agent.local_storage.body_chunks import delete_stored_body_in

    path = local._path(store, row)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(row.content, encoding="utf-8")
    path.chmod(0o600)
    lock_path = path.with_suffix(".txt.lock")
    lock_path.touch(mode=0o600)
    lock_path.chmod(0o600)
    gate = records._derived_lock_path(store)
    gate_lock = gate.with_name(gate.name + ".lock")
    gate_lock.touch(mode=0o600)
    gate_lock.chmod(0o600)
    with store._connection() as conn:
        delete_stored_body_in(conn, row.id)
        if prior_inventory is not None:
            raw_cursor, rows = prior_inventory
            if raw_cursor is not None:
                _write_local_state(conn, records.SHORT_BODY_CURSOR, raw_cursor)
            if rows is not None:
                conn.execute("DELETE FROM maintenance_short_bodies")
                conn.executemany(
                    "INSERT INTO maintenance_short_bodies(rid, version, present) VALUES(?, ?, ?)",
                    [tuple(r) for r in rows],
                )
        conn.commit()
    return row


def _write_legacy(store, source, content="needle 正文", status="done", **extra):
    prior = _snapshot_inventory(store)
    return _materialize_legacy_short(store, local._write(store, source, content, status, **extra), prior_inventory=prior)


def _home(base, patch, stale):
    ctx = wiring.setup_toy(base.resolve(), patch)
    domains = wiring.core.DOMAINS + (state.LOCAL_STORE_SHORT_BODY,)
    patch.setattr(control, "ENABLED", (control.Entry(domains, None, None, None),))
    patch.setattr(domain, "discover_runtime_processes", lambda *a, **k: ctx.result)
    now = datetime.fromtimestamp(time.time() + 8 * 86400, timezone.utc)
    cases = []
    for key, generation in ((wiring.LOCAL, None), (wiring.USER, "2")):
        before = wiring.seed(ctx.home, key, generation)
        root = ctx.home / "owners" / key
        assert ensure_owner_home(ctx.home, owner_identity_from_owner_id(key)).home_dir == root
        assert raise_storage_generation(root / "runtime.db")
        for fixed in wiring.core.DOMAINS:
            json_io.write_private_json_file_atomic(root / fixed.sources[0].pattern, {"example": key})
            assert state.activate(root, fixed, ready=True).state == "imported"
        (root / "data/runtime.db").touch(mode=0o644)
        store = LocalStore(root / "workspace/runtime/workspaces/ws/local_store/local.db")
        rows = [_write_legacy(store, f"sample{i}", "" if stale and i == 2 else "abc") for i in range(10)]
        paths = [local._path(store, r) for r in rows]
        unchanged = {}
        if stale:
            for path, body in zip(paths[:3], (b"xyz", b"abcd", b"older"), strict=True):
                path.write_bytes(body)
                unchanged[path] = _stamp(path)
        for path in paths[-4:]:
            path.unlink()
            path.with_suffix(".txt.lock").unlink()
        assert domain.activate_workspace(root, store, layout=None)["state"] == "active"
        counts = local._complete(SimpleNamespace(root=root, store=store, now=now))
        assert counts["retired"] == 6 - len(unchanged)
        cases.append((root, before, paths, unchanged))
    return cases


@pytest.mark.parametrize("stale", [True, False])
def test_whole_home_restores_only_retired(tmp_path, monkeypatch, capsys, stale):
    cases = _home(tmp_path, monkeypatch, stale)
    errors, restore = [], short_body_export._restore_pages

    def observe(*args, **kwargs):
        try:
            return restore(*args, **kwargs)
        except ValueError as exc:
            errors.append(str(exc).split(":")[0])
            raise

    monkeypatch.setattr(short_body_export, "_restore_pages", observe)
    assert main(["storage", "export-back", "--all", "--json"]) == 0, errors
    messages = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [m["step"] for m in messages] == wiring.STEPS
    for root, before, paths, unchanged in cases:
        assert wiring.markers(root) == before and (root / "data/runtime.db").stat().st_size == 0
        assert not any(p.exists() for p in paths[-4:])
        assert all(p.read_bytes() == b"abc" for p in paths[len(unchanged):6])
        assert unchanged == {p: _stamp(p) for p in unchanged}
    report = messages[2]["short_bodies"]
    assert report["restored"] == (6 if stale else 12)
    if stale:
        assert report["skipped"] == {"differs": 2, "larger": 4}
        assert set(report["samples"]["larger"]) == {2, 3}


def _cursor(store):
    with store._connection() as db:
        raw = _read_local_state(db, records.SHORT_BODY_CURSOR)
        return None if raw is None else json.loads(raw)


@pytest.mark.parametrize("feishu", [False, True])
@pytest.mark.parametrize("point", ["pending", "body", "sidecar", "committed", "stage", "lowered"])
def test_resume_retirement_and_export(tmp_path, monkeypatch, feishu, point):
    env = local._fixture(tmp_path, monkeypatch, feishu=feishu)
    item = _write_legacy(env.store, "retired")
    never = local._path(env.store, _write_legacy(env.store, "never"))
    never.unlink()
    receipt = local._activate(env)
    spec = local._spec(env, receipt)
    path = local._path(env.store, item)
    if point in {"pending", "body", "sidecar"}:
        unlink = domain._unlink

        def stop(fd, name):
            if point != "pending":
                unlink(fd, name)
            if point != "sidecar" or name.endswith(".lock"):
                raise local._Pause

        with monkeypatch.context() as step, pytest.raises(local._Pause):
            step.setattr(domain, "_unlink", stop)
            local._complete(env)
        assert _cursor(env.store)["pending"]
    else:
        assert local._complete(env)["retired"] == 1
    env.store = LocalStore(env.store.db_path)
    if point in {"stage", "lowered"}:
        owner, method = ((export, "restore_storage_generation") if point == "lowered"
                         else (short_body_export, "_stage"))
        original = getattr(owner, method)

        def interrupted(*args, **kwargs):
            original(*args, **kwargs)
            raise local._Pause

        with monkeypatch.context() as step, pytest.raises(local._Pause):
            step.setattr(owner, method, interrupted)
            local._export(spec)
        assert _cursor(env.store) is not None
    assert local._export(spec) == 1
    assert path.read_bytes() == item.content.encode() and not never.exists()
    assert _cursor(env.store) is None and not list(path.parent.glob(".export-local-*"))
    stamp = _stamp(path)
    assert local._export(spec) == 1 and stamp == _stamp(path)


def test_positive_writes_follow_current_version_not_reused_rowid(tmp_path, monkeypatch):
    env = local._fixture(tmp_path, monkeypatch)
    store = env.store
    prior = [_write_legacy(store, key) for key in ("updated", "grown", "removed")]
    receipt = local._activate(env)
    assert local._complete(env)["retired"] == 3
    assert store.delete_record(prior[-1].id)
    fresh = local._write(store, "new", "distinct short")
    updated = local._write(store, "updated", "second")
    grown = local._write(store, "grown", "文" * 12001)
    grown_path = store.root / grown.content_path
    stamp = _stamp(grown_path)
    assert local._export(local._spec(env, receipt)) == 1
    assert _stamp(grown_path) == stamp
    for item in (fresh, updated):
        assert local._path(store, item).read_bytes() == item.content.encode()
    assert not local._path(store, prior[-1]).exists()


def test_existing_reappeared_leaf_is_not_opened_or_rewritten(tmp_path, monkeypatch):
    env = local._fixture(tmp_path, monkeypatch)
    old = _write_legacy(env.store, "retire")
    receipt = local._activate(env)
    assert local._complete(env)["retired"] == 1
    path = local._path(env.store, old)
    path.write_bytes(b"owner copy")
    stamp = _stamp(path)
    monkeypatch.setattr(short_body_export, "_read", lambda *a: pytest.fail("opened existing leaf"))
    assert local._export(local._spec(env, receipt)) == 1
    assert _stamp(path) == stamp


def test_legacy_cursor_is_not_an_inventory(tmp_path, monkeypatch):
    env = local._fixture(tmp_path, monkeypatch)
    old = _write_legacy(env.store, "retire")
    receipt = local._activate(env)
    assert local._complete(env)["retired"] == 1
    saved = _cursor(env.store)
    with env.store._connection() as db:
        legacy = {k: saved[k] for k in ("epoch", "after", "through", "complete", "pending")}
        _write_local_state(db, records.SHORT_BODY_CURSOR, json.dumps(legacy))
        db.commit()
    with pytest.raises(ValueError, match="LOCAL_STORE_EXPORT_INVENTORY"):
        local._export(local._spec(env, receipt))
    assert not local._path(env.store, old).exists() and wiring.markers(env.root)[0] == "3"


def test_multiple_pages_resume_without_recreating_first_page(tmp_path, monkeypatch):
    env = local._fixture(tmp_path, monkeypatch)
    rows = [_write_legacy(env.store, str(i)) for i in range(6)]
    receipt = local._activate(env)
    assert local._complete(env)["retired"] == 6
    assert env.store.delete_record(rows[-1].id)
    spec = local._spec(env, receipt)
    monkeypatch.setattr(short_body_export, "STORAGE_LANE_SLICE_ENTRIES", 2)
    first = local._path(env.store, rows[0])
    third = local._path(env.store, rows[2])
    finish = short_body_export._finish

    def stop(fd, temp, name, raw):
        finish(fd, temp, name, raw)
        if name == third.name:
            raise local._Pause

    with monkeypatch.context() as step, pytest.raises(local._Pause):
        step.setattr(short_body_export, "_finish", stop)
        local._export(spec)
    previous = [_stamp(p) for p in (first, third)]
    assert local._export(spec) == 1
    assert previous == [_stamp(p) for p in (first, third)]
    assert all(local._path(env.store, item).read_text() == item.content for item in rows[:-1])
    assert not local._path(env.store, rows[-1]).exists()
