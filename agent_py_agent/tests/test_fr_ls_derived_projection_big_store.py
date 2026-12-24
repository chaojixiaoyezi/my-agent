"""Ordinary same-owner histories: an unfinished reference proof can maintain only an unpublished index."""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone

import pytest

from agent_py_agent.agent.common.json_io import write_private_json_file_atomic
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.local_storage import LocalStore, records
from agent_py_agent.agent.local_storage.fts_upgrade import fts_upgrade_tick_scope
from agent_py_agent.agent.memory_store import retention_scan as scan
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget
from agent_py_agent.agent.user_space import owner_maintenance as maintenance
from agent_py_agent.agent.user_space.home_layout_v2 import owner_retention_view
from agent_py_agent.agent.user_space.owner_policy_seed_payloads import default_retention_payload

NOW = datetime(2030, 6, 1, tzinfo=timezone.utc)
CUTOFF = NOW.timestamp() - records.DERIVED_RECORD_TTL_SECONDS


@pytest.fixture(params=["local/main", "providers/feishu/users/ordinary"])
def owner(tmp_path, request):
    view = owner_retention_view(tmp_path / "owners" / request.param)
    write_private_json_file_atomic(view.owner_retention_json, default_retention_payload())
    yield view
    with scan._PIN_BUILDS_LOCK:
        resident = scan._CURRENT_PIN_BUILDS.pop(view.owner_home_dir, None)
    if resident:
        resident.close()


def _note_rows(store, count):
    with store._connection() as db:
        db.executemany("INSERT INTO records(id, source_type, source_id, title, content_path, content_hash, "
                       "created_at, updated_at) VALUES(?, 'note', ?, 'ordinary', ?, '', 1, 1)",
                       ((f"note-{i}", f"note-{i}", f"files/note-{i}.txt") for i in range(count)))
        db.commit()


def _job(store):
    with store._connection() as db:
        result = db.execute("SELECT value FROM metadata WHERE key='derived_scan_cursor'").fetchone()
        return json.loads(result[0]) if result else {}


def _all_ids(store):
    with store._connection() as db:
        return {row[0] for row in db.execute("SELECT id FROM records")}


def _pending_tick(owner):
    # 跟随 b5c94056b：一拍做多少由 tick 的 max_steps 决定。墙钟期限放宽到 60 秒只防卡死；
    # 原来的 1 秒在机器高负载时先到期，一拍做得更少，用例就红了（本机负载 100+ 时三次见到，CI 也见过）。
    with fts_upgrade_tick_scope(deadline=time.monotonic() + 60):
        return maintenance._prune_local_store_derived_records(owner.owner_home_dir, now=NOW)


def _short_view(monkeypatch):
    # A normal cold build cannot finish with one entry; no sources, decisions or clocks are substituted.
    monkeypatch.setattr(RetentionScanBudget, "default", classmethod(lambda cls, config=None:
                        cls(1, 1024, float("inf"))))


def _run_source(owner, ref):
    write_private_json_file_atomic(owner.owner_memory_curator_runs_dir / "ordinary.json", {"source_ref": ref})


def _finish(owner, roots=(), *, batch=None):
    batch = batch or object()
    for _ in range(60):
        errors = []
        pins, complete = scan.current_retention_pins(owner, roots, errors, now=NOW, batch=batch,
            scan_budget=RetentionScanBudget(128, 4 << 20, float("inf")))
        assert not errors
        if complete:
            return pins
    pytest.fail("ordinary owner proof did not finish")


def test_large_old_index_resets_in_one_unproved_tick_without_clearing_fifo(owner, monkeypatch):
    store = LocalStore(owner.owner_home_dir / "local_store/local.db", enable_fts=False)
    _note_rows(store, 1512)
    for _ in range(5):
        result = store.prune_derived_records(before=CUTOFF, protected_refs=(), max_scan=1800, max_delete=0)
        if not result["partial"]:
            break
    assert _job(store)["phase"] == "complete"
    # The explicit bounded API starts a normal new cycle at the same cutoff; stop in the middle of reset.
    store.prune_derived_records(before=CUTOFF, protected_refs=(), max_scan=1, max_delete=0)
    assert _job(store)["phase"] == "reset"
    with store._connection() as db:
        db.execute("UPDATE records SET title='changed' WHERE id='note-1511'")
        db.commit()
        assert db.execute("SELECT COUNT(*) FROM maintenance_derived_paths").fetchone()[0] > 1000
    _short_view(monkeypatch)
    # 索引切换每拍只有 8 毫秒切片（records.py prepare.slice_end），机器忙时一拍切不完，下一拍接着做。
    # 要证明的是：没有许可的拍子能把旧索引重置完，每一拍都不清 FIFO、不打开投影。
    for _ in range(64):
        _pending_tick(owner)
        job = _job(store)
        with store._connection() as db:
            assert db.execute("SELECT 1 FROM maintenance_derived_dirty WHERE record_id='note-1511'").fetchone()
            assert not records._projection_ready(db, None)
        if job["phase"] == "scan":
            break
    assert job["phase"] == "scan" and not job["signature"]
    with store._connection() as db:
        assert db.execute("SELECT COUNT(*) FROM records").fetchone()[0] == 1512


def test_cold_pin_scan_advances_index_but_cannot_publish_delete_or_settle_files(owner, monkeypatch):
    store = LocalStore(owner.owner_home_dir / "local_store/local.db", enable_fts=False)
    long_body = "body" * 3500
    target = store.upsert_record(source_type="gateway_request", source_id="normal", title="item", content=long_body,
                                 metadata={"status": "done", "run_id": "ordinary-group"})
    _note_rows(store, 376)
    with store._connection() as db:
        db.execute("UPDATE records SET created_at=1,updated_at=1 WHERE id=?", (target.id,))
        db.commit()
    ids = _all_ids(store)
    _short_view(monkeypatch)
    # 24 拍是这个用例的前提：冷扫描要在保护视图（每拍 1 项）建完之前扫到上界。拍数放大后保护视图先建完，
    # 发布就合法了，用例就不再证明"冷时不能发布"。机器很忙时冷扫描（8 毫秒切片）可能 24 拍扫不完，会红，属负载。
    for _ in range(24):
        result = _pending_tick(owner)
        assert not result.get("deleted_ids") and not result.get("_projection_opened")
        job = _job(store)
        if job and job["position"] == job["upper_rowid"]:
            break
    assert job.get("phase") == "scan" and job["position"] == job["upper_rowid"] and not job["signature"], job
    for _ in range(2):
        _pending_tick(owner)
        assert _job(store) == job and _all_ids(store) == ids
    assert (store.root / target.content_path).read_text() == long_body


@pytest.mark.parametrize("display_first", [False, True])
def test_settled_view_covers_discovered_workspace_and_default_in_either_order(owner, display_first):
    convo = owner.owner_workspace_dir / "runtime/workspaces/work-a/conversations"
    thread = ConversationThread("ordinary-thread", "ordinary", title="hello", created_at=1, updated_at=1,
                                metadata={"source_ref": "workspace-ref"})
    write_private_json_file_atomic(convo / "threads/ordinary-thread.json", thread.to_dict())
    _run_source(owner, "owner-ref")
    roots = (convo,)
    wide, narrow = (roots, ()) if display_first else ((), roots)
    first = _finish(owner, wide)
    publication = scan._CURRENT_PIN_BUILDS[owner.owner_home_dir]
    for requested in (narrow, wide, narrow):
        pins = _finish(owner, requested)
        assert {"workspace-ref", "owner-ref"} <= pins.ids and first.ids <= pins.ids
        assert scan._CURRENT_PIN_BUILDS[owner.owner_home_dir] is publication


@pytest.mark.parametrize("late", ["pin", "dirty"])
def test_real_late_pin_or_ordinary_updated_record_protects_its_group(owner, late):
    store = LocalStore(owner.owner_home_dir / "local_store/local.db", enable_fts=False)
    pair = [store.upsert_record(source_type="gateway_request", source_id=f"member-{i}", title="ordinary",
            content=f"body {i} " * 2000, metadata={"status": "done", "run_id": "ordinary-group"}) for i in range(2)]
    _note_rows(store, 350)
    with store._connection() as db:
        db.execute("UPDATE records SET created_at=1,updated_at=1")
        db.commit()
    # Both versions build through a real bounded scan, then see a real source change.
    store.prune_derived_records(before=CUTOFF, protected_refs=(), max_scan=3, max_delete=0)
    assert _job(store)["phase"] == "scan" and _job(store)["position"] >= 2
    if late == "pin":
        _run_source(owner, pair[0].id)
    else:
        store.upsert_record(source_type="gateway_request", source_id="member-0", title="still running",
                            content="current body " * 1000, metadata={"status": "running", "run_id": "ordinary-group"})
    pins = _finish(owner)
    if late == "pin":
        assert pair[0].id in pins.ids
    for _ in range(20):
        result = store.prune_derived_records(before=CUTOFF, protected_refs=pins.ids, max_scan=128, max_delete=64)
        if not result["partial"]:
            break
    assert not result["partial"] and {item.id for item in pair} <= _all_ids(store)
    assert all((store.root / store.get_record(item.id).content_path).is_file() for item in pair)


def test_unpublished_prefix_replays_all_refs_and_reconciles_post_cursor_edits(owner, monkeypatch):
    store = LocalStore(owner.owner_home_dir / "local_store/local.db", enable_fts=False)
    rows = [store.upsert_record(source_type="gateway_request", source_id=f"source-{i}", title="ordinary",
            content=f"payload {i} " * 1500, metadata={"status": "done", "run_id": f"group-{i // 2}"}) for i in range(5)]
    _note_rows(store, 305)
    with store._connection() as db:
        db.execute("UPDATE records SET created_at=1,updated_at=1")
        db.commit()
    with monkeypatch.context() as narrow:
        _short_view(narrow)
        for _ in range(32):
            _pending_tick(owner)
            if (job := _job(store)).get("position", 0) >= len(rows):
                break
        # On the old implementation no indexed prefix exists yet. It still must
        # preserve both groups after the same genuine publications.
        assert not job or (job["phase"] == "scan" and not job["signature"])
        _run_source(owner, rows[0].content_path)
        store.upsert_record(source_type="gateway_request", source_id="source-2", title="changed",
                            content="current " * 2000, metadata={"status": "running", "run_id": "group-1"})
    verified = _finish(owner)
    assert rows[0].content_path in verified.ids
    for _ in range(64):
        result = store.prune_derived_records(before=CUTOFF, protected_refs=verified.ids, max_scan=80, max_delete=20)
        if not result["partial"]:
            break
    assert not result["partial"] and {r.id for r in rows[:4]} <= _all_ids(store)
    assert rows[4].id not in _all_ids(store)
    assert all((store.root / store.get_record(r.id).content_path).exists() for r in rows[:4])


def test_new_workspace_is_not_authorized_by_a_preexisting_narrow_view(owner):
    _run_source(owner, "old-ref")
    assert "old-ref" in _finish(owner).ids
    convo = owner.owner_workspace_dir / "runtime/workspaces/new-workspace/conversations"
    thread = ConversationThread("new-thread", "ordinary", title="new", created_at=1, updated_at=1,
                                metadata={"source_ref": "fresh-required-ref"})
    write_private_json_file_atomic(convo / "threads/new-thread.json", thread.to_dict())
    errors = []
    pins, complete = scan.current_retention_pins(owner, (convo,), errors, now=NOW, batch=object(),
                                                scan_budget=RetentionScanBudget(1, 128, float("inf")))
    assert not complete and not pins.complete and not errors
    assert {"old-ref", "fresh-required-ref"} <= _finish(owner, (convo,)).ids
