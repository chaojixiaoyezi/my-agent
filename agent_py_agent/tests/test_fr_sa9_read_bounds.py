"""Ordinary component checks: no owner activation, retirement, or live service."""
from __future__ import annotations

import json
import os
from contextlib import ExitStack
from pathlib import Path

from agent_py_agent.agent.local_storage.segment_store import SegmentStore
from agent_py_agent.agent.user_space import home_index_rebuild, home_runtime_query, run_dir_pack
from agent_py_agent.tests.test_review_sa9_monitor_run_pack import (
    DAY,
    _keep_original,
    _published,
    _read_fixture_catalog,
)
from agent_py_agent.tests.test_review_sa9_monitor_run_pack import fixture as fixture


def _state(f, name, *, area="runs", day=DAY, text="ordinary", pack=False):
    root = f.owner.home_dir / area / day / name
    work = root / "work"
    work.mkdir(parents=True)
    (work / "state.json").write_text(json.dumps({"task_id": name, "status": "DONE", "note": text}))
    (work / "run_workspace.json").write_text(json.dumps({"task_id": name, "run_id": name}))
    if pack:
        _published(f, root)
        _keep_original(f, root)
    return root


def test_unreadable_catalog_apply_preserves_existing_four_projection_files(fixture):
    f = fixture
    _state(f, "loose")
    _state(f, "previously-visible", pack=True)
    files = (f.base.global_index_owners_jsonl, f.base.global_index_active_tasks_jsonl,
             f.base.global_index_active_runs_jsonl, f.base.global_index_active_agents_jsonl)
    for path in files:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"task_id":"previously-visible"}\n')
    before = [(p.read_bytes(), p.stat().st_ino, p.stat().st_mtime_ns) for p in files]
    plan = home_index_rebuild.rebuild_home_indexes(f.base, apply=True)
    assert not plan.applied and any(error.get("owner_id") == f.owner.owner_id for error in plan.load_errors)
    assert {ref.task_id for ref in plan.task_refs} == {"loose"}
    assert before == [(p.read_bytes(), p.stat().st_ino, p.stat().st_mtime_ns) for p in files]


def test_order_date_filter_late_match_and_loose_priority(fixture, monkeypatch):
    f = fixture
    _read_fixture_catalog(f, monkeypatch)
    # All loose/packed keys stay in the ordinary reverse Path order, not insertion or mtime order.
    for i in range(24):
        _state(f, f"k{i:02}", text="needle" if i in (2, 4) else "ordinary", pack=True)
    changed = _state(f, "k23", text="loose-authority")
    legacy = _state(f, "legacy", area="tasks")
    _state(f, "another-day", day="2025-07-19", pack=True)
    chosen = home_runtime_query.TaskWorkspaceQuery(date_key=DAY, limit=0)
    rows = home_runtime_query.list_task_workspaces(f.view, chosen)
    assert [row["slug"] for row in rows] == [legacy.name, *(f"k{i:02}" for i in reversed(range(24)))]
    assert rows[1]["state"]["note"] == "loose-authority"
    assert rows[1]["root"] == str(changed)

    reads = []
    actual = SegmentStore.read

    def counted(store, key, revision):
        if key.endswith("/work/state.json"):
            reads.append(key.split("/")[-3])
        return actual(store, key, revision)

    monkeypatch.setattr(SegmentStore, "read", counted)
    previous_snapshot = run_dir_pack._Snapshot
    keys_read = []

    class CountKeys(previous_snapshot):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)

            def count_row(cursor, row):
                if len(cursor.description) == 1 and cursor.description[0][0] == "id":
                    keys_read.append(row[0])
                return row

            self.db.row_factory = count_row

    monkeypatch.setattr(run_dir_pack, "_Snapshot", CountKeys)
    top = home_runtime_query.list_task_workspaces(f.view, home_runtime_query.TaskWorkspaceQuery(date_key=DAY, limit=1))
    assert [row["slug"] for row in top] == [legacy.name] and len(keys_read) <= 1 and not reads
    match = home_runtime_query.TaskWorkspaceQuery(date_key=DAY, query="needle", limit=1)
    assert [row["slug"] for row in home_runtime_query.list_task_workspaces(f.view, match)] == ["k04"]
    assert reads == [f"k{i:02}" for i in range(22, 3, -1)]


def test_cache_miss_recovers_once_and_never_writes_or_erases_a_real_read_error(fixture, monkeypatch):
    f = fixture
    root = _state(f, "one", pack=True)
    path = root / "work/state.json"
    _read_fixture_catalog(f, monkeypatch)
    real = run_dir_pack.read_packed_run_file
    attempts = []

    def read_one(candidate):
        attempts.append(Path(candidate))
        return real(candidate)

    monkeypatch.setattr(run_dir_pack, "read_packed_run_file", read_one)
    stale = {}
    row = home_runtime_query._task_workspace_payload(path, stale)
    assert row["exists"] and row["state"]["task_id"] == "one"
    assert attempts.count(path) == 1 and attempts.count(path.with_name("run_workspace.json")) == 1
    assert stale == {} and not root.exists()
    missing = f.owner.home_dir / "runs" / DAY / "never-published" / "work" / "state.json"
    row = home_runtime_query._task_workspace_payload(missing, stale)
    assert not row["exists"] and row["state"] == {} and row["state_load_error"] == {}
    assert attempts.count(missing) == 1

    def failed(candidate):
        raise OSError("ordinary catalog read failed")

    monkeypatch.setattr(run_dir_pack, "read_packed_run_file", failed)
    row = home_runtime_query._task_workspace_payload(path, stale)
    assert row["state_load_error"]["context"] == "home_runtime_query.task_state"
    assert row["workspace_load_error"]["context"] == "home_runtime_query.run_workspace"
    assert stale == {} and not root.exists()


def _walk(root):
    with ExitStack() as stack:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        stack.callback(os.close, fd)
        result = run_dir_pack._walk(fd, stack)
        return None if result is None else tuple(set(part) for part in result)


def test_inventory_exactly_at_budget_then_one_more_and_nonempty_tool_output(tmp_path, monkeypatch):
    root = tmp_path / "run"
    (root / "work/blobs/tool_outputs").mkdir(parents=True)
    state = root / "work/state.json"
    state.write_text("old bytes")
    # Four valid entries including nested directories. A boundary must not accept a truncated list.
    monkeypatch.setattr(run_dir_pack, "_UNIT_MAX_ENTRIES", 4)
    assert _walk(root) == ({"", "work", "work/blobs", "work/blobs/tool_outputs"}, {"work/state.json"}, set())
    (root / "work/run_workspace.json").write_text("{}")
    assert _walk(root) is None and state.read_text() == "old bytes"
    monkeypatch.setattr(run_dir_pack, "_UNIT_MAX_ENTRIES", 64)
    marker = root / "work/blobs/tool_outputs/index.jsonl"
    marker.write_text('{"event":"kept"}\n')
    assert _walk(root) == (
        {"", "work", "work/blobs", "work/blobs/tool_outputs"},
        {"work/state.json", "work/run_workspace.json", "work/blobs/tool_outputs/index.jsonl"},
        set(),
    )
    extra = root / "work/blobs/tool_outputs/notes.txt"
    extra.write_text("unrecognized\n")
    assert _walk(root) is None and extra.read_text() == "unrecognized\n"


def test_non_directory_catalog_path_is_not_a_complete_empty_archive(fixture):
    f = fixture
    _state(f, "loose")
    stream = f.archive / "segments" / run_dir_pack.RUN_DIR_STREAM
    stream.parent.mkdir(exist_ok=True)
    stream.write_text("ordinary non-directory")
    report = home_index_rebuild.rebuild_home_indexes(f.base, apply=False)
    assert report.load_errors and report.load_errors[0]["owner_id"] == f.owner.owner_id
    assert stream.read_text() == "ordinary non-directory"
