"""合成全户升级、二次回退与恢复中断。安装、停服及盘点只使用本测试的替身。"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.local_storage import LocalStore
from agent_py_agent.agent.memory_store import MemoryRetentionPolicy
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import core_state as core
from agent_py_agent.agent.user_space import local_store_short_body as bodies
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.agent.user_space import storage_activation as activation
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.agent.user_space import storage_export as export
from agent_py_agent.agent.user_space import storage_handoff as batch
from agent_py_agent.agent.user_space.owner_resolver import (
    ensure_owner_home,
    owner_identity_from_owner_id,
)
from agent_py_agent.tests import test_storage_wiring as wiring
from agent_py_agent.tests.test_storage_enabled import _finish

OWNERS = (wiring.LOCAL, wiring.USER, "providers/feishu/users/ou_synth_0002")
SHORT = state.LOCAL_STORE_SHORT_BODY


def _file(root, domain):
    return root / domain.sources[0].pattern


def _write(store, key, content):
    return store.upsert_record(source_type="gateway_request", source_id=key, title=key,
                               content=content, metadata={"status": "done"})


def _home(tmp_path, patch):
    entries = control.ENABLED
    ctx = wiring.setup_toy(tmp_path.resolve(), patch)
    patch.setattr(control, "ENABLED", entries)
    assert control.domains() == (*core.DOMAINS, SHORT)
    patch.setattr(bodies, "discover_runtime_processes", wiring.fence.discover_runtime_processes)
    later = datetime.now(UTC) + timedelta(days=8)
    retire = bodies.retire_owner_short_bodies
    patch.setattr(bodies, "retire_owner_short_bodies", lambda root, store, *, now: retire(root, store, now=later))
    ctx.roots = [ctx.home / "owners" / key for key in OWNERS]
    ctx.before, ctx.items, ctx.stores = {}, {}, {}
    for key, root in zip(OWNERS, ctx.roots, strict=True):
        assert ensure_owner_home(ctx.home, owner_identity_from_owner_id(key)).home_dir == root
        with RuntimeRepository(root / "runtime.db").transaction() as db:
            db.execute("SELECT 1")
        ctx.before[root] = wiring.markers(root)
        for domain in core.DOMAINS:
            json_io.write_private_json_file_atomic(_file(root, domain), {"example": 1})
        store = LocalStore(root / "workspace/runtime/workspaces/ws/local_store/local.db")
        ctx.stores[root] = store.db_path
        ctx.items[root] = [_write(store, f"item-{n}", f"body-{n}") for n in range(3)]
    return ctx


def _export(ctx):
    errors = []

    def observe(original):
        def run(*args, **kwargs):
            try:
                return original(*args, **kwargs)
            except state.OwnerStateError as exc:
                errors.append(exc.code)
                raise
        return run

    with pytest.MonkeyPatch.context() as step:
        step.setattr(batch, "freeze", observe(batch.freeze))
        step.setattr(export, "export_back", observe(export.export_back))
        assert wiring.main(["storage", "export-back", "--all"]) == 0, errors
    assert not control.pending(ctx.home)
    assert {root: wiring.markers(root) for root in ctx.roots} == ctx.before


def _first(ctx):
    _finish(ctx.runner)
    for root in ctx.roots:
        assert state.domain_moved_exact(root, SHORT)
        assert not any(LocalStore(ctx.stores[root])._content_file(row.id).exists() for row in ctx.items[root])


def _foreground(root, domain, saved, *, moved):
    path = _file(root, domain)
    with core.writer(path, domain) as current:
        assert current.require_route() is moved
        if moved:
            current.publish(saved)
        else:
            json_io.write_private_json_file_atomic_unlocked(path, saved)


def _phases(root):
    with state._owner(root) as owner:
        with state._state(owner, state._read_ticket(owner)) as (db, _):
            return dict(db.execute("SELECT domain,state FROM meta"))


@pytest.mark.parametrize("case", ["unbound", "legal_hold", "missing", "all_exported"])
def test_reupgrade_with_file_owned_domains(tmp_path, monkeypatch, case):
    ctx = _home(tmp_path, monkeypatch)
    _first(ctx)
    _export(ctx)
    root = ctx.roots[1]
    for domain in core.DOMAINS:
        _foreground(root, domain, {"old": 2}, moved=False)
    if case == "missing":
        _file(root, core.CURSOR).unlink()
    if case == "legal_hold":
        policy = bodies.owner_retention_view(root).owner_retention_json
        json_io.write_private_json_file_atomic(policy, MemoryRetentionPolicy(legal_hold=True).to_dict())
    activate = activation._entry

    def interrupted(target, entry, *args):
        if target == root and (case == "all_exported" or case == "unbound" and entry.prepare):
            raise InterruptedError
        return activate(target, entry, *args)

    with monkeypatch.context() as step:
        step.setattr(activation, "_entry", interrupted)
        runner = activation.Activation(ctx.home)
        for _ in range(16):
            runner.tick()
            if all(activation._raised(r) for r in ctx.roots):
                break
    assert all(activation._raised(r) for r in ctx.roots)
    phases = _phases(root)
    if case == "legal_hold":
        assert control.status(ctx.home, owner=wiring.USER)["domains"][SHORT.name]["reason"] == "legal_hold"
    if case == "missing":
        assert phases[core.CURSOR.name] == "exported"
    else:
        assert phases[SHORT.name] == "exported"
    untouched = {}
    for domain in core.DOMAINS:
        path = _file(root, domain)
        if case == "missing" and domain is core.CURSOR:
            continue
        moved = phases[domain.name] == "imported"
        _foreground(root, domain, {"latest": 3}, moved=moved)
        if not moved:
            untouched[path] = path.stat().st_ino
    _export(ctx)
    assert set(_phases(root).values()) == {"exported"}
    for domain in core.DOMAINS:
        path = _file(root, domain)
        if case == "missing" and domain is core.CURSOR:
            assert not path.exists()
        else:
            assert json.loads(path.read_bytes()) == {"latest": 3}
    assert all(path.stat().st_ino == inode for path, inode in untouched.items())
    for r in ctx.roots:
        store = LocalStore(ctx.stores[r])
        for row in ctx.items[r]:
            assert store._content_file(row.id).read_bytes() == row.content.encode()
    _export(ctx)


def test_file_writer_during_first_import_is_folded_before_freeze(tmp_path, monkeypatch):
    ctx = _home(tmp_path, monkeypatch)
    root = ctx.roots[0]
    path = _file(root, core.MAINTENANCE)
    confirm = state._confirm

    def publish_then_check(owner, domain, *args):
        if owner.path.parent == root and domain is core.MAINTENANCE:
            json_io.write_private_json_file_atomic(path, {"example": 2})
        return confirm(owner, domain, *args)

    with monkeypatch.context() as step:
        step.setattr(state, "_confirm", publish_then_check)
        ctx.runner.tick()
    assert _phases(root)[core.MAINTENANCE.name] == "delta_pending"
    _export(ctx)
    assert json.loads(path.read_bytes()) == {"example": 2}


@pytest.mark.parametrize("point", [1, 2, 3])
def test_ordinary_interruption_after_lower_does_not_freeze_old_writers(tmp_path, monkeypatch, point):
    ctx = _home(tmp_path, monkeypatch)
    _first(ctx)
    lowered = []
    restore = export.restore_storage_generation

    def stop(path, **kwargs):
        result = restore(path, **kwargs)
        assert result
        lowered.append(path.parent)
        if len(lowered) == point:
            raise InterruptedError
        return result

    with monkeypatch.context() as step:
        step.setattr(export, "restore_storage_generation", stop)
        assert wiring.main(["storage", "export-back", "--all"]) == 1
    assert len(lowered) == point and control.pending(ctx.home)
    for root in lowered:
        for domain in core.DOMAINS:
            _foreground(root, domain, {"after": point}, moved=False)
        store = LocalStore(ctx.stores[root])
        assert _write(store, "item-0", "updated").id == ctx.items[root][0].id
        assert store.delete_record(ctx.items[root][1].id)
    _export(ctx)
    for root in lowered:
        assert all(json.loads(_file(root, d).read_bytes()) == {"after": point} for d in core.DOMAINS)
        store = LocalStore(ctx.stores[root])
        assert store.get_record(ctx.items[root][0].id).content == "updated"
        assert store.get_record(ctx.items[root][1].id) is None
    with control.snapshot(ctx.home) as db:
        assert control.read(db, "handoff")["owners"] == 3
