"""只验证任务链接的 JSON 字节，不启动任务或读写用户记录。"""
from __future__ import annotations

import json
from pathlib import Path

from agent_py_agent.agent.conversation.models import ThreadTaskLink


def test_missing_origin_rewrites_historical_bytes_without_backfill():
    frozen = (Path(__file__).parent / "fixtures/thread_task_link_before_selection.json").read_bytes()
    historical = json.loads(frozen)
    restored = ThreadTaskLink.from_dict(historical)
    created = ThreadTaskLink("thread", "task", "goal", skill_snapshot_refs=tuple(historical["skill_snapshot_refs"]))
    assert created.to_dict() == restored.to_dict()
    assert json.dumps(restored.to_dict(), ensure_ascii=False, sort_keys=True, indent=2).encode() == frozen


def test_explicit_monitor_origin_survives_without_changing_legacy_fields():
    historical = json.loads((Path(__file__).parent / "fixtures/thread_task_link_before_selection.json").read_bytes())
    expected = {**historical, "pack_origin": "monitor_run.v1"}
    restored = ThreadTaskLink.from_dict(expected)
    assert json.loads(json.dumps(restored.to_dict())) == expected
