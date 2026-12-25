from __future__ import annotations

import json
import subprocess
import sys
import urllib.error
from io import BytesIO
from types import SimpleNamespace

import pytest

from agent_py_agent.tests.support.ci_authenticated_gateway import seed_gateway_credential

pytestmark = pytest.mark.usefixtures("gateway_client_credential")


def _config_with_access_mode(tmp_path, access_mode: str) -> str:
    path = tmp_path / f"agent-{access_mode}.yaml"
    path.write_text(f"access_mode: {access_mode}\n", encoding="utf-8")
    return str(path)


def _config_with_owner(tmp_path, *, provider: str, owner_id: str) -> str:
    path = tmp_path / f"agent-{provider}-{owner_id}.yaml"
    path.write_text(
        "\n".join(
            (
                f'my_agent_owner_provider: "{provider}"',
                'my_agent_owner_kind: "user"',
                f'my_agent_owner_id: "{owner_id}"',
                "",
            )
        ),
        encoding="utf-8",
    )
    return str(path)


def test_chat_module_import_does_not_load_full_agent_core() -> None:
    """Fast chat dispatch must not import SimpleAgent before route selection."""
    script = (
        "import sys; import agent_py_agent.cli.chat; "
        "assert 'agent_py_agent.agent.core' not in sys.modules"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_gateway_chat_client_resolves_owner_runtime_without_full_agent(
    tmp_path,
    monkeypatch,
) -> None:
    """Gateway client should share canonical owner paths without constructing SimpleAgent."""
    from agent_py_agent.cli.bootstrap import DEFAULT_CONFIG
    from agent_py_agent.cli.chat_client_context import make_gateway_chat_client

    home = tmp_path / "home"
    monkeypatch.setenv("MY_AGENT_HOME", str(home))
    seed_gateway_credential(home)
    monkeypatch.delenv("MY_AGENT_RUNTIME_CONFIG", raising=False)
    monkeypatch.delenv("MY_AGENT_RUNTIME_CONFIG_LAYERS", raising=False)
    args = SimpleNamespace(config=str(DEFAULT_CONFIG), workspace_root="")

    client = make_gateway_chat_client(args)

    assert client.gateway_client_only is True
    assert client.home_paths.owner_home_dir == home / "owners" / "local" / "main"
    assert client.root == client.home_paths.owner_home_dir.resolve()
    assert str(client.config.gateway_workspace).startswith(str(client.home_paths.owner_workspace_dir))
    assert not hasattr(client, "full_agent")
    with pytest.raises(AttributeError):
        _ = client.conversation_store


def test_gateway_chat_clients_in_different_projects_share_one_owner_service(
    tmp_path,
    monkeypatch,
) -> None:
    """Different TUI cwd values must share transport but retain project-scoped state."""
    from agent_py_agent.cli.chat_client_context import make_gateway_chat_client

    home = tmp_path / "home"
    first_workspace = tmp_path / "project-a"
    second_workspace = tmp_path / "project-b"
    first_workspace.mkdir()
    second_workspace.mkdir()
    monkeypatch.setenv("MY_AGENT_HOME", str(home))
    seed_gateway_credential(home)
    monkeypatch.delenv("MY_AGENT_RUNTIME_CONFIG", raising=False)
    monkeypatch.delenv("MY_AGENT_RUNTIME_CONFIG_LAYERS", raising=False)

    config_path = _config_with_access_mode(tmp_path, "full-access")
    first = make_gateway_chat_client(
        SimpleNamespace(config=config_path, workspace_root=str(first_workspace))
    )
    second = make_gateway_chat_client(
        SimpleNamespace(config=config_path, workspace_root=str(second_workspace))
    )

    expected_gateway = (
        home
        / "owners"
        / "local"
        / "main"
        / "workspace"
        / "runtime"
        / "services"
        / "gateway"
    )
    assert first.config.gateway_workspace == str(expected_gateway)
    assert second.config.gateway_workspace == str(expected_gateway)
    assert first.config.local_store_path != second.config.local_store_path
    assert first.root == first_workspace.resolve()
    assert second.root == second_workspace.resolve()
    assert first.gateway_request_workspace()["cwd"] == str(first_workspace.resolve())
    assert second.gateway_request_workspace()["cwd"] == str(second_workspace.resolve())


def test_scoped_gateway_chat_clients_share_base_gateway_but_keep_owner_runtime(
    tmp_path,
    monkeypatch,
) -> None:
    """Different users must probe one Gateway while retaining separate owner state."""
    from agent_py_agent.cli.chat import gateway_paths
    from agent_py_agent.cli.chat_client_context import make_gateway_chat_client

    home = tmp_path / "home"
    monkeypatch.setenv("MY_AGENT_HOME", str(home))
    seed_gateway_credential(home)
    monkeypatch.delenv("MY_AGENT_RUNTIME_CONFIG", raising=False)
    monkeypatch.delenv("MY_AGENT_RUNTIME_CONFIG_LAYERS", raising=False)

    alice = make_gateway_chat_client(
        SimpleNamespace(
            config=_config_with_owner(tmp_path, provider="tui-test", owner_id="alice"),
            workspace_root="",
        )
    )
    bob = make_gateway_chat_client(
        SimpleNamespace(
            config=_config_with_owner(tmp_path, provider="tui-test", owner_id="bob"),
            workspace_root="",
        )
    )

    expected_gateway = (
        home
        / "owners"
        / "local"
        / "main"
        / "workspace"
        / "runtime"
        / "services"
        / "gateway"
    )
    assert gateway_paths(alice).root == expected_gateway
    assert gateway_paths(bob).root == expected_gateway
    assert alice.root != bob.root
    assert alice.config.session_workspace != bob.config.session_workspace
    # Scoped users already select their canonical owner home through authenticated
    # identity. Sending it again as a host cwd override is both redundant and
    # correctly rejected by the Gateway's remote-owner hard gate.
    assert alice.gateway_request_workspace() == {}
    assert bob.gateway_request_workspace() == {}


def test_scoped_gateway_chat_client_sends_structured_owner_identity(
    monkeypatch,
    tmp_path,
) -> None:
    """One loopback Gateway must still receive the exact scoped user identity."""
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
    from agent_py_agent.cli.chat_client_context import GatewayChatClientAgent

    captured: dict[str, object] = {}

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return json.dumps({"ok": True, "turns": []}).encode()

    def fake_urlopen(request, timeout):
        captured["headers"] = dict(request.header_items())
        captured["payload"] = json.loads(request.data.decode())
        captured["timeout"] = timeout
        return Response()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    client = GatewayChatClientAgent(
        SimpleNamespace(),
        SimpleNamespace(gateway_port=18420),
        tmp_path,
        [tmp_path],
        SimpleNamespace(),
        owner_identity=OwnerIdentity.provider_user("tui-test", "alice"),
    )

    assert client.request_chat_history("same-session", max_turns=3)["ok"] is True
    assert captured["payload"] == {
        "limit": 3,
        "user_id": "alice",
        "channel": "tui-test",
        "conversation_id": "same-session",
    }
    headers = {str(key).casefold(): value for key, value in captured["headers"].items()}
    assert headers["x-user-id"] == "alice"
    assert headers["x-channel"] == "tui-test"


def test_local_user_gateway_chat_client_does_not_collapse_to_local_main(
    monkeypatch,
    tmp_path,
) -> None:
    """local/user thin TUI 必须把用户 ID 发给共享 Gateway，而非伪装成 local-agent。"""
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
    from agent_py_agent.cli.chat_client_context import GatewayChatClientAgent

    captured: dict[str, object] = {}

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return json.dumps({"ok": True, "turns": []}).encode()

    def fake_urlopen(request, timeout):
        captured["headers"] = dict(request.header_items())
        captured["payload"] = json.loads(request.data.decode())
        captured["timeout"] = timeout
        return Response()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    client = GatewayChatClientAgent(
        SimpleNamespace(),
        SimpleNamespace(gateway_port=18420),
        tmp_path,
        [tmp_path],
        SimpleNamespace(),
        owner_identity=OwnerIdentity.provider_user("local", "alice"),
    )

    assert client.request_chat_history("same-session", max_turns=3)["ok"] is True
    assert captured["payload"] == {
        "limit": 3,
        "user_id": "alice",
        "channel": "local",
        "conversation_id": "same-session",
    }
    headers = {str(key).casefold(): value for key, value in captured["headers"].items()}
    assert headers["x-user-id"] == "alice"
    assert headers["x-channel"] == "local"


def test_scoped_thin_tui_idle_ask_uses_owner_identity_without_workspace_override(
    tmp_path,
    monkeypatch,
) -> None:
    """正式认证HTTP提交仍保原scoped身份和零workspace覆盖；宿主冻结owner后才入队。"""
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.cli.chat_client_context import make_gateway_chat_client
    from agent_py_agent.cli.chat_parts.gateway_client import (
        ChatRequestContent,
        submit_chat_request,
    )

    home = tmp_path / "home"
    monkeypatch.setenv("MY_AGENT_HOME", str(home))
    seed_gateway_credential(home)
    monkeypatch.delenv("MY_AGENT_RUNTIME_CONFIG", raising=False)
    monkeypatch.delenv("MY_AGENT_RUNTIME_CONFIG_LAYERS", raising=False)
    client = make_gateway_chat_client(
        SimpleNamespace(
            config=_config_with_owner(tmp_path, provider="tui-test", owner_id="alice"),
            workspace_root="",
        )
    )
    paths = gateway_paths_from_root(tmp_path / "gateway")
    from dataclasses import replace

    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.settings import AgentConfig

    host = SimpleAgent(AgentConfig(my_agent_home=str(home), model_backend="echo"), tmp_path)
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=host))
    server.start()
    client.config = replace(client.config, gateway_port=server.server.server_address[1])
    try:
        request_id, _chunk_path, _response_path = submit_chat_request(
            paths,
            ChatRequestContent(
                prompt="隔离请求",
                inject=[],
                prompt_files=[],
                save=True,
                show_prompt=False,
                resume_context=None,
                chat_session_id="same-session",
            ),
            client,
            workspace_root=client.root,
            workspace_roots=client.workspace_roots,
        )
    finally:
        server.stop()
    payload = json.loads((paths.inbox / f"{request_id}.json").read_text(encoding="utf-8"))

    assert "workspace" not in payload
    assert payload["user_id"] == "alice"
    assert payload["metadata"]["channel"] == "tui-test"
    assert payload["conversation"] == {
        "channel": "tui-test",
        "channel_conversation_id": "same-session",
        "channel_user_id": "alice",
        "canonical_user_id": "alice",
    }


def test_gateway_chat_client_rejects_external_workspace_without_full_access(
    tmp_path,
    monkeypatch,
) -> None:
    """Starting a TUI from /root or another project cannot silently widen WorkspaceOnly."""
    from agent_py_agent.cli.chat_client_context import make_gateway_chat_client

    home = tmp_path / "home"
    external = tmp_path / "external"
    external.mkdir()
    monkeypatch.setenv("MY_AGENT_HOME", str(home))
    monkeypatch.delenv("MY_AGENT_RUNTIME_CONFIG", raising=False)
    monkeypatch.delenv("MY_AGENT_RUNTIME_CONFIG_LAYERS", raising=False)
    config_path = _config_with_access_mode(tmp_path, "restricted")

    with pytest.raises(ValueError, match="WorkspaceOnly"):
        make_gateway_chat_client(
            SimpleNamespace(config=config_path, workspace_root=str(external))
        )


def test_gateway_chat_client_posts_typed_session_lifecycle(monkeypatch, tmp_path) -> None:
    """Lightweight close should use Gateway's structured lifecycle endpoint."""
    from agent_py_agent.cli.chat_client_context import GatewayChatClientAgent

    captured = {}

    class Response:
        status = 202

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return json.dumps({"disposition": "memory_curator_request"}).encode()

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        captured["payload"] = json.loads(request.data.decode())
        captured["timeout"] = timeout
        return Response()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    config = SimpleNamespace(gateway_port=18420)
    client = GatewayChatClientAgent(
        SimpleNamespace(),
        config,
        tmp_path,
        [tmp_path],
        SimpleNamespace(),
    )

    assert client.request_session_lifecycle("sess-test", event="close") is True
    assert captured["url"] == "http://127.0.0.1:18420/ask"
    assert captured["payload"] == {
        "kind": "session_lifecycle",
        "event": "close",
        "user_id": "local-agent",
        "channel": "chat",
        "conversation_id": "sess-test",
    }
    assert captured["timeout"] == 1.0


def test_gateway_chat_client_memory_and_history_stay_on_typed_http(monkeypatch, tmp_path) -> None:
    from agent_py_agent.cli.chat_client_context import GatewayChatClientAgent

    captured: list[tuple[str, dict]] = []

    class Response:
        status = 200

        def __init__(self, body):
            self.body = body

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return json.dumps(self.body).encode()

    def fake_urlopen(request, timeout):
        payload = json.loads(request.data.decode())
        captured.append((request.full_url, payload))
        if request.full_url.endswith("/client/memory"):
            return Response({"ok": True, "records": [{"content": "saved"}]})
        return Response(
            {
                "ok": True,
                "turns": [{"user_message": "问", "assistant_message": "答"}],
                "load_errors": [],
            }
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    client = GatewayChatClientAgent(
        SimpleNamespace(),
        SimpleNamespace(gateway_port=18420),
        tmp_path,
        [tmp_path],
        SimpleNamespace(),
    )

    memory = client.request_memory(
        operation="remember",
        session_id="sess-test",
        content="saved",
        limit=1,
    )
    history = client.request_chat_history("sess-test", max_turns=3)

    assert memory["records"] == [{"content": "saved"}]
    assert history["turns"] == [{"user_message": "问", "assistant_message": "答"}]
    assert captured[0][0].endswith("/client/memory")
    assert captured[0][1]["conversation_id"] == "sess-test"
    assert captured[1][0].endswith("/client/history")


def test_gateway_chat_client_reports_lost_memory_write_response_as_unknown(
    monkeypatch,
    tmp_path,
) -> None:
    from agent_py_agent.cli.chat_client_context import GatewayChatClientAgent

    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(urllib.error.URLError("lost")),
    )
    client = GatewayChatClientAgent(
        SimpleNamespace(),
        SimpleNamespace(gateway_port=18420),
        tmp_path,
        [tmp_path],
        SimpleNamespace(),
    )

    result = client.request_memory(
        operation="remember",
        session_id="sess-test",
        content="may already be committed",
    )

    assert result == {
        "ok": False,
        "outcome": "unknown",
        "http_status": 0,
        "error_code": "MEMORY_WRITE_RESULT_UNKNOWN",
    }


def test_gateway_chat_client_posts_correlated_active_turn_input(monkeypatch, tmp_path) -> None:
    from agent_py_agent.agent.gateway_parts.request_client import GatewayAskExecutionOptions
    from agent_py_agent.cli.chat_client_context import (
        ActiveTurnInputDelivery,
        GatewayChatClientAgent,
    )

    captured: dict[str, object] = {}

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return json.dumps(
                {
                    "request_id": "gwreq-msg-active-1",
                    "status": "steered",
                    "disposition": "active_turn_input",
                    "delivery_status": "accepted",
                }
            ).encode()

    def fake_urlopen(request, timeout):
        captured["url"] = request.full_url
        captured["payload"] = json.loads(request.data.decode())
        captured["timeout"] = timeout
        return Response()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    client = GatewayChatClientAgent(
        SimpleNamespace(),
        SimpleNamespace(gateway_port=18420),
        tmp_path,
        [tmp_path],
        SimpleNamespace(),
    )

    result = client.request_active_turn_input(
        "sess-steer",
        message="把导出格式改成 JSON",
        message_id="steer-client-1",
        expected_turn_id="gwreq-active-1",
        execution_options=GatewayAskExecutionOptions(
            inject=("遵守项目规范",),
            prompt_files=("spec.md",),
            save=False,
            resume_context=True,
            tool_approval=True,
            rich_transcript=True,
        ),
    )
    assert result.delivery is ActiveTurnInputDelivery.ACCEPTED
    assert result.request_id == "gwreq-msg-active-1"
    assert captured == {
        "url": "http://127.0.0.1:18420/client/turn-input",
        "payload": {
            "goal": "把导出格式改成 JSON",
            "user_id": "local-agent",
            "channel": "chat",
            "conversation_id": "sess-steer",
            "metadata": {
                "message_id": "steer-client-1",
                "expected_turn_id": "gwreq-active-1",
            },
            "workspace": {
                "cwd": str(tmp_path.resolve()),
                "roots": [str(tmp_path.resolve())],
            },
            "inject": ["遵守项目规范"],
            "prompt_files": ["spec.md"],
            # 执行选项显式输出默认值，请求指纹覆盖附件；无附件时也是空数组。
            "input_media": [],
            "save": False,
            "include_prompt": False,
            "resume_context": True,
            "client_capabilities": {
                "tool_approval": True,
                "rich_transcript": True,
            },
        },
        "timeout": 2.0,
    }


def test_gateway_chat_client_rejects_non_steer_control_result(monkeypatch, tmp_path) -> None:
    from agent_py_agent.cli.chat_client_context import (
        ActiveTurnInputDelivery,
        GatewayChatClientAgent,
    )

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return json.dumps(
                {"ok": False, "kind": "steer", "delivery_status": "rejected"}
            ).encode()

    monkeypatch.setattr("urllib.request.urlopen", lambda _request, timeout: Response())
    client = GatewayChatClientAgent(
        SimpleNamespace(),
        SimpleNamespace(gateway_port=18420),
        tmp_path,
        [tmp_path],
        SimpleNamespace(),
    )

    result = client.request_active_turn_input(
        "sess-steer",
        message="刚好结束时不要插错任务",
        message_id="steer-client-race",
        expected_turn_id="gwreq-finished",
    )
    assert result.delivery is ActiveTurnInputDelivery.REJECTED


@pytest.mark.parametrize(("old_reply", "elapsed", "expected", "fallback"), [
    ((404, {"error": "not found"}), 0.5, "queued", True),
    ((404, {"error": "not found"}), 1.95, "unknown", False),
    ((404, {"error": "not found", "error_code": "LOCAL_CREDENTIAL_REQUIRED"}), 0.5, "rejected", False),
    ((404, {}), 0.5, "unknown", False),
    ((503, {}), 0.5, "unknown", False),
    ((0, {}), 0.5, "unknown", False),
])
def test_active_turn_input_falls_back_only_on_legacy_missing_route(
    tmp_path, monkeypatch, old_reply, elapsed, expected, fallback,
):
    from agent_py_agent.cli import chat_client_context

    client = chat_client_context.GatewayChatClientAgent(
        SimpleNamespace(), SimpleNamespace(gateway_port=18420), tmp_path, [tmp_path], SimpleNamespace(),
    )
    calls = []
    clock = iter((10.0, 10.0 + elapsed))
    monkeypatch.setattr(chat_client_context, "monotonic", lambda: next(clock))

    def post(path, payload, *, timeout):
        calls.append((path, payload, timeout))
        return old_reply if len(calls) == 1 else (202, {"request_id": "gwreq-queued", "disposition": "queued"})

    monkeypatch.setattr(client, "post_gateway_json", post)
    result = client.request_active_turn_input("session", message="supplement", message_id="turn-supplement",
                                              expected_turn_id="req-live")
    assert result.delivery.value == expected
    assert calls[0][0] == "/client/turn-input" and calls[0][2] == 2.0
    assert calls[0][1]["metadata"]["message_id"] == "turn-supplement"
    if fallback:
        assert calls[1] == ("/ask", calls[0][1], 1.5)
        assert result.request_id == "gwreq-queued"
    else:
        assert len(calls) == 1


def test_gateway_chat_client_preserves_unknown_transport_result(monkeypatch, tmp_path) -> None:
    from agent_py_agent.cli.chat_client_context import (
        ActiveTurnInputDelivery,
        GatewayChatClientAgent,
    )

    def fail_urlopen(_request, timeout):
        del timeout
        raise TimeoutError("response lost after server commit")

    monkeypatch.setattr("urllib.request.urlopen", fail_urlopen)
    client = GatewayChatClientAgent(
        SimpleNamespace(),
        SimpleNamespace(gateway_port=18420),
        tmp_path,
        [tmp_path],
        SimpleNamespace(),
    )

    result = client.request_active_turn_input(
        "sess-steer",
        message="保持同一条消息继续对账",
        message_id="steer-client-unknown",
        expected_turn_id="gwreq-active-unknown",
    )
    assert result.delivery is ActiveTurnInputDelivery.UNKNOWN


@pytest.mark.parametrize(
    ("status", "overrides", "expected"),
    [
        (413, {}, "payload_too_large"),
        (413, {"limit": True}, "payload_too_large"),
        (413, {"error_code": "OTHER_ERROR"}, "unknown"),
        (413, {"retryable": True}, "unknown"),
        (413, {"retryable": 0}, "unknown"),
        (413, {"effect_outcome": "unknown"}, "unknown"),
        (503, {"retryable": True}, "unknown"),
    ],
)
def test_active_turn_payload_too_large_requires_definitive_post_refusal(
    monkeypatch, tmp_path, status, overrides, expected,
) -> None:
    from agent_py_agent.cli.chat_client_context import (
        ActiveTurnInputDelivery,
        GatewayChatClientAgent,
    )

    body = {
        "error_code": "GATEWAY_INBOX_PAYLOAD_TOO_LARGE",
        "retryable": False,
        "effect_outcome": "not_started",
        "limit": 1024,
        **overrides,
    }
    paths = []

    def fail_urlopen(request, timeout):
        paths.append(request.selector)
        raise urllib.error.HTTPError(
            request.full_url, status, "refused", hdrs=None, fp=BytesIO(json.dumps(body).encode()),
        )

    monkeypatch.setattr("urllib.request.urlopen", fail_urlopen)
    client = GatewayChatClientAgent(
        SimpleNamespace(), SimpleNamespace(gateway_port=18420), tmp_path, [tmp_path], SimpleNamespace(),
    )

    submitted = client.request_active_turn_input(
        "session", message="正文", message_id="message-a", expected_turn_id="turn-a",
    )
    queried = client.request_active_turn_input_status("request-a")

    assert submitted.delivery.value == expected
    assert submitted.reason_code == ("GATEWAY_INBOX_PAYLOAD_TOO_LARGE" if expected == "payload_too_large" else "")
    assert submitted.payload_limit_bytes == (1024 if expected == "payload_too_large" and not overrides else None)
    assert queried.delivery is ActiveTurnInputDelivery.UNKNOWN
    assert paths == ["/client/turn-input", "/input-status/request-a"]


def test_input_status_terminal_unknown_is_a_final_unconfirmed_result(monkeypatch, tmp_path) -> None:
    from agent_py_agent.cli.chat_client_context import (
        ActiveTurnInputDelivery,
        GatewayChatClientAgent,
    )

    payloads: list[dict[str, object]] = []

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return json.dumps(payloads.pop(0)).encode()

    monkeypatch.setattr("urllib.request.urlopen", lambda _request, timeout: Response())
    client = GatewayChatClientAgent(
        SimpleNamespace(),
        SimpleNamespace(gateway_port=18420),
        tmp_path,
        [tmp_path],
        SimpleNamespace(),
    )
    base = {"request_id": "gwreq-msg-1", "disposition": "active_turn_input", "delivery_status": "unknown"}
    payloads.extend([{**base, "input_state": "terminal_unknown"}, {**base, "input_state": "active_pending"},
                     {**base, "input_state": "terminal_unknown", "target_turn_id": "turn-of-somebody"},
                     {**base, "input_state": "terminal_unknown", "target_turn_id": ""}])

    final = client.request_active_turn_input_status("gwreq-msg-1")
    pending = client.request_active_turn_input_status("gwreq-msg-1")
    merged = client.request_active_turn_input_status("gwreq-msg-1")
    own_turn = client.request_active_turn_input_status("gwreq-msg-1")

    # 服务端回执已终态未知：不是拒绝（不重发），但不会再变，客户端停止对账；仍在途的继续按未知对账。
    assert (final.delivery, final.request_id) == (ActiveTurnInputDelivery.UNCONFIRMED, "gwreq-msg-1")
    assert pending.delivery is ActiveTurnInputDelivery.UNKNOWN
    assert merged.delivery is ActiveTurnInputDelivery.UNCONFIRMED
    # 第一次的回答在网络上丢了，这句话却已经自己成了一轮并答完：要去取回答，不能说“没有确认”。
    assert (own_turn.delivery, own_turn.request_id) == (ActiveTurnInputDelivery.QUEUED, "gwreq-msg-1")


# LLM: G2b 拒绝路径：401/403 是确定性鉴权拒绝。客户端必须按 REJECTED 收口（带结构化原因码），
#   不能退化成 UNKNOWN 无限重排。这里用真实 HTTPError 走解码层，判据只看状态码与 error_code 字段。
# 函数用途: 断言插话收到 403 + LOCAL_CREDENTIAL_REQUIRED 时是 REJECTED 并带原因码。
def test_active_turn_input_403_is_rejected_with_reason_code(monkeypatch, tmp_path) -> None:
    import urllib.error
    from io import BytesIO

    from agent_py_agent.cli.chat_client_context import (
        ActiveTurnInputDelivery,
        GatewayChatClientAgent,
    )

    def fail_urlopen(_request, timeout):
        del timeout
        raise urllib.error.HTTPError(
            "http://127.0.0.1:18420/client/turn-input",
            403,
            "forbidden",
            hdrs=None,
            fp=BytesIO(b'{"error": "forbidden", "error_code": "LOCAL_CREDENTIAL_REQUIRED"}'),
        )

    monkeypatch.setattr("urllib.request.urlopen", fail_urlopen)
    client = GatewayChatClientAgent(
        SimpleNamespace(),
        SimpleNamespace(gateway_port=18420),
        tmp_path,
        [tmp_path],
        SimpleNamespace(),
    )

    result = client.request_active_turn_input(
        "sess-steer",
        message="这条应该被明确拒绝",
        message_id="steer-client-403",
        expected_turn_id="gwreq-active-403",
    )
    assert result.delivery is ActiveTurnInputDelivery.REJECTED
    assert result.reason_code == "LOCAL_CREDENTIAL_REQUIRED"
    assert result.auth_denied is True


# LLM: 没有结构化 error_code 的 401 仍然是 auth 类：按 REJECTED 收口，原因码留空由 UI 用通用文案兜底。
# 函数用途: 断言 401 无原因码时也判 REJECTED。
def test_active_turn_input_401_without_code_is_rejected(monkeypatch, tmp_path) -> None:
    import urllib.error

    from agent_py_agent.cli.chat_client_context import (
        ActiveTurnInputDelivery,
        GatewayChatClientAgent,
    )

    def fail_urlopen(_request, timeout):
        del timeout
        raise urllib.error.HTTPError(
            "http://127.0.0.1:18420/client/turn-input", 401, "unauthorized", hdrs=None, fp=None
        )

    monkeypatch.setattr("urllib.request.urlopen", fail_urlopen)
    client = GatewayChatClientAgent(
        SimpleNamespace(),
        SimpleNamespace(gateway_port=18420),
        tmp_path,
        [tmp_path],
        SimpleNamespace(),
    )

    result = client.request_active_turn_input(
        "sess-steer",
        message="401 也要明确拒绝",
        message_id="steer-client-401",
        expected_turn_id="gwreq-active-401",
    )
    assert result.delivery is ActiveTurnInputDelivery.REJECTED
    assert result.reason_code == ""


# LLM: G2b 拒绝路径：/input-status 与 /result 在"没带凭据"时回 404 并带 LOCAL_CREDENTIAL_REQUIRED。
#   客户端必须认这个带码 404 是拒绝（重启即可），而不是 UNKNOWN 无限重排；真 404（不带码）仍按未知重试。
# 函数用途: 断言带码 404 判 REJECTED、不带码 404 仍判 UNKNOWN。
def test_active_turn_input_credential_404_is_rejected_but_plain_404_is_not(monkeypatch, tmp_path) -> None:
    from agent_py_agent.cli.chat_client_context import (
        ActiveTurnInputDelivery,
        GatewayChatClientAgent,
    )

    def make_client():
        return GatewayChatClientAgent(
            SimpleNamespace(),
            SimpleNamespace(gateway_port=18420),
            tmp_path,
            [tmp_path],
            SimpleNamespace(),
        )

    def denial(_request, timeout):
        del timeout
        raise urllib.error.HTTPError(
            "http://127.0.0.1:18420/input-status/gwreq-msg-404",
            404,
            "not found",
            hdrs=None,
            fp=BytesIO(b'{"error": "not_found", "error_code": "LOCAL_CREDENTIAL_REQUIRED"}'),
        )

    monkeypatch.setattr("urllib.request.urlopen", denial)
    result = make_client().request_active_turn_input_status("gwreq-msg-404")
    assert result.delivery is ActiveTurnInputDelivery.REJECTED
    assert result.reason_code == "LOCAL_CREDENTIAL_REQUIRED"
    assert result.auth_denied is True

    def plain_404(_request, timeout):
        del timeout
        raise urllib.error.HTTPError(
            "http://127.0.0.1:18420/input-status/gwreq-msg-missing",
            404,
            "not found",
            hdrs=None,
            fp=BytesIO(b'{"error": "not_found"}'),
        )

    monkeypatch.setattr("urllib.request.urlopen", plain_404)
    result = make_client().request_active_turn_input_status("gwreq-msg-missing")
    assert result.delivery is ActiveTurnInputDelivery.UNKNOWN
    assert result.auth_denied is False


# LLM: 解码层置位 auth_denied 的直接断言（g2bfix4 ①）：TUI 分流只看这个结构化标志，置位规则
#   一旦漂移，401/403（含无码）和带码 404 会被错判成普通拒绝或 UNKNOWN。这里直接调用解码函数
#   覆盖五格：401/403/带码 404 置位；无码 404 与普通 202 不置位。
# 函数用途: 直接断言 _active_turn_input_result 的 auth_denied 置位规则。
def test_active_turn_input_result_sets_auth_denied_only_for_typed_denials() -> None:
    from agent_py_agent.cli.chat_client_context import (
        ActiveTurnInputDelivery,
        _active_turn_input_result,
    )

    forbidden = _active_turn_input_result(403, {"error": "forbidden"})
    assert (forbidden.delivery, forbidden.auth_denied) == (ActiveTurnInputDelivery.REJECTED, True)

    unauthorized = _active_turn_input_result(401, {})
    assert (unauthorized.delivery, unauthorized.auth_denied) == (
        ActiveTurnInputDelivery.REJECTED,
        True,
    )

    credential_404 = _active_turn_input_result(
        404, {"error": "not_found", "error_code": "LOCAL_CREDENTIAL_REQUIRED"}
    )
    assert (credential_404.delivery, credential_404.auth_denied) == (
        ActiveTurnInputDelivery.REJECTED,
        True,
    )

    plain_404 = _active_turn_input_result(404, {"error": "not_found"})
    assert (plain_404.delivery, plain_404.auth_denied) == (ActiveTurnInputDelivery.UNKNOWN, False)

    queued = _active_turn_input_result(202, {"disposition": "queued", "request_id": "gwreq-1"})
    assert queued.delivery is ActiveTurnInputDelivery.QUEUED
    assert queued.auth_denied is False
