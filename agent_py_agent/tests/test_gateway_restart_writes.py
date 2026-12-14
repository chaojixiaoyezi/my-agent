"""真实网关接班：只在独立测试进程的临时工作区写合成行。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agent_py_agent.agent.gateway_parts import (
    queue_service,
    read_json_file,
    recover_gateway_processing_requests,
    request_worker,
)
from agent_py_agent.agent.gateway_parts.io import update_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.tooling._filesystem_write import WriteFileTool
from agent_py_agent.tests.test_decisive_gateway_stop_restart import (
    _ask,
    _owner_agent,
    _reply,
    _Wire,
    http,
)


class _Append(_Wire):
    def __init__(self, steps, *, offset=0):
        super().__init__(None)
        self.steps = steps
        self.offset = offset
        self.prompts = []

    def __call__(self, request):
        seen = self.main_calls
        result = super().__call__(request)
        if self.main_calls == seen:
            return result
        self.prompts.append(json.dumps(request.payload, ensure_ascii=False))
        if seen >= len(self.steps):
            return result
        item = self.steps[seen]
        if item == "exit":
            os._exit(71)  # 独立测试进程在下一次模型等待中退出，上一轮回执已提交。
        return _reply(request.payload, None, ("write_file", {
            "path": "fixture.txt", "mode": "append", "content": item + "\n",
        }), self.offset + self.main_calls)


def _old_process(root, phase):
    old = _owner_agent(root, "tui")
    paths = gateway_paths(old)
    ensure_gateway_folders(paths)
    _, pending, _ = _ask(paths, old, "tui", "向 fixture.txt 依次追加 A、B、C，各占一行。")
    claim = claim_request(paths, pending)
    assert claim is not None
    if phase == "lease":
        update_json_file_atomic(claim.path, lambda row: dict(row, lease_heartbeat_at=time.time() - 300))
        os._exit(71)
    http.post_json = _Append(["A", "exit"])
    original = WriteFileTool.execute

    def observe(tool, params):
        result = original(tool, params)
        assert result.ok
        target = tool.resolve_write_path("fixture.txt")
        assert target.is_relative_to(root)
        (root / "destination").write_text(str(target.relative_to(root)))
        if phase == "stop":
            update_json_file_atomic(claim.path, lambda row: queue_service.mark_request_stopping_payload(
                row, user_id="fixture", now=time.time()))
        if phase in {"unknown", "changed", "stop"}:
            os._exit(71)  # 文件已落盘；没有向协调器交回执。
        return result

    WriteFileTool.execute = observe
    request_worker._process_claimed_gateway_request_path(old, paths, claim.path, "old", claim=claim)
    raise AssertionError("未到预期停机点")


@pytest.mark.parametrize("phase", ["between", "unknown", "changed", "stop", "lease"])
def test_same_turn_resume_writes(tmp_path, monkeypatch, phase):
    # 不复用旧进程的锁、线程或 liveness 替身。只在子进程内模拟进程突然消失。
    script = ("import sys; from pathlib import Path; "
              "from agent_py_agent.tests.test_gateway_restart_writes import _old_process; "
              "_old_process(Path(sys.argv[1]),sys.argv[2])")
    child = subprocess.run([sys.executable, "-X", "gil=0", "-c", script, str(tmp_path), phase],
                           cwd=Path(__file__).resolve().parents[2], timeout=90)
    assert child.returncode == 71
    successor = _owner_agent(tmp_path, "tui")
    paths = gateway_paths(successor)
    [path] = list(paths.processing.glob("*.json"))
    if phase != "lease":
        target = tmp_path / (tmp_path / "destination").read_text()
        assert target.is_relative_to(tmp_path) and target.read_text() == "A\n"
        if phase == "changed":
            target.write_text("other\n")
    summary = recover_gateway_processing_requests(
        paths, startup=phase != "lease", agent=successor, lease_stale_seconds=1)
    if phase == "stop":
        assert summary["requeued"] == 0
        assert read_json_file(paths.terminal / path.name)["terminal_response"]["interruption_reason"] == "request_cancelled"
        return
    assert summary["requeued"] == 1
    pending = paths.inbox / path.name
    row = read_json_file(pending)
    assert row["active_turn_recovery"]["cause"] == ("processing_lease_expired" if phase == "lease" else "gateway_restart")
    eligible = row.get("not_before_at") or time.time()
    monkeypatch.setattr(queue_service, "_claim_wall_now", lambda now=None: eligible if now is None else now)
    claim = claim_request(paths, pending)
    assert claim and claim.lease_epoch == 2
    # 新 call ID 的同一副作用也不能再进 handler。新步骤照常按原权限申请。
    wire = _Append(["A", "B", "C"], offset=100)
    monkeypatch.setattr(http, "post_json", wire)
    writes = []
    original = WriteFileTool.execute

    def track(tool, params):
        writes.append(params["content"])
        return original(tool, params)

    monkeypatch.setattr(WriteFileTool, "execute", track)
    assert request_worker._process_claimed_gateway_request_path(successor, paths, claim.path, "next", claim=claim)
    result = read_json_file(paths.terminal / path.name)["terminal_response"]
    if phase == "changed":
        assert not writes and target.read_text() == "other\n"
        assert "结果未知" in wire.prompts[0] and "write_file" in wire.prompts[0]
        return
    assert result["ok"], result.get("error_code")
    assert writes == (["A\n"] if phase == "lease" else []) + ["B\n", "C\n"]
    assert "只做只读核对" not in wire.prompts[0]
    if phase != "lease":
        assert target.read_text() == "A\nB\nC\n"
        assert len([n for n in result["channel_delivery"]["host_notices"] if "重启" in n["text"]]) == 1
    if phase == "unknown":
        assert "结果未知" in wire.prompts[0] and "write_file" in wire.prompts[0] and "只读" in wire.prompts[0]
