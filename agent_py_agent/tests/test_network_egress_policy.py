"""Layer 3 owner 出站策略（Option B）：校验、身份默认、父子封顶、统一判定与宿主网络闸接入。

覆盖：
- permissions.v1 network.egress 严格校验（host / *.suffix / IP / CIDR / IP:PORT / host:port，坏值整份关网）；
- Option B 默认：本机管理员 local/main 缺省 open（旧行为），其它 owner 缺省 public_only；显式 mode/allow 优先；
- 父子封顶：更严模式胜出、allow 取交集、deny 与 denied_ports 取并集；
- egress_decision：永久 metadata / Gateway 端口、端口粒度、IPv4 映射 IPv6、整组解析结果、主机名不能放行回环；
- 宿主网络闸：未给策略时逐字节保持原判定；给策略时 owner allow 并入私网授权、拒绝带原因码与下一步。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.contracts.gates.network_safety import (
    NetworkEgressInvalid,
    NetworkEgressPolicy,
    NetworkSafetyFacts,
    cap_network_egress,
    egress_decision,
    evaluate_network_safety_gate,
    resolve_network_egress_policy,
    validate_network_egress,
)
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_policy import (
    owner_egress_record,
    owner_network_scope,
    resolve_effective_owner_policy,
)
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)


def _resolver(table):
    def resolve(host):
        if host not in table:
            raise OSError("nxdomain")
        return table[host]
    return resolve


def _policy(mode="allowlist", allow=(), deny=(), denied_ports=()):
    return NetworkEgressPolicy(mode, tuple(allow), tuple(deny), tuple(denied_ports), "explicit")


# ----------------------------------------------------------------- 校验


@pytest.mark.parametrize("entry", ["example.com", "*.example.com", "93.184.216.34", "10.0.0.0/8", "10.1.2.3:5432",
                                   "db.internal:5432", "[2001:db8::1]:443", "2001:db8::/32", "localhost:6379"])
def test_valid_entry_forms_are_accepted(entry):
    normalized = validate_network_egress({"allow": [entry]})
    assert normalized["mode"] == "allowlist"  # allow 非空且缺 mode 即 allowlist
    assert len(normalized["allow"]) == 1


@pytest.mark.parametrize("value", [
    {"mode": "everything"},
    {"allow": "example.com"},
    {"allow": [1]},
    {"allow": ["http://example.com"]},
    {"allow": ["exa mple.com"]},
    {"allow": ["10.1"]},                 # 含糊的数字形式不当主机名
    {"allow": ["0.0.0.0/0"]},             # 全网段不允许写进 allow
    {"allow": ["169.254.169.254"]},       # 永久禁止的 metadata 不能被授权
    {"allow": ["metadata.google.internal"]},
    {"allow": ["[2001:db8::1]:"]},        # 方括号后必须是合法端口
    {"allow": ["[example.com]:443"]},     # 方括号只用于 IPv6
    {"allow": ["example.com:0"]},
    {"denied_ports": [70000]},
    {"denied_ports": ["22"]},
    {"unknown_field": True},
    "public_only",
])
def test_invalid_egress_values_raise(value):
    with pytest.raises(NetworkEgressInvalid):
        validate_network_egress(value)


def test_deny_may_name_metadata_redundantly():
    assert validate_network_egress({"mode": "public_only", "deny": ["169.254.169.254"]})["deny"]


def test_option_b_defaults_by_identity():
    assert resolve_network_egress_policy(None, local_admin=True).mode == "open"
    assert resolve_network_egress_policy(None, local_admin=False).mode == "open"  # 用户决策 2：缺省 open
    explicit = resolve_network_egress_policy({"mode": "open"}, local_admin=False)
    assert explicit.mode == "open" and explicit.source == "explicit"
    allow_only = resolve_network_egress_policy({"allow": ["10.0.0.5:5432"]}, local_admin=True)
    assert allow_only.mode == "allowlist" and allow_only.allow == ("10.0.0.5:5432",)


def test_open_without_rules_does_not_restrict_but_explicit_deny_does():
    assert not NetworkEgressPolicy().restricts
    assert NetworkEgressPolicy("open", deny=("10.0.0.0/8",)).restricts
    assert NetworkEgressPolicy("open", denied_ports=(25,)).restricts
    assert NetworkEgressPolicy("public_only").restricts


def test_record_round_trip_and_invalid_record():
    policy = _policy("allowlist", allow=("api.example.com:443",), denied_ports=(25,))
    record = {**policy.to_record(), "owner_id": "feishu/user/x", "private_grants": ["10.0.0.0/8"]}
    assert NetworkEgressPolicy.from_record(record) == policy
    assert NetworkEgressPolicy.from_record({"mode": "bogus"}) is None
    assert NetworkEgressPolicy.from_record("allowlist") is None
    assert policy.fingerprint() == NetworkEgressPolicy.from_record(record).fingerprint()


# ----------------------------------------------------------------- 父子封顶


def test_capping_stricter_mode_wins_allow_intersects_deny_unions():
    parent = _policy("public_only", allow=("10.0.0.0/8", "*.corp.example"), deny=("bad.example",), denied_ports=(25,))
    child = _policy("open", allow=("10.1.0.0/16", "api.corp.example:443", "other.example"), deny=("x.example",),
                    denied_ports=(22,))
    capped = cap_network_egress(child, parent)
    assert capped.mode == "public_only"
    assert set(capped.allow) == {"10.1.0.0/16", "api.corp.example:443"}  # other.example 不在父级 allow 覆盖内
    assert set(capped.deny) == {"bad.example", "x.example"}
    assert set(capped.denied_ports) == {22, 25}
    assert cap_network_egress(_policy("allowlist", allow=("a.example",)), _policy("open")).allow == ("a.example",)
    assert cap_network_egress(_policy("open"), parent).allow == parent.allow  # 不施加限制的一边取另一边原样
    assert cap_network_egress(_policy("public_only"), None).mode == "public_only"


@pytest.mark.parametrize(("child", "parent"), [
    (_policy("allowlist", allow=("a.example",)), _policy("allowlist")),  # 父级全拒：子级条目不能复活
    (_policy("allowlist", allow=("10.0.0.5:5432",)), _policy("public_only")),  # 父级无私网授权
    (_policy("open", allow=("10.0.0.5",)), _policy("public_only")),  # open 下的条目是授权，同样不能越过父级
    (_policy("public_only"), _policy("public_only", allow=("10.0.0.0/8",))),  # 子级自己没有的授权不能从父级继承
])
def test_capping_never_grants_beyond_either_side(child, parent):
    capped = cap_network_egress(child, parent)
    assert capped.allow == ()
    assert not egress_decision("10.0.0.5", 5432, capped, resolver=lambda _h: ("10.0.0.5",)).allowed
    public = egress_decision("a.example", 443, capped, resolver=lambda _h: ("93.184.216.34",))
    assert public.allowed is (capped.mode == "public_only")  # allowlist 交集为空即全拒


# ----------------------------------------------------------------- 判定


def test_allowlist_port_granularity_and_next_step():
    policy = _policy("allowlist", allow=("10.0.0.5:5432", "api.example.com"))
    resolve = _resolver({"api.example.com": ("93.184.216.34",)})
    assert egress_decision("10.0.0.5", 5432, policy, resolver=resolve).code == "EGRESS_ALLOWLISTED"
    denied = egress_decision("10.0.0.5", 6379, policy, resolver=resolve)
    assert not denied.allowed and denied.code == "EGRESS_NOT_ALLOWLISTED"
    text = denied.message()
    assert "EGRESS_NOT_ALLOWLISTED" in text and "10.0.0.5:6379" in text and "mode=allowlist" in text
    assert "network.egress.allow" in text and '"10.0.0.5:6379"' in text
    assert denied.reason_phrase() == "my-agent egress denied: EGRESS_NOT_ALLOWLISTED 10.0.0.5:6379 mode=allowlist"
    assert egress_decision("api.example.com", 443, policy, resolver=resolve).allowed


def test_public_only_blocks_loopback_private_cgnat_ula_and_allows_public():
    policy = _policy("public_only")
    for host in ("127.0.0.1", "10.1.2.3", "192.168.1.1", "172.16.0.9", "100.64.0.1", "fd00::1", "::1"):
        decision = egress_decision(host, 80, policy)
        assert decision.code == "EGRESS_PRIVATE_BLOCKED", (host, decision)
    assert egress_decision("93.184.216.34", 443, policy).code == "EGRESS_ALLOWED"


def test_public_only_explicit_allow_unlocks_internal_service_only_on_that_port():
    policy = _policy("public_only", allow=("127.0.0.1:5432", "10.0.0.0/24"))
    assert egress_decision("127.0.0.1", 5432, policy).allowed
    assert egress_decision("127.0.0.1", 6379, policy).code == "EGRESS_PRIVATE_BLOCKED"
    assert egress_decision("10.0.0.77", 8080, policy).allowed


def test_metadata_and_gateway_port_are_permanent():
    policy = _policy("open", allow=("127.0.0.1:8420",))
    assert egress_decision("169.254.169.254", 80, policy).code == "EGRESS_METADATA_BLOCKED"
    assert egress_decision("metadata.google.internal", 80, policy).code == "EGRESS_METADATA_BLOCKED"
    hidden = egress_decision("rebind.example", 80, policy, resolver=_resolver({"rebind.example": ("169.254.169.254",)}))
    assert hidden.code == "EGRESS_METADATA_BLOCKED"
    gateway = egress_decision("127.0.0.1", 8420, policy)
    assert gateway.code == "EGRESS_GATEWAY_PORT_BLOCKED"
    registered = egress_decision("127.0.0.1", 9999, _policy("open", allow=("127.0.0.1:9999",)), gateway_ports=(9999,),
                                 gateway_port_state="known")
    assert registered.code == "EGRESS_GATEWAY_PORT_BLOCKED"
    assert "白名单不能放行" in gateway.message()


@pytest.mark.parametrize("host", ["::ffff:127.0.0.1", "::ffff:7f00:1", "::ffff:10.0.0.5"])
def test_ipv4_mapped_ipv6_is_judged_as_ipv4(host):
    decision = egress_decision(host, 80, _policy("public_only"))
    assert decision.code == "EGRESS_PRIVATE_BLOCKED"
    assert egress_decision(host, 8420, _policy("open")).code == "EGRESS_GATEWAY_PORT_BLOCKED" or "10.0.0.5" in host


def test_every_resolved_address_must_pass_and_first_is_pinned():
    policy = _policy("public_only")
    mixed = egress_decision("mixed.example", 443, policy,
                            resolver=_resolver({"mixed.example": ("93.184.216.34", "10.0.0.1")}))
    assert mixed.code == "EGRESS_PRIVATE_BLOCKED" and mixed.pinned_ip == ""
    clean = egress_decision("clean.example", 443, policy,
                            resolver=_resolver({"clean.example": ("93.184.216.34", "93.184.216.35")}))
    assert clean.allowed and clean.pinned_ip == "93.184.216.34"
    assert egress_decision("nx.example", 443, policy, resolver=_resolver({})).code == "EGRESS_DNS_FAILED"


def test_hostname_allow_cannot_unlock_loopback_rebinding():
    policy = _policy("allowlist", allow=("evil.example",))
    decision = egress_decision("evil.example", 80, policy, resolver=_resolver({"evil.example": ("127.0.0.1",)}))
    assert not decision.allowed and decision.code == "EGRESS_HOSTNAME_LOOPBACK_BLOCKED"
    assert '"127.0.0.1:80"' in decision.message()
    assert egress_decision("localhost", 80, _policy("allowlist", allow=("localhost:80",)),
                           resolver=_resolver({"localhost": ("127.0.0.1",)})).allowed


def test_deny_rules_and_denied_ports_win_over_allow():
    policy = _policy("open", allow=("*.example.com",), deny=("bad.example.com", "10.9.0.0/16:22"), denied_ports=(25,))
    resolve = _resolver({"bad.example.com": ("93.184.216.34",), "ok.example.com": ("93.184.216.34",)})
    assert egress_decision("bad.example.com", 443, policy, resolver=resolve).code == "EGRESS_DENYLISTED"
    assert egress_decision("ok.example.com", 25, policy, resolver=resolve).code == "EGRESS_PORT_DENIED"
    assert egress_decision("10.9.1.1", 22, policy).code == "EGRESS_DENYLISTED"
    assert egress_decision("10.9.1.1", 80, policy).allowed  # open：端口不同的私网不受该 deny 影响


def test_host_private_grants_apply_to_public_only():
    policy = _policy("public_only")
    assert egress_decision("10.0.0.5", 80, policy, allowed_private_hosts=("10.0.0.0/24",)).allowed
    assert egress_decision("127.0.0.1", 80, policy, allowed_private_hosts=("10.0.0.0/24",)).code == "EGRESS_PRIVATE_BLOCKED"


# ----------------------------------------------------------------- 宿主网络闸


def _facts(url, resolver, **kwargs):
    return NetworkSafetyFacts(url=url, resolver=resolver, **kwargs)


def test_gate_without_policy_is_unchanged():
    resolve = _resolver({"example.com": ("93.184.216.34",), "lan.example": ("10.0.0.5",)})
    for url in ("https://example.com/", "http://lan.example/", "http://127.0.0.1:5000/"):
        base = evaluate_network_safety_gate(_facts(url, resolve))
        same = evaluate_network_safety_gate(_facts(url, resolve, egress_policy=None))
        assert base.to_dict() == same.to_dict()


def test_gate_with_owner_policy_merges_allow_and_reports_egress_code():
    resolve = _resolver({"db.lan": ("10.0.0.5",), "example.com": ("93.184.216.34",)})
    policy = _policy("public_only", allow=("10.0.0.5:8080",))
    granted = evaluate_network_safety_gate(_facts("http://db.lan:8080/x", resolve, egress_policy=policy))
    assert granted.allowed, granted.to_dict()
    other_port = evaluate_network_safety_gate(_facts("http://db.lan:9090/x", resolve, egress_policy=policy))
    assert not other_port.allowed and other_port.finding_codes[0].startswith("NETWORK_PRIVATE")
    allowlist = _policy("allowlist", allow=("10.0.0.5:8080",))
    denied = evaluate_network_safety_gate(_facts("https://example.com/", resolve, egress_policy=allowlist))
    assert not denied.allowed and denied.finding_codes[0] == "EGRESS_NOT_ALLOWLISTED"
    message = denied.findings[0].evidence["message"]
    assert "mode=allowlist" in message and "example.com:443" in message


def test_host_tool_error_text_carries_egress_message():
    from agent_py_agent.agent.contracts.gates.network_safety import NetworkSafetySettings
    from agent_py_agent.agent.tooling.web import _network_safety_error

    outcome = _network_safety_error("web_fetch", "https://example.com/", lambda _h: ("93.184.216.34",),
                                    NetworkSafetySettings(egress_policy=_policy("allowlist", allow=("a.example",))))
    assert outcome is not None and outcome.reported_error_code == "EGRESS_NOT_ALLOWLISTED"
    assert "下一步" in outcome.output and "network.egress.allow" in outcome.output


def test_web_search_provider_endpoint_follows_owner_policy():
    from agent_py_agent.agent.tooling.web_search import BingHtmlProvider, _search_with_providers

    class Fake(BingHtmlProvider):
        def search(self, query, limit):
            raise AssertionError("被拒绝的 provider 不能发请求")

    result = _search_with_providers([Fake(timeout=1)], "q", 3, egress_policy=_policy("allowlist", allow=("a.example",)))
    assert result.rows == [] and result.failures[0]["error"] == "EGRESS_NOT_ALLOWLISTED"
    assert "www.bing.com:443" in result.failures[0]["message"]


# ----------------------------------------------------------------- owner 策略文件


def _user_home(tmp_path, owner_id="ou_egress"):
    paths = ensure_my_agent_home(tmp_path / "home")
    owner = ensure_owner_home(paths.root, OwnerIdentity.provider_user("feishu", owner_id))
    return paths, home_paths_with_owner(paths, owner)


def _write_permissions(paths, network):
    payload = json.loads(paths.owner_permissions_json.read_text())
    payload["network"] = network
    paths.owner_permissions_json.write_text(json.dumps(payload))


def test_owner_policy_option_b_defaults(tmp_path):
    admin, user = _user_home(tmp_path)
    assert resolve_effective_owner_policy(admin).network_egress.mode == "open"
    assert "egress" not in resolve_effective_owner_policy(admin).to_dict()["network"]
    policy = resolve_effective_owner_policy(user)
    assert policy.network_enabled and policy.network_egress.mode == "open"
    assert "egress" not in policy.to_dict()["network"]


def test_owner_policy_explicit_egress_and_invalid_fails_closed(tmp_path):
    _admin, user = _user_home(tmp_path)
    _write_permissions(user, {"enabled": True, "egress": {"allow": ["10.0.0.5:5432"], "denied_ports": [25]}})
    policy = resolve_effective_owner_policy(user)
    assert policy.network_egress.mode == "allowlist" and policy.network_egress.denied_ports == (25,)
    _write_permissions(user, {"enabled": True, "egress": {"mode": "wide-open"}})
    broken = resolve_effective_owner_policy(user)
    assert not broken.network_enabled
    error = next(item for item in broken.load_errors if item["error_code"] == "OWNER_PERMISSIONS_INVALID")
    assert "network.egress" in error["detail"]


def test_owner_network_scope_and_record_shape(tmp_path):
    _admin, user = _user_home(tmp_path)
    agent = SimpleNamespace(home_paths=user, owner_policy=resolve_effective_owner_policy(user),
                            config=SimpleNamespace(allowed_private_hosts=["10.0.0.0/8", 3]))
    enabled, egress = owner_network_scope(agent)
    assert enabled and egress.mode == "open"
    record = owner_egress_record(agent, egress)
    assert record["mode"] == "open" and record["owner_id"] == user.owner_id
    assert record["private_grants"] == ["10.0.0.0/8"]
    assert owner_egress_record(agent, NetworkEgressPolicy())["mode"] == "open"  # 普通 owner 的 open 也下发记录
    assert owner_egress_record(SimpleNamespace(home_paths=_admin), NetworkEgressPolicy()) is None


def test_ledger_stamps_record_only_for_restricting_owner(tmp_path):
    from agent_py_agent.agent.agent_core.tool_runtime_ledger import _attach_owner_network_scope

    admin, user = _user_home(tmp_path)
    for paths, expected in ((admin, None), (user, "open")):
        agent = SimpleNamespace(home_paths=paths, owner_policy=resolve_effective_owner_policy(paths),
                                config=SimpleNamespace(allowed_private_hosts=[]))
        boundary: dict = {}
        _attach_owner_network_scope(boundary, agent)
        assert (boundary.get("network_egress") or {}).get("mode") == expected
        assert boundary.get("network_access_mode") != "disabled"
    agent = SimpleNamespace(home_paths=user, owner_policy=resolve_effective_owner_policy(user),
                            config=SimpleNamespace(allowed_private_hosts=[]))
    capped: dict = {"effective_permissions": {"network_enabled": True,
                                              "network_egress": {"mode": "allowlist", "allow": ["10.0.0.5:5432"]}}}
    _attach_owner_network_scope(capped, agent)
    assert capped["network_egress"]["mode"] == "allowlist"
    broken: dict = {"effective_permissions": {"network_enabled": True, "network_egress": {"mode": "bogus"}}}
    _attach_owner_network_scope(broken, agent)
    assert broken["network_access_mode"] == "disabled" and "network_egress" not in broken
