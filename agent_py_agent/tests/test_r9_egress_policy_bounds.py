"""出站规划只使用本代可信策略和宿主解析结果。"""

from __future__ import annotations

import json
import socket
import threading
from contextlib import closing
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.attempt import netns_egress
from agent_py_agent.agent.attempt.egress_broker import (
    EgressBroker,
    _bounded_netns_resolver,
    plan_sandbox_egress,
)
from agent_py_agent.agent.attempt.netns_egress import (
    NetnsEgressReadiness,
    plan_netns_egress,
    plan_owner_netns_egress,
)
from agent_py_agent.agent.contracts.gates.network_safety import (
    NetworkEgressPolicy,
    resolve_network_egress_policy,
)
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_policy import owner_egress_record
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)


def _private_owner(tmp_path):
    root = ensure_my_agent_home(tmp_path / "agent-home")
    owner = ensure_owner_home(root.root, OwnerIdentity.provider_user("feishu", "r9-policy-test"))
    return home_paths_with_owner(root, owner)


def _write_policy(home, *, enabled=True, egress):
    with home.owner_permissions_json.open(encoding="utf-8") as source:
        document = json.load(source)
    document["network"] = {"enabled": enabled, "egress": egress}
    home.owner_permissions_json.write_text(json.dumps(document), encoding="utf-8")


def test_live_owner_policy_and_frozen_ceiling_precede_dns_and_digest(tmp_path, monkeypatch):
    home = _private_owner(tmp_path)
    egress = {"mode": "allowlist", "allow": ["app.internal:8443", "cache.internal:8443"]}
    _write_policy(home, egress=egress)
    cap = NetworkEgressPolicy(mode="allowlist", allow=("app.internal:8443",), denied_ports=(21,))
    record = owner_egress_record(SimpleNamespace(home_paths=home, config=None), cap)
    record["egress_enforcement"] = "netns"
    record["resolved_ips_by_host"] = {"app.internal": ("10.7.5.4",)}
    calls = []

    def resolve(host):
        calls.append(host)
        return ("10.7.5.3",)

    ready = NetnsEgressReadiness(True, "NETNS_READY", "fixture")
    monkeypatch.setattr(netns_egress, "probe_netns_egress_readiness", lambda **_kw: ready)
    monkeypatch.setattr(netns_egress, "default_netns_manager", lambda: object())
    with closing(EgressBroker(resolver=resolve)) as broker:
        plan = plan_sandbox_egress(record, network_access=True, platform_name="Linux", broker=broker)
    assert plan.fact == "netns:allowlist"
    assert plan.netns_plan is not None
    assert calls == ["app.internal"]
    assert {(r.cidr, r.port) for r in plan.netns_plan.allow_rules} == {("10.7.5.3/32", 8443)}
    assert plan.netns_plan.denied_ports == (21,)
    broad = plan_owner_netns_egress(home.root, home.owner_id, resolver=resolve)
    assert plan.netns_plan.policy_sha256 != broad.policy_sha256
    _write_policy(home, egress={"mode": "allowlist", "allow": ["cache.internal:8443"]})
    narrowed = plan_owner_netns_egress(home.root, home.owner_id, ceiling=cap, resolver=resolve)
    assert narrowed.allow_rules == ()
    _write_policy(home, egress=egress, enabled=False)
    disabled = plan_owner_netns_egress(home.root, home.owner_id, ceiling=cap, resolver=resolve)
    assert (disabled.network_access, disabled.code) == (False, "NETWORK_DISABLED")


def test_exact_short_suffix_and_address_rules_share_a_checked_snapshot(monkeypatch):
    monkeypatch.setattr(netns_egress, "_host_inventory", lambda: ("svc.corp.internal", "corp.internal", "other.test"))
    answers = {"gitlab": ("10.1.0.4",), "redis": ("10.1.0.5",), "app.internal": ("172.16.0.8",),
               "svc.corp.internal": ("100.64.0.9",)}
    calls = []

    def resolve(host):
        calls.append(host)
        return answers[host]

    policy = NetworkEgressPolicy(mode="public_only", allow=(
        "10.0.0.0/8:9200", "172.16.0.0/12", "100.64.0.0/10", "[fd00::1]:8443",
        "gitlab", "redis:6379", "app.internal:8443", "app.internal:443", "*.corp.internal:8443",
    ))
    result = plan_netns_egress(policy, resolver=resolve)
    assert result.network_access and result.unresolved_allow_rules == ()
    assert sorted(calls) == sorted(answers)
    assert {(r.cidr, r.port) for r in result.allow_rules} == {
        ("10.0.0.0/8", 9200), ("172.16.0.0/12", None), ("100.64.0.0/10", None), ("fd00::1/128", 8443),
        ("10.1.0.4/32", None), ("10.1.0.5/32", 6379), ("172.16.0.8/32", 8443), ("172.16.0.8/32", 443),
        ("100.64.0.9/32", 8443),
    }


@pytest.mark.parametrize("deny", ["service.internal:8443", "*.corp.internal:8443"])
def test_incomplete_denial_cannot_fall_through_to_an_address_allow(deny):
    policy = NetworkEgressPolicy(mode="allowlist", allow=("10.7.0.0/16:8443",), deny=(deny,))
    supplied = {"service.internal": ("10.7.5.3", "invalid-address"), "svc.corp.internal": ("10.7.5.4",)}
    plan = plan_netns_egress(policy, resolved_ips_by_host=supplied)
    assert (plan.network_access, plan.code) == (False, "EGRESS_UNRESOLVED_DENY_RULE")
    assert plan.unresolved_deny_rules == (deny,)
    assert "10.7.0.0/16" not in plan.netns_nftables_policy


def test_named_denial_precedes_address_allow_and_grants_cannot_expand_allowlist():
    resolved = {"internal.test": ("10.7.5.3",)}
    grants = ("10.7.5.4",)
    policy = NetworkEgressPolicy(mode="allowlist", allow=("10.7.5.3:5443",), deny=("internal.test:5443",))
    result = plan_netns_egress(policy, resolved_ips_by_host=resolved, private_grants=grants)
    deny_index = result.netns_nftables_policy.index("EGRESS_DENYLISTED")
    allow_index = result.netns_nftables_policy.index("EGRESS_ALLOWLISTED")
    assert deny_index < allow_index
    assert "10.7.5.4" not in result.netns_nftables_policy
    public = plan_netns_egress(NetworkEgressPolicy(mode="public_only"), private_grants=grants)
    assert {(r.cidr, r.port) for r in public.allow_rules} == {("10.7.5.4/32", None)}


def test_long_dns_returns_before_native_resolution_finishes():
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def resolver(_host):
        started.set()
        try:
            assert release.wait(5)
            return ("10.7.5.3",)
        finally:
            finished.set()

    resolve = _bounded_netns_resolver(resolver, 0.1)
    try:
        assert resolve("slow.internal") == ()
        assert started.wait(2)
        assert not finished.is_set()
        assert resolve("another.internal") == ()
    finally:
        release.set()
    assert finished.wait(2)


def _read_connect_status(route, host, port):
    from base64 import b64encode

    auth = b64encode(f"egress:{route.token}".encode())
    with socket.create_connection(("127.0.0.1", route.port), timeout=3) as connection:
        connection.sendall(f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n".encode()
                           + b"Proxy-Authorization: Basic " + auth + b"\r\n\r\n")
        with connection.makefile("rb") as data:
            return int(data.readline().split()[1])


def test_ordinary_open_enters_live_l1_baseline_and_admin_retains_direct_path(tmp_path, monkeypatch):
    monkeypatch.delenv("MY_AGENT_EGRESS_LAYER", raising=False)
    home = _private_owner(tmp_path)
    _write_policy(home, egress={"mode": "open"})
    policy = NetworkEgressPolicy(mode="open", source="explicit")
    record = owner_egress_record(SimpleNamespace(home_paths=home, config=None), policy)
    assert record is not None and record["owner_id"] == home.owner_id
    with closing(EgressBroker(gateway_endpoint=lambda: ((18765,), "known"),
                              local_address_probe=lambda host: host == "10.7.5.3")) as broker:
        dialed = []

        def record_unexpected_dial(decision):
            dialed.append(decision)
            raise OSError("fixture does not dial external endpoints")

        monkeypatch.setattr(broker, "_connect", record_unexpected_dial)
        plan = plan_sandbox_egress(record, network_access=True, platform_name="Darwin", broker=broker)
        try:
            assert plan.network_access and plan.route is not None
            assert _read_connect_status(plan.route, "127.0.0.1", 8080) == 403
            assert _read_connect_status(plan.route, "10.7.5.3", 18765) == 403
            assert dialed == []
        finally:
            plan.release()
        admin_record = {**record, "owner_id": "local/main"}
        unchanged = plan_sandbox_egress(admin_record, network_access=True, platform_name="Darwin", broker=broker)
        assert unchanged.network_access and unchanged.route is None
    assert owner_egress_record(SimpleNamespace(home_paths=SimpleNamespace(owner_id="local/main")), policy) is None


def test_missing_mode_in_explicit_ordinary_scope_means_allowlist():
    assert resolve_network_egress_policy(None, local_admin=False).mode == "open"  # 用户决策 2：缺省 open
    assert resolve_network_egress_policy({"allow": []}, local_admin=False).mode == "allowlist"
    assert resolve_network_egress_policy({"mode": "public_only", "allow": []}, local_admin=False).mode == "public_only"
    assert resolve_network_egress_policy(None, local_admin=True).mode == "open"
