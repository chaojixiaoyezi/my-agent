"""从 Gateway 前台入口验证两类 owner 的路由恢复，供应商线路使用合成回复。"""
from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration import lifecycle
from agent_py_agent.agent.backends import http
from agent_py_agent.agent.backends.errors import ProviderResponseError
from agent_py_agent.agent.concurrency.interrupt import register_interruptible
from agent_py_agent.agent.conversation.control_commands import (
    conversation_request_interrupt_name,
    parse_conversation_command,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import im_task_routing, request_execution
from agent_py_agent.agent.gateway_parts.control_service import (
    GatewayControlScope,
    execute_gateway_conversation_control,
)
from agent_py_agent.agent.gateway_parts.im_dispatch_policy import (
    IM_DISPATCH_KEY,
    capture_gateway_input_context_for_owner,
)
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.test_session_task_real_chain import (
    ScriptedWire,
    _agent_config,
    _ready_gateway_paths,
    _select_scripted_model,
)

_PROMPT = "请整理这份合成资料"
_ANSWER = "合成资料已核对。"
_FALLBACK_CODE = "ROUTE_CLASSIFICATION_FALLBACK"


@pytest.mark.parametrize(("owner", "channel"), [
    (OwnerIdentity.local_main(), "chat"),
    (OwnerIdentity.provider_user("feishu", "synthetic-user"), "feishu"),
], ids=["tui-local-main", "feishu-scoped"])
@pytest.mark.parametrize(("replies", "expected_kind", "validation_stage"), [
    (('{"kind":"chat"}', '```json\n{"kind":"task","package_ids":[]}\n```'), "chat", "strict_json"),
    ((None, None), "chat", "provider_schema"),
    (('{"kind":"task","package_ids":[]}',), "task", None),
], ids=["invalid-output", "invalid-provider-envelope", "valid-task"])
def test_gateway_route_completes_and_reuses_persisted_chat(
    tmp_path, monkeypatch, caplog, owner, channel, replies, expected_kind, validation_stage,
):
    config = _agent_config(
        tmp_path, my_agent_owner_provider=owner.provider,
        my_agent_owner_kind=owner.owner_kind, my_agent_owner_id=owner.owner_id,
    )
    config.enable_plugins = False
    config.prompt_files = []
    agent = SimpleAgent(config, tmp_path / "workspace")
    _select_scripted_model(agent, config)
    paths = _ready_gateway_paths(agent)
    monkeypatch.setattr(lifecycle, "auto_start_tasks", lambda *_: {"status": "test-deferred"})
    probe = ScriptedWire()
    remaining = iter(replies)
    route_calls, main_calls = [], []

    def wire(request):
        payload = request.payload
        if payload.get("response_format"):
            route_calls.append(payload["response_format"])
            text = next(remaining)
            if text is None:
                raise ProviderResponseError("invalid synthetic envelope", error_code="MODEL_SCHEMA_INVALID")
        elif [tool["function"]["name"] for tool in payload.get("tools", [])] == ["my_agent_capability_probe"]:
            return probe(request)
        else:
            main_calls.append(payload)
            text = _ANSWER
        return {"choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]}

    monkeypatch.setattr(http, "post_json", wire)
    scope = GatewayControlScope(owner.owner_id, channel, "route-session", resolved_owner=owner)
    control = execute_gateway_conversation_control(agent, paths, parse_conversation_command("/route true"), scope)
    assert control.ok, control.message
    dispatch, _ = capture_gateway_input_context_for_owner(
        home_paths=agent.home_paths, config=agent.config, scope=scope, capability_root=agent.root,
    )
    assert dispatch["mode"] == "delegated" and dispatch["channel"] == channel
    assert dispatch["owner_id"] == agent.home_paths.owner_id
    request_id = "route-request"
    path = paths.processing / f"{request_id}.json"
    write_json_file_atomic(path, {
        "id": request_id, "kind": "ask", "prompt": _PROMPT, "user_id": owner.owner_id,
        "status": "processing", "turn_phase": "open", "execution_attempt_id": "route-attempt",
        "metadata": {"channel": channel, "message_id": "synthetic-message"},
        "conversation": {
            "canonical_user_id": owner.owner_id, "channel": channel,
            "channel_user_id": owner.owner_id, "channel_conversation_id": scope.conversation_id,
        },
        IM_DISPATCH_KEY: dispatch,
    })
    with caplog.at_level(logging.WARNING, logger=im_task_routing.__name__):
        with register_interruptible(conversation_request_interrupt_name(request_id)):
            response = request_execution._handle_gateway_request(agent, path)
        assert response["ok"], response
        assert response["owner_id"] == agent.home_paths.owner_id
        assert len(route_calls) == len(replies)
        for response_format in route_calls:
            assert response_format["type"] == "json_schema"
            sent = response_format["json_schema"]
            assert sent["strict"] is True
            assert sent["schema"]["required"] == ["kind", "package_ids"]
            assert sent["schema"]["properties"]["kind"]["enum"] == ["chat", "task"]
        assert len(main_calls) == 1
        tasks, errors = agent.conversation_store.session_tasks.list_report(limit=0)
        assert not errors
        stored_request = json.loads(path.read_text(encoding="utf-8"))
        marker = stored_request[im_task_routing.IM_ROUTING_KEY]
        assert marker["kind"] == expected_kind and marker["package_refs"] == []
        assert marker["request_id"] == request_id
        if expected_kind == "task":
            [task] = tasks
            assert task.goal == _PROMPT and task.sender_thread_id == marker["source_thread_id"]
            assert not main_calls[0].get("tools")
        else:
            assert not tasks and main_calls[0].get("tools")
            assert response["response"] == _ANSWER
            source = agent.conversation_store.threads.require(marker["source_thread_id"])
            replay = SimpleNamespace(agent=agent, request=stored_request, request_path=path, request_id=request_id)
            assert im_task_routing.prepare_im_task_dispatch(replay, source, _PROMPT) is None
            with pytest.raises(DataCorruptionError, match="路由与原请求不符"):
                im_task_routing.prepare_im_task_dispatch(replay, source, "另一份合成资料")
            assert len(route_calls) == len(replies)
            assert json.loads(path.read_text(encoding="utf-8"))[im_task_routing.IM_ROUTING_KEY] == marker

    warnings = [record for record in caplog.records if record.getMessage().startswith(_FALLBACK_CODE)]
    if validation_stage:
        [warning] = warnings
        assert warning.levelno == logging.WARNING
        assert f"attempt_count={len(replies)}" in warning.getMessage()
        assert f"validation_stage={validation_stage}" in warning.getMessage()
        assert f"request_id={request_id}" in warning.getMessage()
    else:
        assert not warnings
