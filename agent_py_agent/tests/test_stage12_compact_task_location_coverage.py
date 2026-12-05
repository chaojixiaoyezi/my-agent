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
_GOAL = "继续处理当前任务"
_NEXT_STEP = "执行已经核实的下一步"


def _scope(tmp_path, owner_id, *, warmed=True):
    owner = tmp_path / "owners" / owner_id
    task = owner / "tasks" / "2026-12-03" / _TASK_ID
    (task / "work").mkdir(parents=True)
    (owner / "task.json").write_text(json.dumps({"goal": _GOAL, "next_actions": [_NEXT_STEP]}))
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
    if warmed:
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


def _cycle(owner):
    return run_memory_compact_auto_cycle(owner, MemoryCompactAutoCycleOptions(
        current_tokens=9_500, max_context_tokens=10_000, plan_options=_options().plan_options, allow_apply=True,
    ))


def _snapshot(result):
    return json.loads(Path(result["refs"]["work_state_snapshot"]).read_bytes())


def _continuation(cycle):
    assert cycle["allowed_to_continue"] and cycle["apply_id"]
    packet = cycle["continue_packet"]
    work = packet["work_state_snapshot"]
    assert work["goal"] == _GOAL and work["next_step"] == _NEXT_STEP
    assert packet["typed_envelope"]["work_state"] == work
    return work


@pytest.mark.parametrize("owner_id", ["local/main", "providers/feishu/users/stage12-scope"])
def test_busy_task_ref_publishes_partial_with_previous_truth_preserved(tmp_path, owner_id):
    scope, owner, task = _scope(tmp_path, owner_id)
    first = apply_memory_compact(owner, _options())
    previous_ref = Path(first["refs"]["work_state_snapshot"])
    assert json.loads(previous_ref.read_bytes())["acceptance"]["items"] == [_ACCEPTANCE]
    before = previous_ref.read_bytes()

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
        cycle = _cycle(owner)
        continuation = _continuation(cycle)
        current = _snapshot(cycle["apply_result"])
        assert current["source_load_errors"] == [report]
        assert continuation["acceptance"]["source_status"] == "partial"
        assert continuation["task_source_recheck"]["recheck"] == {"trigger": "next_compact_apply", "task_id": _TASK_ID}
        context_block = cycle["resume_result"]["context_block"]
        assert "COMPACT_TASK_LOCATION_INCOMPLETE" in context_block
        assert "## Acceptance\n\n- 待核验" in context_block
        assert "- 验收: 待核验" in cycle["apply_result"]["handoff_summary"]
        lineage = cycle["continue_packet"]["lineage"]
        assert lineage["previous_apply_id"] == first["apply_id"]
        assert lineage["previous_metadata_ref"] == first["refs"]["metadata"]
        assert previous_ref.read_bytes() == before
        assert (task / "ACCEPTANCE.md").is_file()
    finally:
        release.set()
        writer.join(5)
    assert not writer.is_alive()

    retry = _cycle(owner)
    recovered = _snapshot(retry["apply_result"])
    assert "task_source_recheck" not in _continuation(retry)
    assert recovered["acceptance"]["source_status"] == "recorded"
    assert recovered["acceptance"]["items"] == [_ACCEPTANCE]
    assert previous_ref.read_bytes() == before


def test_task_ref_partial_backfill_carries_exact_cursor_and_keeps_direct_facts(tmp_path):
    scope, owner, _task = _scope(tmp_path, "local/main")
    direct = owner / "tasks" / _TASK_ID
    direct.mkdir()
    (direct / "CONSTRAINTS.md").write_text("- 保持原始工作区\n")
    with scope.source.open("a") as writer:
        for number in range(130):
            row = {"owner_id": "local/main", "task_id": f"task-update-{number}", "task_path": str(owner / "tasks/new")}
            writer.write(json.dumps(row) + "\n")
    first = _cycle(owner)
    snapshot = _snapshot(first["apply_result"])
    report, = snapshot["source_load_errors"]
    assert report["reason"] == "index_backfill_deferred"
    assert report["effect_outcome"] == "partial"
    assert report["coverage"]["index_records_read"] == 128
    assert report["coverage"]["index_offset"] > 0
    assert report["coverage"]["index_complete"] is False
    assert snapshot["acceptance"]["source_status"] == "partial"
    assert snapshot["constraints"]["source_status"] == "recorded"
    assert snapshot["constraints"]["items"] == ["保持原始工作区"]
    assert _continuation(first)["task_source_recheck"]["coverage"] == report["coverage"]

    second = _cycle(owner)
    recovered = _snapshot(second["apply_result"])
    assert second["apply_result"]["lineage"]["previous_apply_id"] == first["apply_id"]
    assert recovered["source_load_errors"] == []
    assert recovered["acceptance"]["items"] == [_ACCEPTANCE]
    assert "task_source_recheck" not in _continuation(second)


@pytest.mark.parametrize("owner_id", ["local/main", "providers/feishu/users/stage12-scope"])
def test_cold_task_ref_index_does_not_gate_first_compact_or_continuation(tmp_path, owner_id):
    _scope_info, owner, _task = _scope(tmp_path, owner_id, warmed=False)
    first = _cycle(owner)
    before = _continuation(first)["task_source_recheck"]
    assert before["coverage"]["index_records_read"] == 128
    assert before["coverage"]["index_complete"] is False
    second = _cycle(owner)
    after = _continuation(second)["task_source_recheck"]
    assert after["coverage"]["index_records_read"] == 128
    assert after["coverage"]["index_offset"] > before["coverage"]["index_offset"]
    assert _snapshot(second["apply_result"])["acceptance"]["source_status"] == "partial"


def test_corrupt_task_ref_projection_still_blocks_publication(tmp_path):
    scope, owner, _task = _scope(tmp_path, "local/main", warmed=False)
    scope.projection.parent.mkdir()
    scope.projection.write_bytes(b"invalid test fixture SQLite header")
    with pytest.raises(IncompleteCompactSources) as error:
        apply_memory_compact(owner, _options())
    assert error.value.source_error["reason"] == "task_ref_lookup_failed"
    assert "recheck" not in error.value.source_error
    published = [
        path for path in (owner / "memory_archive").glob("runs/*/compact_applies/*")
        if path.name != "ledger.jsonl.lock"
    ]
    assert published == []
