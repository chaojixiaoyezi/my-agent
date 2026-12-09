from __future__ import annotations

import json
from dataclasses import replace

import pytest

from agent_py_agent.agent.backends import http
from agent_py_agent.agent.backends.errors import ProviderRequestRejectedError
from agent_py_agent.tests.test_tool_default_deferral_chain import (
    _PROMPT,
    _chain,
    _DeferralWire,
    _Setup,
)


def _declare_chat_evidence(monkeypatch, *, off_list: str = "supported", strict: bool = False):
    original = http.HttpBackend.probe_tool_protocol_snapshot

    def bind(backend, *, run_id, **kwargs):
        backend.bind_native_schema_evidence(shallow_schema="supported", off_list_calls=off_list,
                                           strict=strict, evidence="local-wire-test")
        return original(backend, run_id=run_id, **kwargs)

    monkeypatch.setattr(http.HttpBackend, "probe_tool_protocol_snapshot", bind)


class _CapturedDeferralWire(_DeferralWire):
    def __init__(self, *, script=None, rejections=None):
        super().__init__(script or (("tool_search", {"names": ["schedule"]}), ("schedule", {"action": "list"})))
        self.payloads = []
        self.rejections = rejections or {}
        self.rejected = []

    def __call__(self, request):
        payload = request.payload
        if _PROMPT in json.dumps(payload, ensure_ascii=False):
            self.payloads.append(json.loads(json.dumps(payload)))
            if len(self.payloads) in self.rejections:
                name, side_effect_state = self.rejections[len(self.payloads)]
                self.rejected.append(name)
                raise ProviderRequestRejectedError("local scripted rejection", status_code=400, details={
                    "provider_error": {"error": {
                        "schema": "native_off_list_tool_rejection.v1", "code": "OFF_LIST_TOOL_REJECTED",
                        "tool_name": name, "side_effect_state": side_effect_state,
                    }},
                })
        return super().__call__(request)


def _tool_bytes(payload):
    return json.dumps(payload["tools"], ensure_ascii=False, separators=(",", ":")).encode()


def _tool_names(payload):
    return [tool["function"]["name"] for tool in payload["tools"]]


def _search_result(payload):
    row = next(value for value in payload["messages"] if value["role"] == "tool")
    return json.JSONDecoder().raw_decode(row["content"].split("\n", 1)[1])[0]


@pytest.mark.parametrize("off_list,strict,inline", [("supported", False, True), ("unknown", False, False),
                                                     ("supported", True, False)])
def test_default_pin_uses_real_scoped_search_and_by_name_call(tmp_path, monkeypatch, off_list, strict, inline):
    _declare_chat_evidence(monkeypatch, off_list=off_list, strict=strict)
    chain, _wire = _chain(tmp_path, monkeypatch, _Setup())
    assert chain.agent.config.tool_discovery_cache_pin_enabled is True
    wire = _CapturedDeferralWire()
    monkeypatch.setattr(http, "post_json", wire)
    result = chain.ask("A", _PROMPT)
    assert result["ok"], result
    first, second, final = wire.payloads
    assert "schedule" not in _tool_names(first)
    discovered = _search_result(second)
    if inline:
        assert _tool_bytes(first) == _tool_bytes(second) == _tool_bytes(final)
        assert discovered["callable_by_name"] == ["schedule"]
        # eba622516（S6 影子运行动作）起 schedule 的 compact 行超过同一回执的页上限，按设计改给只读详情入口指针，
        #   不内联 input_schema；按名调用不受影响（见下方 handler_executed）。
        row = discovered["tools"][0]
        assert set(row) == {"name", "description", "schema_hash", "schema_request"}
        assert row["name"] == "schedule" and row["schema_request"] == {"name": "schedule", "pointer": ""}
    else:
        assert "schedule" in _tool_names(second)
        assert discovered["loaded_for_next_model_call"] == ["schedule"]
        assert "input_schema" not in discovered["tools"][0]
    results = [row["content"] for row in final["messages"] if row["role"] == "tool"]
    assert sum("tool=schedule; status=succeeded; handler_executed=true" in row for row in results) == 1
    thread = chain.agent.conversation_store.threads.require(chain.threads["A"])
    assert ("schedule" in thread.loaded_tool_names) is not inline


@pytest.mark.parametrize("rejection", ["not_started", "unknown", "sent", "committed"])
def test_only_proven_pre_dispatch_rejection_reloads_once(tmp_path, monkeypatch, rejection):
    _declare_chat_evidence(monkeypatch)
    chain, _wire = _chain(tmp_path, monkeypatch, _Setup())
    wire = _CapturedDeferralWire(rejections={2: ("schedule", rejection)})
    monkeypatch.setattr(http, "post_json", wire)
    result = chain.ask("A", _PROMPT)
    assert wire.rejected
    first, refused, *later = wire.payloads
    assert _tool_bytes(first) == _tool_bytes(refused)
    thread = chain.agent.conversation_store.threads.require(chain.threads["A"])
    if rejection != "not_started":
        assert not result["ok"] and not later and "schedule" not in thread.loaded_tool_names
        return
    assert result["ok"], result
    reloaded, final = later
    assert "schedule" in _tool_names(reloaded) and _tool_bytes(reloaded) == _tool_bytes(final)
    assert "schedule" in thread.loaded_tool_names
    outputs = [row["content"] for row in final["messages"] if row["role"] == "tool"]
    assert sum("tool=schedule; status=succeeded; handler_executed=true" in value for value in outputs) == 1


@pytest.mark.parametrize("second_refusal", [3, 4])
def test_two_inline_names_can_each_reload_in_one_run(tmp_path, monkeypatch, second_refusal):
    _declare_chat_evidence(monkeypatch)
    chain, _wire = _chain(tmp_path, monkeypatch, _Setup())
    names = ["schedule", "compact_policy"]
    wire = _CapturedDeferralWire(
        script=(("tool_search", {"names": names}), ("schedule", {"action": "list"}),
                ("compact_policy", {"action": "status"})),
        rejections={2: ("schedule", "not_started"), second_refusal: ("compact_policy", "not_started")},
    )
    monkeypatch.setattr(http, "post_json", wire)
    result = chain.ask("A", _PROMPT)
    assert result["ok"], result
    assert wire.rejected == names
    first, refused, once, fourth, fifth, final = wire.payloads
    assert set(_search_result(refused)["callable_by_name"]) == set(names)
    assert _tool_bytes(first) == _tool_bytes(refused)
    assert (set(_tool_names(once)) - set(_tool_names(refused))) == {"schedule"}
    before_second_load, after_second_load = (once, fourth) if second_refusal == 3 else (fourth, fifth)
    assert (set(_tool_names(after_second_load)) - set(_tool_names(before_second_load))) == {"compact_policy"}
    assert _tool_bytes(final) == _tool_bytes(after_second_load)
    outputs = [row["content"] for row in final["messages"] if row["role"] == "tool"]
    for name in names:
        assert sum(f"tool={name}; status=succeeded; handler_executed=true" in value for value in outputs) == 1
    thread = chain.agent.conversation_store.threads.require(chain.threads["A"])
    assert thread.loaded_tool_names[-2:] == tuple(names)


@pytest.mark.parametrize("guard", ["repeated", "revoked", "executed", "no_inline_proof"])
def test_unsafe_off_list_refusal_stops_without_redispatch(tmp_path, monkeypatch, guard):
    from agent_py_agent.agent.agent_core.runtime import capability_refresh

    _declare_chat_evidence(monkeypatch)
    chain, _wire = _chain(tmp_path, monkeypatch, _Setup())
    refusal = ("schedule", "not_started")
    if guard == "revoked":
        refresh = capability_refresh.refresh_subagent_capabilities

        def revoke_on_recheck(agent, params, *, tool_name=""):
            refreshed = refresh(agent, params, tool_name=tool_name)
            if tool_name != "schedule":
                return refreshed
            return replace(refreshed, allowed_tools=[name for name in refreshed.tool_runtime_snapshot.available_tool_names
                                                    if name != tool_name])

        monkeypatch.setattr(capability_refresh, "refresh_subagent_capabilities", revoke_on_recheck)
    rejections = {"repeated": {2: refusal, 3: refusal}, "revoked": {2: refusal}, "executed": {3: refusal},
                  "no_inline_proof": {2: refusal}}
    script = (("tool_search", {"names": ["compact_policy"]}),) if guard == "no_inline_proof" else None
    wire = _CapturedDeferralWire(script=script, rejections=rejections[guard])
    monkeypatch.setattr(http, "post_json", wire)
    result = chain.ask("A", _PROMPT)
    assert not result["ok"], result
    assert len(wire.payloads) == max(rejections[guard])
    final = wire.payloads[-1]
    assert ("schedule" in _tool_names(final)) is (guard == "repeated")
    outputs = [row["content"] for row in final["messages"] if row["role"] == "tool"]
    assert sum("tool=schedule; status=succeeded; handler_executed=true" in value for value in outputs) == (
        1 if guard == "executed" else 0)
    thread = chain.agent.conversation_store.threads.require(chain.threads["A"])
    assert ("schedule" in thread.loaded_tool_names) is (guard == "repeated")


def test_trusted_unexecuted_tool_record_remains_eligible_for_reload(tmp_path, monkeypatch):
    _declare_chat_evidence(monkeypatch)
    chain, _wire = _chain(tmp_path, monkeypatch, _Setup())
    wire = _CapturedDeferralWire(script=(("schedule", {}), ("schedule", {"action": "list"})),
                                 rejections={2: ("schedule", "not_started")})
    monkeypatch.setattr(http, "post_json", wire)
    chain.ask("A", _PROMPT)
    first, refused, reloaded, final = wire.payloads
    assert _tool_bytes(first) == _tool_bytes(refused)
    assert "schedule" in _tool_names(reloaded)
    outputs = [row["content"] for row in final["messages"] if row["role"] == "tool"]
    assert sum("tool=schedule; status=failed; handler_executed=false" in value for value in outputs) == 1
    assert sum("tool=schedule; status=succeeded; handler_executed=true" in value for value in outputs) == 1


def test_healthy_gateway_compact_reuses_proven_discovery_prefix(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation import tool_discovery
    from agent_py_agent.tests.test_cache_prefix_regression import _environment

    _declare_chat_evidence(monkeypatch)
    chain, _simulator, scenario = _environment(tmp_path, monkeypatch)
    script_for = scenario._script_for

    def script(marker, count):
        if marker.startswith("SIM-COMPACT-SEED") and count < 2:
            return ({"tool": "tool_search", "arguments": {"names": ["schedule"]}} if count == 0
                    else {"tool": "schedule", "arguments": {"action": "list"}})
        return script_for(marker, count)

    monkeypatch.setattr(scenario, "_script_for", script)
    first = chain.ask("SIM", "SIM-COMPACT-SEED\n" + ("stable prior conversation text " * 3000))
    assert first["ok"], first
    assert len(scenario.payloads) == 3
    original = _tool_bytes(scenario.payloads[-1])
    assert all(_tool_bytes(payload) == original for payload in scenario.payloads)
    result_rows = [row["content"] for row in scenario.payloads[-1]["messages"] if row["role"] == "tool"]
    assert any("tool=schedule; status=succeeded; handler_executed=true" in row for row in result_rows)
    thread_id = chain.threads["SIM"]
    before = chain.agent.conversation_store.threads.require(thread_id)
    assert before.metadata["pending_discovered_tools"] == ["schedule"]

    def cold_scan(*_args):
        pytest.fail("健康的有效表不许枚举冷工具")

    monkeypatch.setattr(tool_discovery, "_rediscoverable_cold_order", cold_scan)
    next_result = chain.ask("SIM", "SIM-COMPACT-NEXT\n继续核对。")
    assert next_result["ok"], next_result
    after = chain.agent.conversation_store.threads.require(thread_id)
    assert after.compact_generation == before.compact_generation + 1
    assert after.loaded_tool_names == before.loaded_tool_names
    assert after.metadata["pending_discovered_tools"] == ["schedule"]
    assert _tool_bytes(scenario.payloads[-1]) == original
