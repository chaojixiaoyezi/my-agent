from __future__ import annotations

import json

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

    def bind(backend, *, run_id):
        backend.bind_native_schema_evidence(shallow_schema="supported", off_list_calls=off_list,
                                           strict=strict, evidence="local-wire-test")
        return original(backend, run_id=run_id)

    monkeypatch.setattr(http.HttpBackend, "probe_tool_protocol_snapshot", bind)


class _CapturedDeferralWire(_DeferralWire):
    def __init__(self, *, rejection=""):
        super().__init__((("tool_search", {"names": ["schedule"]}), ("schedule", {"action": "list"})))
        self.payloads = []
        self.rejection = rejection
        self.rejected = False

    def __call__(self, request):
        payload = request.payload
        if _PROMPT in json.dumps(payload, ensure_ascii=False):
            self.payloads.append(json.loads(json.dumps(payload)))
            if self.rejection and len(self.payloads) == 2 and not self.rejected:
                self.rejected = True
                raise ProviderRequestRejectedError("local scripted rejection", status_code=400, details={
                    "provider_error": {"error": {
                        "schema": "native_off_list_tool_rejection.v1", "code": "OFF_LIST_TOOL_REJECTED",
                        "tool_name": "schedule", "side_effect_state": self.rejection,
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
        assert discovered["tools"][0]["input_schema"]
    else:
        assert "schedule" in _tool_names(second)
        assert discovered["loaded_for_next_model_call"] == ["schedule"]
        assert "input_schema" not in discovered["tools"][0]
    results = [row["content"] for row in final["messages"] if row["role"] == "tool"]
    assert sum("tool=schedule; status=succeeded; handler_executed=true" in row for row in results) == 1
    thread = chain.agent.conversation_store.threads.require(chain.threads["A"])
    assert ("schedule" in thread.loaded_tool_names) is not inline


@pytest.mark.parametrize("rejection", ["not_started", "unknown"])
def test_only_proven_pre_dispatch_rejection_reloads_once(tmp_path, monkeypatch, rejection):
    _declare_chat_evidence(monkeypatch)
    chain, _wire = _chain(tmp_path, monkeypatch, _Setup())
    wire = _CapturedDeferralWire(rejection=rejection)
    monkeypatch.setattr(http, "post_json", wire)
    result = chain.ask("A", _PROMPT)
    assert wire.rejected
    first, refused, *later = wire.payloads
    assert _tool_bytes(first) == _tool_bytes(refused)
    thread = chain.agent.conversation_store.threads.require(chain.threads["A"])
    if rejection == "unknown":
        assert not result["ok"] and not later and "schedule" not in thread.loaded_tool_names
        return
    assert result["ok"], result
    reloaded, final = later
    assert "schedule" in _tool_names(reloaded) and _tool_bytes(reloaded) == _tool_bytes(final)
    assert "schedule" in thread.loaded_tool_names
    outputs = [row["content"] for row in final["messages"] if row["role"] == "tool"]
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
