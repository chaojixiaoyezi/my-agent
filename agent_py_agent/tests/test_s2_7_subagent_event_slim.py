"""S2-7：subagent_run_saved 事件不再重复 title 与全部 metadata 的原文。

锁定：
- 事件载荷保留身份与状态字段，goal 与 title 截成固定长度的摘要，并记 goal 原长度；键名不变。
- 完整 goal、title 与正文仍在同一 record 行里，可以按 record_id 取回。
- 事件在 SQL 与 JSONL 里的体积不随 goal 变长而增长。
- 其它 log_record 调用方不给精简载荷时，事件仍是 title 加全部 metadata。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_py_agent.agent.local_storage import LocalStore
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.services.indexing.service import (
    SUBAGENT_EVENT_TEXT_PREVIEW_CHARS,
)


def _saved_events(store: LocalStore, run_id: str):
    return [item for item in store.timeline(limit=200, event_type="subagent_run_saved")
            if item.payload.get("run_id") == run_id]


def _jsonl_lines(store: LocalStore, run_id: str) -> list[bytes]:
    lines = Path(store.events_path).read_bytes().splitlines()
    return [line for line in lines
            if json.loads(line)["event_type"] == "subagent_run_saved" and json.loads(line)["payload"]["run_id"] == run_id]


def test_saved_event_keeps_identity_and_state_but_only_a_goal_preview(tmp_path):
    store = LocalStore(tmp_path / "local.db")
    manager = SubAgentManager(tmp_path, workspace_root=tmp_path, local_store=store)
    goal = "整理三条要点并逐条核对来源。" * 400
    run = manager.create_run(goal=goal, thought="执行", plan=["整理"], role="worker")

    event = _saved_events(store, run.id)[0]
    payload = event.payload
    limit = SUBAGENT_EVENT_TEXT_PREVIEW_CHARS
    assert payload["goal"] == goal[:limit] + "…" and payload["goal_chars"] == len(goal)
    assert payload["title"] == f"Subagent {run.id}: {goal}"[:limit] + "…"
    assert (payload["source_type"], payload["source_id"], payload["run_id"]) == ("subagent_run", run.id, run.id)
    for key in ("status", "verification_status", "channel_status", "root_id", "parent_id", "depth",
                "evidence_count", "task_dir", "updated_at", "runtime_closeout_pending"):
        assert key in payload, key
    # 完整原文仍在同一 record 行里。
    record = store.get_record(event.record_id)
    assert record.metadata["goal"] == goal and record.title == f"Subagent {run.id}: {goal}"
    assert goal in record.content
    # 时间线标题来自 record 行，仍是完整标题。
    assert event.title == record.title


def test_saved_event_size_does_not_grow_with_the_goal(tmp_path):
    sizes = []
    # 两个目标都超过摘要长度，只比较截断之后的体积。
    for repeat in (100, 4000):
        root = tmp_path / str(repeat)
        root.mkdir()
        store = LocalStore(root / "local.db")
        manager = SubAgentManager(root, workspace_root=root, local_store=store)
        run = manager.create_run(goal="长目标" * repeat, thought="执行", plan=["整理"], role="worker")
        line = _jsonl_lines(store, run.id)[0]
        with store._connection() as conn:
            row = conn.execute("SELECT length(CAST(payload_json AS BLOB)) FROM events WHERE event_type=? "
                               "AND json_extract(payload_json,'$.run_id')=?", ("subagent_run_saved", run.id)).fetchone()
        sizes.append((len(line), row[0]))
    small, large = sizes
    # 只有 goal_chars 的位数与任务目录名等长度差异；远小于目标本身增长的 11,700 字。
    assert abs(large[0] - small[0]) < 64 and abs(large[1] - small[1]) < 64, sizes
    assert large[0] < 2048, sizes


def test_short_goal_is_kept_whole(tmp_path):
    store = LocalStore(tmp_path / "local.db")
    manager = SubAgentManager(tmp_path, workspace_root=tmp_path, local_store=store)
    run = manager.create_run(goal="短目标", thought="执行", plan=["整理"], role="worker")
    payload = _saved_events(store, run.id)[0].payload
    assert payload["goal"] == "短目标" and payload["goal_chars"] == 3
    assert payload["title"] == f"Subagent {run.id}: 短目标"


@pytest.mark.parametrize("event_payload", [None, {"status": "DONE"}])
def test_log_record_payload_defaults_to_title_and_metadata(tmp_path, event_payload):
    store = LocalStore(tmp_path / "local.db")
    extra = {} if event_payload is None else {"event_payload": event_payload}
    store.log_record(source_type="note", source_id="n1", title="标题", content="正文",
                     metadata={"goal": "原文", "status": "DONE"}, event_type="note_saved", **extra)
    payload = store.timeline(limit=5, event_type="note_saved")[0].payload
    if event_payload is None:
        assert payload == {"source_type": "note", "source_id": "n1", "title": "标题", "goal": "原文", "status": "DONE"}
    else:
        assert payload == {"source_type": "note", "source_id": "n1", "status": "DONE"}
