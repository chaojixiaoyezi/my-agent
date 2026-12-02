"""PROD-1：升级前已有 owner（permissions.json 未写 network.egress）在非 netns 生产路径上的出站兼容。

- source 由 network.egress 是否存在决定：生产形状 network.enabled=true 且无 egress → 普通 owner 与宿主管理员均为
  open/default（用户决策 2）；宿主白名单一致性按显式 public_only owner 验证。
- 宿主 allowed_private_hosts 对 default owner 生效：宿主抓取闸、L1 出站代理判定与 L2 netns 规划三处结论一致；
  显式 allowlist owner 仍被拦，显式 open 放行，管理员缺省 open。
- 拒绝文案点名宿主配置 allowed_private_hosts，并提示按 owner 配置时必须保留 mode=public_only。
- 迁移助手：dry-run 只对 default owner 给建议；apply 走摘要 CAS，显式 owner 与读取后被改过的 owner 不被改写。
私网地址按既有约定不写字面值：主机名条目 + 运行时由整数构造的地址。
"""

import ipaddress
import json

import pytest

from agent_py_agent.agent.attempt.netns_egress import (
    allocate_netns_topology,
    plan_netns_egress,
    probe_netns_egress_readiness,
)
from agent_py_agent.agent.contracts.gates.network_safety import (
    NetworkEgressPolicy,
    NetworkSafetyFacts,
    egress_decision,
    evaluate_network_safety_gate,
)
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_policy import (
    owner_egress_record,
    read_owner_network_authority,
)
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)

_HOST = "intranet.example.test"
_OTHER = "other-intranet.example.test"
# 运行时构造的 RFC 1918 段内地址（不写字面私网地址）。
_PRIVATE_IP = str(ipaddress.ip_address((10 << 24) | (7 << 16) | (5 << 8) | 4))
_PRIVATE_OTHER = str(ipaddress.ip_address((10 << 24) | (7 << 16) | (5 << 8) | 9))


def _resolver(host):
    return {_HOST: [_PRIVATE_IP], _OTHER: [_PRIVATE_OTHER]}.get(host, [])


def _owner(root, identity, *, network):
    owner = ensure_owner_home(root.root, identity)
    paths = home_paths_with_owner(root, owner)
    document = json.loads(paths.owner_permissions_json.read_text(encoding="utf-8"))
    document["network"] = network
    paths.owner_permissions_json.write_text(json.dumps(document), encoding="utf-8")
    return paths


@pytest.fixture
def home(tmp_path):
    return ensure_my_agent_home(tmp_path / "home")


def _agent(paths, hosts):
    class _Config:
        allowed_private_hosts = list(hosts)

    class _Agent:
        home_paths = paths
        config = _Config()

    return _Agent()


def _l1_decision(paths, policy, host, hosts):
    record = owner_egress_record(_agent(paths, hosts), policy)
    grants = tuple(record["private_grants"]) if record else ()
    return egress_decision(host, 443, NetworkEgressPolicy.from_record(record) if record else policy,
                           resolver=_resolver, allowed_private_hosts=grants)


def _web_gate(policy, host, hosts):
    return evaluate_network_safety_gate(NetworkSafetyFacts(
        url=f"https://{host}/status", resolver=_resolver, allowed_private_hosts=tuple(hosts), egress_policy=policy))


def _netns_accepts(policy, host, ip, hosts):
    plan = plan_netns_egress(policy, private_grants=tuple(hosts), resolved_ips_by_host={_HOST: (_PRIVATE_IP,)},
                             resolver=_resolver, topology=allocate_netns_topology(slot_index=3, token="b2up0003"))
    accept = f"ip daddr {ip}/32 counter accept"
    drop = f"ip daddr {ipaddress.ip_network(f'{ip}/8', strict=False)} counter drop"
    text = plan.netns_nftables_policy
    if accept not in text:
        return False
    return drop not in text or text.index(accept) < text.index(drop)


def test_production_shaped_permissions_yield_default_source(home):
    group = _owner(home, OwnerIdentity.provider_group("feishu", "b2-group"), network={"enabled": True})
    policy, code = read_owner_network_authority(home.root, group.owner_id)
    assert code == "" and policy == NetworkEgressPolicy(mode="open", source="default")
    admin, code = read_owner_network_authority(home.root, "local/main")
    assert code == "" and admin.mode == "open" and admin.source == "default"


def test_default_owner_honours_host_allowlist_on_every_non_netns_path(home):
    # 缺省已是 open（用户决策 2）；宿主白名单三处一致性按显式 public_only owner 验证。
    group = _owner(home, OwnerIdentity.provider_group("feishu", "b2-group"),
                   network={"enabled": True, "egress": {"mode": "public_only"}})
    policy, _ = read_owner_network_authority(home.root, group.owner_id)
    hosts = [_HOST]
    assert _web_gate(policy, _HOST, hosts).allowed
    assert _l1_decision(group, policy, _HOST, hosts).code == "EGRESS_ALLOWED"
    assert _netns_accepts(policy, _HOST, _PRIVATE_IP, hosts)
    # 未授权的内网目标：三条路径同样拒绝（非 netns 与 netns 判定一致）。
    assert not _web_gate(policy, _OTHER, hosts).allowed
    assert _l1_decision(group, policy, _OTHER, hosts).code == "EGRESS_PRIVATE_BLOCKED"
    assert not _netns_accepts(policy, _OTHER, _PRIVATE_OTHER, hosts)
    # 宿主未配置白名单时 default owner 仍被拦（不凭空放宽）。
    assert _l1_decision(group, policy, _HOST, []).code == "EGRESS_PRIVATE_BLOCKED"


def test_explicit_policies_and_admin_are_not_widened(home):
    hosts = [_HOST]
    restricted = _owner(home, OwnerIdentity.provider_user("feishu", "b2-restricted"),
                        network={"enabled": True, "egress": {"mode": "allowlist", "allow": ["api.example.com:443"]}})
    policy, _ = read_owner_network_authority(home.root, restricted.owner_id)
    assert policy.source == "explicit" and policy.mode == "allowlist"
    assert _web_gate(policy, _HOST, hosts).findings[0].code == "EGRESS_NOT_ALLOWLISTED"
    assert _l1_decision(restricted, policy, _HOST, hosts).code == "EGRESS_NOT_ALLOWLISTED"
    assert not _netns_accepts(policy, _HOST, _PRIVATE_IP, hosts)
    opened = _owner(home, OwnerIdentity.provider_user("feishu", "b2-open"),
                    network={"enabled": True, "egress": {"mode": "open"}})
    policy, _ = read_owner_network_authority(home.root, opened.owner_id)
    assert policy.source == "explicit" and _l1_decision(opened, policy, _HOST, []).allowed
    admin, _ = read_owner_network_authority(home.root, "local/main")
    assert admin.mode == "open" and egress_decision(_HOST, 443, admin, resolver=_resolver).allowed


def test_non_netns_host_without_cap_net_admin_is_reported_not_raised():
    readiness = probe_netns_egress_readiness(platform_name="Linux", ip_path="/usr/sbin/ip", nft_path="/usr/sbin/nft",
                                             euid=1000, cap_eff_hex="0000000000000000")
    assert not readiness.ready and readiness.code == "NETNS_CAP_NET_ADMIN_REQUIRED"


def test_private_block_message_names_host_allowlist_and_keeps_public_only():
    decision = egress_decision(_HOST, 8443, NetworkEgressPolicy(mode="public_only", source="default"),
                               resolver=_resolver)
    assert decision.code == "EGRESS_PRIVATE_BLOCKED"
    text = decision.message()
    assert "agent_config.yaml" in text and "allowed_private_hosts" in text and f'"{_HOST}"' in text
    assert '"mode": "public_only"' in text and f'"{_HOST}:8443"' in text and "network.egress.allow" in text


def test_web_search_precheck_and_hops_honour_the_deployment_allowlist(monkeypatch):
    from agent_py_agent.agent.contracts.gates.network_safety import NetworkSafetySettings
    from agent_py_agent.agent.tooling import web_search

    monkeypatch.setattr(web_search, "_default_network_resolver", _resolver)

    class _IntranetProvider:
        name = "intranet-search"
        checked_transport = True
        endpoint = (_HOST, 443)

    default = NetworkEgressPolicy(mode="public_only", source="default")
    hosts = (_HOST,)
    assert web_search._provider_egress_denial(_IntranetProvider(), default, hosts) is None
    assert web_search._provider_egress_denial(_IntranetProvider(), default)["error"] == "EGRESS_PRIVATE_BLOCKED"
    restricted = NetworkEgressPolicy(mode="allowlist", allow=("api.example.com:443",), source="explicit")
    assert web_search._provider_egress_denial(_IntranetProvider(), restricted, hosts)["error"] == "EGRESS_NOT_ALLOWLISTED"
    url = f"https://{_HOST}/search?q=status"
    pinned = web_search._search_pin(url, NetworkSafetySettings(egress_policy=default, allowed_private_hosts=hosts), {})
    assert pinned.error is None and pinned.ip == _PRIVATE_IP
    assert web_search._search_pin(url, NetworkSafetySettings(egress_policy=default), {}).error is not None
    # 与 web_fetch 同一合同：部署名单实时读取，撤权立即生效；逐调用热注入的授权独立合并。
    live = [_HOST]
    tool = web_search.WebSearchTool(timeout=1, allowed_private_hosts=lambda: list(live))
    assert tool.allowed_private_hosts == hosts
    tool.allowed_private_hosts = (_OTHER,)
    assert tool.allowed_private_hosts == (_HOST, _OTHER)
    live.clear()
    assert tool.allowed_private_hosts == (_OTHER,)


def test_migration_dry_run_then_apply_uses_cas_and_skips_explicit(home):
    from agent_py_agent.agent.gateway_parts.network_egress_admin import (
        apply_default_egress_migration,
        get_owner_network,
        plan_default_egress_migration,
    )

    group = _owner(home, OwnerIdentity.provider_group("feishu", "b2-group"), network={"enabled": True})
    moved = _owner(home, OwnerIdentity.provider_user("feishu", "b2-moved"), network={"enabled": True})
    explicit = _owner(home, OwnerIdentity.provider_user("feishu", "b2-explicit"),
                      network={"enabled": True, "egress": {"mode": "allowlist", "allow": ["api.example.com:443"]}})
    explicit_bytes = explicit.owner_permissions_json.read_bytes()
    report = plan_default_egress_migration(home.root, allow=[_HOST], limit=50)
    actions = {row["owner_id"]: row["action"] for row in report["entries"]}
    assert actions["local/main"] == "skip_admin"
    assert actions[explicit.owner_id] == "skip_explicit"
    assert actions[group.owner_id] == actions[moved.owner_id] == "propose"
    # dry-run 不写任何文件。
    assert explicit.owner_permissions_json.read_bytes() == explicit_bytes
    assert read_owner_network_authority(home.root, group.owner_id)[0].source == "default"
    updates = [row["update"] for row in report["entries"] if row["action"] == "propose"]
    # dry-run 之后被改过的 owner：CAS 冲突，如实报告，不覆盖。
    document = json.loads(moved.owner_permissions_json.read_text(encoding="utf-8"))
    document["network"] = {"enabled": True, "egress": {"mode": "allowlist", "allow": ["api.example.com:443"]}}
    moved.owner_permissions_json.write_text(json.dumps(document), encoding="utf-8")
    widened = {**next(row for row in updates if row["owner_id"] == group.owner_id), "egress": {"mode": "open"}}
    result = apply_default_egress_migration(home.root, [*updates, widened], actor_owner_id="local/main")
    by_owner = {}
    for row in result["results"]:
        by_owner.setdefault(row["owner_id"], []).append(row)
    assert by_owner[group.owner_id][0]["effect_outcome"] == "committed"
    assert by_owner[group.owner_id][0]["source"] == "explicit"
    assert by_owner[group.owner_id][1]["status"] == 422
    assert by_owner[moved.owner_id][0]["status"] == 409
    policy, _ = read_owner_network_authority(home.root, group.owner_id)
    assert policy.mode == "public_only" and policy.allow == (_HOST,)
    assert read_owner_network_authority(home.root, moved.owner_id)[0].mode == "allowlist"
    assert explicit.owner_permissions_json.read_bytes() == explicit_bytes
    assert get_owner_network(home.root, group.owner_id)["source"] == "explicit"


# LLM: 真实 Registry 装配必须把部署私网授权同时交给 web_search 与 web_fetch；只给 web_fetch 时检索预检仍按空集合拒绝。
# 函数用途: 覆盖 Registry bootstrap 把同一份私网授权（静态元组或实时回调）交给两个网络工具。
def test_registry_bootstrap_hands_private_allowlist_to_web_search(tmp_path):
    from agent_py_agent.agent.tooling.registry import ToolRegistry, ToolRegistryParams

    hosts = ("git.corp.local", "*.corp.local")
    common = dict(workspace_root=tmp_path, max_chars=1000, max_entries=10, max_matches=10, web_max_chars=1000,
                  http_timeout=5, catalog_limit=30, retrieval_limit=10, vector_search_enabled=False)
    tools = ToolRegistry(ToolRegistryParams(**common, allowed_private_hosts=hosts)).tools
    assert tools["web_search"].allowed_private_hosts == tools["web_fetch"].allowed_private_hosts == hosts
    live = ["git.corp.local"]
    tools = ToolRegistry(ToolRegistryParams(**common, allowed_private_hosts_provider=lambda: tuple(live))).tools
    live.append("*.corp.local")  # 实时回调：装配之后的改动无需重建工具
    assert tools["web_search"].allowed_private_hosts == hosts
