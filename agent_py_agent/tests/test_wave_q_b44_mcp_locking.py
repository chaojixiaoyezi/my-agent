"""验证 MCP 快照读锁和并发目录发布。"""

import sys
from concurrent.futures import Future
from threading import Event, Thread, current_thread
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.bot_tool_policy import _BotToolRegistry
from agent_py_agent.agent.tooling.plugin_registration import refresh_plugin_client
from agent_py_agent.agent.tooling.registry import (
    ToolRegistry,
    ToolRegistryParams,
    _claim_registry_connections,
    _initialize_registry_mcp,
    _reconnect_registry_client,
)
from agent_py_agent.tests.test_mcp_client import _ECHO_SERVER

_WAIT = 5
_REMOTE = "mcp__echo__echo"
_LOCAL = "read_file"
_SURFACE = "b44-test"


def _start_daemon(function, *args, **kwargs):
    result = Future()

    def run():
        try:
            result.set_result(function(*args, **kwargs))
        except BaseException as error:
            result.set_exception(error)

    # 回归到不可重入锁自锁时，pytest 仍能退出。
    Thread(target=run, daemon=True).start()
    return result


@pytest.fixture(params=["local/main", "providers/feishu/users/wave-q-b44"], ids=["tui", "feishu"])
def owner(tmp_path, request, monkeypatch):
    monkeypatch.delenv("MY_AGENT_CONFIG", raising=False)
    owner_id = request.param
    root = tmp_path / "owner"
    root.mkdir()
    scoped = owner_id != "local/main"
    registry = ToolRegistry(ToolRegistryParams(
        workspace_root=root,
        owner_scope_root=str(root) if scoped else "",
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
            "connect_timeout": 30,
            "timeout": _WAIT,
            "eager_surfaces": [_SURFACE],
        }},
        defer_mcp_connect=True,
    ))
    try:
        yield registry
    finally:
        # 自锁的基线不会启动真实子进程，也不能在主测试线程进入关闭路径。
        if registry._mcp_prepare_lock.acquire(timeout=0.25):
            registry._mcp_prepare_lock.release()
            registry.close_mcp_clients()


def _claim(registry):
    with registry._mcp_prepare_lock:
        _initialize_registry_mcp(registry)
        (claim,) = _claim_registry_connections(registry, registry._mcp_clients)
        assert registry._mcp_connecting[id(claim[0])] is claim[1]
        assert not claim[1].is_set()
    return claim


def _connect(registry, claim):
    _start_daemon(_reconnect_registry_client, registry, *claim).result(timeout=_WAIT)
    client, completed, *_ = claim
    assert completed.is_set() and id(client) not in registry._mcp_connecting
    assert registry.tools[_REMOTE].client is client


def test_snapshot_without_mcp_dependency_returns_with_prepare_lock_held(owner):
    registry = owner
    claim = _claim(registry)
    with registry._mcp_prepare_lock:
        read = _start_daemon(registry.runtime_snapshot, allowed_tools=[_LOCAL])
        assert _LOCAL in read.result(timeout=_WAIT).available_tool_names
        assert not claim[1].is_set()
    _connect(registry, claim)


def test_stale_borrower_projects_catalog_with_prepare_lock_held(owner):
    registry = owner
    borrower = ToolRegistry(registry._construction_params)
    try:
        assert borrower.share_same_owner_mcp_state_from(registry)
        _connect(registry, _claim(registry))
        assert not registry._mcp_connecting and _REMOTE not in borrower.tools
        with registry._mcp_prepare_lock:
            read = _start_daemon(borrower.runtime_snapshot, allowed_tools=[_REMOTE])
            assert _REMOTE in read.result(timeout=_WAIT).available_tool_names
            assert borrower.tools[_REMOTE] is registry.tools[_REMOTE]
    finally:
        borrower.close_mcp_clients()


class _PausedSnapshot(dict):
    def __init__(self, tools, pause):
        super().__init__(tools)
        self.pause = pause

    def items(self):
        return self.pause(super().items())

    def values(self):
        return self.pause(super().values())


class _PausedCatalog(dict):
    """让读线程在拿到快照或开始遍历后停住，直到真实 MCP 提交改变字典大小。"""

    def __init__(self, tools):
        super().__init__(tools)
        self.reader = None
        self.reading = Event()
        self.published = Event()

    def _before_continuing(self):
        if current_thread() is self.reader:
            self.reading.set()
            assert self.published.wait(_WAIT), "MCP 目录未在读线程暂停时提交"

    def copy(self):
        snapshot = super().copy()
        if current_thread() is self.reader:
            return _PausedSnapshot(snapshot, self._iterate)
        return snapshot

    def _iterate(self, entries):
        iterator = iter(entries)
        yield next(iterator)
        self._before_continuing()
        yield from iterator

    def items(self):
        return self._iterate(super().items())

    def values(self):
        return self._iterate(super().values())


@pytest.mark.parametrize("path", ["plugin", "bot"])
def test_catalog_readers_survive_mcp_publication_mid_read(owner, path):
    registry = owner
    claim = _claim(registry)
    tools = registry.tools = _PausedCatalog(registry.tools)
    candidate = SimpleNamespace(model_spec=SimpleNamespace(name=_REMOTE))
    plugin_publications = []
    plugin = SimpleNamespace(discover_tools=lambda transport: [candidate],
                             publish_discovered_tools=lambda transport, discovered: plugin_publications.extend(discovered))
    guard = SimpleNamespace(policy={"tool_names": [_LOCAL],
                                   "bot_execution_policy": {"workspace_root": registry.workspace_root}})

    def read():
        tools.reader = current_thread()
        if path == "plugin":
            return refresh_plugin_client(registry, plugin, object())
        return _BotToolRegistry(registry, guard).tools

    future = _start_daemon(read)
    try:
        assert tools.reading.wait(_WAIT), "目录读线程未取得迭代器或快照"
        _connect(registry, claim)
    finally:
        tools.published.set()
    result = future.result(timeout=_WAIT)
    if path == "plugin":
        assert result is None and plugin_publications == [candidate]
    else:
        assert set(result) == {_LOCAL}
