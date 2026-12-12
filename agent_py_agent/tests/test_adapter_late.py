from __future__ import annotations

"""adapter late response tracking tests."""

import json

from agent_py_agent.agent.gateway_parts.adapter import _record_late_pending
from agent_py_agent.agent.gateway_parts.paths import AdapterPaths


def _make_adapter_paths(tmp_path):
    return AdapterPaths(
        root=tmp_path / "adapter",
        inbox=tmp_path / "adapter" / "inbox",
        processing=tmp_path / "adapter" / "processing",
        done=tmp_path / "adapter" / "done",
        failed=tmp_path / "adapter" / "failed",
        outbox=tmp_path / "adapter" / "outbox",
    )


def test_late_pending_recorded_on_timeout(tmp_path):
    paths = _make_adapter_paths(tmp_path)
    paths.root.mkdir(parents=True, exist_ok=True)

    _record_late_pending(paths, "req-123", 30.0)

    late_path = paths.root / "late_pending.jsonl"
    assert late_path.exists()
    lines = late_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["request_id"] == "req-123"
    assert entry["original_timeout"] == 30.0
    assert entry["checked"] is False
    assert "timeout_at" in entry
