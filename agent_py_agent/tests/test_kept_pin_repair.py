"""入库线程引用复查，使用真实归档、会话库、游标和维护通道。"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.memory_archive.tool_output_retention import (
    maintain_owner_tool_outputs_lane,
)
from agent_py_agent.agent.memory_store import retention_scan as scan
from agent_py_agent.agent.memory_store import retention_scan_budget as budgets
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.storage_lanes import (
    StorageLaneBudget,
    StorageLaneRequest,
    validate_lane_receipt,
)
from agent_py_agent.tests.test_issues_w9_tool_output_retention import artifact, request
from agent_py_agent.tests.test_kept_thread_pin_progress import (
    _advance,
    _fill,
    _finish,
    _persist,
    _thread,
)
from agent_py_agent.tests.test_kept_thread_pin_progress import home as home


def _until(home, reached):
    for _ in range(3000):
        report = _persist(home)
        if reached(report):
            return report
        assert report.scan_partial
    pytest.fail("引用扫描未能完成")


def _first_page(home):
    return _until(home, lambda r: r.scan_cursor.get("pins:projection", {}).get("page_epoch"))


@pytest.mark.parametrize("move", ["resume", "publish", "commit"])
def test_changed_link_keeps_the_new_target_and_retires_its_sibling(home, tmp_path, move):
    _fill(home, 1_000)
    root = home.owner_home_dir
    setup = home, RuntimeRepository(runtime_db_path(root)), datetime.now(timezone.utc)
    target, _ = artifact(setup, "link-kept")
    sibling, _ = artifact(setup, "link-expired")
    old = tmp_path / "old-project"
    old.mkdir()
    alias = old / target.name
    alias.write_text("{}")
    _thread(home, 0, [str(alias)])
    _first_page(home)

    def redirect():
        old.rename(tmp_path / "previous")
        old.symlink_to(target.parent, target_is_directory=True)
        assert alias.samefile(target)

    if move == "resume":
        scan.release_owner_pin_builds(root)
    if move != "commit":
        redirect()
    _until(home, lambda r: not r.scan_partial)
    pins, complete = scan._CURRENT_PIN_BUILDS[root].value
    observed = pins.protects(target, [])
    assert complete

    def commit(operation):
        if move == "commit" and not old.is_symlink():
            redirect()
        return operation()

    rereads = []
    orig_read = kept_files.read_with_stat

    def count_read(path, **kwargs):
        if path.parent.name == "threads":
            rereads.append(path.name)
        return orig_read(path, **kwargs)

    cursor = {}
    deleted = 0
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(kept_files, "read_with_stat", count_read)
        for _ in range(512):
            row = validate_lane_receipt(maintain_owner_tool_outputs_lane(replace(request(setup, cursor=cursor), commit=commit)))
            assert not row.get("errors"), row
            deleted += row.get("deleted_items", 0)
            assert target.is_file(), (move, observed, row)
            if row["complete"]:
                break
            cursor = row["cursor"]
    print(move, observed, deleted, len(rereads), target.exists(), sibling.exists())
    assert row["complete"] and observed == (move != "commit")
    assert len(rereads) == (128 if move == "commit" else 0)
    assert alias.samefile(target) and deleted == 1 and not sibling.exists()


def _write_policy(home, **overrides):
    policy = replace(MemoryRetentionPolicy(), **overrides)
    home.owner_retention_json.write_text(json.dumps(policy.to_dict(), ensure_ascii=False), encoding="utf-8")


def test_legal_hold_task_ids_do_not_enumerate_whole_owner_pin_ids(home, monkeypatch):
    _fill(home, 1_000)
    root = home.owner_home_dir
    now = datetime.now(timezone.utc)
    old_iso = (now - timedelta(days=400)).isoformat()
    _write_policy(home, completed_task_days=365, legal_hold_task_ids=("manual-hold",))
    for name, run_id in (("held-by-run", "manual-hold"), ("pinned-by-thread", "R-000000-0"), ("retire-me", "free-run")):
        state = home.owner_runs_dir / "2025-05-01" / name / "work" / "state.json"
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(json.dumps({"task_id": name, "run_id": run_id, "status": "DONE", "updated_at": old_iso}))
    iter_calls = 0
    orig_iter = scan._PinUnion.__iter__

    def count_iter(self):
        nonlocal iter_calls
        iter_calls += 1
        return orig_iter(self)

    monkeypatch.setattr(scan._PinUnion, "__iter__", count_iter)
    actions = []
    for _ in range(512):
        report = _persist(home)
        actions.extend(a for a in report.actions if a.category == "completed_task")
        if not report.scan_partial:
            break
    container = Path(home.owner_trash_dir) / "retention" / "completed_task" / "box-1"
    (container / "payload" / "work").mkdir(parents=True, exist_ok=True)
    (container / "tombstone.json").write_text(json.dumps({
        "status": "trashed", "category": "completed_task", "moved_at": old_iso,
        "source_path": str(home.owner_runs_dir / "2025-05-01" / "box-1"),
        "workspace_identity": {"schema": "completed-task-children.v1", "agents_generation": None, "ids": ["manual-hold"]},
    }))
    (container / "payload" / "work" / "state.json").write_text(
        json.dumps({"task_id": "box-1", "run_id": "free-box", "status": "DONE", "updated_at": old_iso}))
    pins, complete = scan._CURRENT_PIN_BUILDS[root].value
    assert complete and scan.trash_payload_pinned(pins, container, [])
    assert [a.path.name for a in actions] == ["retire-me"]
    assert iter_calls == 0


def test_sealed_segment_retirement_does_not_expand_pin_sets(home, monkeypatch):
    _fill(home, 1_000)
    root = home.owner_home_dir
    now = datetime.now(timezone.utc)
    repo = RuntimeRepository(runtime_db_path(root))
    chain = repo.record_run_creation(owner_id=home.owner_id, run_id="seg-run", goal="sealed segment")
    repo.settle_agent_attempt(agent_run_id=chain["agent_run_id"], attempt_id=chain["attempt_id"],
                              now=(now - timedelta(days=400)).timestamp())
    directory = root / "blobs" / "tool_outputs"
    directory.mkdir(parents=True, exist_ok=True)
    kept_seg = "index.sealed-20250101-20250102-000001.jsonl"
    old_seg = "index.sealed-20250103-20250104-000002.jsonl"
    entries = []
    for idx, (seg_name, call_id) in enumerate(((kept_seg, "R-000000-0"), (old_seg, "unpinned-call")), start=1):
        raw = (json.dumps({"kind": "tool_call", "call_id": call_id, "attempt_id": chain["attempt_id"],
                           "created_at": (now - timedelta(days=400)).isoformat()}) + "\n").encode("utf-8")
        (directory / seg_name).write_bytes(raw)
        entries.append({"name": seg_name, "sha256": hashlib.sha256(raw).hexdigest(), "size_bytes": len(raw),
                        "rows": 1, "first_day": f"2025-01-0{idx}", "last_day": f"2025-01-0{idx + 1}"})
    (directory / "index.sealed.manifest").write_text(
        json.dumps({"version": 1, "next_seq": 3, "compacted_bytes": 0, "segments": entries}), encoding="utf-8")
    _finish(home)
    iter_calls = 0
    orig_iter = scan._PinUnion.__iter__

    def count_iter(self):
        nonlocal iter_calls
        iter_calls += 1
        return orig_iter(self)

    monkeypatch.setattr(scan._PinUnion, "__iter__", count_iter)
    req = StorageLaneRequest("tool_outputs", home, now.timestamp(), {"next_pass_at": now.timestamp() + 3600},
                             StorageLaneBudget(128, 8 << 20, time.monotonic() + 2.0), False, False, None, None)
    row = validate_lane_receipt(maintain_owner_tool_outputs_lane(req))
    assert not row.get("errors"), row
    assert (directory / kept_seg).is_file() and not (directory / old_seg).exists()
    assert iter_calls == 0


@pytest.mark.parametrize("workspaces", [10, 100])
def test_multipage_workspaces_share_one_indexed_pin_table(home, workspaces, monkeypatch):
    root = home.owner_home_dir
    ws_base = Path(home.owner_workspace_dir) / "runtime" / "workspaces"
    per_ws = 140
    with kept_files.transaction(root, scope="user", durable=False):
        for i in range(per_ws):
            _thread(home, i)
    for w in range(workspaces):
        tdir = ws_base / f"ws-{w:03}" / "conversations" / "threads"
        with kept_files.transaction(root, scope="user", durable=False):
            for t in range(per_ws):
                name = f"t_{t:04}"
                doc = ConversationThread(name, "ws", owner_id=home.owner_id,
                                         updated_at=datetime.now(timezone.utc).timestamp(),
                                         metadata={"source_refs": [f"W-{w:03}-{t:04}"]})
                kept_files.write(tdir / f"{name}.json", json.dumps(doc.to_dict()).encode(), durable=False)
    pins = _finish(home)
    snapshot = scan._CURRENT_PIN_BUILDS[root]
    dbs = {u.extra.db for u in snapshot.units.values() if isinstance(u.extra, scan._ThreadPins)}
    selects = []
    for db in dbs:
        db.set_trace_callback(lambda sql: selects.append(sql) if sql.lstrip().upper().startswith("SELECT") else None)
    try:
        assert "absent-global-id" not in pins.ids
        miss_selects = len(selects)
        selects.clear()
        total_ids = len(pins.ids)
        len_selects = len(selects)
    finally:
        for db in dbs:
            db.set_trace_callback(None)
    print("workspaces", workspaces, "dbs", len(dbs), "miss", miss_selects, "len", len_selects, "total", total_ids)
    assert total_ids >= workspaces * per_ws and {"W-000-0000", f"W-{workspaces - 1:03}-{per_ws - 1:04}"} <= pins.ids
    assert len(dbs) == 1 and miss_selects == 1 and len_selects <= 2
    rereads = []
    orig_read = kept_files.read_with_stat

    def count_read(path, **kwargs):
        rereads.append(path)
        return orig_read(path, **kwargs)

    monkeypatch.setattr(kept_files, "read_with_stat", count_read)
    _thread(home, 0, ["main-new-ref"])
    updated = _finish(home)
    assert "main-new-ref" in updated.ids and "main-new-ref" not in pins.ids and "W-001-0000" in updated.ids
    assert len(rereads) == per_ws


def test_large_reference_pages_split_by_bytes_and_charge_resume_budget(home):
    _fill(home, 1_000)
    root = home.owner_home_dir
    with kept_files.transaction(root, scope="user", durable=False):
        for i in range(128):
            _thread(home, i, [f"{i:06}" + "x" * 262138])
    for _ in range(6):
        report = _persist(home)
        assert report.scan_partial
    with kept_files.read_leaf(root, "user") as db:
        sizes = [size for size, in db.execute("SELECT length(page) FROM retention_pin_steps ORDER BY slot")]
    assert len(sizes) >= 2 and max(sizes) <= budgets.RETENTION_SCAN_SLICE_BYTES
    scan.release_owner_pin_builds(root)
    resumed = _persist(home)
    slice_bytes = resumed.scan_cursor["pins:projection"]["slice_bytes"]
    assert 0 < slice_bytes <= budgets.RETENTION_SCAN_SLICE_BYTES
    _until(home, lambda r: not r.scan_partial)
    pins, complete = scan._CURRENT_PIN_BUILDS[root].value
    assert complete and ("000000" + "x" * 262138) in pins.ids and ("000127" + "x" * 262138) in pins.ids


@pytest.mark.parametrize("mode", ["mid_discovery_restart", "zero_conversation_days"])
def test_progress_pages_follow_proof_cycle_and_drain_cleanly(home, mode, monkeypatch):
    _fill(home, 1_000)
    root = home.owner_home_dir
    if mode == "zero_conversation_days":
        _write_policy(home, conversation_days=0)
        _until(home, lambda r: not r.scan_partial)
        with kept_files.read_leaf(root, "user") as db:
            remaining = (
                db.execute("SELECT count(*) FROM retention_pin_steps").fetchone()[0]
                if db.execute("SELECT 1 FROM sqlite_schema WHERE name='retention_pin_steps'").fetchone()
                else 0
            )
        assert remaining == 0
        return
    _until(home, lambda r: r.scan_cursor.get("pins:projection", {}).get("phase") == "discovery")
    for _ in range(4):
        report = _persist(home)
        if not report.scan_partial:
            break
    assert report.scan_partial
    scan.release_owner_pin_builds(root)
    rereads = []
    orig_read = kept_files.read_with_stat

    def count_read(path, **kwargs):
        if path.parent.name == "threads":
            rereads.append(path.name)
        return orig_read(path, **kwargs)

    monkeypatch.setattr(kept_files, "read_with_stat", count_read)
    _until(home, lambda r: not r.scan_partial)
    assert rereads == []
    with kept_files.read_leaf(root, "user") as db:
        assert db.execute("SELECT count(*) FROM retention_pin_steps").fetchone()[0] == 0


@pytest.mark.parametrize("count,expected", [(100, 1), (1_000, 8), (10_000, 79)])
def test_cold_thread_directory_fetches_first_page_once(home, count, expected, monkeypatch):
    if count >= 500:
        _fill(home, count)
    else:
        with kept_files.transaction(home.owner_home_dir, scope="user", durable=False):
            for i in range(count):
                _thread(home, i)
    calls = []
    orig_page = scan._kept_directory_page

    def count_page(directory, pattern, *, after="", limit):
        calls.append(after)
        return orig_page(directory, pattern, after=after, limit=limit)

    monkeypatch.setattr(scan, "_kept_directory_page", count_page)
    pins = _finish(home)
    print("page_calls", count, len(calls), calls.count(""))
    assert calls.count("") == 1 and len(calls) == expected
    _thread(home, 0, ["after-cold-once"])
    assert "after-cold-once" in _finish(home).ids and "after-cold-once" not in pins.ids


@pytest.mark.parametrize("after", [False, True])
@pytest.mark.parametrize("change", ["change", "add", "remove"])
def test_kept_threads_change_add_remove_before_or_after_publication(home, change, after, monkeypatch):
    _fill(home, 1_000)
    root = home.owner_home_dir
    for _ in range(256):
        first, complete = _advance(home)
        snapshot = scan._CURRENT_PIN_BUILDS[root]
        if complete == after and snapshot.pacing(False)["progress"] > 128:
            break
    assert complete == after
    target_path = root / "conversations/threads/thread_000000.json"
    if change == "remove":
        kept_files.remove(target_path)
    elif change == "add":
        _thread(home, 1_000, ["new-kept-id", "data/kept-db.bin"])
    else:
        doc = ConversationThread("thread_000000", "probe", owner_id=home.owner_id,
                                 updated_at=datetime.now(timezone.utc).timestamp(),
                                 metadata={"source_refs": ["new-kept-id", "data/kept-db.bin"]})
        kept_files.write(target_path, json.dumps(doc.to_dict()).encode(), durable=False)
    rereads = []
    orig_read = kept_files.read_with_stat

    def count_read(path, **kwargs):
        if path.parent.name == "threads":
            rereads.append(path.name)
        return orig_read(path, **kwargs)

    monkeypatch.setattr(kept_files, "read_with_stat", count_read)
    pins = _finish(home)
    expected_full = 1_001 if change == "add" else 999 if change == "remove" else 1_000
    assert len(scan._CURRENT_PIN_BUILDS[root].sources) < 128
    assert (len(rereads) == expected_full) if after else (expected_full <= len(rereads) <= expected_full + 128)
    assert ("new-kept-id" in pins.ids) == (change in {"add", "change"})
    assert ("R-000000-0" in pins.ids) == (change == "add")
    assert pins.paths.overlaps(root / "data/kept-db.bin") == (change in {"add", "change"})
    if after:
        assert "R-000000-0" in first.ids and "new-kept-id" not in first.ids
