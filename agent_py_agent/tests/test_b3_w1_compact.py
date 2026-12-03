"""覆盖当前回合归档 apply、七节交接与真实冷热保留尾部。"""
from __future__ import annotations

import json
from dataclasses import asdict
from functools import partial
from pathlib import Path

from agent_py_agent.agent.conversation.compact import _compact_tail_fold_ids, _fold_compact_tail
from agent_py_agent.agent.conversation.message_selection import (
    _SegmentedMessageSnapshotRows,
    select_message_snapshot,
)
from agent_py_agent.agent.conversation.native_history import (
    CANONICAL_NATIVE_MESSAGES_METADATA_KEY,
    canonical_native_messages_envelope,
    canonical_native_messages_from_metadata,
)
from agent_py_agent.agent.conversation.store_layout import ConversationStorage
from agent_py_agent.agent.conversation.tool_context_window import (
    TERMINAL_TOOL_FOLD_METADATA_KEY,
    build_conversation_terminal_tool_fold,
)
from agent_py_agent.agent.memory_archive.compact import MemoryCompactPlanOptions
from agent_py_agent.agent.memory_archive.compact_apply import (
    MemoryCompactApplyOptions,
    apply_memory_compact,
)
from agent_py_agent.agent.memory_archive.compact_runtime_handoff import build_scoped_runtime_handoff
from agent_py_agent.agent.memory_archive.compact_semantic_summary import (
    LiveToolHistorySummaryRequest,
    _accept_live_summary,
    is_live_semantic_handoff,
    validate_handoff_candidate,
)
from agent_py_agent.agent.memory_archive.compact_work_state.sources import read_scoped_task_state
from agent_py_agent.agent.subagents.models import SubAgentTask
from agent_py_agent.agent.subagents.services.agent_run_state import (
    build_agent_run_state,
    build_agent_state_locator,
)
from agent_py_agent.agent.subagents.services.persistence.run_index import SubagentRunIndex
from agent_py_agent.agent.tooling.runtime_contracts import ToolResult
from agent_py_agent.tests.test_compact_scoped_checkpoint import compact_case as _compact_case
from agent_py_agent.tests.test_transcript_cold_rotation import _commit_rotation

compact_case = _compact_case


def test_fresh_live_handoff_validates_seven_sections_and_adds_authoritative_anchors():
    old_text = ("[compact-live-handoff.v1]\ncurrent_progress: ready\nuser_constraints: none\n"
                "completed: none\nfailures: none\nunresolved: none\nnext_step: verify")
    new_text = ("[compact-live-handoff.v2]\nuser_requirements: preserve data\nkey_files: none\n"
                "verified_results: none\nerrors_and_side_effects: none\npending_user_requests: verify data\n"
                "current_work: ready\nnext_step: verify")
    record = {"tool": "read_file", "status": "failed", "ok": False, "output_externalized": True,
              "model_parameters": {"path": "work/result.md"}, "scoped_call_id": "scope:call", "error_code": "FILE_NOT_FOUND"}
    request = LiveToolHistorySummaryRequest(history=[ToolResult("call", "read_file", "failed", metadata={
        "archive_output_record": record,
    })], backend=None, previous_summary=old_text)
    assert validate_handoff_candidate(old_text) == (False, "HANDOFF_HEADER")
    assert not is_live_semantic_handoff(_accept_live_summary(request, old_text))
    assert validate_handoff_candidate(new_text) == (True, "")
    result = _accept_live_summary(request, new_text)
    assert is_live_semantic_handoff(result)
    assert new_text in result and "[compact-tool-anchors]" in result
    assert '"artifact_ref": "scope:call"' in result and '"path": "work/result.md"' in result


def test_compact_tail_folding_preserves_cold_snapshot_and_canonical_tool_pairs(compact_case, monkeypatch):
    case = compact_case
    _thread, _rows, _original, path = _commit_rotation(case, monkeypatch)
    assert path.with_suffix(".manifest.json").exists()
    messages = [{"role": "user", "content": [{"type": "text", "text": "初始输入"}]}]
    records = []
    for number in range(7):
        call_id = f"call-{number}"
        messages.extend([
            {"role": "assistant", "content": [{"type": "thinking", "thinking": "原思考"},
                {"type": "tool_use", "id": call_id, "name": "read_file", "input": {"path": "facts.md"}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call_id,
                                         "content": f"原工具结果-{number}", "is_error": False}]},
        ])
        records.append({"call_id": call_id, "scoped_call_id": f"scope:{call_id}", "output_path": "/host-only/blob",
                        "output_externalized": number != 1, "ok": True})
    messages.append({"role": "assistant", "content": [{"type": "text", "text": "最终正文"}]})
    original_envelope = canonical_native_messages_envelope(messages)
    final = case.store.messages.append({"thread_id": case.thread_id, "role": "assistant", "content": "最终正文",
        "metadata": {"turn_end_reason": "completed", CANONICAL_NATIVE_MESSAGES_METADATA_KEY: original_envelope,
                     TERMINAL_TOOL_FOLD_METADATA_KEY: build_conversation_terminal_tool_fold(case.agent, records)}})
    snapshot = select_message_snapshot(case.store.messages, case.thread_id)
    assert isinstance(snapshot, _SegmentedMessageSnapshotRows)
    folded = _fold_compact_tail(snapshot, _compact_tail_fold_ids(snapshot))
    folded.validate()
    actual = canonical_native_messages_from_metadata(folded[-1].metadata)
    assert folded[0] == snapshot[0] and folded[-1].message_id == final.message_id
    assert actual[2]["content"][0]["content"] == "[Archive Ref: artifact_ref=scope:call-0; read_artifact]"
    assert actual[4] == messages[4]
    assert actual[6]["content"][0]["tool_use_id"] == "call-2"
    assert tuple(actual[7:]) == tuple(messages[7:])
    assert snapshot[-1].metadata[CANONICAL_NATIVE_MESSAGES_METADATA_KEY] == original_envelope
    assert tuple(folded[-2:])[-1] == folded[-1]


def _write_indexed_run(index, run_id, parent, root, status, time):
    task = SubAgentTask(id=run_id, goal="case", thought="", plan=[], parent_id=parent, root_id=root,
                        status=status, created_at=time, updated_at=time, ended_at=time if status == "DONE" else 0)
    path = index.workspace / run_id / "task.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(asdict(task)))
    index.upsert(task)
    return task, path


def test_current_apply_uses_scoped_index_and_bounded_guidance_with_large_workspace(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    task_id = "gateway:req-c5"
    storage = ConversationStorage(root / "conversations")
    thread_id = "thread-c5"
    index_root = root / "runs"
    index_root.mkdir()
    index = SubagentRunIndex(index_root)
    for number in range(21):
        _write_indexed_run(index, f"done-{number:02}", task_id, task_id, "DONE", number + 1)
    _write_indexed_run(index, "running-descendant", "done-20", task_id, "RUNNING", 40)
    _write_indexed_run(index, "unrelated", "other-task", "other-task", "RUNNING", 41)

    guidance = storage.guidance_path("task", task_id)
    old = json.dumps({"target_type": "task", "target_id": task_id, "message": "old" * 100, "created_at": 1}) + "\n"
    guidance.write_text(old * 800 + json.dumps({"target_type": "task", "target_id": task_id,
                                                         "message": "latest guidance", "created_at": 50}) + "\n")
    options = MemoryCompactApplyOptions(MemoryCompactPlanOptions(source_mode="current_turn", request_id="req-c5",
        run_id="root-c5", task_id=task_id, scope_refs={"thread_id": thread_id,
             "guidance_dir": str(storage.guidance_dir), "run_index_root": str(index_root)},
        scoped_activity_reader=lambda ids, request, limit: index.scoped_activity_ids(ids, request, recent_limit=limit)))

    opened = []
    from agent_py_agent.agent.memory_archive import compact_runtime_handoff

    read_tail = compact_runtime_handoff.read_tail_snapshot_beneath

    def measure_tail(workspace, parts, **kwargs):
        snapshot = read_tail(workspace, parts, **kwargs)
        if snapshot is not None:
            opened.append(len(snapshot.content))
        return snapshot

    monkeypatch.setattr(compact_runtime_handoff, "read_tail_snapshot_beneath", measure_tail)
    path_glob = Path.glob
    history_enumeration = []

    def observe_glob(path, pattern, *args, **kwargs):
        if "tasks" in path.parts or "workspaces" in path.parts or path == root:
            history_enumeration.append((path, pattern))
        return path_glob(path, pattern, *args, **kwargs)

    with monkeypatch.context() as measured:
        measured.setattr(Path, "glob", observe_glob)
        result = apply_memory_compact(root, options)
        for number in range(150):
            (root / "tasks" / "2026-01-01" / f"unrelated-{number}" / "work" / "agents").mkdir(parents=True)
        second = apply_memory_compact(root, options)
    first_state = json.loads(Path(result["refs"]["work_state_snapshot"]).read_text())["runtime_handoff"]
    second_state = json.loads(Path(second["refs"]["work_state_snapshot"]).read_text())["runtime_handoff"]
    assert first_state == second_state
    assert not history_enumeration and opened == [64 * 1024] * 2
    assert first_state["source_coverage"] == {"guidance": "partial", "agent_tree": "partial"}
    assert first_state["recent_guidance"][0]["message"] == "latest guidance"
    tree = first_state["agent_tree"]
    assert [row["run_id"] for row in tree["active_agents"]] == ["running-descendant"]
    assert tree["recent_agents"][1]["run_id"] == "done-20" and tree["counts"]["total"] == 21


def test_scoped_handoff_rejects_canonical_leaf_symlink(tmp_path):
    root = tmp_path.resolve() / "owner"
    index_root = root / "runs"
    index_root.mkdir(parents=True)
    index = SubagentRunIndex(index_root)
    task, locator = _write_indexed_run(index, "child", "root", "root", "RUNNING", 2)
    directory = root / "tasks/root/work/agents/child"
    directory.mkdir(parents=True)
    task.agent_run_workspace_dir = str(directory)
    task.task_workspace_dir = str(root / "tasks/root")
    external = tmp_path / "external-state.json"
    external.write_text(json.dumps({**asdict(task), "last_progress_summary": "foreign marker"}))
    (directory / "canonical_state.json").symlink_to(external)
    locator.write_text(json.dumps(build_agent_state_locator(task, build_agent_run_state(task))))
    handoff = build_scoped_runtime_handoff(
        root, ["root"], [], {"run_index_root": str(index_root)}, request_id="req",
        state_reader=partial(read_scoped_task_state, workspace=root),
        activity_reader=lambda ids, request, limit: index.scoped_activity_ids(ids, request, recent_limit=limit),
    )
    assert handoff["source_coverage"]["agent_tree"] == "partial"
    assert "foreign marker" not in json.dumps(handoff)
