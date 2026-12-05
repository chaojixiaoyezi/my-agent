from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from agent_py_agent.agent.local_storage import LocalStore
from agent_py_agent.agent.subagents.manager import SubAgentManager


def test_subagent_save_writes_failure_handoff_for_failed_run(tmp_path) -> None:
    store = LocalStore(tmp_path / "local.db")
    manager = SubAgentManager(tmp_path / "subagents", local_store=store)
    task = manager.create_run(
        goal="处理黑盒大输出",
        thought="失败前要留下恢复线索。",
        plan=["调用黑盒", "保存避坑信息"],
    )
    task.status = "FAILED"
    task.failure_type = "tool_output_context_overflow"
    task.latest_summary = "黑盒输出可能撑爆上下文，已停止继续展开。"
    task.current_step = "保存失败交接"
    task.blockers = ["工具输出过大"]
    task.artifact_refs = ["artifacts/tool_outputs/blackbox.txt"]
    task.evidence_refs = ["reports/status_report.json"]
    manager.save(task)

    loaded = manager.load(task.id)
    payload = json.loads(Path(loaded.failure_handoff_json).read_text(encoding="utf-8"))
    projected = store.get_agent_run(task.id)

    assert loaded.failure_handoff.failure_type == "tool_output_context_overflow"
    assert loaded.failure_handoff.risk_level == "high"
    assert loaded.failure_handoff.last_safe_checkpoint_ref == loaded.checkpoint_json
    assert loaded.failure_handoff.artifact_refs == ["artifacts/tool_outputs/blackbox.txt"]
    assert loaded.failure_handoff.avoid_next_time
    assert loaded.failure_handoff.recommended_next_action == "先外置黑盒输出，再让接管代理读取摘要和 checkpoint。"
    assert payload["run_id"] == task.id
    assert payload["warning"] == "黑盒输出可能撑爆上下文，已停止继续展开。"
    assert projected is not None
    assert projected.metadata["failure_handoff_ref"] == loaded.failure_handoff_json


def test_subagent_save_does_not_write_failure_handoff_for_error_status_alias(tmp_path) -> None:
    manager = SubAgentManager(tmp_path)
    task = manager.create_run(
        goal="旧状态别名不驱动失败交接",
        thought="ERROR 不是当前子代理状态协议。",
        plan=["保存", "确认不生成 failure handoff"],
    )
    task.status = "ERROR"
    manager.save(task)

    loaded = manager.load(task.id)

    assert loaded.failure_handoff.run_id == ""
    assert not Path(loaded.failure_handoff_json).exists()


def test_subagent_save_removes_failure_handoff_after_successful_retry(tmp_path) -> None:
    manager = SubAgentManager(tmp_path / "subagents")
    task = manager.create_run(
        goal="先失败后恢复",
        thought="保留恢复线索，成功后清理当前失败态。",
        plan=["fail", "retry"],
    )
    task.status = "BLOCKED"
    task.failure_type = "capability_request"
    task.blockers = ["缺少 write_file"]
    manager.save(task)
    handoff_path = Path(manager.load(task.id).failure_handoff_json)
    assert handoff_path.exists()

    task = manager.load(task.id)
    task.status = "DONE"
    task.verification_status = "VERIFIED"
    task.failure_type = ""
    task.blockers = []
    manager.save(task)

    loaded = manager.load(task.id)
    assert loaded.failure_handoff.run_id == ""
    assert not handoff_path.exists()


def _openai_tool_call(name, arguments, *, call_id):
    return {"tool_calls": [{
        "index": 0, "id": call_id, "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }]}, "tool_calls"


def _replay_child_stream(tmp_path, monkeypatch, *, on_business, allowed_tool="read_file"):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig

    agent = SimpleAgent(AgentConfig(
        model_backend="openai_compatible", model_name="fixture",
        api_base="https://example.invalid/v1", api_key="fixture-key",
        stream_enabled=True, enable_tools=True, my_agent_home=str(tmp_path / "home"),
    ), tmp_path)
    task = agent.subagents.create_run(goal="核对材料", thought="", plan=[], allowed_tools=[allowed_tool])
    sent = []

    def stream(_path, payload, _headers, *_timeouts, **_options):
        names = [tool["function"]["name"] for tool in payload["tools"]]
        if names == ["my_agent_capability_probe"]:
            nonce = re.search(r"nonce ([0-9a-f]+)", json.dumps(payload["messages"]))[1]
            delta, finish = _openai_tool_call(names[0], {"nonce": nonce}, call_id="probe")
        else:
            assert allowed_tool in names
            sent.append(payload)
            delta, finish = on_business(task, len(sent))
        yield json.dumps({"choices": [{"delta": delta, "finish_reason": finish}]})
        yield "[DONE]"

    monkeypatch.setattr(agent.backend, "request_stream", stream)
    monkeypatch.setattr(agent.backend, "request_stream_iter", stream)
    return agent, task, sent


def test_empty_stream_keeps_provider_evidence_on_the_original_subagent_attempt(tmp_path, monkeypatch):
    from agent_py_agent.agent.agent_core.runner.dispatch import _runner_retry_reason
    from agent_py_agent.agent.subagents.services.agent_run_state import (
        canonical_state_path_for_task,
    )

    agent, task, sent = _replay_child_stream(tmp_path, monkeypatch, on_business=lambda *_: ({}, "stop"))

    result = agent.run_subagent(task.id, dry_run=False, probe=False)
    loaded = agent.subagents.load(task.id)
    # 首次空响应 + 按 model_empty_response_repair_count 纠正，全部留在原 attempt，不另起 runner 重试。
    sampled = 1 + agent.config.model_empty_response_repair_count

    assert len(sent) == sampled
    assert result.status == loaded.status == "FAILED"
    assert not result.ok and loaded.runner_attempts == 1 and not loaded.runner_active_attempt_id
    assert loaded.failure_type == "model_empty_response"
    assert _runner_retry_reason(loaded, runner_retry_limit=10) == ""
    assert loaded.error_code == result.error_code == "MODEL_EMPTY_RESPONSE"
    assert loaded.error_details == result.error_details
    assert result.error_details["phase"] == "provider_response"
    assert result.error_details["effect_scope"] == "provider_response_tools"
    assert result.error_details["effect_outcome"] == "not_started"
    assert result.error_details["next_action"]
    attempts = result.error_details["sampling_attempts"]
    assert len(attempts) == sampled
    assert all(item["response_shape"] == "empty_final" and item["stream_end_frame"] is True for item in attempts)
    canonical_path = canonical_state_path_for_task(loaded)
    assert canonical_path is not None
    canonical = json.loads(canonical_path.read_text(encoding="utf-8"))
    handoff = json.loads(Path(loaded.failure_handoff_json).read_text(encoding="utf-8"))
    native = json.loads(Path(loaded.runner_result_json).read_text(encoding="utf-8"))
    assert canonical["error_code"] == handoff["error_code"] == native["error_code"] == "MODEL_EMPTY_RESPONSE"
    assert canonical["error_details"] == handoff["error_details"] == native["error_details"]
    assert handoff["recommended_next_action"] == result.error_details["next_action"]



def test_empty_stream_after_a_committed_write_does_not_replay_the_tool(tmp_path, monkeypatch):
    def respond(_task, number):
        if number == 1:
            return _openai_tool_call("write_file", {"path": "record.txt", "content": "已写入"},
                                     call_id="original-write")
        return {}, "stop"

    agent, task, sent = _replay_child_stream(
        tmp_path, monkeypatch, on_business=respond, allowed_tool="write_file",
    )
    result = agent.run_subagent(task.id, dry_run=False, probe=False)
    loaded = agent.subagents.load(task.id)

    # 写入轮 + 首次空响应 + 按配置预算纠正；已提交写入绝不重放。
    assert len(sent) == 2 + agent.config.model_empty_response_repair_count and loaded.runner_attempts == 1
    assert result.error_code == "MODEL_EMPTY_RESPONSE"
    assert (Path(agent.home_paths.owner_home_dir) / "record.txt").read_text(encoding="utf-8") == "已写入"
    run = agent.subagents.runtime_db.agent_run_for_run_id(task.id)
    with agent.subagents.runtime_db.transaction() as conn:
        [operation] = conn.execute(
            "SELECT attempt_id, status, outcome_json FROM tool_operations WHERE agent_run_id=? AND operation_type=?",
            (run["agent_run_id"], "write_file"),
        ).fetchall()
    assert operation["attempt_id"] == run["current_attempt_id"]
    assert operation["status"] == "SUCCEEDED"
    assert json.loads(operation["outcome_json"])["result"]["effect_outcome"] == "committed"
    assert result.error_details["effect_scope"] == "provider_response_tools"


@pytest.mark.parametrize("kind", ["repaired", "timeout"])
def test_empty_correction_can_succeed_and_timeout_keeps_its_own_classification(tmp_path, monkeypatch, kind):
    from agent_py_agent.agent.backends.errors import ProviderTimeoutError

    def respond(_task, number):
        if kind == "timeout":
            raise ProviderTimeoutError("等待供应商超时", stage="wall_clock")
        return ({"content": "核对完成"} if number == 2 else {}), "stop"

    agent, task, sent = _replay_child_stream(tmp_path, monkeypatch, on_business=respond)
    result = agent.run_subagent(task.id, dry_run=False, probe=False)
    loaded = agent.subagents.load(task.id)

    assert loaded.runner_attempts == 1
    if kind == "timeout":
        assert len(sent) == 2 and result.status == "FAILED"
        assert loaded.failure_type == "provider_timeout"
        assert loaded.failure_handoff.failure_type == "provider_timeout"
        # 超时保留自己的分类与结构化码，不被空响应证据覆盖。
        assert result.error_code == loaded.error_code == "PROVIDER_TIMEOUT"
        assert loaded.error_details["cause"]["timeout_stage"] == "wall_clock"
        assert loaded.error_details["phase"] == "provider_request"
    else:
        assert result.error_code == loaded.error_code == ""
        assert len(sent) == 2 and result.status == "DONE" and result.ok
        assert loaded.failure_type == ""
        assert not Path(loaded.failure_handoff_json).exists()
