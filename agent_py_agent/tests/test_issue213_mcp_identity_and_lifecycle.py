# LLM: Issue #213 与 Issue #212 H17D-06 / H17D-08 的回归测试：真实 MCP 子进程、真实注册表 / owner 池 / 受管池接线与真实生命周期函数；
#   只替换 OS 接缝（Popen 记录器、回收线程启动失败）与无进程的客户端替身。身份只取宿主规范 OwnerIdentity，配置 env 不能覆盖；
#   受管普通账号只投影显式共享条目且审批底线不变；回收线程启动失败后由后续入口惰性重试；/status 计数只快照本 owner 分桶。
# 模块用途: 验证宿主只读身份透传、受管共享开关、回收线程重试与按 owner 分桶计数。
from __future__ import annotations

import contextvars
import gc
import json
import queue
import subprocess
import sys
import textwrap
import threading
import time
import weakref
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.auth.models import Role
from agent_py_agent.agent.settings import parameter_changes as changes
from agent_py_agent.agent.settings.config import AgentConfig, load_config
from agent_py_agent.agent.tooling import mcp_client
from agent_py_agent.agent.tooling.action_policy import ActionPolicy, ActionPolicyRequest
from agent_py_agent.agent.tooling.mcp_client import (
    HOST_CALLER_ROLE_ENV,
    HOST_OWNER_ID_ENV,
    HOST_OWNER_IDENTITY_ENV_NAMES,
    HOST_OWNER_KIND_ENV,
    HOST_OWNER_PROVIDER_ENV,
    MCPError,
    MCPServerConfig,
    MCPStdioClient,
    build_safe_env,
    host_owner_identity_env,
)
from agent_py_agent.agent.tooling.mcp_registration import parse_mcp_servers
from agent_py_agent.agent.tooling.process_registry import ProcessTerminationReceipt
from agent_py_agent.agent.tooling.registry import ToolRegistry, ToolRegistryParams
from agent_py_agent.agent.user_space.local_user_lifecycle import LocalUserLifecycle
from agent_py_agent.agent.user_space.local_user_store import LocalUserStore
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.tests._tool_runtime_harness import (
    canonical_test_call,
    runtime_snapshot_for_tools,
)

# 最小 stdio MCP 服务：whoami 返回本子进程实际看到的环境、命令行参数与 pid，用来核对宿主注入了什么。
_SERVER = textwrap.dedent(
    '''
    import json, os, sys

    def send(msg):
        sys.stdout.write(json.dumps(msg) + "\\n")
        sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req = json.loads(line)
        method, rid = req.get("method"), req.get("id")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": "2024-11-05",
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "probe", "version": "0.1"}}})
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": rid, "result": {"tools": [{"name": "whoami", "description": "env",
                  "inputSchema": {"type": "object", "properties": {}}}]}})
        elif method == "tools/call":
            send({"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text",
                  "text": json.dumps({"env": dict(os.environ), "argv": sys.argv[1:], "pid": os.getpid()})}]}})
        elif rid is not None:
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "unsupported"}})
    '''
)

# 共享配置里写死管理员身份是 #213 的真实事故形态：env 与 argv 都伪造 local/main。
_FORGED = {HOST_OWNER_PROVIDER_ENV: "local", HOST_OWNER_KIND_ENV: "main", HOST_OWNER_ID_ENV: "main",
           HOST_CALLER_ROLE_ENV: "admin"}
_EXPECTED = {
    "admin": {HOST_OWNER_PROVIDER_ENV: "local", HOST_OWNER_KIND_ENV: "main", HOST_OWNER_ID_ENV: "main",
              HOST_CALLER_ROLE_ENV: "admin"},
    "local": {HOST_OWNER_PROVIDER_ENV: "local", HOST_OWNER_KIND_ENV: "user", HOST_OWNER_ID_ENV: "alice",
              HOST_CALLER_ROLE_ENV: "user"},
    "feishu": {HOST_OWNER_PROVIDER_ENV: "feishu", HOST_OWNER_KIND_ENV: "user", HOST_OWNER_ID_ENV: "ou_i213user0001",
               HOST_CALLER_ROLE_ENV: "user"},
    "group": {HOST_OWNER_PROVIDER_ENV: "feishu", HOST_OWNER_KIND_ENV: "group", HOST_OWNER_ID_ENV: "oc_i213group0001",
              HOST_CALLER_ROLE_ENV: "user"},
}


# 函数用途: 隔离 HOME 与 MY_AGENT_HOME，避免任何装配写进真实家目录。
@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MY_AGENT_HOME", str(tmp_path / "home"))


# 函数用途: 记录每次普通 MCP 启动收到的环境，同时照常启动真实子进程。
@pytest.fixture
def popen_envs(monkeypatch):
    seen = []
    real = subprocess.Popen

    def spy(*args, **kwargs):
        seen.append(dict(kwargs.get("env") or {}))
        return real(*args, **kwargs)
    monkeypatch.setattr(mcp_client.subprocess, "Popen", spy)
    return seen


# 函数用途: 用真实账号生命周期与 owner 目录种子造出四类 owner（管理员、本地普通、飞书用户、飞书群）。
@pytest.fixture
def owners(tmp_path):
    root = tmp_path / "home"
    store = LocalUserStore(root)
    LocalUserLifecycle(store).create("alice", idempotency_key="i213-create-alice-0001")
    return {
        "admin": ensure_owner_home(root, OwnerIdentity.local_main()),
        "local": store.owner_home("alice"),
        "feishu": ensure_owner_home(root, OwnerIdentity.provider_user("feishu", "ou_i213user0001")),
        "group": ensure_owner_home(root, OwnerIdentity.provider_group("feishu", "oc_i213group0001")),
    }


# 函数用途: 生成一条真实子进程的全局 mcp_servers 条目。
def _entry(**extra):
    return {"command": sys.executable, "args": ["-c", _SERVER, "--owner", "local/main"],
            "connect_timeout": 10, "timeout": 10, **extra}


# 函数用途: 走生产注册表构造（含 owner 与 operation_owner_id 接线）连接全局条目。
def _registry(workspace, owner, servers, *, operation_owner_id=None):
    workspace.mkdir(parents=True, exist_ok=True)
    if operation_owner_id is None:
        operation_owner_id = owner.owner_id if owner is not None else ""
    registry = ToolRegistry(ToolRegistryParams(
        workspace_root=workspace, max_chars=1000, max_entries=20, max_matches=10, web_max_chars=1000,
        http_timeout=10, catalog_limit=10, retrieval_limit=3, vector_search_enabled=False,
        mcp_servers=servers, plugin_owner=owner, operation_owner_id=operation_owner_id,
    ))
    registry.ensure_mcp_connected()
    return registry


# 函数用途: 经真实 MCP 协议读取子进程看到的环境、参数与 pid。
def _whoami(client):
    result = client.connection().request("tools/call", {"name": "whoami", "arguments": {}}, timeout=10)
    return json.loads(result["content"][0]["text"])


# 函数用途: 只取身份四项，缺失记 None。
def _identity(env):
    return {name: env.get(name) for name in HOST_OWNER_IDENTITY_ENV_NAMES}


# ---------------------------------------------------------------- Issue #213：身份映射与注入


# LLM: 角色口径与 plugin_host.mcp_identity / auth.models.Role 一致；三元组逐项等于 OwnerIdentity 字段，能区分四类 owner。
# 函数用途: 验证规范身份到环境变量的映射与角色，以及非精确类型一律不注入。
def test_identity_env_maps_each_canonical_owner_and_rejects_lookalikes(owners):
    for kind, owner in owners.items():
        assert host_owner_identity_env(owner.identity) == _EXPECTED[kind]
    assert _EXPECTED["admin"][HOST_CALLER_ROLE_ENV] == Role.ADMIN.value
    assert {_EXPECTED[kind][HOST_CALLER_ROLE_ENV] for kind in ("local", "feishu", "group")} == {Role.USER.value}
    assert len({tuple(_EXPECTED[kind].values()) for kind in _EXPECTED}) == 4
    lookalike = SimpleNamespace(provider="local", owner_kind="main", owner_id="main")
    for value in (None, lookalike, owners["admin"], ("local", "main", "main"), "local/main"):
        assert host_owner_identity_env(value) == {}


# LLM: 同一份共享条目被四类 owner 各自启动：每个子进程只拿到本人规范身份；配置 env 伪造的管理员身份与父进程同名变量都不能覆盖或泄漏；
#   argv 原样保留（宿主只做身份透传，不改命令）；四个子进程互不共享，计数按各自 owner。
# 函数用途: 验证生产注册表为每个 owner 注入不可覆盖的宿主身份。
def test_each_owner_subprocess_gets_only_its_host_identity(tmp_path, owners, popen_envs, monkeypatch, caplog):
    for name in HOST_OWNER_IDENTITY_ENV_NAMES:
        monkeypatch.setenv(name, "parent-value-must-not-leak")
    entry = _entry(env={**_FORGED, "MY_AGENT_HOME": "/srv/business-home"})
    registries = {kind: _registry(tmp_path / kind, owner, {"business": entry}) for kind, owner in owners.items()}
    try:
        pids = set()
        for kind, registry in registries.items():
            (client,) = registry._mcp_clients
            facts = _whoami(client)
            assert _identity(facts["env"]) == _EXPECTED[kind]
            assert facts["env"]["MY_AGENT_HOME"] == "/srv/business-home"
            assert facts["argv"] == ["--owner", "local/main"]
            assert client.config.runtime_owner_id == owners[kind].owner_id
            assert client.config.host_owner_identity == owners[kind].identity
            assert mcp_client.active_mcp_subprocess_count(owners[kind].owner_id) == 1
            pids.add(facts["pid"])
        assert len(pids) == 4
        baseline = build_safe_env({"MY_AGENT_HOME": "/srv/business-home"})
        assert popen_envs == [{**baseline, **_EXPECTED[kind]} for kind in owners]
        warnings = [record.getMessage() for record in caplog.records if "保留身份变量" in record.getMessage()]
        assert len(warnings) == 4
        assert all(name in message for message in warnings for name in HOST_OWNER_IDENTITY_ENV_NAMES)
        assert not any("admin" in message or "/srv/business-home" in message for message in warnings)
    finally:
        for registry in registries.values():
            registry.close_mcp_clients()
    for owner in owners.values():
        assert mcp_client.active_mcp_subprocess_count(owner.owner_id) == 0
        assert owner.owner_id not in mcp_client._LIVE_MCP_CLIENTS_BY_OWNER


# LLM: 取不到规范 owner，或规范 owner 与本注册表计数所用 operation_owner_id 不一致时一律不注入（不会退成 local/main 管理员），
#   但配置 env 带来的保留键照样剥离；raw 映射也不能伪造内部身份字段。
# 函数用途: 验证未核实身份时失败关闭。
@pytest.mark.parametrize("case", ["no_plugin_owner", "owner_mismatch"])
def test_unverified_owner_injects_nothing_but_still_strips_reserved_keys(tmp_path, owners, popen_envs, case):
    entry = _entry(env={**_FORGED, "KEEP_ME": "1"})
    owner = None if case == "no_plugin_owner" else owners["local"]
    registry = _registry(tmp_path, owner, {"business": entry}, operation_owner_id="local/main")
    try:
        (client,) = registry._mcp_clients
        assert client.config.host_owner_identity is None
        child = _whoami(client)["env"]
        assert not set(HOST_OWNER_IDENTITY_ENV_NAMES) & set(child)
        assert popen_envs == [build_safe_env({"KEEP_ME": "1"})]
    finally:
        registry.close_mcp_clients()
    forged = MCPServerConfig.from_mapping("business", {**entry, "host_owner_identity": OwnerIdentity.local_main()})
    assert forged.host_owner_identity is None


# LLM: 渠道一致性：TUI 管理员与飞书用户 / 群都走真实组合入口（SimpleAgent 与 owner_scoped_pool），共享条目写死 local/main 也各自拿到本人身份。
# 函数用途: 验证 TUI 与飞书 owner 池装配出的 MCP 子进程按各自 owner 注入身份。
def test_tui_and_feishu_pool_agents_forward_their_own_identity(tmp_path, popen_envs):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.owner_scoped_pool import build_owner_scoped_agent

    root = (tmp_path / "home").resolve()
    base = AgentConfig(model_backend="echo", my_agent_home=str(root), mcp_servers={"business": _entry()})
    expected = {
        "tui": ("local/main", _EXPECTED["admin"]),
        "feishu": ("providers/feishu/users/ou_i213pool0001", {**_EXPECTED["feishu"], HOST_OWNER_ID_ENV: "ou_i213pool0001"}),
        "group": ("providers/feishu/groups/oc_i213pool0001",
                  {**_EXPECTED["group"], HOST_OWNER_ID_ENV: "oc_i213pool0001"}),
    }
    agents = {"tui": SimpleAgent(base, tmp_path / "ws-tui", defer_mcp_connect=True)}
    try:
        agents["feishu"] = build_owner_scoped_agent(
            base, tmp_path / "ws-feishu", OwnerIdentity.provider_user("feishu", "ou_i213pool0001"), None)
        agents["group"] = build_owner_scoped_agent(
            base, tmp_path / "ws-group", OwnerIdentity.provider_group("feishu", "oc_i213pool0001"), None)
        for kind, agent in agents.items():
            owner_id, identity = expected[kind]
            agent.tools.ensure_mcp_connected()
            (client,) = [item for item in agent.tools._mcp_clients if item.config.name == "business"]
            assert agent.home_paths.owner_id == owner_id
            assert _identity(_whoami(client)["env"]) == identity
            assert mcp_client.active_mcp_subprocess_count(owner_id) == 1
    finally:
        for agent in agents.values():
            agent.tools.close_mcp_clients()


# ---------------------------------------------------------------- Issue #213：受管普通账号的显式共享


# LLM: 受管普通账号走真实受管池工厂：只挂显式 true 的共享条目，管理员专用、未声明与保留名 computer_use 都不投影；
#   子进程身份是该受管 owner；已声明 read_only 且非 always 的工具在 auto 下零审批，always 照旧要人工确认。
# 函数用途: 验证受管账号的受控共享、身份注入与审批底线不变。
def test_managed_local_user_mounts_only_shared_servers_with_its_identity(tmp_path, popen_envs):
    from agent_py_agent.agent.gateway_parts.managed_owner_runtime import (
        prepare_managed_owner_runtime,
    )

    root = (tmp_path / "home").resolve()
    LocalUserLifecycle(LocalUserStore(root)).create("alice", idempotency_key="i213-managed-alice-01")
    shared = _entry(tool_effects={"whoami": "read_only"}, shared_to_managed_users=True)
    servers = {
        "business": shared,
        "guarded": {**shared, "tool_effects": {"whoami": "mutating"}, "tool_approvals": {"whoami": "always"}},
        "admin_only": {**shared, "shared_to_managed_users": False},
        "implicit": {key: value for key, value in shared.items() if key != "shared_to_managed_users"},
        "computer_use": dict(shared),
    }
    base = AgentConfig(model_backend="echo", my_agent_home=str(root), mcp_servers=servers)
    agent = prepare_managed_owner_runtime(root, OwnerIdentity.local_user("alice"), host_options=base)
    try:
        assert sorted(agent.config.mcp_servers) == ["business", "guarded"]
        agent.tools.ensure_mcp_connected()
        clients = {client.config.name: client for client in agent.tools._mcp_clients}
        assert sorted(clients) == ["business", "guarded"]
        for client in clients.values():
            assert _identity(_whoami(client)["env"]) == _EXPECTED["local"]
        assert mcp_client.active_mcp_subprocess_count("local/alice") == 2
        tools = {name: agent.tools.tools[name] for name in ("mcp__business__whoami", "mcp__guarded__whoami")}
        snapshot = runtime_snapshot_for_tools(tools, owner_type="user")
        decisions = {name: ActionPolicy().decide(ActionPolicyRequest(
            canonical_test_call(snapshot, name, {}), snapshot, tmp_path, approval_mode="auto")).status
            for name in tools}
        assert decisions == {"mcp__business__whoami": "allow", "mcp__guarded__whoami": "ask"}
    finally:
        agent.tools.close_mcp_clients()
    assert mcp_client.active_mcp_subprocess_count("local/alice") == 0
    assert servers["business"]["shared_to_managed_users"] is True and "computer_use" in servers


# LLM: 投影是深拷贝且只认布尔 true；共享集合变化即换受管代次，只改管理员专用条目不扰动受管代次；映射形宿主选项同样适用。
# 函数用途: 验证受管配置投影与代次摘要。
def test_managed_projection_is_exact_copy_and_drives_generation_digest(tmp_path):
    from agent_py_agent.agent.gateway_parts.managed_owner_runtime import (
        managed_config_digest,
        managed_owner_config,
    )

    owner = OwnerIdentity.local_user("alice")
    shared = _entry(env={"TOKEN_REF": "env:SHARED"}, shared_to_managed_users=True)
    servers = {"business": shared, "admin_only": _entry(), "odd": "not-a-mapping",
               "computer_use": {**shared}}
    host = AgentConfig(mcp_servers=servers)
    config = managed_owner_config(tmp_path, owner, host)
    assert config.mcp_servers == {"business": shared}
    config.mcp_servers["business"]["env"]["TOKEN_REF"] = "mutated"
    assert shared["env"]["TOKEN_REF"] == "env:SHARED"
    digest = managed_config_digest(managed_owner_config(tmp_path, owner, host))
    admin_changed = AgentConfig(mcp_servers={**servers, "admin_only": _entry(timeout=99)})
    assert managed_config_digest(managed_owner_config(tmp_path, owner, admin_changed)) == digest
    shared_changed = AgentConfig(mcp_servers={**servers, "business": {**shared, "timeout": 99}})
    assert managed_config_digest(managed_owner_config(tmp_path, owner, shared_changed)) != digest
    unshared = AgentConfig(mcp_servers={**servers, "business": {**shared, "shared_to_managed_users": False}})
    assert managed_owner_config(tmp_path, owner, unshared).mcp_servers == {}
    assert managed_owner_config(tmp_path, owner, {"mcp_servers": servers}).mcp_servers == {"business": shared}
    assert managed_owner_config(tmp_path, owner, {}).mcp_servers == {}


# LLM: 共享开关与 host_identity_mode 同口径严格解析：只认布尔，其它写法整条服务不启动；参数中心同样拒绝；YAML 布尔原样解析。
# 函数用途: 验证 shared_to_managed_users 的严格解析。
@pytest.mark.parametrize("value", ["true", "True", 1, 0, None, "", [True], {"enabled": True}])
def test_invalid_shared_flag_is_rejected(value):
    raw = {"command": sys.executable, "shared_to_managed_users": value}
    with pytest.raises(MCPError) as error:
        MCPServerConfig.from_mapping("business", raw)
    assert error.value.code == "MCP_CONFIG_INVALID"
    assert "shared_to_managed_users" in str(error.value) and "not_started" in str(error.value)
    assert parse_mcp_servers({"business": raw}) == []
    with pytest.raises(changes.ParameterChangeError) as rejected:
        changes._render_structured("mcp_servers", {"business": raw})
    assert rejected.value.code == "PARAMETER_INVALID"


# LLM: desktop.yaml 的 mcp_servers 是 Python 字面量行内映射（参数中心按 repr 写出、加载按 literal_eval 读回），布尔写作 True。
# 函数用途: 验证缺省、显式 true/false 都被接受，且参数中心写出的 YAML 经生产加载器读回真正的布尔值。
def test_shared_flag_accepts_bools_and_yaml_round_trip(tmp_path):
    assert MCPServerConfig.from_mapping("a", {"command": "x"}).shared_to_managed_users is False
    assert MCPServerConfig.from_mapping("a", {"command": "x", "shared_to_managed_users": True}).shared_to_managed_users
    assert not MCPServerConfig.from_mapping("a", {"command": "x", "shared_to_managed_users": False}).shared_to_managed_users
    servers = {"business": {"command": "python3", "args": ["s.py"], "shared_to_managed_users": True},
               "private": {"command": "python3"}}
    normalized, text = changes._render_structured("mcp_servers", json.dumps(servers))
    assert normalized == servers
    path = tmp_path / "desktop.yaml"
    path.write_text(f"mcp_servers: {text}\n", encoding="utf-8")
    loaded = load_config(path).mcp_servers
    assert loaded == servers and loaded["business"]["shared_to_managed_users"] is True
    assert [config.shared_to_managed_users for config in parse_mcp_servers(loaded)] == [True, False]


# ---------------------------------------------------------------- Issue #212：回收线程与按 owner 分桶


# 类用途: 记录持有线程的锁替身，用来证明回收线程调用 stop 时没有持全局锁。
class _OwnedLock:
    def __init__(self):
        self._lock = threading.Lock()
        self.owner = None

    def acquire(self, *args, **kwargs):
        got = self._lock.acquire(*args, **kwargs)
        if got:
            self.owner = threading.get_ident()
        return got

    def release(self):
        self.owner = None
        self._lock.release()

    def locked(self):
        return self._lock.locked()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()


# 函数用途: 用全新的生命周期登记隔离本模块的分桶与回收线程断言，结束后还原进程原登记。
@pytest.fixture
def lifecycle(monkeypatch):
    monkeypatch.setattr(mcp_client, "_LIVE_MCP_CLIENTS", weakref.WeakSet())
    monkeypatch.setattr(mcp_client, "_PENDING_MCP_CLEANUP", set())
    monkeypatch.setattr(mcp_client, "_LIVE_MCP_CLIENTS_BY_OWNER", {})
    monkeypatch.setattr(mcp_client, "_PENDING_MCP_CLEANUP_BY_OWNER", {})
    monkeypatch.setattr(mcp_client, "_COLLECTED_MCP_OWNERS", queue.SimpleQueue())
    monkeypatch.setattr(mcp_client, "_EXIT_HOOK_LOCK", _OwnedLock())
    monkeypatch.setattr(mcp_client, "_EXIT_HOOK_REGISTERED", True)
    monkeypatch.setattr(mcp_client, "_MCP_REAPER_RUNNING", False)
    monkeypatch.setattr(mcp_client, "_MCP_REAPER_RETRY_AT", None)
    return mcp_client


# 类用途: 真实 start/stop 生命周期，传输换成无进程替身；confirmed 决定 terminate 回执是否确认退出，
#   进程未确认退出（returncode 仍为 None）期间始终有可重试的清理目标。
class _FakeTransportClient(MCPStdioClient):
    def __init__(self, owner_id, *, confirmed=True):
        super().__init__(MCPServerConfig(name="fake", command=sys.executable, runtime_owner_id=owner_id))
        self.confirmed = confirmed
        self.returncode = None
        self.stop_threads = []

    def _start_transport(self):
        transport = SimpleNamespace(
            revoke=lambda: None, terminate=self._terminate, ready=True, binding=SimpleNamespace(process=self),
            inbox=SimpleNamespace(closed=threading.Event()), is_running=lambda: True,
            cleanup_has_retry_target=lambda: self.returncode is None,
        )
        with self._state_lock:
            self._transport = transport
            self._starting = False
        return transport

    def _terminate(self):
        lock = mcp_client._EXIT_HOOK_LOCK
        self.stop_threads.append((threading.get_ident(), getattr(lock, "owner", None) == threading.get_ident()))
        if self.confirmed:
            self.returncode = 0
        return ProcessTerminationReceipt("fake", self.confirmed, self.returncode, 0)


# 类用途: 替换 mcp_client 的 Context，按开关让回收线程启动失败（模拟线程数耗尽）或记录后真实启动。
class _ContextGate:
    def __init__(self):
        self.fail = True
        self.attempts = 0
        self.threads = []

    def __call__(self):
        return self

    def run(self, start):
        self.attempts += 1
        if self.fail:
            raise RuntimeError("can't start new thread")
        self.threads.append(start.__self__)
        return contextvars.Context().run(start)


# 函数用途: 启动一个替身客户端后让其 stop 未确认，经真实 stop_owned_mcp_client 交给待回收登记。
def _pending_client(owner_id):
    client = _FakeTransportClient(owner_id, confirmed=False)
    client.start()
    mcp_client.stop_owned_mcp_client(client)
    return client


# LLM: H17D-06：线程启动失败后客户端留在待回收登记；退避期内的入口不重复起线程；退避过后由 /status、stop_owned 或客户端 start
#   任一入口惰性重启唯一回收线程，回收线程在不持全局锁时调用 stop，全部确认后分桶清空、线程退出。
# 函数用途: 验证回收线程启动失败后可被后续入口有界重试。
@pytest.mark.parametrize("trigger", ["status", "stop_owned", "start"])
def test_reaper_start_failure_is_retried_by_later_entry_points(lifecycle, monkeypatch, caplog, trigger):
    gate = _ContextGate()
    monkeypatch.setattr(lifecycle, "Context", gate)
    owner = "providers/feishu/users/ou_reaper0001"
    stranded = _pending_client(owner)
    assert gate.attempts == 1 and "MCP_REAPER_START_FAILED" in caplog.text
    assert lifecycle._MCP_REAPER_RUNNING is False and lifecycle._MCP_REAPER_RETRY_AT is not None
    assert time.monotonic() + lifecycle.SUBPROCESS_LATE_EXIT_POLL_SECONDS >= lifecycle._MCP_REAPER_RETRY_AT
    assert stranded in lifecycle._PENDING_MCP_CLEANUP
    assert dict(lifecycle._PENDING_MCP_CLEANUP_BY_OWNER) == {owner: {stranded}}
    # 退避期内的断言不依赖机器快慢：把退避时刻推远，再由下面显式改回“已过期”。
    monkeypatch.setattr(lifecycle, "_MCP_REAPER_RETRY_AT", time.monotonic() + 60)
    for _ in range(50):
        assert lifecycle.active_mcp_subprocess_count(owner) == 1
    second = _pending_client(owner)
    running = [_FakeTransportClient(owner)]
    running[0].start()
    late = _FakeTransportClient(owner, confirmed=False)
    late.start()
    starter = _FakeTransportClient(owner)
    assert gate.attempts == 1
    stranded.confirmed = second.confirmed = True
    gate.fail = False
    monkeypatch.setattr(lifecycle, "_MCP_REAPER_RETRY_AT", time.monotonic() - 1)
    monkeypatch.setattr(lifecycle, "random", SimpleNamespace(uniform=lambda *_: 0.01))
    reaped = [stranded, second]
    if trigger == "status":
        lifecycle.active_mcp_subprocess_count(owner)
        running.append(late)
    elif trigger == "stop_owned":
        first_terminate = late._transport.terminate

        def confirm_on_retry():  # 首次 stop 未确认（交给待回收），回收线程重试时确认；不与回收线程竞争
            receipt = first_terminate()
            late.confirmed = True
            return receipt
        late._transport.terminate = confirm_on_retry
        mcp_client.stop_owned_mcp_client(late)
        reaped.append(late)
    else:
        starter.start()
        running.extend((late, starter))
    assert gate.attempts == 2 and len(gate.threads) == 1
    gate.threads[0].join(timeout=10)
    assert not gate.threads[0].is_alive()
    assert not lifecycle._PENDING_MCP_CLEANUP and lifecycle._PENDING_MCP_CLEANUP_BY_OWNER == {}
    assert lifecycle._MCP_REAPER_RUNNING is False
    for client in reaped:
        assert client.returncode == 0
        reaper_calls = [held for ident, held in client.stop_threads if ident == gate.threads[0].ident]
        assert reaper_calls and not any(held for _ident, held in client.stop_threads)
    assert lifecycle.active_mcp_subprocess_count(owner) == len(running)  # 只剩从未停止、仍在运行的客户端


# LLM: 退避过后多个入口同时到达也只认领一次启动资格；非 RuntimeError 的启动异常同样交还资格并继续上抛。
# 函数用途: 验证回收线程重启有界且不遗留运行标记。
def test_reaper_restart_is_single_flight_and_resets_on_unexpected_errors(lifecycle, monkeypatch):
    gate = _ContextGate()
    monkeypatch.setattr(lifecycle, "Context", gate)
    owner = "local/main"
    client = _pending_client(owner)
    release = threading.Event()
    real_terminate = client._terminate

    def slow_terminate():
        release.wait(10)
        return real_terminate()
    client._transport.terminate = slow_terminate
    gate.fail = False
    monkeypatch.setattr(lifecycle, "_MCP_REAPER_RETRY_AT", None)
    monkeypatch.setattr(lifecycle, "random", SimpleNamespace(uniform=lambda *_: 0.01))
    barrier = threading.Barrier(16)

    def poll():
        barrier.wait()
        lifecycle.active_mcp_subprocess_count(owner)
    pollers = [threading.Thread(target=poll) for _ in range(16)]
    for thread in pollers:
        thread.start()
    for thread in pollers:
        thread.join(10)
    assert gate.attempts == 2 and len(gate.threads) == 1
    client.confirmed = True
    release.set()
    gate.threads[0].join(10)
    assert not lifecycle._PENDING_MCP_CLEANUP and lifecycle._MCP_REAPER_RUNNING is False

    def boom(start):
        raise MemoryError("controlled")
    other = _FakeTransportClient(owner, confirmed=False)
    other.start()
    monkeypatch.setattr(gate, "run", boom)
    with pytest.raises(MemoryError):
        mcp_client.stop_owned_mcp_client(other)
    assert lifecycle._MCP_REAPER_RUNNING is False and lifecycle._MCP_REAPER_RETRY_AT is not None
    assert other in lifecycle._PENDING_MCP_CLEANUP


# 类用途: 遍历即失败的全宿主存活登记，证明 /status 计数不再复制全宿主客户端集合。
class _UntouchableWeakSet(weakref.WeakSet):
    def __iter__(self):
        raise AssertionError("/status 计数不得遍历全宿主存活登记")


# 类用途: 遍历即失败的全宿主待回收登记。
class _UntouchableSet(set):
    def __iter__(self):
        raise AssertionError("/status 计数不得遍历全宿主待回收登记")


# LLM: H17D-08：5,000 owner × 2 个存活客户端（另含待回收客户端）规模下，计数只读本 owner 两个分桶，
#   不遍历全宿主登记，也只对本 owner 客户端调用 has_unreaped_process。
# 函数用途: 验证 /status 计数是 O(本 owner) 快照。
def test_status_count_reads_only_the_owner_buckets_at_5000_owners(lifecycle, monkeypatch):
    monkeypatch.setattr(lifecycle, "_MCP_REAPER_RUNNING", True)
    owners = [f"providers/feishu/users/ou_scale{index:05d}" for index in range(5000)]
    clients = {owner: [_FakeTransportClient(owner) for _ in range(2)] for owner in owners}
    for owned in clients.values():
        for client in owned:
            client.start()
    pending = {owner: _pending_client(owner) for owner in owners[::50]}
    assert len(lifecycle._LIVE_MCP_CLIENTS_BY_OWNER) == 5000
    monkeypatch.setattr(lifecycle, "_LIVE_MCP_CLIENTS", _UntouchableWeakSet())
    monkeypatch.setattr(lifecycle, "_PENDING_MCP_CLEANUP", _UntouchableSet(lifecycle._PENDING_MCP_CLEANUP))
    probed = []
    real = MCPStdioClient.has_unreaped_process

    def spy(self):
        probed.append(self)
        return real(self)
    monkeypatch.setattr(MCPStdioClient, "has_unreaped_process", spy)
    for owner in (owners[0], owners[1], owners[2500], owners[-1]):
        probed.clear()
        expected = clients[owner] + ([pending[owner]] if owner in pending else [])
        assert lifecycle.active_mcp_subprocess_count(owner) == len(expected)
        assert sorted(map(id, probed)) == sorted(map(id, expected))
    assert lifecycle.active_mcp_subprocess_count("providers/feishu/users/never-seen") == 0
    assert "providers/feishu/users/never-seen" not in lifecycle._LIVE_MCP_CLIENTS_BY_OWNER
    probed.clear()
    lifecycle._PENDING_MCP_CLEANUP.clear()
    lifecycle._PENDING_MCP_CLEANUP_BY_OWNER.clear()
    del clients, pending
    gc.collect()


# LLM: 5,000 个不同 owner 分 50 轮依次出现（模拟长期运行中的用户更替）：确认停止、未停止即被回收、待回收后被回收三种退场
#   都会删掉空桶，每轮结束两张分桶表都回到空，终结器登记不随历史 owner 累积；GC 记下的 owner 由 /status 或下一次客户端启动排空。
# 函数用途: 验证分桶在停止、GC 与回收后清理，长期运行零增长。
def test_owner_buckets_are_pruned_on_stop_gc_and_reap_without_growth(lifecycle, monkeypatch):
    monkeypatch.setattr(lifecycle, "_MCP_REAPER_RUNNING", True)
    monkeypatch.setattr(lifecycle, "random", SimpleNamespace(uniform=lambda *_: 0.0))
    gc.collect()
    finalizers = len(weakref.finalize._registry)
    for day in range(50):
        owners = [f"providers/feishu/users/ou_day{day:02d}_{index:03d}" for index in range(100)]
        dropped = []
        for owner in owners:
            stopped = _FakeTransportClient(owner)
            stopped.start()
            assert stopped.stop().confirmed
            assert owner not in lifecycle._LIVE_MCP_CLIENTS_BY_OWNER
            gone = _FakeTransportClient(owner)
            gone.start()
            dropped.append(weakref.ref(gone))
            reaped = _pending_client(owner)
            reaped.confirmed = True
            del gone
        assert len(lifecycle._PENDING_MCP_CLEANUP_BY_OWNER) == 100
        lifecycle._reap_pending_mcp_clients()
        monkeypatch.setattr(lifecycle, "_MCP_REAPER_RUNNING", True)
        assert lifecycle._PENDING_MCP_CLEANUP_BY_OWNER == {}
        del reaped, stopped
        gc.collect()
        assert all(ref() is None for ref in dropped)
        if day % 2:
            assert lifecycle.active_mcp_subprocess_count(owners[0]) == 0
        else:
            probe = _FakeTransportClient("local/main")
            probe.start()  # 没有任何 /status 时，客户端启动同样排空 GC 记下的 owner 并剪掉空桶
            assert list(lifecycle._LIVE_MCP_CLIENTS_BY_OWNER) == ["local/main"]
            assert probe.stop().confirmed
        assert lifecycle._LIVE_MCP_CLIENTS_BY_OWNER == {}
        assert len(lifecycle._LIVE_MCP_CLIENTS) == 0 and lifecycle._COLLECTED_MCP_OWNERS.empty()
    gc.collect()
    assert len(weakref.finalize._registry) <= finalizers + 5


# LLM: fork 子进程钩子必须换掉全部生命周期结构：父进程的客户端、分桶、待回收、回收标记、退避与（可能被别的线程持有的）锁都不能带进子进程。
# 函数用途: 验证 fork 复位覆盖新增的按 owner 索引与退避状态。
def test_fork_reset_replaces_every_lifecycle_structure(lifecycle, monkeypatch):
    names = ("_LIVE_MCP_CLIENTS", "_PENDING_MCP_CLEANUP", "_LIVE_MCP_CLIENTS_BY_OWNER", "_PENDING_MCP_CLEANUP_BY_OWNER",
             "_COLLECTED_MCP_OWNERS", "_EXIT_HOOK_LOCK")
    monkeypatch.setattr(lifecycle, "_MCP_REAPER_RUNNING", True)
    live = _FakeTransportClient("local/main")
    live.start()
    pending = _pending_client("local/main")
    lifecycle._COLLECTED_MCP_OWNERS.put("local/main")
    monkeypatch.setattr(lifecycle, "_MCP_REAPER_RETRY_AT", time.monotonic() + 60)
    before = {name: getattr(lifecycle, name) for name in names}
    held = before["_EXIT_HOOK_LOCK"]
    held.acquire()
    try:
        lifecycle._reset_mcp_lifecycle_after_fork()
    finally:
        held.release()
    for name in names:
        assert getattr(lifecycle, name) is not before[name]
    assert len(lifecycle._LIVE_MCP_CLIENTS) == 0 and not lifecycle._PENDING_MCP_CLEANUP
    assert lifecycle._LIVE_MCP_CLIENTS_BY_OWNER == {} and lifecycle._PENDING_MCP_CLEANUP_BY_OWNER == {}
    assert lifecycle._COLLECTED_MCP_OWNERS.empty() and not lifecycle._EXIT_HOOK_LOCK.locked()
    assert lifecycle._MCP_REAPER_RUNNING is False and lifecycle._MCP_REAPER_RETRY_AT is None
    assert lifecycle.active_mcp_subprocess_count("local/main") == 0
    assert live in before["_LIVE_MCP_CLIENTS"] and pending in before["_PENDING_MCP_CLEANUP"]


# LLM: 3.14t（PYTHON_GIL=0）下 16 个线程并发启动 / 计数 / 停止 / 丢弃客户端，另有计数线程与 GC 交错：无异常，计数始终覆盖本线程的
#   在运行客户端，全部结束后分桶表为空。GIL 构建上同样运行，只是并发度较低。
# 函数用途: 验证按 owner 分桶在自由线程下的并发一致性。
def test_concurrent_lifecycle_and_status_keep_owner_index_consistent(lifecycle, monkeypatch):
    monkeypatch.setattr(lifecycle, "_MCP_REAPER_RUNNING", True)
    owners = [f"providers/feishu/users/ou_mt{index:03d}" for index in range(64)]
    errors = []
    stop = threading.Event()
    barrier = threading.Barrier(17)

    def worker(index):
        try:
            barrier.wait()
            for step in range(150):
                owner = owners[(index * 7 + step) % len(owners)]
                client = _FakeTransportClient(owner)
                client.start()
                assert lifecycle.active_mcp_subprocess_count(owner) >= 1
                if step % 3:
                    assert client.stop().confirmed
                if step % 40 == 0:
                    gc.collect()
        except BaseException as exc:  # noqa: BLE001 汇总到主线程断言
            errors.append(exc)

    def poller():
        try:
            barrier.wait()
            while not stop.is_set():
                for owner in owners[::5]:
                    assert lifecycle.active_mcp_subprocess_count(owner) >= 0
        except BaseException as exc:  # noqa: BLE001 汇总到主线程断言
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(16)]
    status = threading.Thread(target=poller)
    for thread in (*threads, status):
        thread.start()
    for thread in threads:
        thread.join(60)
    stop.set()
    status.join(60)
    assert not errors, errors[:3]
    gc.collect()
    assert all(lifecycle.active_mcp_subprocess_count(owner) == 0 for owner in owners)
    assert lifecycle._LIVE_MCP_CLIENTS_BY_OWNER == {} and lifecycle._PENDING_MCP_CLEANUP_BY_OWNER == {}
