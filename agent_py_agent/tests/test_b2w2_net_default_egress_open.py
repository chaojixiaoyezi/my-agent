# LLM: 用户决策 2：未声明 network.egress（source=default）的 owner 缺省 open；普通 owner 的 open 必须仍下发出站记录，
#   命令沙箱经真实出站代理路由、宿主工具与 netns 规划同样拒绝云 metadata 与本机 Gateway 端口；显式收窄与子代理封顶不变。
#   地址一律由网络闸常量运行时构造，不写字面私网/回环地址；Gateway 端口用本测试自己占住的临时端口，不连宿主上的真实服务。
# 模块用途: 守卫缺省 open、永久基线在各执行面的落实、显式收窄权威与既有权限文件不改写。
from __future__ import annotations

import base64
import ipaddress
import json
import socket
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.tool_runtime_ledger import _attach_owner_network_scope
from agent_py_agent.agent.attempt import egress_broker
from agent_py_agent.agent.attempt.netns_egress import allocate_netns_topology, plan_netns_egress
from agent_py_agent.agent.contracts.gates.network_safety import (
    PERMANENT_BLOCKED_HOSTS,
    PERMANENT_BLOCKED_NETWORKS,
    PERMANENT_LOOPBACK_NETWORKS,
    NetworkEgressPolicy,
    NetworkSafetyFacts,
    cap_network_egress,
    evaluate_network_safety_gate,
    resolve_network_egress_policy,
)
from agent_py_agent.agent.tooling import web_search
from agent_py_agent.agent.tooling.registry_invoke import (
    _boundary_network_egress,
    _sandbox_network_egress_record,
)
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_policy import (
    read_owner_network_authority,
    resolve_effective_owner_policy,
)
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)

_META_HOST = sorted(PERMANENT_BLOCKED_HOSTS)[0]
_META_NETWORK = next(network for network in PERMANENT_BLOCKED_NETWORKS if network.version == 4)
_META_IP = str(_META_NETWORK[1])
_LOOPBACK = str(PERMANENT_LOOPBACK_NETWORKS[0][1])
# 运行时由整数构造的公网地址（不写字面地址）。
_PUBLIC_IP = str(ipaddress.ip_address((93 << 24) | (184 << 16) | (216 << 8) | 34))
_KINDS = {
    "external_user": lambda: OwnerIdentity.provider_user("feishu", "ou_b2w2_net"),
    "external_group": lambda: OwnerIdentity.provider_group("feishu", "oc_b2w2_net"),
    "local_user": lambda: OwnerIdentity.local_user("b2w2net"),
}


@pytest.fixture
def home(tmp_path):
    return ensure_my_agent_home(tmp_path / "home")


@pytest.fixture
def gateway_port():
    # 占住一个临时端口当作“本机 Gateway 绑定端口”：拒绝发生在连接之前，端口上没有任何服务。
    with socket.socket() as held:
        held.bind((_LOOPBACK, 0))
        yield held.getsockname()[1]


# 函数用途: 建一个 owner 并把 permissions.json 的 network 块改成给定值，返回其 HomePaths。
def _owner(home, identity, network):
    owner = ensure_owner_home(home.root, identity)
    paths = home_paths_with_owner(home, owner)
    document = json.loads(paths.owner_permissions_json.read_text(encoding="utf-8"))
    document["network"] = network
    paths.owner_permissions_json.write_text(json.dumps(document), encoding="utf-8")
    return paths


# 函数用途: 构造工具入口使用的最小 Agent 宿主（owner 路径、创建期策略与宿主配置）。
def _agent(paths):
    return SimpleNamespace(home_paths=paths, owner_policy=resolve_effective_owner_policy(paths),
                           config=SimpleNamespace(allowed_private_hosts=[]))


# 函数用途: 按工具入口的同一路径给一次模型命令生成 boundary 出站记录。
def _shell_boundary(paths):
    boundary: dict = {}
    _attach_owner_network_scope(boundary, _agent(paths))
    return boundary


# 函数用途: 经出站代理路由发一次 CONNECT，返回状态码与 X-My-Agent-Egress 原因码。
def _connect_through(route, host, port):
    auth = base64.b64encode(f"egress:{route.token}".encode())
    with socket.create_connection((_LOOPBACK, route.port), timeout=5) as client:
        client.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n".encode()
                       + b"Proxy-Authorization: Basic " + auth + b"\r\n\r\n")
        with client.makefile("rb") as response:
            status = int(response.readline().split()[1])
            code = ""
            while (line := response.readline()) not in (b"\r\n", b""):
                name, _, value = line.decode("latin-1").partition(":")
                if name.strip().lower() == "x-my-agent-egress":
                    code = value.strip()
    return status, code


def test_omitted_egress_is_open_for_every_owner_and_explicit_blocks_keep_their_rule():
    for local_admin in (True, False):
        assert resolve_network_egress_policy(None, local_admin=local_admin) == NetworkEgressPolicy("open", source="default")
    assert resolve_network_egress_policy({"allow": []}, local_admin=False).mode == "allowlist"
    assert resolve_network_egress_policy({"deny": []}, local_admin=False).mode == "allowlist"
    assert resolve_network_egress_policy({"deny": []}, local_admin=True).mode == "open"
    for mode in ("public_only", "allowlist", "open"):
        explicit = resolve_network_egress_policy({"mode": mode}, local_admin=False)
        assert (explicit.mode, explicit.source) == (mode, "explicit")


def test_subagent_cap_keeps_child_narrowing_under_open_default_parent():
    parent = resolve_network_egress_policy(None, local_admin=False)
    assert parent == NetworkEgressPolicy("open", source="default")
    child = NetworkEgressPolicy("public_only", source="explicit")
    assert cap_network_egress(child, parent).mode == "public_only"
    assert cap_network_egress(parent, child).mode == "public_only"
    assert cap_network_egress(parent, NetworkEgressPolicy("allowlist", allow=("api.example.com:443",))).mode == "allowlist"


@pytest.mark.parametrize("kind", sorted(_KINDS))
def test_omitted_egress_shell_plan_routes_through_proxy_and_refuses_permanent_targets(home, gateway_port, kind):
    paths = _owner(home, _KINDS[kind](), {"enabled": True})
    policy, code = read_owner_network_authority(home.root, paths.owner_id)
    assert code == "" and policy == NetworkEgressPolicy("open", source="default")
    record = _sandbox_network_egress_record(_shell_boundary(paths))
    assert record is not None and record["mode"] == "open" and record["owner_id"] == paths.owner_id
    broker = egress_broker.EgressBroker(gateway_endpoint=lambda: ((gateway_port,), "known"))
    try:
        plan = egress_broker.plan_sandbox_egress(record, network_access=True, platform_name="Darwin", broker=broker)
        assert plan.network_access and plan.route is not None and plan.route.mode == "open"
        assert _connect_through(plan.route, _META_HOST, 80) == (403, "EGRESS_METADATA_BLOCKED")
        assert _connect_through(plan.route, _META_IP, 80) == (403, "EGRESS_METADATA_BLOCKED")
        assert _connect_through(plan.route, _LOOPBACK, gateway_port) == (403, "EGRESS_GATEWAY_PORT_BLOCKED")
    finally:
        broker.close()


def test_local_admin_omitted_egress_keeps_the_plain_plan(home):
    admin = home_paths_with_owner(home, ensure_owner_home(home.root))
    boundary = _shell_boundary(admin)
    assert "network_egress" not in boundary and boundary.get("network_access_mode") != "disabled"
    plan = egress_broker.plan_sandbox_egress(_sandbox_network_egress_record(boundary), network_access=True,
                                             platform_name="Darwin")
    assert plan.network_access and plan.route is None


def test_host_tools_refuse_permanent_targets_for_open_default_owner(home, gateway_port):
    paths = _owner(home, _KINDS["external_group"](), {"enabled": True})
    policy = _boundary_network_egress(_shell_boundary(paths))
    assert policy is not None and (policy.mode, policy.source) == ("open", "default")

    def facts(url, resolved):
        return NetworkSafetyFacts(url=url, resolver=lambda _host: resolved, egress_policy=policy,
                                  gateway_ports=(gateway_port,), gateway_port_state="known",
                                  local_address_probe=lambda _ip: True)

    assert not evaluate_network_safety_gate(facts(f"http://{_META_HOST}/", [])).allowed
    assert not evaluate_network_safety_gate(facts(f"http://{_META_IP}/", [_META_IP])).allowed
    gateway = evaluate_network_safety_gate(facts(f"http://{_LOOPBACK}:{gateway_port}/", [_LOOPBACK]))
    assert not gateway.allowed


def test_web_search_uses_checked_transport_for_open_owner_layer(monkeypatch):
    policy = NetworkEgressPolicy("open", source="default")

    class _OwnTransport:
        name = "own-transport"

    denied = web_search._provider_egress_denial(_OwnTransport(), policy)
    assert denied is not None and denied["error"] == "EGRESS_TRANSPORT_UNCHECKED"

    class _Metadata:
        name = "metadata-endpoint"
        checked_transport = True
        endpoint = (_META_HOST, 80)

    assert web_search._provider_egress_denial(_Metadata(), policy)["error"] == "EGRESS_METADATA_BLOCKED"
    scopes = []

    class _Checked:
        name = "checked"
        checked_transport = True
        endpoint = ("search.example.com", 443)

        def search(self, query, limit):
            scopes.append(web_search._SEARCH_EGRESS_SCOPE.get())
            return []

    monkeypatch.setattr(web_search, "_default_network_resolver", lambda _host: [_PUBLIC_IP])
    web_search._search_with_providers([_Checked()], "q", 3, egress_policy=policy)
    assert len(scopes) == 1 and scopes[0] is not None and scopes[0].egress_policy == policy


def test_netns_plan_for_open_default_owner_keeps_permanent_drops(home, gateway_port):
    paths = _owner(home, _KINDS["local_user"](), {"enabled": True})
    record = _sandbox_network_egress_record(_shell_boundary(paths))
    assert record is not None and record["mode"] == "open"
    plan = plan_netns_egress(record, gateway_ports=(gateway_port,),
                             topology=allocate_netns_topology(slot_index=5, token="b2w2net5"))
    assert plan.network_access and plan.mode == "open"
    text = plan.netns_nftables_policy
    assert f"ip daddr {_META_NETWORK}" in text and "EGRESS_METADATA_BLOCKED" in text
    assert str(gateway_port) in text and "EGRESS_GATEWAY_PORT_BLOCKED" in text


def test_explicit_narrowing_stays_authoritative_and_stored_files_are_never_rewritten(home):
    from agent_py_agent.agent.gateway_parts.network_egress_admin import (
        get_owner_network,
        update_owner_network,
    )

    narrowed = _owner(home, _KINDS["external_user"](), {"enabled": True, "egress": {"mode": "public_only"}})
    policy, _ = read_owner_network_authority(home.root, narrowed.owner_id)
    assert (policy.mode, policy.source) == ("public_only", "explicit")
    listed = _owner(home, _KINDS["local_user"](), {"enabled": True, "egress": {"allow": ["api.example.com:443"]}})
    assert read_owner_network_authority(home.root, listed.owner_id)[0].mode == "allowlist"
    group = _owner(home, _KINDS["external_group"](), {"enabled": True})
    before = group.owner_permissions_json.read_bytes()
    assert read_owner_network_authority(home.root, group.owner_id)[0].mode == "open"
    assert resolve_effective_owner_policy(group).network_egress.mode == "open"
    assert group.owner_permissions_json.read_bytes() == before
    view = get_owner_network(home.root, group.owner_id)
    reply = update_owner_network(home.root, {"owner_id": group.owner_id, "expected_sha256": view["permissions_sha256"],
                                             "enabled": True, "egress": {"mode": "public_only", "allow": []}},
                                 actor_owner_id="local/main")
    assert reply["effect_outcome"] == "committed"
    policy, _ = read_owner_network_authority(home.root, group.owner_id)
    assert (policy.mode, policy.source) == ("public_only", "explicit")
    assert _sandbox_network_egress_record(_shell_boundary(group))["mode"] == "public_only"
