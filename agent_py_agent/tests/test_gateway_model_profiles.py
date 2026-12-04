"""模型配置 API 的 owner、错误脱敏与无聊天副作用合同。"""

import asyncio
import json
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

from agent_py_agent.agent.common.json_io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts import http_handlers, model_profile_service
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.tests.test_model_profiles import Host, profile


class Handler:
    _auth_middleware = object()

    def __init__(self, body, user="alice"):
        self.body = body
        self.user = user
        self.reply = None

    def _read_json(self):
        return self.body

    def _send_json(self, status, payload):
        self.reply = (status, payload)


def test_model_api_uses_authenticated_owner_and_does_not_return_secrets(tmp_path, monkeypatch):
    base = Host(tmp_path)
    base.home_paths = home_paths(tmp_path)
    owners = {name: SimpleNamespace(config=base.config, home_paths=home_paths_with_owner(
        base.home_paths, resolve_owner_home(tmp_path, OwnerIdentity.provider_user("local", name)),
    )) for name in ("alice", "bob")}
    scopes = []

    def resolve(base, scope):
        scopes.append(scope)
        return OwnerIdentity.provider_user("local", scope.user_id)

    monkeypatch.setattr(model_profile_service, "resolve_gateway_scope_owner", resolve)
    monkeypatch.setattr(http_handlers, "require_trusted_source", lambda handler: False)
    monkeypatch.setattr(http_handlers, "_request_channel", lambda handler: (handler.user, "local"))
    monkeypatch.setattr(http_handlers, "_request_identity", lambda handler: (handler.user, None))
    profile_id = str(uuid4())
    request = Handler({"operation": "add", "conversation_id": "sess-a", "user_id": "bob",
                       "profile_id": profile_id, "profile": profile()})
    model_profile_service.handle_client_models(request, SimpleNamespace(agent=base))
    assert request.reply[0] == 200 and request.reply[1]["ok"]
    assert scopes[-1].user_id == "alice"
    assert "secret" not in json.dumps(request.reply)
    # 640e478ee 起列表不再平铺部署 default 行：新增只落在已认证的 alice 目录，bob 目录保持为空。
    assert [row["id"] for row in execute_model_profile_operation(owners["alice"], "list", {})["profiles"]] == [profile_id]
    assert execute_model_profile_operation(owners["bob"], "list", {})["profiles"] == []
    denied = Handler({"operation": "select", "conversation_id": "sess-b", "profile_id": profile_id}, "bob")
    model_profile_service.handle_client_models(denied, SimpleNamespace(agent=base))
    assert denied.reply[0] == 400


def test_model_api_does_not_echo_unexpected_error_or_bad_json(monkeypatch):
    monkeypatch.setattr(http_handlers, "require_trusted_source", lambda handler: False)
    monkeypatch.setattr(http_handlers, "_request_channel", lambda handler: (handler.user, "local"))
    monkeypatch.setattr(http_handlers, "_request_identity", lambda handler: (handler.user, None))

    def broken(*args):
        raise ValueError("private-secret-from-a-different-layer")

    monkeypatch.setattr(model_profile_service, "resolve_gateway_scope_owner", broken)
    handler = Handler({"operation": "list", "conversation_id": "s"})
    model_profile_service.handle_client_models(handler, SimpleNamespace(agent=object()))
    assert handler.reply[0] == 500 and "private-secret" not in json.dumps(handler.reply)


def test_model_api_rejects_untrusted_before_reading_body(monkeypatch):
    monkeypatch.setattr(http_handlers, "require_trusted_source", lambda handler: True)
    handler = Handler(None)
    model_profile_service.handle_client_models(handler, SimpleNamespace(agent=object()))
    assert handler.reply is None


def test_cold_owner_model_menu_does_not_initialize_agent(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts import request_worker

    initialized = []

    def forbidden_pool(agent):
        initialized.append(True)
        raise AssertionError("模型菜单不能创建 owner Agent 或启动后台服务")

    monkeypatch.setattr(request_worker, "_owner_pool", forbidden_pool)
    monkeypatch.setattr(http_handlers, "require_trusted_source", lambda handler: False)
    monkeypatch.setattr(http_handlers, "_request_channel", lambda handler: (handler.user, "local"))
    monkeypatch.setattr(http_handlers, "_request_identity", lambda handler: (handler.user, None))
    server = SimpleNamespace(agent=SimpleNamespace(
        home_paths=home_paths(tmp_path),
        config=AgentConfig(gateway_per_user_owner_scoping=True),
    ))
    profile_id = str(uuid4())
    operations = [
        {"operation": "list"},
        {"operation": "add", "profile_id": profile_id, "profile": profile()},
        {"operation": "select", "profile_id": profile_id},
    ]
    for payload in operations:
        handler = Handler({"conversation_id": "cold-session", **payload})
        model_profile_service.handle_client_models(handler, server)
        assert handler.reply[0] == 200 and handler.reply[1]["ok"]
    assert handler.reply[1]["selected"] == profile_id
    assert initialized == []
    assert handler.reply[1]["thread_id"].startswith("thread-")
    assert handler.reply[1]["default_selected"] == "default"
    assert not list((tmp_path / "owners").rglob("model_usage/*.jsonl"))


def test_model_list_roundtrip_reads_committed_binding_while_channel_lock_is_held(tmp_path):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths
    from agent_py_agent.cli.chat_client_context import GatewayChatClientAgent

    agent = SimpleAgent(AgentConfig(model_backend="echo", auth_enabled=False,
        gateway_per_user_owner_scoping=False, enable_plugins=False, enable_subagents=False,
        my_agent_home=str(tmp_path / "home")), tmp_path / "workspace")
    server = GatewayHTTPServer(0, gateway_paths(agent), params=GatewayHTTPServerParams(agent=agent))

    server.start()
    try:
        agent.config.gateway_port = server.server.server_address[1]
        client = GatewayChatClientAgent(None, agent.config, tmp_path, [tmp_path / "workspace"], agent.home_paths)
        session = "wire-busy"
        selector = {"channel": "chat", "channel_conversation_id": session, "channel_user_id": "local-agent"}
        with agent.conversation_store.threads.channel_transition(**selector):
            cold = client.request_models(session_id=session, operation="list")
            assert cold["ok"] and cold["selection_scope"] == "owner_default"
            assert not cold["thread_id"] and "selection_binding" not in cold
        profile_id = str(uuid4())
        assert client.request_models(session_id=session, operation="add", payload={
            "profile_id": profile_id, "profile": profile(),
        })["ok"]
        thread = agent.conversation_store.threads.resolve(**selector)
        assert thread is not None
        with agent.conversation_store.threads.channel_transition(**selector):
            listing = client.request_models(session_id=session, operation="list")
            assert listing["ok"] and listing["thread_id"] == thread.thread_id
            assert listing["selection_revision"] == thread.model_selection_revision
            assert listing["selection_binding"] == selector
            result = client.request_models(session_id=session, operation="select", payload={"profile_id": profile_id})
            assert result["error_code"] == "MODEL_METADATA_BUSY" and result["retryable"] is False
            assert result["effect_outcome"] == "unknown" and result["next_action"]
        expected = {"profile_id": profile_id, "expected_thread_id": thread.thread_id,
                    "expected_revision": listing["selection_revision"]}
        mismatch = client.request_models(session_id=session, operation="select", payload={
            **expected, "expected_thread_id": "thread-replaced",
        })
        assert mismatch["error_code"] == "MODEL_SELECTION_CONDITION_MISMATCH"
        assert mismatch["field"] == "expected_thread_id" and mismatch["effect_outcome"] == "not_started"
        assert client.request_models(session_id=session, operation="select", payload=expected)["ok"]
        latest = client.request_models(session_id=session, operation="list")
        assert latest["selected"] == profile_id and latest["selection_revision"] > listing["selection_revision"]
        stale = client.request_models(session_id=session, operation="select", payload=expected)
        assert stale["field"] == "expected_revision" and stale["effect_outcome"] == "not_started"
    finally:
        server.stop()


def test_tui_outbox_first_model_selection_commits_legacy_revision_zero_once(tmp_path):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths
    from agent_py_agent.cli.chat_client_context import GatewayChatClientAgent
    from agent_py_agent.cli.chat_parts.tui_model_selection_wait import _submit_original_setting
    from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime

    workspace = tmp_path / "workspace"
    agent = SimpleAgent(AgentConfig(model_backend="echo", auth_enabled=False,
        gateway_per_user_owner_scoping=False, enable_plugins=False, enable_subagents=False,
        my_agent_home=str(tmp_path / "home")), workspace)
    server = GatewayHTTPServer(0, gateway_paths(agent), params=GatewayHTTPServerParams(agent=agent))
    session = "legacy-model-selection"
    stop_event = Event()
    params = SimpleNamespace(use_gateway=True, paths=server.paths, current_session_id=session,
                             tui_runtime=TuiRuntime(session), stop_event=stop_event)
    app = SimpleNamespace(_my_agent_control_params=params)

    async def choose(payload):
        return await asyncio.wait_for(_submit_original_setting(app, payload), timeout=10)

    server.start()
    try:
        agent.config.gateway_port = server.server.server_address[1]
        client = GatewayChatClientAgent(None, agent.config, workspace, [workspace], agent.home_paths)
        params.agent = client
        profile_id = str(uuid4())
        assert client.request_models(session_id=session, operation="add", payload={
            "profile_id": profile_id, "profile": profile(),
        })["ok"]
        threads = agent.conversation_store.threads
        thread = threads.resolve(channel="chat", channel_conversation_id=session, channel_user_id="local-agent")
        assert thread is not None
        # 旧版 v10 记录没有选择版本字段，通道绑定仍指向原线程。
        legacy = thread.to_dict()
        legacy["model_profile_id"] = ""
        for field in ("model_selection_revision", "model_selection_source",
                      "model_selection_last_explicit_revision", "model_selection_selected_at"):
            legacy.pop(field, None)
        record = threads.storage.thread_path(thread.thread_id)
        write_json_file_atomic(record, legacy)
        legacy_bytes = record.read_bytes()

        listing = client.request_models(session_id=session, operation="list")
        assert listing["ok"] and listing["thread_id"] == thread.thread_id
        assert listing["selected"] == listing["default_selected"] == "default"
        assert listing["selection_revision"] == 0
        assert record.read_bytes() == legacy_bytes

        payload = {"profile_id": profile_id, "expected_thread_id": thread.thread_id,
                   "expected_revision": listing["selection_revision"]}
        result = asyncio.run(choose(payload))
        assert result["control_state"] == "completed" and result["ok"], result
        assert (result["thread_id"], result["selected"], result["selection_revision"]) == (
            thread.thread_id, profile_id, 1,
        )
        stale = asyncio.run(choose(payload))
        assert stale["control_state"] == "completed" and not stale["ok"], stale
        saved = threads.require(thread.thread_id)
        assert saved.model_profile_id == profile_id
        assert saved.model_selection_revision == saved.model_selection_last_explicit_revision == 1
    finally:
        stop_event.set()
        reconciler = getattr(params, "control_operation_reconciler", None)
        if reconciler is not None:
            reconciler._wake.set()
            reconciler._settings_wake.set()
        server.stop()
