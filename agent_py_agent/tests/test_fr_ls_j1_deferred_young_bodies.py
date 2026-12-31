"""K2a revisits are hints in local.db, not a second proof of removal or export."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import write_private_json_file_atomic
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.local_storage import LocalStore, records
from agent_py_agent.agent.local_storage.schema import _read_local_state
from agent_py_agent.agent.memory_store import retention_scan_budget
from agent_py_agent.agent.user_space import local_store_short_body as bodies
from agent_py_agent.tests import test_local_short_body_domain as local
from agent_py_agent.tests.test_fr_ls_body_read import OLD, _doctor
from agent_py_agent.tests.test_fr_ls_body_read import old_tree as old_tree

DAY = 86400
DUE = "maintenance_short_body_due"
BASE_TIME = 1_900_000_000
OLD_READ = """
import json, sys
from pathlib import Path
from agent_py_agent.agent.local_storage import LocalStore
s = LocalStore(Path(sys.argv[1]))
expected = json.loads(sys.argv[2])
for key, content in expected:
    assert s.get_record(key).content == content
    assert any(row.id == key and row.content == content for row in s.search('needle'))
assert not s.missing_content_files()
"""


def _setup(tmp_path, mp, *, feishu=False, stores=1):
    env = local._fixture(tmp_path, mp, feishu=feishu)
    env.stores = [env.store]
    for i in range(1, stores):
        env.stores.append(LocalStore(env.store.db_path.parents[2] / f"ws-{i}/local_store/local.db"))
    env.ts = BASE_TIME
    mp.setattr(bodies, "datetime", SimpleNamespace(now=lambda tz: datetime.fromtimestamp(env.ts, tz)))
    env.plan = bodies.WorkspacePass().plan
    return env


def _add(store, key, stamp, mp, *, mtime=None, **meta):
    with mp.context() as step:
        step.setattr(records, "time", SimpleNamespace(time=lambda: stamp))
        row = local._write(store, key, f"needle {key}", **meta)
    path = local._path(store, row)
    os.utime(path, (mtime if mtime is not None else stamp,) * 2)
    return row


def _read(store):
    with store._connection() as db:
        cursor = json.loads(_read_local_state(db, records.SHORT_BODY_CURSOR) or "null")
        due = None if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (DUE,)).fetchone() else [
            tuple(entry) for entry in db.execute("SELECT rid, version, due, reason FROM maintenance_short_body_due ORDER BY rid")]
        inventory = [] if not cursor else [tuple(r) for r in db.execute(
            "SELECT rid,version FROM maintenance_short_bodies ORDER BY rid")]
        return cursor, due, inventory


def _tick(env, *, generation=0):
    work = bodies.WorkspacePass(layout=env.layout, plan=env.plan, cycle_generation=generation)
    if not bodies.eligible(env.root, work=work):
        assert work.reason in {"references_pending"}, work.reason
        return work.reason, None
    result = bodies.activate_stores(env.root, ready=True, proof_for=None, deadline_s=float("inf"), work=work)
    code = result[bodies.state.LOCAL_STORE_SHORT_BODY.name][0].state
    # 还有别的库没切换时，“只切换”的那一拍说本拍到此为止。
    assert code in {"imported", "more", "references_pending", "yielded", "RETIRE_BUDGET_EXHAUSTED"}, code
    return code, work.selected


def _settle(env, *, generation=0):
    for _ in range(128):
        code, _ = _tick(env, generation=generation)
        if code == "imported":
            return
    pytest.fail("synthetic owner did not settle")


def _exists(s, r):
    path = local._path(s, r)
    assert path.is_file() == path.with_suffix(".txt.lock").is_file()
    return path.is_file()


@pytest.mark.parametrize("feishu", [False, True])
def test_three_stores_revisit_young_without_new_rowids(tmp_path, monkeypatch, feishu):
    env = _setup(tmp_path, monkeypatch, feishu=feishu, stores=3)
    rows = [(s, [_add(s, f"age-{a}", env.ts - a * DAY, monkeypatch) for a in range(1, 7)]) for s in env.stores]
    _settle(env)
    assert all(_read(s)[0]["complete"] and all(_exists(s, r) for r in group) for s, group in rows)
    env.ts += 8 * DAY
    _settle(env, generation=1)  # multi-store owners do not owe a new full round
    for s, group in rows:
        assert not any(_exists(s, r) for r in group)
        assert _read(s)[1] == [] and len(_read(s)[2]) == len(group)
        assert all(s.get_record(r.id).content == r.content for r in group)
        assert {(r.id, r.content) for r in s.search("needle", limit=len(group))} == {(r.id, r.content) for r in group}
        assert _doctor(s)["ok"]


def test_rewrite_and_newer_body_clock_both_postpone_until_strictly_seven_days(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch, stores=2)
    s = env.store
    r = _add(s, "rewrite", env.ts - DAY, monkeypatch, mtime=env.ts)
    _settle(env)
    entry = _read(s)[1][0]
    assert entry[2:] == (BASE_TIME + 7 * DAY, "recent")
    env.ts += 3 * DAY
    new = _add(LocalStore(s.db_path), "rewrite", env.ts, monkeypatch)
    assert new.id == r.id
    env.ts = BASE_TIME + 8 * DAY
    _settle(env)
    refreshed = _read(s)[1][0]
    assert _exists(s, r) and entry[1] != refreshed[1] and refreshed[2:] == (BASE_TIME + 10 * DAY, "recent")
    env.ts = BASE_TIME + 10 * DAY
    _settle(env)
    assert _exists(s, r)
    env.ts += 1
    _settle(env)
    assert not _exists(s, r) and len(_read(s)[2]) == 1


def test_only_an_old_unpinned_row_retires_next_visit(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch, stores=2)
    s = env.store
    old, young = (_add(s, key, env.ts - age * DAY, monkeypatch) for key, age in (("old", 9), ("young", 1)))
    source = env.root / "conversations/threads/demo.json"

    def hold(refs):
        write_private_json_file_atomic(source, ConversationThread("demo", "demo", metadata={"source_ref": refs}).to_dict())

    hold([old.id, young.id])
    _settle(env)
    env.ts += DAY
    _settle(env)
    assert _exists(s, old) and _exists(s, young)
    hold([])
    env.ts += DAY + 1
    _settle(env)
    assert not _exists(s, old) and _exists(s, young)


def test_ordinary_restart_between_due_pages_is_exact_once(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch, stores=2)
    s = env.store
    rows = [_add(s, f"again-{i}", env.ts - DAY, monkeypatch) for i in range(6)]
    _settle(env)
    env.ts += 8 * DAY
    scan = bodies._scan
    pages = []

    def two(store, ticket, conn, pins, plan, budget, idle):
        # Only cap the already-qualified body page. The number of previous reference
        # attempts is not a protocol (a references_pending call need not have a body pass).
        budget.max_entries = min(2, budget.max_entries)
        result = scan(store, ticket, conn, pins, plan, budget, idle)
        if store.db_path == s.db_path and result.get("checked"):
            pages.append(result)
        return result

    with monkeypatch.context() as step:
        step.setattr(bodies, "_scan", two)
        for _ in range(128):
            _tick(env)
            if pages:
                break
    count = len(_read(s)[2])
    assert len(pages) == 1 and 0 < count == pages[0]["checked"] <= 2 < len(rows)
    assert pages[0]["counts"]["retired"] == count
    before = _read(s)[2]
    env.plan = bodies.WorkspacePass().plan  # a fresh controller with no scheduling state
    _settle(env)
    assert all(not _exists(s, r) for r in rows)
    cursor, queued, inventory = _read(s)
    assert not queued and cursor["entries"] == len(inventory) == len(rows)
    assert set(before).issubset(inventory)


def test_two_siblings_share_the_owner_page_and_due_index(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch, stores=2)
    a, b = env.stores
    old = [_add(a, f"big-{i}", env.ts - DAY, monkeypatch) for i in range(10)]
    small = [_add(b, f"small-{i}", env.ts - DAY, monkeypatch) for i in range(10)]
    _settle(env)
    # 19,990 synthetic orphan hints model rows already erased by the foreground.
    # Looking them up must not block the sibling or invent a positive restore witness.
    with a._connection() as db, db:
        db.executemany("INSERT INTO maintenance_short_body_due VALUES (?,?,?,'recent')",
                       ((1000 + i, bytes(32), env.ts + DAY) for i in range(19_990)))
        assert db.execute("SELECT COUNT(*) FROM maintenance_short_body_due").fetchone()[0] == 20_000
        query = db.execute("EXPLAIN QUERY PLAN SELECT rid,version FROM maintenance_short_body_due "
                           "WHERE due<=? ORDER BY due LIMIT 8", (env.ts,)).fetchall()
        assert "INDEX" in " ".join(r[-1] for r in query)
    env.ts += 8 * DAY
    # This test isolates owner rotation. Give the small store sufficient wall-clock
    # budget for ten genuine removals; retain the product's 128-entry and byte caps.
    # The paired controller measurement uses the unchanged real 75 ms default.
    monkeypatch.setattr(retention_scan_budget, "RETENTION_SCAN_SLICE_MS", 5000)
    scan = bodies._scan
    admissions = []
    selected = []
    at_first_sibling = None

    def observe(store, ticket, conn, pins, plan, budget, idle):
        limit = budget.max_entries - budget.entries
        result = scan(store, ticket, conn, pins, plan, budget, idle)
        if result.get("checked"):
            admissions.append((store.db_path, result["checked"], result["counts"].get("retired", 0)))
            assert 0 < result["checked"] <= limit
        return result

    monkeypatch.setattr(bodies, "_scan", observe)
    for _ in range(128):
        _, path = _tick(env)
        if path:
            selected.append(path)
        if path == b.db_path and at_first_sibling is None:
            with a._connection() as db:
                at_first_sibling = db.execute("SELECT count(*) FROM maintenance_short_body_due").fetchone()[0]
        if any(p == b.db_path for p, _, _ in admissions):
            break
    assert b.db_path in selected[:2] and at_first_sibling is not None
    assert 20_000 - at_first_sibling <= retention_scan_budget.RETENTION_SCAN_SLICE_ENTRIES
    assert [entry for entry in admissions if entry[0] == b.db_path] == [(b.db_path, 10, 10)]
    assert not any(_exists(b, r) for r in small) and len(_read(a)[2]) <= len(old)


def test_strict_age_pins_and_single_store_daily_repass_stay_intact(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch)
    s = env.store
    early = _add(s, "early", env.ts - 7 * DAY, monkeypatch)
    held = _add(s, "held", env.ts - 9 * DAY, monkeypatch)
    source = env.root / "conversations/threads/demo.json"
    write_private_json_file_atomic(source, ConversationThread("demo", "demo", metadata={"source_ref": [held.id]}).to_dict())
    _settle(env)
    assert _exists(s, early) and _exists(s, held)
    env.ts += DAY
    _settle(env, generation=1)
    assert not _exists(s, early) and _exists(s, held)
    assert _read(s)[0]["cycle_generation"] == 1


@pytest.mark.parametrize("feishu", [False, True])
def test_export_closes_inventory_and_both_old_readers_use_separate_copies(tmp_path, monkeypatch, feishu, old_tree):
    env = _setup(tmp_path, monkeypatch, feishu=feishu)
    s = env.store
    rows = [_add(s, "first", env.ts - 9 * DAY, monkeypatch), _add(s, "later", env.ts - DAY, monkeypatch)]
    receipt = local._activate(env)
    assert receipt["state"] == "active"
    _settle(env)
    env.ts += 8 * DAY
    _settle(env, generation=1)  # both versions retire both rows on their normal single-store pass
    assert all(not _exists(s, r) for r in rows)
    assert local._export(local._spec(env, receipt)) == 1
    assert _read(s) == (None, None, [])
    for rev in OLD:
        src = old_tree(rev)
        copy = tmp_path / ("exported-" + rev[:9])
        shutil.copytree(s.root, copy)
        expected = json.dumps([(r.id, r.content) for r in rows])
        subprocess.run([sys.executable, "-X", "gil=0", "-c", OLD_READ, str(copy / "local.db"), expected],
                       cwd=src, env=dict(os.environ, PYTHONPATH=str(src)), check=True, timeout=90)


def test_legacy_completed_round_is_seeded_once(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch, stores=2)
    s = env.store
    row = _add(s, "legacy-young", env.ts - DAY, monkeypatch)
    # Build a supported pre-J1 completed inventory from scratch, not by modifying a live epoch.
    # On the old release the completed initial pass had visited this still-young record.
    epoch = bodies._generation(env.root, require_ticket=True)
    with s._connection() as db, db:
        rid = db.execute("SELECT rowid FROM records WHERE id=?", (row.id,)).fetchone()[0]
        db.execute("CREATE TABLE maintenance_short_bodies(rid INTEGER PRIMARY KEY, version BLOB NOT NULL, present TEXT)")
        cursor = dict(epoch=epoch, inventory=1, after=rid, through=rid, complete=True,
                      pending=None, entries=0, skipped={}, samples={})
        db.execute("INSERT INTO metadata(key,value) VALUES(?,?)", (records.SHORT_BODY_CURSOR, json.dumps(cursor)))
    _settle(env)
    seeded, queued, inventory = _read(s)
    assert seeded["due_table"] == 1 and seeded["complete"] and len(queued) == 1 and not inventory
    later = _add(LocalStore(s.db_path), "after-upper", env.ts - DAY, monkeypatch)
    _settle(env)
    assert _read(s) == (seeded, queued, inventory) and _exists(s, later)
    env.ts += 8 * DAY
    _settle(env)
    assert not _exists(s, row) and _exists(s, later)


def test_terminal_clock_and_daily_open_run_are_hints_only(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch, stores=2)
    s = env.store
    closed = _add(s, "closed", env.ts - 10 * DAY, monkeypatch, completed_at=env.ts - DAY)
    opened = _add(s, "opening", env.ts - 10 * DAY, monkeypatch, status="running")
    _settle(env)
    assert [(round(due - env.ts), reason) for _, _, due, reason in _read(s)[1]] == [
        (6 * DAY, "recent_run"), (DAY, "open_run")]
    env.ts += 8 * DAY
    _settle(env)
    assert not _exists(s, closed) and _exists(s, opened)
    assert _read(s)[1][0][3] == "open_run"


def test_published_due_intent_resumes_after_an_ordinary_stop(tmp_path, monkeypatch):
    env = _setup(tmp_path, monkeypatch, stores=2)
    s = env.store
    row = _add(s, "resume", env.ts - DAY, monkeypatch)
    _settle(env)
    env.ts += 8 * DAY
    publish = bodies._publish_pending
    seen = []

    def stop_at_durable_boundary(page, pending):
        publish(page, pending)
        seen.append(pending[0])
        raise InterruptedError("fixture stopping before unlink")

    with monkeypatch.context() as step:
        step.setattr(bodies, "_publish_pending", stop_at_durable_boundary)
        for _ in range(48):
            work = bodies.WorkspacePass(layout=env.layout, plan=env.plan)
            if bodies.eligible(env.root, work=work):
                bodies.activate_stores(env.root, ready=True, proof_for=None, deadline_s=float("inf"), work=work)
            if seen:
                break
    cursor, queued, inv = _read(s)
    assert seen and cursor["pending"][0] == seen[0] and queued and not inv and _exists(s, row)
    env.plan = bodies.WorkspacePass().plan
    _settle(env)
    c, queued, inv = _read(s)
    assert not _exists(s, row) and not queued and len(inv) == c["entries"] == 1 and not c["pending"]
