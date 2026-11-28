"""LLM: 三方复审 H08 / H09 / Neon P0-2 回归（纯策略代数，不联网、不解析真实 DNS）。

- H08：父子/创建期封顶时 allow 逐对求精确交集（地址维与端口维分别求交），双方分别允许的服务不能因“没有一条原规则被
  完整覆盖”而消失；结果必须是双方可达集合的子集，任一侧单独拒绝的目标仍拒绝。
- H09：owner 单份文档仍限 512 条；宿主由合法文档封顶得到的有效快照（deny 并集可超过 512）必须能原样回读，不能被
  当成损坏而关网。
- Neon P0-2：带 owner 出站策略时非法/越界 URL 端口返回 NETWORK_PORT_INVALID，而不是抛出 ValueError。
"""

from __future__ import annotations

import itertools

import pytest

from agent_py_agent.agent.contracts.gates.network_safety import (
    NetworkEgressInvalid,
    NetworkEgressPolicy,
    NetworkSafetyFacts,
    NetworkSafetySettings,
    cap_network_egress,
    egress_decision,
    evaluate_network_safety_gate,
    validate_network_egress,
)
from agent_py_agent.agent.subagents.effective_permissions import _child_network_egress

_PUBLIC = {"units.lab.example.com": ("93.184.216.10",), "api.example.com": ("93.184.216.11",),
           "lab.example.com": ("93.184.216.12",), "other.org": ("93.184.216.13",),
           "x.lab.example.com": ("93.184.216.14",)}


def _resolve(host):
    return _PUBLIC.get(host, ("93.184.216.99",))


def _allowlist(*allow):
    return NetworkEgressPolicy("allowlist", allow=tuple(allow), source="explicit")


def _allowed(policy, host, port):
    return egress_decision(host, port, policy, resolver=_resolve).allowed


@pytest.mark.parametrize("left,right,expected", [
    (("*.lab.example.com",), ("*.example.com:443",), ("*.lab.example.com:443",)),
    (("api.example.com",), ("*.example.com:8443",), ("api.example.com:8443",)),
    (("10.0.0.0/8:5432",), ("10.1.2.0/24",), ("10.1.2.0/24:5432",)),
    (("2001:db8::/32",), ("[2001:db8:1::/48]:443",), ("[2001:db8:1::/48]:443",)),
    (("*.example.com:443",), ("*.example.com:80",), ()),
    (("*.example.com",), ("*.example.org",), ()),
    (("api.example.com",), ("93.184.216.11",), ()),  # 主机名与 IP 规则不同维：保守舍弃
])
def test_allow_intersection_is_exact_in_both_operand_orders(left, right, expected):
    for child, parent in ((left, right), (right, left)):
        capped = cap_network_egress(_allowlist(*child), _allowlist(*parent))
        assert capped.mode == "allowlist"
        assert capped.allow == expected


def test_capped_policy_is_exactly_the_intersection_of_both_reachable_sets():
    left = _allowlist("*.lab.example.com", "api.example.com", "10.0.0.0/8:5432")
    right = _allowlist("*.example.com:443", "10.1.2.0/24", "other.org:443")
    capped = cap_network_egress(left, right)
    hosts = ("units.lab.example.com", "x.lab.example.com", "lab.example.com", "api.example.com", "other.org",
             "10.1.2.7", "10.9.9.9")
    for host, port in itertools.product(hosts, (443, 80, 5432)):
        both = _allowed(left, host, port) and _allowed(right, host, port)
        assert _allowed(capped, host, port) == both, (host, port, capped.allow)
    assert _allowed(capped, "units.lab.example.com", 443)
    assert not _allowed(capped, "units.lab.example.com", 80)


def test_self_intersection_and_redundant_results_are_stable():
    policy = _allowlist("*.example.com", "*.lab.example.com:443", "api.example.com")
    assert cap_network_egress(policy, policy).allow == policy.allow
    narrower = _allowlist("*.example.com:443", "api.example.com")
    capped = cap_network_egress(policy, narrower)
    # api.example.com:443 被 *.example.com:443 覆盖、api.example.com 与 *.example.com 的交集就是 api.example.com 本身。
    assert capped.allow == ("*.example.com:443", "api.example.com")
    assert NetworkEgressPolicy.from_record(capped.to_record()) == capped


def test_mixed_mode_and_open_side_keep_documented_conservative_rules():
    public = NetworkEgressPolicy("public_only", source="default")
    assert cap_network_egress(_allowlist("api.example.com"), public).allow == ()
    assert cap_network_egress(_allowlist("api.example.com"), public).mode == "allowlist"
    open_policy = NetworkEgressPolicy("open")
    assert cap_network_egress(_allowlist("api.example.com"), open_policy).allow == ("api.example.com",)
    denied = cap_network_egress(NetworkEgressPolicy("public_only", deny=("a.example",)),
                                NetworkEgressPolicy("public_only", deny=("b.example",), denied_ports=(25,)))
    assert denied.deny == ("a.example", "b.example") and denied.denied_ports == (25,)


def test_effective_snapshot_with_more_than_one_document_of_denials_round_trips():
    first = validate_network_egress({"deny": [f"h{index}.example.com" for index in range(300)]})
    second = validate_network_egress({"deny": [f"g{index}.example.com" for index in range(300)]})
    left = NetworkEgressPolicy("public_only", deny=first["deny"], source="explicit")
    right = NetworkEgressPolicy("public_only", deny=second["deny"], source="explicit")
    capped = cap_network_egress(left, right)
    assert len(capped.deny) == 600
    restored = NetworkEgressPolicy.from_record(capped.to_record())
    assert restored is not None and restored.deny == capped.deny and restored.mode == "public_only"
    # 子代理快照路径同样回读：不能冻结成全拒绝的 invalid 快照。
    snapshot = _child_network_egress(capped.to_record(), {"network_egress": left.to_record()})
    assert snapshot is not None and snapshot["mode"] == "public_only" and snapshot.get("source") != "invalid"
    assert len(snapshot["deny"]) == 600
    assert not egress_decision("h7.example.com", 443, restored, resolver=_resolve).allowed


def test_owner_document_limit_and_strict_snapshot_validation_are_kept():
    with pytest.raises(NetworkEgressInvalid):
        validate_network_egress({"deny": [f"x{index}.example.com" for index in range(513)]})
    assert NetworkEgressPolicy.from_record({"mode": "allowlist", "allow": ["169.254.169.254"]}) is None
    assert NetworkEgressPolicy.from_record({"mode": "allowlist", "allow": ["bad host"]}) is None
    assert NetworkEgressPolicy.from_record({"mode": "wide", "allow": []}) is None
    # source 不是授权依据：自称 parent_capped 的坏记录同样拒绝。
    assert NetworkEgressPolicy.from_record({"mode": "allowlist", "allow": ["/bad"], "source": "parent_capped"}) is None


@pytest.mark.parametrize("url", ["http://example.com:99999/", "http://example.com:abc/", "https://example.com:-1/"])
def test_invalid_url_port_with_owner_policy_is_a_structured_denial(url):
    facts = NetworkSafetyFacts(url=url, resolver=lambda _host: ("93.184.216.34",),
                               egress_policy=NetworkEgressPolicy("public_only"))
    decision = evaluate_network_safety_gate(facts)
    assert not decision.allowed and decision.finding_codes[0] == "NETWORK_PORT_INVALID"
    from agent_py_agent.agent.tooling.web import _network_safety_error

    outcome = _network_safety_error("web_fetch", url, lambda _host: ("93.184.216.34",),
                                    NetworkSafetySettings(egress_policy=NetworkEgressPolicy("public_only")))
    assert outcome is not None and outcome.reported_error_code == "NETWORK_PORT_INVALID"
    assert outcome.error_code == "TOOL_INVALID_ARGUMENTS"
