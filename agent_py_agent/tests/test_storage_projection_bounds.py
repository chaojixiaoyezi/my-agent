"""合成库只核对路径、游标和 K2a 只读证明，不设删行预算，不执行正文退役。"""
from __future__ import annotations

import json
import random
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.local_storage import LocalStore, records
from agent_py_agent.agent.local_storage.schema import _read_local_state
from agent_py_agent.agent.user_space import local_store_short_body as bodies
from agent_py_agent.tests.test_storage_enabled import _legacy_short_body

_CUTOFF = 1_750_000_000
_PENDING = "LOCAL_STORE_PROJECTION_PENDING"


def _notes(store, start, count):
    with store._connection() as conn:
        conn.executemany(
            "INSERT INTO records (id,source_type,source_id,title,content_path,content_hash,created_at,updated_at) "
            "VALUES(?,'note',?,'synthetic',?,'',1,1)",
            ((f"note-{i}", f"note-{i}", f"files/note-{i}.txt") for i in range(start, start + count)),
        )
        conn.commit()


def _step(store, refs=()):
    result = store.prune_derived_records(before=_CUTOFF, max_scan=256, protected_refs=refs, max_delete=0)
    assert 0 <= result["scanned"] <= 256 and not result["deleted_ids"] and not result["pending_files"]
    with store._connection() as conn:
        return json.loads(_read_local_state(conn, "derived_scan_cursor"))


def _reach(store, phase, refs=()):
    for _ in range(12):
        job = _step(store, refs)
        if job["phase"] == phase:
            return job
    pytest.fail(f"未到 {phase}: {job}")


def _write(store, source, group):
    row = store.upsert_record(source_type="gateway_request", source_id=source, title=source, content="example",
                              metadata={"status": "done", "run_id": group})
    return _legacy_short_body(store, row)[0]


def _plan(ref):
    refs = frozenset({ref})
    return records._DerivedPrunePlan(_CUTOFF, records.DERIVED_PRUNABLE_SOURCE_TYPES, refs, refs, 0)


def test_ordinary_relative_store_and_absolute_store_agree_on_index_identity(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    store = LocalStore(Path("ordinary/local.db"), enable_fts=False)
    row = _write(store, "item", "group")
    _reach(store, "complete")
    canonical = str(store._content_file(row.id).resolve())
    for view in (store, LocalStore(store.db_path.resolve(), enable_fts=False)):
        with view._connection() as conn:
            conn.execute("BEGIN")
            indexed = conn.execute("SELECT path FROM maintenance_derived_paths WHERE record_id=?", (row.id,)).fetchone()
            assert indexed[0] == canonical
            root = records._derived_step_root(conn, "group", create=False)[0]
            for ref in (row.content_path, canonical):
                assert records._derived_pin_roots(view, conn, _plan(ref), None) == {root}


def test_initial_scan_recognizes_canonical_pin_for_relative_record(tmp_path):
    store = LocalStore(tmp_path / "local.db", enable_fts=False)
    row = _write(store, "first", "shared")
    _write(store, "second", "shared")
    canonical = str(store._content_file(row.id).resolve())
    assert not Path(row.content_path).is_absolute()
    _reach(store, "complete", {canonical})
    with store._connection() as conn:
        assert records._derived_step_root(conn, "shared", create=False)[1]
        assert conn.execute("SELECT COUNT(*) FROM records").fetchone()[0] == 2


def test_scan_freezes_at_transition_and_later_writes_take_the_fifo(tmp_path):
    store = LocalStore(tmp_path / "local.db", enable_fts=False)
    _notes(store, 0, 280)
    _reach(store, "complete")
    # 固定截止日正常开启下一轮，清空需两片。重开后写入仍由正式发布机制登记。
    assert _step(store)["phase"] == "reset"
    store = LocalStore(store.db_path, enable_fts=False)
    _notes(store, 280, 7)
    job = _step(store)
    assert job["phase"] == "scan" and job["upper_rowid"] == 287
    _notes(store, 287, 1)
    job = _step(store)
    assert job["phase"] == "delete" and job["upper_rowid"] == 287
    with store._connection() as conn:
        assert [r[0] for r in conn.execute("SELECT record_id FROM maintenance_derived_dirty")] == ["note-287"]
    assert _reach(store, "complete")["upper_rowid"] == 287
    with store._connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM maintenance_derived_paths").fetchone()[0] == 288
        assert not conn.execute("SELECT 1 FROM maintenance_derived_dirty LIMIT 1").fetchone()


def _available(store, plan):
    with store._connection() as conn:
        conn.execute("BEGIN")
        proof = bodies._proof(store, conn, plan)
        page = SimpleNamespace(conn=conn, proof=proof)
        available = set()
        for row in conn.execute("SELECT * FROM records WHERE source_type='gateway_request'"):
            keys = records.derived_run_keys(records._derived_metadata(row), source_id=row["source_id"])
            if bodies._path_or_group_hold(page, records.managed_body(store, row), row, keys, True) is None:
                available.add(row["source_id"])
        return available, proof


@pytest.mark.parametrize("seed", range(32))
def test_projection_admission_is_subset_of_fresh_while_fifo_drains(tmp_path, seed):
    rng = random.Random(seed)
    count = rng.randrange(257, 385)
    retained = rng.randrange(4)
    working = LocalStore(tmp_path / "working/local.db", enable_fts=False)
    fresh = LocalStore(tmp_path / "fresh/local.db", enable_fts=False)
    stores = working, fresh
    for store in stores:
        rows = [_write(store, f"item-{i}", f"group-{i // 2}") for i in range(8)]
        _notes(store, 0, count)
        if store is working:
            _reach(store, "delete")
        with store._connection() as conn:
            conn.execute("UPDATE records SET title='new' WHERE source_type='note'")
            conn.commit()
    ref = rows[retained * 2].content_path
    plan = _plan(ref)
    with working._connection() as conn:
        conn.execute("BEGIN")
        assert conn.execute("SELECT COUNT(*) FROM maintenance_derived_dirty").fetchone()[0] == count
        with pytest.raises(BlockingIOError, match=_PENDING):
            bodies._proof(working, conn, plan)
    assert _step(working)["phase"] == "delete"
    # FIFO 仍有尾项，本拍才出现新的正文引用。只查准入，不动文件。
    available, proof = _available(working, plan)
    assert len(proof.dirty) == count - 256
    assert len(proof.paths) == count - 256
    _reach(fresh, "complete", {ref})
    rebuilt, _ = _available(fresh, plan)
    assert available <= rebuilt == {f"item-{i}" for i in range(8) if i // 2 != retained}
    assert len(available) == 6
