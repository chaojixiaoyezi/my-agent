"""使用真实发布投影与确定性写锁验证 Compact 工作状态发布边界。"""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from threading import Event, Thread

import pytest

from agent_py_agent.agent.memory_archive.compact import MemoryCompactPlanOptions
from agent_py_agent.agent.memory_archive.compact_apply import (
    IncompleteCompactSources,
    MemoryCompactApplyOptions,
    apply_memory_compact,
)
from agent_py_agent.agent.memory_archive.compact_apply.work_state import (
    WorkStateSnapshotRequest,
    build_work_state_snapshot,
)
from agent_py_agent.agent.memory_archive.compact_auto import (
    MemoryCompactAutoCycleOptions,
    run_memory_compact_auto_cycle,
)
from agent_py_agent.agent.user_space.home_indexes import lookup_task_ref, task_ref_lookup_scope

_TASK_ID = "task-index-only"
_ACCEPTANCE = "核对已发布任务的验收记录"


def _scope(tmp_path, owner_id):
    owner = tmp_path / "owners" / owner_id
    task = owner / "tasks" / "2026-12-03" / _TASK_ID
    (task / "work").mkdir(parents=True)
    (task / "work/state.json").write_text(json.dumps({"task_id": _TASK_ID, "owner_id": owner_id}))
    (task / "ACCEPTANCE.md").write_text(f"- {_ACCEPTANCE}\n")
    (task / "TEST_CHECKLIST.md").write_text("- 核对实际发布位置\n")
    scope = task_ref_lookup_scope(owner)
    scope.source.parent.mkdir(parents=True)
    with scope.source.open("w") as writer:
        for number in range(2048):
            row = {"owner_id": owner_id, "task_id": f"task-noise-{number:05}", "status": "complete",
                   "task_path": str(owner / "tasks" / f"task-noise-{number:05}")}
            writer.write(json.dumps(row) + "\n")
        writer.write(json.dumps({"owner_id": owner_id, "task_id": _TASK_ID, "task_path": str(task)}) + "\n")
    for _ in range(20):
        result = lookup_task_ref(owner, _TASK_ID, busy_retries=0)
        if result["status"] == "found":
            break
    assert result["paths"] == [str(task)]
    return scope, owner, task


def _options():
    return MemoryCompactApplyOptions(MemoryCompactPlanOptions(
        task_id=_TASK_ID, request_id="req-compact-coverage", source_mode="current_turn",
    ))


def _partial_snapshot(owner):
    request = WorkStateSnapshotRequest(
        {"workspace_root": str(owner), "scope": {"task_id": _TASK_ID}, "source_scope": {"mode": "current_turn"}},
        {"source_refs": {"snapshot_files": [], "archive_files": [], "token_ledgers": []}},
        {name: owner / name for name in ("context_md", "apply_bundle_json", "restore_refs_json")},
        "2026-12-03", "snapshot", "plan",
    )
    return build_work_state_snapshot(request)


def _apply_files(owner):
    return {path: path.read_bytes() for path in (owner / "memory_archive").rglob("*") if path.is_file()}


@pytest.mark.parametrize("owner_id", ["local/main", "providers/feishu/users/stage12-scope"])
def test_busy_task_ref_defers_snapshot_publication_and_preserves_previous_truth(tmp_path, owner_id):
    scope, owner, task = _scope(tmp_path, owner_id)
    first = apply_memory_compact(owner, _options())
    previous_ref = Path(first["refs"]["work_state_snapshot"])
    assert json.loads(previous_ref.read_bytes())["acceptance"]["items"] == [_ACCEPTANCE]
    before = _apply_files(owner)

    with scope.source.open("a") as writer:
        writer.write(json.dumps({"owner_id": owner_id, "task_id": "unrelated-published-update",
                                 "task_path": str(owner / "tasks/unrelated")}) + "\n")
    locked, release = Event(), Event()

    def hold_projection_writer():
        with closing(sqlite3.connect(scope.projection)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            locked.set()
            release.wait(10)
            conn.rollback()

    writer = Thread(target=hold_projection_writer)
    writer.start()
    try:
        assert locked.wait(5)
        snapshot = _partial_snapshot(owner)
        assert snapshot["acceptance"]["source_status"] == "partial"
        assert snapshot["latest_tests"]["status"] == "partial"
        assert "acceptance" not in snapshot["missing_fields"]
        assert "acceptance" in snapshot["source_quality"]["deferred_fields"]
        report, = snapshot["source_load_errors"]
        assert report["reason"] == "sqlite_busy"
        assert report["coverage"]["index_complete"] is False
        with pytest.raises(IncompleteCompactSources) as error:
            apply_memory_compact(owner, _options())
        assert error.value.source_error == report
        cycle = run_memory_compact_auto_cycle(owner, MemoryCompactAutoCycleOptions(
            current_tokens=9_500, max_context_tokens=10_000, plan_options=_options().plan_options, allow_apply=True,
        ))
        assert cycle["status"] == "blocked_incomplete_sources" and not cycle["apply_id"]
        assert cycle["source_load_errors"] == [report]
        assert report["effect_outcome"] == "not_started"
        assert _apply_files(owner) == before
        assert (task / "ACCEPTANCE.md").is_file()
    finally:
        release.set()
        writer.join(5)
    assert not writer.is_alive()

    second = apply_memory_compact(owner, _options())
    recovered = json.loads(Path(second["refs"]["work_state_snapshot"]).read_bytes())
    assert recovered["acceptance"]["source_status"] == "recorded"
    assert recovered["acceptance"]["items"] == [_ACCEPTANCE]
    assert previous_ref.read_bytes() == before[previous_ref]


def test_task_ref_partial_backfill_carries_exact_cursor_and_keeps_direct_facts(tmp_path):
    scope, owner, _task = _scope(tmp_path, "local/main")
    direct = owner / "tasks" / _TASK_ID
    direct.mkdir()
    (direct / "CONSTRAINTS.md").write_text("- 保持原始工作区\n")
    with scope.source.open("a") as writer:
        for number in range(130):
            row = {"owner_id": "local/main", "task_id": f"task-update-{number}", "task_path": str(owner / "tasks/new")}
            writer.write(json.dumps(row) + "\n")
    snapshot = _partial_snapshot(owner)
    report, = snapshot["source_load_errors"]
    assert report["reason"] == "index_backfill_deferred"
    assert report["coverage"]["index_records_read"] == 128
    assert report["coverage"]["index_offset"] > 0
    assert report["coverage"]["index_offset"] > 0
    assert report["coverage"]["index_complete"] is False
    assert snapshot["acceptance"]["source_status"] == "partial"
    assert snapshot["constraints"]["source_status"] == "recorded"
    assert snapshot["constraints"]["items"] == ["保持原始工作区"]
    recovered = _partial_snapshot(owner)
    assert recovered["source_load_errors"] == []
    assert recovered["acceptance"]["items"] == [_ACCEPTANCE]
