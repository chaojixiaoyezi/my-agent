from __future__ import annotations

import hashlib
import io
import json
from contextlib import contextmanager
from dataclasses import dataclass
from email.message import Message
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.auth.manager import AuthManager
from agent_py_agent.agent.auth.middleware import AuthMiddleware
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import http_service
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPHandler,
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.memory_store.jsonl import JsonlMemory, MemoryRecord
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.agent.user_space.runtime_paths import resolve_runtime_paths_for_agent


# LLM: 所有快照只读本测试临时树，包含目录、内容与mtime；不接触真实owner或密钥。
# 函数用途: 捕获读取前后是否新增目录、索引、锁或改写记忆。
def snapshot(root):
    return {
        str(p.relative_to(root)): (
            p.is_dir(),
            None if p.is_dir() else hashlib.sha256(p.read_bytes()).hexdigest(),
            p.stat().st_mtime_ns,
        )
        for p in root.rglob("*")
    }


# LLM: 预置的正式事件只是测试数据，不经过用户确认或声称真实promotion；保原版本/删除/过期及LF容错输入。
# 函数用途: 写出可由原JsonlMemory.all验证的唯一JSONL，之后读取必须零副作用。
def seed(path, label):
    records = [
        MemoryRecord("user", label + "旧", entry_id="stable", version=1),
        MemoryRecord("user", label + "当前", entry_id="stable", action="replace", version=2),
        MemoryRecord("user", label + "删除", entry_id="removed"),
        MemoryRecord("user", "", entry_id="removed", action="remove", version=2),
        MemoryRecord("user", label + "过期", entry_id="expired", expires_at=1),
        MemoryRecord("user", label + "末项", entry_id="tail"),
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(record.to_json() for record in records) + "\n{broken\n[1]\n", encoding="utf-8"
    )
    return [label + "当前", label + "末项"]



@dataclass
class Case:
    server: GatewayHTTPServer
    home: Path
    paths: dict
    expected: dict



@contextmanager
def memory_case(tmp_path, monkeypatch):
    root = (tmp_path / "home").resolve()
    monkeypatch.setenv("MY_AGENT_HOME", str(root))
    config = AgentConfig(
        my_agent_home=str(root),
        gateway_per_user_owner_scoping=True,
        model_backend="echo",
        enable_plugins=False,
        enable_subagents=False,
        prompt_files=[],
    )
    base = home_paths(root)
    paths = {}
    expected = {}
    owners = {
        "alice": OwnerIdentity.provider_user("local", "alice"),
        "bob": OwnerIdentity.provider_user("local", "bob"),
        "group": OwnerIdentity.provider_group("local", "same-name"),
        "main": OwnerIdentity.local_main(),
    }
    for key, owner in owners.items():
        home = home_paths_with_owner(base, resolve_owner_home(root, owner))
        paths[key] = resolve_runtime_paths_for_agent(config, home.owner_home_dir, home).paths[
            "memory_path"
        ]
        expected[key] = seed(paths[key], key)
    gateway = gateway_paths_from_root(tmp_path / "gateway")
    agent = SimpleAgent(config, tmp_path / "workspace")
    middleware = AuthMiddleware(AuthManager(auth_enabled=True))
    server = GatewayHTTPServer(
        0, gateway, params=GatewayHTTPServerParams(agent=agent, auth_middleware=middleware),
    )
    server._prepare_local_credential()
    monkeypatch.setattr(http_service, "_server_instance", server)
    yield Case(server, root, paths, expected)


# LLM: 原HTTP Handler只换内存字节流，不开监听/网络；真实route、G1 middleware、身份副本、body和JSON编码全部执行。
# 函数用途: 用原宿主临时凭据调用客户端memory入口并返回原状态/完整JSON。
def request(case, body=None, *, actor="alice", credential=True, headers=()):
    payload = {"conversation_id": "same-name", "operation": "recent", "limit": 2, **(body or {})}
    raw = json.dumps(payload).encode()
    handler = GatewayHTTPHandler.__new__(GatewayHTTPHandler)
    handler.server = SimpleNamespace(
        request_queue_timeout=case.server.agent.config.gateway_http_queue_timeout_seconds,
    )
    handler.command = "POST"
    handler.path = "/client/memory"
    handler.request_version = "HTTP/1.1"
    handler.requestline = "POST /client/memory HTTP/1.1"
    handler.client_address = ("127.0.0.1", 1)
    handler.headers = Message()
    handler.headers["Content-Type"] = "application/json"
    handler.headers["Content-Length"] = str(len(raw))
    if credential:
        handler.headers["X-Gateway-Token"] = case.server._local_client_credential
    handler.headers["X-User-Id"] = actor
    handler.headers["X-Channel"] = "local"
    for name, value in headers:
        handler.headers[name] = value
    handler.rfile = io.BytesIO(raw)
    handler.wfile = io.BytesIO()
    handler._dispatch_route("POST")
    head, content = handler.wfile.getvalue().split(b"\r\n\r\n", 1)
    return int(head.split(b" ", 2)[1]), json.loads(content)


@pytest.mark.parametrize(
    "key,actor,metadata",
    [
        ("alice", "alice", {}),
        ("bob", "bob", {}),
        ("group", "alice", {"channel_chat_type": "group", "channel_chat_id": "same-name"}),
        ("group", "bob", {"channel_chat_type": "group", "channel_chat_id": "same-name"}),
        ("main", "local-agent", {}),
    ],
)
def test_recent_reads_only_authenticated_owner_memory(
    tmp_path, monkeypatch, key, actor, metadata
):
    with memory_case(tmp_path, monkeypatch) as case:
        before = {k: p.read_bytes() for k, p in case.paths.items()}
        status, result = request(
            case, {"metadata": metadata, "user_id": "body-spoof", "channel": "chat"}, actor=actor
        )
        assert status == 200 and result["ok"], result
        assert [r["content"] for r in result["records"]] == case.expected[key]
        assert [r["entry_id"] for r in result["records"]] == ["stable", "tail"]
        assert all(set(r) == {"entry_id", "kind", "role", "content"} for r in result["records"])
        assert {k: p.read_bytes() for k, p in case.paths.items()} == before
        assert case.server.server is None and case.server._thread is None


def test_new_owner_cannot_read_existing_owner_memory(tmp_path, monkeypatch):
    with memory_case(tmp_path, monkeypatch) as case:
        before = {k: p.read_bytes() for k, p in case.paths.items()}
        status, result = request(case, actor="never-seen")
        assert status == 200 and result == {
            "operation": "recent",
            "ok": True,
            "records": [],
            "error_code": "",
        }
        assert {k: p.read_bytes() for k, p in case.paths.items()} == before


@pytest.mark.parametrize("fault", ["credential", "duplicate_actor"])
def test_original_auth_and_scope_reject_before_memory_body_or_leaf(tmp_path, monkeypatch, fault):
    with memory_case(tmp_path, monkeypatch) as case:
        before = {k: p.read_bytes() for k, p in case.paths.items()}
        status, _ = request(
            case,
            {},
            credential=fault != "credential",
            headers=(("X-User-Id", "bob"),) if fault == "duplicate_actor" else (),
        )
        assert status == 403
        assert {k: p.read_bytes() for k, p in case.paths.items()} == before


def test_explicit_path_leaf_reuses_original_materialization_without_constructor(
    tmp_path, monkeypatch
):
    path = tmp_path / "memory.jsonl"
    expected = seed(path, "leaf")
    original = JsonlMemory(path)
    before = snapshot(tmp_path)
    values = original.all()
    assert [r.content for r in values] == expected
    module = import_module("agent_py_agent.agent.memory_store.jsonl")

    def forbidden(*args, **kwargs):
        raise AssertionError("read leaf cannot construct JsonlMemory")

    monkeypatch.setattr(JsonlMemory, "__init__", forbidden)
    actual = module.read_memory_records_from_path(path)
    assert actual == values and snapshot(tmp_path) == before


def test_all_keeps_original_file_and_event_virtual_overrides(tmp_path):
    record = MemoryRecord("user", "override", entry_id="override")

    class Events(JsonlMemory):
        def _read_memory_events(self, path):
            assert path == self.path
            return [record]

    class File(JsonlMemory):
        def _read_memory_file(self, path):
            assert path == self.path
            return [record]

    assert Events(tmp_path / "events.jsonl").all() == [record]
    assert File(tmp_path / "file.jsonl").all() == [record]


def test_default_conversation_keeps_same_owner_scope(tmp_path, monkeypatch):
    with memory_case(tmp_path, monkeypatch) as case:
        before = {k: p.read_bytes() for k, p in case.paths.items()}
        status, result = request(case, {"conversation_id": ""})
        assert status == 200 and result["ok"]
        assert [row["content"] for row in result["records"]] == case.expected["alice"]
        assert {k: p.read_bytes() for k, p in case.paths.items()} == before



def test_search_and_remember_are_bound_to_authenticated_owner_over_http(tmp_path, monkeypatch):
    import urllib.request

    with memory_case(tmp_path, monkeypatch) as case:
        server = case.server
        server.start()
        try:
            port = server.server.server_address[1]
            def post(actor, operation, **fields):
                query = urllib.request.Request(
                    f"http://127.0.0.1:{port}/client/memory",
                    data=json.dumps({"operation": operation, "conversation_id": "memory-test", **fields}).encode(),
                    headers={"Content-Type": "application/json", "X-Gateway-Token": server._local_client_credential,
                             "X-User-Id": actor, "X-Channel": "local"},
                )
                with urllib.request.urlopen(query, timeout=20) as reply:
                    assert reply.status == 200
                    return json.load(reply)
            content = "请记住隔离测试的图书索引是海棠。"
            result = post("writer", "remember", content=content)
            assert result["ok"] and result["records"][0]["content"] == content
            key = result["records"][0]["entry_id"]
            for actor, expected in [("writer", True), ("other", False)]:
                found = post(actor, "search", query="图书索引")
                assert found["ok"]
                assert (key in {r["entry_id"] for r in found["records"]}) is expected
        finally:
            server.stop()


def test_materialization_error_returns_no_partial_rows_or_internal_text(tmp_path, monkeypatch):
    with memory_case(tmp_path, monkeypatch) as case:
        def failed(_memory):
            raise ValueError("private content marker")

        monkeypatch.setattr(JsonlMemory, "all", failed)
        code, error = request(case)
        assert code == 200 and not error["ok"] and error["records"] == []
        assert error["error_code"] == "ValueError" and "private content marker" not in str(error)
