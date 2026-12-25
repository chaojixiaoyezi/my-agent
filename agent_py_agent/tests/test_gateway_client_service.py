from __future__ import annotations

import json
import socket
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from types import SimpleNamespace as _StoreDomain

from agent_py_agent.agent.gateway_parts import client_service
from agent_py_agent.agent.gateway_parts.client_credentials import GatewayClientCredentials
from agent_py_agent.agent.gateway_parts.client_service import (
    execute_gateway_client_memory,
    read_gateway_client_history,
)
from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.paths import GatewayPaths
from agent_py_agent.agent.user_space.home_layout import home_paths


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _paths(root: Path) -> GatewayPaths:
    return GatewayPaths(
        root=root,
        pid=root / "gateway.pid",
        adapter_pid=root / "adapter.pid",
        state=root / "state.json",
        heartbeat=root / "heartbeat.json",
        stop_request=root / "stop.request",
        log=root / "gateway.log",
        inbox=root / "pending",
        processing=root / "processing",
        done=root / "done",
        failed=root / "failed",
        responses=root / "responses",
        history=root / "history.jsonl",
    )


# LLM: HTTP正例沿真实服务器生成的G1与原身份头，不绕middleware或从body授权。
# 函数用途: 用测试自己的宿主客户端提交原记忆/历史请求。
def _post_json(port: int, path: str, payload: dict, agent) -> dict:
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json",
                 **GatewayClientCredentials(agent.home_paths.root).headers(),
                 "X-User-Id": payload["user_id"], "X-Channel": payload["channel"]},
    )
    with urllib.request.urlopen(request, timeout=2.0) as response:
        return json.loads(response.read().decode())


def test_gateway_client_memory_uses_resolved_owner_agent(monkeypatch) -> None:
    records = [SimpleNamespace(entry_id="m-1", kind="fact", role="user", content="one")]

    class Agent:
        memory = SimpleNamespace(all=lambda: records)

        def recall(self, query, limit):
            assert (query, limit) == ("needle", 3)
            return records

        def remember(self, content, *, kind):
            assert (content, kind) == ("saved", "fact")
            return SimpleNamespace(entry_id="m-2", kind=kind, role="user", content=content)

    owner_agent = Agent()
    monkeypatch.setattr(
        client_service,
        "resolve_gateway_scope_agent",
        lambda _base, _scope: owner_agent,
    )
    scope = GatewayControlScope("local-agent", "chat", "sess-test")

    recent = execute_gateway_client_memory(object(), scope=scope, operation="recent", limit=3)
    search = execute_gateway_client_memory(
        object(),
        scope=scope,
        operation="search",
        query="needle",
        limit=3,
    )
    saved = execute_gateway_client_memory(
        object(),
        scope=scope,
        operation="remember",
        content="saved",
    )

    assert recent.ok is True and recent.records[0]["entry_id"] == "m-1"
    assert search.ok is True and search.records[0]["content"] == "one"
    assert saved.ok is True and saved.records[0]["entry_id"] == "m-2"


def test_gateway_client_history_returns_only_complete_foreground_turns(monkeypatch, tmp_path) -> None:
    rows = [
        SimpleNamespace(
            role="user",
            content="first",
            metadata={"gateway_request_id": "req-1"},
        ),
        SimpleNamespace(
            role="assistant",
            content="answer",
            metadata={"gateway_request_id": "req-1"},
        ),
        SimpleNamespace(
            role="user",
            content="incomplete",
            metadata={"gateway_request_id": "req-2"},
        ),
        SimpleNamespace(
            role="assistant",
            content="background",
            metadata={
                "gateway_request_id": "req-3",
                "task_id": "task-audit",
                "reason": "audit_finding",
                "background_delivery_reason": "scheduled",
            },
        ),
    ]

    for index, row in enumerate(rows):
        row.message_id = f"msg-{index}"
        row.thread_id = "thread-1"

    class Store:
        def __init__(self, *args, **kwargs):
            self.storage = SimpleNamespace(bindings_path=tmp_path / "bindings.json")
            self.threads = _StoreDomain(resolve_report=self._fake_resolve_thread_report)
            self.messages = _StoreDomain(history_page_report=self._fake_history_page_report)

        def _fake_resolve_thread_report(self, **kwargs):
            assert kwargs["channel_conversation_id"] == "sess-test"
            return SimpleNamespace(thread_id="thread-1"), None

        def _fake_history_page_report(self, thread_id, *, before, limit):
            assert thread_id == "thread-1"
            assert limit == 16
            assert before is None
            return SimpleNamespace(rows=tuple(rows), before=0, after=4096, errors=())

    owner_agent = SimpleNamespace(conversation_store=Store())
    monkeypatch.setattr(
        client_service,
        "resolve_gateway_scope_agent",
        lambda _base, _scope: owner_agent,
    )

    result = read_gateway_client_history(
        object(),
        scope=GatewayControlScope("local-agent", "chat", "sess-test"),
        max_turns=2,
    )

    assert result.ok is True
    assert result.thread_id == "thread-1"
    assert result.message_cursor == 4096
    assert result.turns == (
        {
            "request_id": "req-1",
            "user_message": "first",
            "assistant_message": "answer",
        },
    )
    assert [event["kind"] for event in result.display_events] == [
        "user_message", "assistant_completed", "user_message",
    ]


def test_gateway_http_routes_client_memory_and_history(monkeypatch, tmp_path) -> None:
    from agent_py_agent.agent.gateway_parts import http_handlers

    memory_result = SimpleNamespace(
        to_dict=lambda: {"ok": True, "operation": "recent", "records": []}
    )
    history_result = SimpleNamespace(
        to_dict=lambda: {"ok": True, "thread_id": "thread-1", "turns": []}
    )
    monkeypatch.setattr(
        http_handlers,
        "execute_gateway_client_memory",
        lambda *_args, **_kwargs: memory_result,
    )
    monkeypatch.setattr(
        http_handlers,
        "read_gateway_client_history",
        lambda *_args, **_kwargs: history_result,
    )
    port = _free_port()
    server = GatewayHTTPServer(
        port,
        _paths(tmp_path),
        params=GatewayHTTPServerParams(agent=SimpleNamespace(home_paths=home_paths(tmp_path / "agent-home"))),
    )
    server.start()
    try:
        common = {
            "user_id": "local-agent",
            "channel": "chat",
            "conversation_id": "sess-test",
        }
        memory = _post_json(port, "/client/memory", {**common, "operation": "recent"}, server.agent)
        history = _post_json(port, "/client/history", {**common, "limit": 3}, server.agent)
    finally:
        server.stop()

    assert memory == {"ok": True, "operation": "recent", "records": []}
    assert history == {"ok": True, "thread_id": "thread-1", "turns": []}


def test_history_pairing_channel_filter_and_limits():
    import pytest

    from agent_py_agent.agent.conversation.channels import LOCAL_CHAT_SOURCE
    from agent_py_agent.cli.chat_parts.history import _paired_gateway_chat_turns

    def row(request_id, role, content, channel=LOCAL_CHAT_SOURCE, **metadata):
        return SimpleNamespace(channel=channel, role=role, content=content,
                               metadata={"gateway_request_id": request_id, **metadata})

    rows = [
        row("a", "assistant", "early"), row("a", "user", "first"), row("b", "user", "second", "feishu"),
        row("b", "assistant", "remote", "feishu"), row("a", "user", "edited"), row("a", "assistant", "answer"),
        row("a", "assistant", "aside", assistant_part_id="commentary"),
        row("a", "assistant", "notice", task_id="t", reason="audit_finding", background_delivery_reason="detached"),
        row("c", "user", "unfinished"),
    ]
    gateway = client_service._paired_history_turns
    assert gateway(rows, max_turns=2) == (
        {"request_id": "a", "user_message": "edited", "assistant_message": "answer"},
        {"request_id": "b", "user_message": "second", "assistant_message": "remote"},
    )
    assert _paired_gateway_chat_turns(rows, max_turns=None) == (("edited", "answer"),)
    with pytest.raises(TypeError):
        gateway(rows, max_turns=None)
    rows.append(SimpleNamespace(channel="feishu"))
    assert _paired_gateway_chat_turns(rows, max_turns=2) == (("edited", "answer"),)
    with pytest.raises(AttributeError):
        gateway(rows, max_turns=None)
