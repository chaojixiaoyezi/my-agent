"""回环假供应商：线路证明可以跨工具视图，工具授权和记账不跨运行。"""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.native_tool_protocol import (
    native_schema_presentation,
    resolve_native_tools,
)
from agent_py_agent.agent.backends import http, probe_attestation
from agent_py_agent.agent.tooling.mcp_registration import MCPProxyTool
from agent_py_agent.tests._tool_runtime_harness import (
    make_test_model_spec,
    make_test_runtime_policy,
)
from agent_py_agent.tests.test_b3_rework_provider_capability import _params, _Provider, _serve
from agent_py_agent.tests.test_restart_probe_warm import (
    _PROFILE,
    _TRIPLE,
    _backend,
    _call,
    _forget_ram,
    _owner,
    _proof,
)


@pytest.fixture(scope="module")
def server():
    provider = _Provider()
    with _serve(provider) as endpoint:
        yield endpoint, provider


@pytest.fixture
def wire(server):
    endpoint, provider = server
    provider.probes.clear()
    provider.business.clear()
    yield endpoint, provider
    assert not provider.business


def _views(owner):
    before = owner.tools.runtime_snapshot(run_id="before")
    name = "mcp__fixture__lookup"
    owner.tools.register(MCPProxyTool(SimpleNamespace(is_running=lambda: True, config=None), "lookup",
                                      make_test_model_spec(name), make_test_runtime_policy()))
    added = owner.tools.runtime_snapshot(run_id="added")
    assert added.available_tool_names == before.available_tool_names | {name}
    item = added.runtime(name)
    spec = replace(item.model_spec, input_schema={"type": "object", "properties": {"flag": {"type": "boolean"}}},
                   schema_hash="")
    changed = replace(added, run_id="changed", snapshot_hash="", runtimes=tuple(
        replace(r, model_spec=spec) if r is item else r for r in added.runtimes))
    assert changed.runtime(name).model_spec.schema_hash != item.model_spec.schema_hash
    narrow = owner.tools.runtime_snapshot(allowed_tools=["read_file"], run_id="narrow")
    assert narrow.available_tool_names == {"read_file"}
    return before, added, changed, narrow


@pytest.mark.parametrize("feishu", [False, True])
@pytest.mark.parametrize("reuse", ["instance", "memo", "restart"])
def test_route_evidence_survives_turn_tool_changes(tmp_path, wire, feishu, reuse):
    endpoint, provider = wire
    with _owner(tmp_path, feishu=feishu) as owner:
        before, added, changed, narrow = _views(owner)
        initial = _backend(owner, endpoint)
        first = _call(initial, before, before.run_id)
        assert provider.probes == _TRIPLE
        stamp = _proof(owner).stat().st_mtime_ns
        for view in (added, changed, narrow, before):
            if reuse == "restart":
                _forget_ram()
            host = initial if reuse == "instance" else _backend(owner, endpoint)
            current = _call(host, view, view.run_id)
            assert provider.probes == _TRIPLE
            assert current.run_id == view.run_id and current.capability == first.capability
            assert _proof(owner).stat().st_mtime_ns == stamp
            params = _params(view, current)
            if view is narrow:
                host.tools = owner.tools
                assert not native_schema_presentation(host, params).shallow
                assert [tool["name"] for tool in resolve_native_tools(host, params)] == ["read_file"]
            else:
                assert native_schema_presentation(host, params).pin_inline
            if host is not initial:
                assert not host._model_call_ledger.records()
        records = initial._model_call_ledger.records()
        assert len(records) == 3 and all(r.is_probe and r.run_id == before.run_id for r in records)


@pytest.mark.parametrize("feishu", [False, True])
def test_native_only_does_not_grant_schema_evidence(tmp_path, wire, feishu):
    endpoint, provider = wire
    with _owner(tmp_path, feishu=feishu) as owner:
        narrow = owner.tools.runtime_snapshot(allowed_tools=["read_file"], run_id="limited")
        first = _call(_backend(owner, endpoint), narrow, narrow.run_id)
        assert provider.probes == ["native"] and not first.capability.schema_evidence
        _forget_ram()
        host = _backend(owner, endpoint)
        full = owner.tools.runtime_snapshot(run_id="full")
        second = _call(host, full, full.run_id)
        assert provider.probes == _TRIPLE and len(host._model_call_ledger.records()) == 2
        assert native_schema_presentation(host, _params(full, second)).pin_inline


@pytest.mark.parametrize("case", ["contract", "token", "route", "model", "endpoint", "provider",
                                  "expired", "invalid", "revoked"])
def test_route_or_proof_mismatch_still_reprobes(tmp_path, wire, monkeypatch, case):
    endpoint, provider = wire
    with _owner(tmp_path) as owner:
        view = owner.tools.runtime_snapshot(run_id="first")
        first = _backend(owner, endpoint)
        _call(first, view)
        assert provider.probes == _TRIPLE
        path = _proof(owner)
        options = {"token": {"token": "changed"}, "route": {"route": "changed"}, "model": {"model": "changed"},
                   "provider": {"adapter": "anthropic_compatible"}}.get(case, {})
        if case == "contract":
            descriptor = http._capability_probe_tool

            def changed_probe(*, shallow=False):
                tool = descriptor(shallow=shallow)
                tool["input_schema"]["properties"]["optional"] = {"type": "boolean"}
                return tool

            monkeypatch.setattr(http, "_capability_probe_tool", changed_probe)
        elif case == "endpoint":
            endpoint += "/other"
        elif case == "expired":
            now = probe_attestation.time()
            monkeypatch.setattr(probe_attestation, "time", lambda: now + 86410)
        elif case == "invalid":
            path.write_bytes(b"invalid")
        elif case == "revoked":
            http.invalidate_capability_probe_memo(first.backend, reason="http_400_tool")
        if case in {"expired", "invalid", "revoked"}:
            _forget_ram()
        _call(_backend(owner, endpoint, **options), view, "next")
        assert provider.probes == _TRIPLE * 2


@pytest.mark.parametrize("shared", [False, True])
def test_only_shared_profile_can_share_ram_and_never_disk(tmp_path, wire, shared):
    endpoint, provider = wire
    with _owner(tmp_path) as one, _owner(tmp_path, feishu=True) as two:
        profile = ("shared:" if shared else "") + _PROFILE
        initial = _backend(one, endpoint, profile=profile)
        _call(initial, one.tools.runtime_snapshot(run_id="first"), "first")
        view = two.tools.runtime_snapshot(run_id="second")
        other = _backend(two, endpoint, profile=profile)
        _call(other, view, "second")
        assert provider.probes == _TRIPLE * (1 if shared else 2)
        assert len(other._model_call_ledger.records()) == (0 if shared else 3)
        _forget_ram()
        _call(_backend(two, endpoint, profile=profile), view, "restart")
        assert provider.probes == _TRIPLE * 2
        if shared:
            for owner in (one, two):
                assert not (owner.home_paths.owner_home_dir / "cache" / "probe-v1").exists()
