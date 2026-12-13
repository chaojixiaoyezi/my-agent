"""真实结构化后端下的父级短裁决、单行脱敏帧告警与失败后收件箱自愈回归。"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.capability_request_tool import CapabilityRequestTool
from agent_py_agent.agent.agent_core.orchestration.tools.capability import (
    ResolveCapabilityRequestsTool,
)
from agent_py_agent.agent.agent_core.orchestration.tools.pending_requests import (
    ListPendingRequestsTool,
)
from agent_py_agent.agent.agent_core.runtime import guidance
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.agent_core.runtime.turn_trigger import (
    TURN_TRIGGER_LIFECYCLE_WAKE,
    TurnTrigger,
)
from agent_py_agent.agent.agent_core.tool_loop import tool_wait_input
from agent_py_agent.agent.backends.base import BackendOptions
from agent_py_agent.agent.backends.openai_chat import OpenAICompatibleBackend
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.subagents.capability_scope import (
    DIRECT_PARENT_TOOL_AUTHORITY_ATTR,
    creation_tool_authority_snapshot,
)
from agent_py_agent.agent.user_space.approval_mode import execute_approval_mode_operation
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home

_CAPABILITY_LOGGER = "agent_py_agent.agent.agent_core.orchestration.tools.capability"


def _setup_parent_and_open_child_request(tmp_path, channel: str):
    identity = (
        OwnerIdentity.local_main()
        if channel == "local"
        else OwnerIdentity.provider_user("feishu", "synthetic-worker")
    )
    home = tmp_path / f"home-{channel}"
    owner = resolve_owner_home(home, identity).home_dir
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            enable_plugins=False,
            my_agent_home=str(home),
            my_agent_owner_provider=identity.provider,
            my_agent_owner_kind=identity.owner_kind,
            my_agent_owner_id=identity.owner_id,
            access_mode="full-access" if channel == "local" else "workspace-write",
        ),
        owner,
    )
    execute_approval_mode_operation(
        agent.home_paths, "set", "full-access" if channel == "local" else "auto"
    )
    backend = OpenAICompatibleBackend(
        BackendOptions(
            api_base="https://api.example.test/v1",
            api_key="synthetic-api-key",
            model_name="synthetic-structured-model",
            stream_enabled=False,
        )
    )
    agent.backend = backend

    parent = "main-parent"
    target = owner / "workspace" / "report-output"
    store = agent.conversation_store
    thread = store.threads.get_or_create(
        dict(
            canonical_user_id="synthetic-user",
            channel=channel,
            owner_id=agent.home_paths.owner_id,
            channel_conversation_id=f"conv-{channel}",
            channel_user_id="synthetic-user",
        )
    )
    store.tasks.bind(dict(thread_id=thread.thread_id, task_id=parent, goal="汇总报告", status="active"))
    agent._current_run_params = RunParams(request_id=parent, run_id=parent, task_id=parent)

    snapshot = agent.tools.runtime_snapshot(run_id=parent, wait_for_mcp=False)
    child = agent.subagents.create_run(
        goal="生成分项结果",
        thought="准备写入",
        plan=["申请写权限"],
        parent_id=parent,
        root_id=parent,
        depth=1,
        allowed_tools=["read_file"],
        parent_access_mode=agent.config.access_mode,
        attributes={DIRECT_PARENT_TOOL_AUTHORITY_ATTR: creation_tool_authority_snapshot(snapshot)},
    )
    store.tasks.bind(dict(thread_id=thread.thread_id, task_id=child.id, goal="生成分项结果", status="active"))
    outcome = CapabilityRequestTool(agent).execute(
        dict(
            run_id=child.id,
            problem="写入分项汇总产物",
            requested_tools=["write_file"],
            path_scope=[str(target)],
            risk_level="high",
        )
    )
    request_payload = json.loads(outcome.output)
    assert request_payload["status"] == "OPEN"
    return agent, backend, thread, parent, child, target, request_payload["request_id"]


def _capability_warnings(caplog):
    return [record for record in caplog.records if record.name == _CAPABILITY_LOGGER]


def _parent_params(agent, parent: str, thread_id: str, *, trigger=None):
    return SimpleNamespace(
        user_prompt="汇总所有子代理报告",
        request_id=parent,
        run_id=parent,
        task_id=parent,
        attempt_id="",
        context_scope="conversation",
        tool_runtime_snapshot=agent.tools.runtime_snapshot(run_id=parent, wait_for_mcp=False),
        task_attributes={"conversation_thread_id": thread_id},
        live_archive_state={},
        tool_context=[],
        runtime_injections=[],
        turn_trigger=trigger,
    )


@pytest.mark.parametrize("channel", ["local", "feishu"])
@pytest.mark.parametrize("entrypoint", ["tool_wait", "guidance"])
def test_short_review_dispatches_structured_backend_without_type_error(
    tmp_path, monkeypatch, caplog, channel, entrypoint
):
    agent, backend, thread, parent, child, _target, request_id = _setup_parent_and_open_child_request(
        tmp_path, channel
    )
    sent_payloads: list[dict[str, object]] = []

    def fake_request_json(_url, payload, *_args, **_kwargs):
        sent_payloads.append(payload)
        content = json.dumps(
            {"decisions": [{"index": 0, "decision": "grant", "reason": "允许写入既定目录"}]},
            ensure_ascii=False,
        )
        return {
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 32, "completion_tokens": 16, "total_tokens": 48},
        }

    monkeypatch.setattr(backend, "request_json", fake_request_json)
    monkeypatch.setattr(guidance, "inject_pending_guidance", lambda *_a, **_k: False)
    trigger = (
        TurnTrigger(TURN_TRIGGER_LIFECYCLE_WAKE, reason="subagent_capability_request_open")
        if entrypoint == "guidance"
        else None
    )
    params = _parent_params(agent, parent, thread.thread_id, trigger=trigger)

    with caplog.at_level(logging.WARNING, logger=_CAPABILITY_LOGGER):
        if entrypoint == "tool_wait":
            tool_wait_input.reply_to_pending_input(SimpleNamespace(agent=agent, params=params))
        else:
            guidance.inject_pending_turn_input(agent, params)

    assert not _capability_warnings(caplog)
    assert len(sent_payloads) == 1
    assert sent_payloads[0]["response_format"]["type"] == "json_schema"
    assert "tools" not in sent_payloads[0]

    reloaded = agent.subagents.load(child.id)
    assert reloaded.capability_requests[0].id == request_id
    assert reloaded.capability_requests[0].status == "GRANTED"
    (grant,) = reloaded.capability_grants
    assert grant.request_scope["resolved_by"] == "parent_capability_review"
    assert str(grant.request_scope["auxiliary_call_id"]).startswith("auxiliary:parent_capability_review:")


@pytest.mark.parametrize("failure_mode", ["stdlib_inner_frame", "secret_multiline"])
def test_short_review_warning_reports_innermost_package_frame_and_redacts_secrets(
    tmp_path, monkeypatch, caplog, failure_mode
):
    agent, backend, thread, parent, _child, _target, _request_id = _setup_parent_and_open_child_request(
        tmp_path, "local"
    )
    secret = "sk-syntheticsecret1234567890abcdef"

    def failing_request_json(_url, _payload, *_args, **_kwargs):
        if failure_mode == "stdlib_inner_frame":
            # json.loads fails inside Python stdlib json/decoder.py; warning must point to strict_json.py.
            return {
                "choices": [{"message": {"content": "not-valid-json"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
            }
        raise RuntimeError(f"Authorization: Bearer {secret}\nsecond detail line")

    monkeypatch.setattr(backend, "request_json", failing_request_json)
    params = _parent_params(agent, parent, thread.thread_id)

    with caplog.at_level(logging.WARNING, logger=_CAPABILITY_LOGGER):
        tool_wait_input.reply_to_pending_input(SimpleNamespace(agent=agent, params=params))

    warnings = _capability_warnings(caplog)
    assert len(warnings) == 1
    record = warnings[0]
    message = record.getMessage()
    assert record.exc_info is None
    assert "\n" not in message and "\r" not in message
    if failure_mode == "stdlib_inner_frame":
        assert "JSONDecodeError" in message
        assert "strict_json.py:" in message
        assert "decoder.py" not in message
    else:
        assert "RuntimeError" in message
        assert "test_parent_capability_review.py:" in message
        assert secret not in message
        assert "<redacted>" in message


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_failed_short_review_self_heals_to_parent_pending_inbox_on_next_turn(
    tmp_path, monkeypatch, caplog, channel
):
    agent, backend, thread, parent, child, _target, request_id = _setup_parent_and_open_child_request(
        tmp_path, channel
    )

    def broken_request_json(*_args, **_kwargs):
        raise RuntimeError("upstream structured endpoint unavailable")

    monkeypatch.setattr(backend, "request_json", broken_request_json)
    monkeypatch.setattr(guidance, "inject_pending_guidance", lambda *_a, **_k: False)

    wait_params = _parent_params(agent, parent, thread.thread_id)
    with caplog.at_level(logging.WARNING, logger=_CAPABILITY_LOGGER):
        tool_wait_input.reply_to_pending_input(SimpleNamespace(agent=agent, params=wait_params))
    assert len(_capability_warnings(caplog)) == 1
    assert agent.subagents.load(child.id).capability_requests[0].status == "OPEN"

    # Next turn on the parent: even while short review still fails, the durable open-request wake
    # is injected into the parent's turn context and the request remains visible in pending_inbox.
    next_turn_params = _parent_params(
        agent,
        parent,
        thread.thread_id,
        trigger=TurnTrigger(TURN_TRIGGER_LIFECYCLE_WAKE, reason="subagent_capability_request_open"),
    )
    injected = guidance.inject_pending_turn_input(agent, next_turn_params)
    assert injected is True
    assert any(request_id in str(entry) for entry in next_turn_params.tool_context)

    inbox_outcome = ListPendingRequestsTool(agent).execute({})
    assert inbox_outcome.ok, inbox_outcome.output
    inbox_page = json.loads(inbox_outcome.output)
    matching = [item for item in inbox_page["items"] if item["request_id"] == request_id]
    assert len(matching) == 1
    assert matching[0]["request_state"] == "OPEN"
    assert matching[0]["handling_parent"]["run_id"] == parent
    assert matching[0]["wait"]["waiting"] is True

    resolved = ResolveCapabilityRequestsTool(agent).execute(
        dict(run_id=child.id, request_id=request_id, decision="grant", reason="父级收件箱核验通过")
    )
    assert resolved.ok, resolved.output
    assert agent.subagents.load(child.id).capability_requests[0].status == "GRANTED"
    after_inbox = json.loads(ListPendingRequestsTool(agent).execute({}).output)
    assert after_inbox["items"] == []
