"""用受控线程交错验证 MCP 目录发布和连接围栏。"""

import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event, Lock
from time import monotonic

import pytest

from agent_py_agent.agent.tooling import mcp_registration
from agent_py_agent.agent.tooling.mcp_client import MCPStdioClient
from agent_py_agent.agent.tooling.models import BaseTool, ToolHandlerOutcome
from agent_py_agent.agent.tooling.registry import ToolRegistry, ToolRegistryParams
from agent_py_agent.tests._tool_runtime_harness import (
    make_test_model_spec,
    make_test_runtime_policy,
)
from agent_py_agent.tests.test_mcp_client import _ECHO_SERVER

_WAIT = 5
_REMOTE = "mcp__echo__echo"
_LOCAL = "wave_q_local"


class _BusinessTool(BaseTool):
    runtime_policy = make_test_runtime_policy("read_only")

    def __init__(self, name):
        self.model_spec = make_test_model_spec(name)

    def execute(self, params):
        return ToolHandlerOutcome(self.model_spec.name, True, "本地工具已执行")


@pytest.fixture(params=["local/main", "providers/feishu/users/wave-q-mcp"], ids=["tui", "feishu"])
def registry(tmp_path, request):
    owner_id = request.param
    tools = ToolRegistry(ToolRegistryParams(
        workspace_root=tmp_path,
        owner_scope_root=str(tmp_path) if owner_id != "local/main" else "",
        operation_owner_id=owner_id,
        max_chars=1000,
        max_entries=20,
        max_matches=10,
        web_max_chars=1000,
        http_timeout=10,
        catalog_limit=10,
        retrieval_limit=3,
        vector_search_enabled=False,
        mcp_servers={"echo": {
            "command": sys.executable,
            "args": ["-c", _ECHO_SERVER],
            "connect_timeout": _WAIT,
            "timeout": _WAIT,
        }},
        defer_mcp_connect=True,
    ))
    try:
        yield tools
    finally:
        tools.close_mcp_clients()


@pytest.mark.parametrize("name_conflict", [False, True], ids=["preserves-business", "rechecks-conflict"])
def test_refresh_commits_against_latest_tool_directory(registry, monkeypatch, name_conflict):
    registry.ensure_mcp_connected()
    client = registry._mcp_clients[0]
    transport = client.connection()
    previous_tool = registry.tools[_REMOTE]
    candidate_name = "mcp__echo__changed"
    entered, release = Event(), Event()
    original_build = mcp_registration.build_proxy_tool
    echo_info = client.list_tools(transport=transport)[0]

    def list_tools(*, transport):
        assert transport is client.connection()
        return [replace(echo_info, name="changed")]

    def build(*args, **kwargs):
        proxy = original_build(*args, **kwargs)
        entered.set()
        assert release.wait(_WAIT), "等待业务工具登记超时"
        return proxy

    monkeypatch.setattr(client, "list_tools", list_tools)
    monkeypatch.setattr(mcp_registration, "build_proxy_tool", build)
    business = _BusinessTool("wave_q_business")
    conflict = _BusinessTool(candidate_name)
    updates = {business.model_spec.name: business}
    if name_conflict:
        updates[candidate_name] = conflict

    with ThreadPoolExecutor(max_workers=2) as pool:
        refresh = pool.submit(
            mcp_registration.refresh_registered_mcp_client, registry, client, transport=transport,
        )
        try:
            assert entered.wait(_WAIT), "刷新未进入代理构建"
            pool.submit(registry.update_tools, updates).result(timeout=_WAIT)
            assert registry.tools[_REMOTE] is previous_tool
            generation_before_publish = registry._tool_registry_generation
        finally:
            release.set()
        assert refresh.result(timeout=_WAIT) == (0 if name_conflict else 1)

    assert registry.tools[business.model_spec.name] is business
    replacement = registry.tools[candidate_name]
    if name_conflict:
        assert replacement is conflict
    else:
        assert isinstance(replacement, mcp_registration.MCPProxyTool)
        assert replacement.client is client
    assert _REMOTE not in registry.tools
    assert registry._tool_registry_generation > generation_before_publish


def test_slow_handshake_only_waits_for_explicit_mcp_dependency(registry, monkeypatch):
    registry.register(_BusinessTool(_LOCAL))
    entered, release = Event(), Event()
    original_start = MCPStdioClient.start
    attempts = []
    attempts_lock = Lock()

    def start(client):
        with attempts_lock:
            attempts.append(client)
        entered.set()
        assert release.wait(_WAIT), "等待解除 MCP 握手阻塞超时"
        return original_start(client)

    def prepare_local():
        registry.prepare_for_run()
        return registry.runtime_snapshot(allowed_tools=[_LOCAL])

    def wait_to_deadline():
        deadline = monotonic() + 0.05
        snapshot = registry.runtime_snapshot(allowed_tools=[_REMOTE], mcp_deadline=deadline)
        return snapshot, monotonic() >= deadline

    monkeypatch.setattr(MCPStdioClient, "start", start)
    with ThreadPoolExecutor(max_workers=3) as pool:
        registry.prepare_for_run()
        assert not entered.is_set()
        prepare = pool.submit(registry.runtime_snapshot, allowed_tools=[_REMOTE])
        try:
            assert entered.wait(_WAIT), "初次准备未进入 MCP 握手"
            snapshot = pool.submit(prepare_local).result(timeout=2)
            assert _LOCAL in snapshot.available_tool_names
            expired_snapshot, reached_deadline = pool.submit(wait_to_deadline).result(timeout=2)
            assert reached_deadline, "显式 MCP 依赖提前结束等待"
            assert _REMOTE not in expired_snapshot.available_tool_names
        finally:
            release.set()
        prepare.result(timeout=_WAIT)

    with attempts_lock:
        assert attempts == [registry._mcp_clients[0]._server]
    ready = registry.runtime_snapshot(allowed_tools=[_REMOTE], mcp_deadline=monotonic() + _WAIT)
    assert _REMOTE in ready.available_tool_names


@pytest.mark.parametrize("reopen", [False, True], ids=["revoked", "new-generation"])
def test_late_refresh_cannot_publish_after_registry_rotation(registry, monkeypatch, reopen):
    registry.ensure_mcp_connected()
    old_client = registry._mcp_clients[0]
    old_transport = old_client.connection()
    entered, release = Event(), Event()
    original_build = mcp_registration.build_proxy_tool

    def build(client, *args, **kwargs):
        proxy = original_build(client, *args, **kwargs)
        if client is old_client:
            entered.set()
            assert release.wait(_WAIT), "等待撤销旧连接超时"
        return proxy

    def rotate():
        registry.close_mcp_clients()
        if reopen:
            registry.reopen_mcp_clients()
            registry.ensure_mcp_connected()
        return registry.tools.get(_REMOTE)

    # 让旧发现抵达提交回调，验证目录层也会拒绝已经撤销的客户端。
    monkeypatch.setattr(old_client, "publish_tools", lambda transport, publish: publish())
    monkeypatch.setattr(mcp_registration, "build_proxy_tool", build)

    with ThreadPoolExecutor(max_workers=2) as pool:
        old_refresh = pool.submit(
            mcp_registration.refresh_registered_mcp_client, registry, old_client, transport=old_transport,
        )
        try:
            assert entered.wait(_WAIT), "旧连接未进入代理构建"
            fresh_tool = pool.submit(rotate).result(timeout=2)
            if reopen:
                assert fresh_tool is not None and fresh_tool.client is not old_client
            else:
                assert fresh_tool is None
            generation_after_rotation = registry._tool_registry_generation
        finally:
            release.set()
        assert old_refresh.result(timeout=_WAIT) == 0

    assert registry.tools.get(_REMOTE) is fresh_tool
    assert registry._tool_registry_generation == generation_after_rotation


def test_borrowed_facade_projects_owner_catalog_after_connection_claim_is_removed(registry, monkeypatch):
    facade = ToolRegistry(registry._construction_params)
    entered, release = Event(), Event()
    original_start = MCPStdioClient.start

    def start(client):
        entered.set()
        assert release.wait(_WAIT), "等待解除 MCP 握手阻塞超时"
        return original_start(client)

    def unexpected_network_call(*args, **kwargs):
        pytest.fail("构建借用门面快照时触发 MCP 网络操作")

    monkeypatch.setattr(MCPStdioClient, "start", start)
    completion = None
    try:
        assert facade.share_same_owner_mcp_state_from(registry)
        registry.prepare_for_run()
        registry.runtime_snapshot(allowed_tools=[_REMOTE], mcp_deadline=monotonic() + 0.05)
        assert entered.wait(_WAIT), "owner 未进入 MCP 握手"
        with registry._mcp_prepare_lock:
            (client,) = registry._mcp_clients
            completion = registry._mcp_connecting[id(client)]
        assert _REMOTE not in facade.tools

        release.set()
        assert completion.wait(_WAIT), "owner 未完成 MCP 连接"
        assert not registry._mcp_connecting
        assert _REMOTE in registry.tools
        assert _REMOTE not in facade.tools

        monkeypatch.setattr(client._server, "start", unexpected_network_call)
        monkeypatch.setattr(client, "reconnect", unexpected_network_call)
        monkeypatch.setattr(client, "list_tools", unexpected_network_call)
        snapshot = facade.runtime_snapshot(allowed_tools=[_REMOTE])
        assert _REMOTE in snapshot.available_tool_names
        assert facade.tools[_REMOTE] is registry.tools[_REMOTE]
    finally:
        release.set()
        if completion is not None:
            assert completion.wait(_WAIT), "替身连接线程未退出"
        facade.close_mcp_clients()
