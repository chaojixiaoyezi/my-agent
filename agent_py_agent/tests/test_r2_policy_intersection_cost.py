"""C6 以旧逐对算法为独立对照，按解释器事件计数核对工作量。"""

from __future__ import annotations

import random
import sys

import pytest

from agent_py_agent.agent.contracts.gates import network_safety as safety
from agent_py_agent.agent.contracts.gates.network_safety import (
    NetworkEgressPolicy,
    _EgressRule,
    _parse_egress_rule,
    cap_network_egress,
)


def _reference_covers(parent: _EgressRule, child: _EgressRule) -> bool:
    if parent.port is not None and parent.port != child.port:
        return False
    if parent.network is not None:
        return (child.network is not None and child.network.version == parent.network.version
                and child.network.subnet_of(parent.network))
    if parent.host:
        return child.host == parent.host
    if child.host:
        return child.host.endswith("." + parent.suffix)
    return bool(child.suffix) and (child.suffix == parent.suffix or child.suffix.endswith("." + parent.suffix))


def _reference_pair(left: _EgressRule, right: _EgressRule) -> _EgressRule | None:
    if left.port is not None and right.port is not None and left.port != right.port:
        return None
    port = left.port if left.port is not None else right.port
    if left.network is not None or right.network is not None:
        if left.network is None or right.network is None or left.network.version != right.network.version:
            return None
        if left.network.subnet_of(right.network):  # type: ignore[arg-type]
            narrower = left
        elif right.network.subnet_of(left.network):  # type: ignore[arg-type]
            narrower = right
        else:
            return None
    elif left.host and right.host:
        narrower = left if left.host == right.host else None
    elif left.host:
        narrower = left if left.host.endswith("." + right.suffix) else None
    elif right.host:
        narrower = right if right.host.endswith("." + left.suffix) else None
    elif left.suffix == right.suffix or left.suffix.endswith("." + right.suffix):
        narrower = left
    elif right.suffix.endswith("." + left.suffix):
        narrower = right
    else:
        narrower = None
    if narrower is None:
        return None
    if narrower.port == port:
        return narrower
    body = narrower.text
    if narrower.network is not None and narrower.network.version == 6:
        body = f"[{body}]"
    return _parse_egress_rule(f"{body}:{port}")


def _reference_allow(child_rules: tuple[_EgressRule, ...], parent_rules: tuple[_EgressRule, ...]) -> tuple[str, ...]:
    merged: dict[str, _EgressRule] = {}
    for left in child_rules:
        for right in parent_rules:
            rule = _reference_pair(left, right)
            if rule is not None:
                merged.setdefault(rule.text, rule)
    rules = tuple(merged.values())
    return tuple(rule.text for rule in rules
                 if not any(other is not rule and _reference_covers(other, rule) for other in rules))


def _reference(child: NetworkEgressPolicy, parent: NetworkEgressPolicy | None) -> NetworkEgressPolicy:
    if parent is None:
        return child
    order = ("open", "public_only", "allowlist")
    mode = max((child.mode, parent.mode), key=order.index)
    if child.mode == "open" and not child.allow:
        allow = parent.allow
    elif (parent.mode == "open" and not parent.allow) or child.allow == parent.allow:
        allow = child.allow
    else:
        allow = _reference_allow(tuple(map(_parse_egress_rule, child.allow)),
                                 tuple(map(_parse_egress_rule, parent.allow)))
    return NetworkEgressPolicy(
        mode, allow, tuple(dict.fromkeys((*child.deny, *parent.deny))),
        tuple(sorted(set(child.denied_ports) | set(parent.denied_ports))),
        "parent_capped" if parent.mode != "open" or parent.deny or parent.denied_ports else child.source,
    )


def _policy(*allow: str, mode: str = "allowlist", deny: tuple[str, ...] = (),
            denied_ports: tuple[int, ...] = (), source: str = "explicit") -> NetworkEgressPolicy:
    policy = NetworkEgressPolicy.from_record({
        "mode": mode, "allow": allow, "deny": deny, "denied_ports": denied_ports, "source": source,
    })
    assert policy is not None
    return policy


@pytest.mark.parametrize("seed", [63, 140, 5947])
def test_index_matches_pairwise_reference_in_both_orders(seed):
    rng = random.Random(seed)
    addresses = (
        "*.example.test", "*.a.example.test", "*.b.a.example.test",
        "example.test", "a.example.test", "b.a.example.test", "c.b.a.example.test",
        "10.0.0.0/8", "10.0.0.0/16", "10.2.0.0/16", "10.2.0.1", "192.0.2.10",
        "2001:db8::/32", "2001:db8::/48", "2001:db8:1::/48", "2001:db8:1::1",
        "2001:db8::%en0/32", "2001:db8::%en1/48", "2001:db8::%en0",
        "2001:db8::%en1", "2001:db8::", "2001:db8::1%en1",
    )
    rules = []
    for address in addresses:
        rules.append(address)
        address_with_port = f"[{address}]" if ":" in address else address
        rules.extend(f"{address_with_port}:{port}" for port in (1, 443, 65535))
    for _ in range(100):
        left, right = (
            _policy(*rng.sample(rules, rng.randrange(20)),
                    mode=rng.choice(("open", "public_only", "allowlist")),
                    deny=tuple(rng.sample(rules, 5)), denied_ports=tuple(rng.sample(range(1, 10), 3)),
                    source=rng.choice(("explicit", "captured"))) for _ in range(2)
        )
        for child, parent in ((left, right), (right, left), (left, None), (left, left)):
            expected = _reference(child, parent)
            result = cap_network_egress(child, parent)
            assert result.to_record() == expected.to_record()
            assert NetworkEgressPolicy.from_record(result.to_record()) == result


def test_ipv6_scope_comparison_uses_start_and_preserves_pair_order():
    child = _policy("2001:db8::%alpha/32", "2001:db8::1%beta", "[2001:db8::%beta/48]:21")
    parent = _policy("[2001:db8::%beta/48]:80", "[2001:db8::%alpha/48]:53",
                     "2001:db8::1%beta", "2001:db8::%beta/32")
    assert cap_network_egress(child, parent).allow == (
        "[2001:db8::%alpha/48]:53", "2001:db8::1%beta", "[2001:db8::%beta/48]:21",
    )
    assert cap_network_egress(parent, child) == _reference(parent, child)


def test_snapshot_allow_and_deny_over_document_limit_round_trip():
    child = _policy(*(f"h{i}.example.test" for i in range(513)),
                    deny=tuple(f"l{i}.example.test" for i in range(300)), denied_ports=(8, 5))
    parent = _policy("*.example.test:65535", deny=tuple(f"r{i}.example.test" for i in range(300)),
                     denied_ports=(5, 7))
    for left, right in ((child, parent), (parent, child)):
        result = cap_network_egress(left, right)
        assert result == _reference(left, right)
        assert len(result.allow) == 513 and len(result.deny) == 600
        restored = NetworkEgressPolicy.from_record(result.to_record())
        assert restored == result
        assert cap_network_egress(restored, parent) == _reference(restored, parent)


def _work(child: NetworkEgressPolicy, parent: NetworkEgressPolicy) -> tuple[int, int]:
    # 计数不依赖调度或耗时。测量热路径，基线与新算法均先预热文本解析。
    safety._parsed_egress_rules(child.allow)
    safety._parsed_egress_rules(parent.allow)
    work = 0
    module_file = safety.__file__

    def trace(frame, event, _arg):
        nonlocal work
        if event == "call" and frame.f_code.co_filename != module_file:
            return None
        if event in ("call", "line"):
            work += 1
        return trace

    previous = sys.gettrace()
    sys.settrace(trace)
    try:
        result = cap_network_egress(child, parent)
    finally:
        sys.settrace(previous)
    return work, len(result.allow)


@pytest.mark.parametrize("scenario", ["disjoint", "covered"])
def test_index_work_scales_with_rules_at_k32_and_k128(scenario):
    def case(size):
        if scenario == "disjoint":
            return (_policy(*(f"h{i}.example.test" for i in range(size))),
                    _policy(*(f"g{i}.example.test" for i in range(size))))
        # 两侧都有同端口的宽规则。每个窄规则与每个端口相交，但所有窄结果已被宽规则覆盖。
        width = size // 2
        broad = tuple(f"*.example.test:{port}" for port in range(1, width + 1))
        narrow = tuple(f"h{i}.example.test" for i in range(width))
        return _policy(*narrow, *broad), _policy(*broad)

    small, small_output = _work(*case(32))
    large, large_output = _work(*case(128))
    assert (small_output, large_output) == ((0, 0) if scenario == "disjoint" else (16, 64))
    assert large < 6 * small, (scenario, small, large)


def test_index_work_scales_with_emitted_results_only():
    child = _policy(*(f"h{i}.example.test" for i in range(32)))

    def case(size):
        return _work(child, _policy(*(f"*.example.test:{port}" for port in range(1, size + 1))))

    small, small_output = case(8)
    large, large_output = case(32)
    assert (small_output, large_output) == (256, 1024)
    assert large < 5 * small, (small, large)
