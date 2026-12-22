"""The empty, pre-471 and current K2a catalogs on independent synthetic owners."""
from __future__ import annotations

import json

import pytest

from agent_py_agent.agent.local_storage.short_body_ticket import SHORT_BODY_CURSOR
from agent_py_agent.agent.user_space import local_store_short_body as bodies
from agent_py_agent.tests import test_local_short_body_domain as local

_CUTOFF = 1_750_000_000
# Freeze what the old writer actually published, including sqlite_schema whitespace.
_LEGACY_DDL = """CREATE TABLE maintenance_short_bodies(
        rid INTEGER PRIMARY KEY, version BLOB NOT NULL, present TEXT)"""


@pytest.fixture(params=[False, True], ids=["local-main", "feishu"])
def env(tmp_path, monkeypatch, request):
    from types import SimpleNamespace

    from agent_py_agent.agent.memory_store import retention_scan_budget

    now = [retention_scan_budget.time.monotonic()]
    # g/g2 的 PIN_SCAN_PENDING 发生在 DDL 前置扫描；这里仍真扫条目和字节，逻辑钟不靠机器速度。
    monkeypatch.setattr(retention_scan_budget, "time", SimpleNamespace(monotonic=lambda: now[0]))
    return local._fixture(tmp_path, monkeypatch, feishu=request.param)


def _legacy_empty(env, ddl=_LEGACY_DDL):
    epoch = bodies._generation(env.root, require_ticket=True)
    assert epoch
    cursor = dict(epoch=epoch, inventory=1, pending=None, complete=True, after=None,
                  through=None, entries=0, skipped={}, samples={})
    with env.store._connection() as db, db:
        db.execute(ddl)
        db.execute("INSERT INTO metadata(key,value) VALUES(?,?)", (SHORT_BODY_CURSOR, json.dumps(cursor)))


def _step(store, cutoff):
    result = store.prune_derived_records(before=cutoff, max_scan=2, max_delete=0)
    assert not result["deleted_ids"] and result["scanned"] <= 2
    return result["cursor"]["phase"]


def _complete_projection(store):
    for i in range(5):
        store.upsert_record(source_type="note", source_id=f"sample-{i}", title="note", content="sample")
    for _ in range(32):
        if _step(store, _CUTOFF) == "complete":
            return
    pytest.fail("synthetic projection did not complete")


def _version(store):
    with store._connection() as db:
        return db.execute("PRAGMA main.schema_version").fetchone()[0]


@pytest.mark.parametrize("legacy", [False, True], ids=["activation", "upgrade"])
def test_known_ddl_preserves_complete_projection(env, legacy):
    if legacy:
        _legacy_empty(env)
    _complete_projection(env.store)
    before = _version(env.store)
    assert local._activate(env)["state"] == "active"
    assert _version(env.store) - before == (2 if legacy else 3)
    assert _step(env.store, _CUTOFF + 60) == "delete"


def test_other_ddl_in_activation_window_restarts_projection(env):
    _complete_projection(env.store)
    assert local._activate(env)["state"] == "active"
    with env.store._connection() as db, db:
        db.execute("CREATE TABLE example_catalog_note(label TEXT)")
    assert _step(env.store, _CUTOFF + 60) == "reset"


def test_changed_declaration_restarts_projection(env):
    assert local._activate(env)["state"] == "active"
    _complete_projection(env.store)
    # Ordinary additive migration on an isolated database, not a catalog rewrite.
    with env.store._connection() as db, db:
        db.execute("ALTER TABLE maintenance_short_body_due ADD COLUMN local_note TEXT")
    assert _step(env.store, _CUTOFF + 60) == "reset"


def test_same_columns_but_different_sql_does_not_count_as_known_upgrade(env):
    # A separate, empty legacy fixture with ordinary one-line DDL: identical
    # columns, not the catalog text emitted by the released writer. No replacement.
    _legacy_empty(env, " ".join(_LEGACY_DDL.split()))
    _complete_projection(env.store)
    before = _version(env.store)
    assert local._activate(env)["state"] == "active"
    assert _version(env.store) - before == 2  # exactly the same as the known upgrade
    assert _step(env.store, _CUTOFF + 60) == "reset"


def test_export_cleanup_restarts_projection(env):
    receipt = local._activate(env)
    assert receipt["state"] == "active"
    _complete_projection(env.store)
    assert local._export(local._spec(env, receipt)) == 1
    with env.store._connection() as db:
        assert not db.execute("SELECT name FROM main.sqlite_schema WHERE name IN "
                              "('maintenance_short_bodies','maintenance_short_body_due','maintenance_short_body_due_at')").fetchall()
    assert _step(env.store, _CUTOFF + 60) == "reset"
