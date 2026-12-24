"""A changing pin source must not invalidate independent evidence or permit stale deletion."""
from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from agent_py_agent.agent.local_storage import LocalStore, records
from agent_py_agent.agent.memory_store import candidates
from agent_py_agent.agent.memory_store import retention_scan as scan
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget
from agent_py_agent.agent.user_space import local_store_short_body
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.tests.test_memory_candidate_daily_v2 import _user_observation

NOW = 2_000_000_000.0


def _observe(index):
    return replace(_user_observation(message_id=f"busy-{index}"), subject_key=f"test.busy.{index}")


def _pins(home, limit=128):
    errors = []
    pins, complete = scan.current_retention_pins(home, (), errors, now=datetime.now(timezone.utc),
        scan_budget=RetentionScanBudget(limit, 8 * 1024 * 1024, float("inf")))
    assert not errors
    return pins if complete else None


def test_incremental_header_change_during_first_read_preserves_unaffected_rows(tmp_path, monkeypatch):
    home = ensure_my_agent_home(tmp_path)
    service = candidates.CandidateService(home.owner_memory_candidates_jsonl)
    service.observe_many([_observe(i) for i in range(96)])
    parsed = []
    original = candidates._parse_candidate_line

    def parse(raw, *args, **kwargs):
        row = original(raw, *args, **kwargs)
        parsed.append(row.candidate_id)
        return row

    monkeypatch.setattr(candidates, "_parse_candidate_line", parse)
    next_id = 96
    for tick in range(60):
        if tick % 5 == 1:
            service.observe(_observe(next_id))
            next_id += 1
        pins = _pins(home)
        if pins is not None:
            break
    else:
        pytest.fail("a new candidate every five slices prevented complete publication")
    assert all(f"busy-{i}" in pins.ids for i in range(next_id))
    assert len(parsed) <= next_id + 2


def test_indexed_row_change_replaces_only_its_own_contribution(tmp_path, monkeypatch):
    home = ensure_my_agent_home(tmp_path)
    service = candidates.CandidateService(home.owner_memory_candidates_jsonl)
    rows = service.observe_many([_observe(i) for i in range(36)])
    assert _pins(home, 10000) is not None
    service.transition(rows[5].candidate_id, "approved", reviewer="synthetic")
    service.observe(_observe(36))
    parsed = []
    original = candidates._parse_candidate_line

    def parse(raw, *args, **kwargs):
        row = original(raw, *args, **kwargs)
        parsed.append(row.candidate_id)
        return row

    monkeypatch.setattr(candidates, "_parse_candidate_line", parse)
    pins = _pins(home, 10000)
    assert pins and {"busy-0", "busy-5", "busy-36"} <= pins.ids
    assert len(parsed) == 2


def _write(store, source, **extra):
    return store.upsert_record(source_type="gateway_request", source_id=source, title=source, content=source,
                               metadata={"status": "done", **extra})


def _store(tmp_path, count):
    from agent_py_agent.agent.local_storage.body_chunks import row_revision

    store = LocalStore(tmp_path / "local.db")
    with store.connection_batch():
        rows = [_write(store, f"key-{i}", run_id="linked" if i < 2 else f"solo-{i}") for i in range(count)]
    with sqlite3.connect(store.db_path) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("UPDATE records SET created_at=?,updated_at=?", (NOW - 40 * 86400,) * 2)
        for row in conn.execute("SELECT id,content_path,content_hash,created_at,updated_at FROM records").fetchall():
            rev = row_revision(row)
            conn.execute("UPDATE ls_body_revision SET revision=? WHERE record_id=?", (rev, row["id"]))
            conn.execute("UPDATE ls_body SET revision=? WHERE record_id=?", (rev, row["id"]))
    return store, rows


def _stored_content_path(store, record_id):
    with sqlite3.connect(store.db_path) as conn:
        return conn.execute("SELECT content_path FROM records WHERE id=?", (record_id,)).fetchone()[0]


@pytest.mark.parametrize("ref", ["key-1", "record", "path"])
def test_changing_ref_sets_converge_and_protect_the_whole_late_group(tmp_path, ref):
    store, rows = _store(tmp_path, 36)
    protected = {"record": rows[1].id, "path": _stored_content_path(store, rows[1].id)}.get(ref, ref)
    deleted = set()
    for tick in range(64):
        refs = {f"rotating-{tick}"}
        if tick >= 2:
            refs.add(protected)
        report = store.prune_derived_records(now=NOW, max_scan=5, max_delete=5, protected_refs=refs)
        assert report["scanned"] <= 5
        deleted.update(report["deleted_ids"])
        assert not deleted.intersection({rows[0].id, rows[1].id})
        if not report["partial"]:
            break
    assert deleted == {r.id for r in rows[2:]}
    assert all(store.get_record(r.id) for r in rows[:2])


def _proof(store, refs, expected):
    plan = records._DerivedPrunePlan(NOW - 7 * 86400, records.DERIVED_PRUNABLE_SOURCE_TYPES,
                                     frozenset(refs), frozenset(refs), 0)
    with store._connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        assert records._projection_ready(conn, plan)
        proof = local_store_short_body._proof(store, conn, plan)
        for target, safe in expected:
            row = conn.execute("SELECT * FROM records WHERE id=?", (target.id,)).fetchone()
            path = records.managed_body(store, row)
            assert records._unreferenced(conn, row, path, plan, plan.cutoff, proof) is safe
        conn.rollback()


def test_short_body_view_accounts_for_dirty_bridge_alias_and_new_pin(tmp_path):
    store, rows = _store(tmp_path, 270)
    for _ in range(20):
        report = store.prune_derived_records(now=NOW, max_scan=100, max_delete=0, protected_refs=())
        if report["cursor"]["phase"] == "delete":
            break
    _write(store, "bridge", run_id="linked", status="running")
    alias = store.upsert_record(source_type="memory", source_id="alias", title="alias", content="alias")
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("UPDATE records SET content_path=? WHERE id=?", (_stored_content_path(store, rows[2].id), alias.id))
    _proof(store, {rows[3].id}, [(rows[0], False), (rows[2], False), (rows[3], False), (rows[4], True)])
    # A bounded view must fail closed instead of ignoring a long queue.
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("UPDATE records SET title=title")
    with store._connection() as conn:
        plan = records._DerivedPrunePlan(NOW, records.DERIVED_PRUNABLE_SOURCE_TYPES, frozenset(), frozenset(), 0)
        assert not records._projection_ready(conn, plan)
        with pytest.raises(BlockingIOError, match="LOCAL_STORE_PROJECTION_PENDING"):
            local_store_short_body._proof(store, conn, plan)
