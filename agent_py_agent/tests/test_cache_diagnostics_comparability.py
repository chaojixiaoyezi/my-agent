"""S1-6（V2-W10）：逐次缓存诊断带请求面版本、逐组件可比位与不可比原因；可比调用单独计分母，诊断不改请求字节。"""
from __future__ import annotations

import copy
import hashlib
import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent_py_agent.agent.agent_core.native_tool_protocol import native_tool_use_active
from agent_py_agent.agent.agent_core.tool_model_generation import (
    _prompt_components_unavailable_reason,
    _prompt_system_components,
)
from agent_py_agent.agent.backends import gateway_helpers
from agent_py_agent.agent.backends import responses_websocket as ws
from agent_py_agent.agent.backends.base import BackendOptions
from agent_py_agent.agent.backends.cache_diagnostics import (
    COMPONENT_COMPARABLE_CALLS_CODE,
    SYSTEM_COMPONENT_NAMES,
    compare_request_surfaces,
    public_cache_diagnostic,
    request_surface,
)
from agent_py_agent.agent.backends.gateway_helpers import GatewayRequest, provider_attempt_observer
from agent_py_agent.agent.backends.openai_chat import OpenAICompatibleBackend
from agent_py_agent.agent.conversation.model_metrics import (
    _add_cache_change_counts,
    public_cache_change_counts,
)
from agent_py_agent.agent.prompting_parts.builder import PromptRenderInput, render_prepared_prompt
from agent_py_agent.agent.prompting_parts.cache_layout import prompt_cache_layout
from agent_py_agent.agent.tooling.runtime_contracts import ProviderToolCapability

# 60-TUI v2 两侧实际部署的模型（Astra 报告 §P2 缓存可观测性）。
_DEPLOYED_QWEN_MODEL = "qwen3.6-35b-a3b"


def _components(**overrides):
    base = {name: hashlib.sha256(name.encode()).hexdigest()[:16] for name in SYSTEM_COMPONENT_NAMES}
    base.update(overrides)
    return tuple(base.items())


def _render(*, native: bool, components=()):
    return render_prepared_prompt(PromptRenderInput(
        system_prompt="稳定系统前缀 PRIVATE-BODY", memory_text="", owner_scope="owner: a", dynamic="",
        workspace_context="cwd: /work", injection_fragments=(), tool_catalog="# Tools\n- read_file",
        recommendations="", execution_facts="", user_prompt="整理今天的数据", task_and_transcript="",
        native_tool_use=native, stable_components=tuple(components),
    ))


class _FakeResp(BytesIO):
    status = 200
    headers = {}

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def _surfaces_through_transports(prompt):
    """沿真实观察者把 prompt 的组件事实交给 HTTP 与 WebSocket 两条出站路径，返回两份请求面与原载荷。"""
    payload = {"model": "m", "system": [{"type": "text", "text": str(prompt)}],
               "messages": [{"role": "user", "content": "hi"}], "tools": []}
    request = GatewayRequest(api_base="https://api.example.invalid", api_key="synthetic-key", path="/v1/messages",
                             payload=payload, headers={"Content-Type": "application/json"}, timeout=10.0)
    ws_request = GatewayRequest(api_base="https://api.example.invalid", api_key="synthetic-key",
                                path="/v1/responses", payload={"model": "m", "stream": True, "input": []},
                                headers={"Content-Type": "application/json"}, timeout=10.0)
    sent = copy.deepcopy(payload)
    events: list[dict] = []
    with patch("agent_py_agent.agent.backends.gateway_helpers._gateway_urlopen",
               return_value=_FakeResp(b'{"ok": true}')):
        with provider_attempt_observer(events.append, cache_diagnostics=True,
                                       system_components=_prompt_system_components(prompt),
                                       components_unavailable_reason=_prompt_components_unavailable_reason(prompt)):
            gateway_helpers.post_json(request)
            ws_event = ws._attempt_event(ws_request, 1)
    started = next(event for event in events if event.get("status") == "started")
    # 诊断只读载荷：出站请求字节与诊断前完全一致。
    assert request.payload == sent
    return started["request_surface"], ws_event["request_surface"]


def test_text_protocol_prompt_is_not_comparable_and_names_the_reason():
    prompt = _render(native=False)
    assert prompt_cache_layout(prompt) is None and _prompt_components_unavailable_reason(prompt) == "text_protocol_prompt"
    for surface in _surfaces_through_transports(prompt):
        assert surface["schema"] == "request_surface.v2"
        assert surface["components_unavailable_reason"] == "text_protocol_prompt"
        diagnostic = compare_request_surfaces(surface, surface)
        assert diagnostic["request_surface_version"] == "v2"
        assert diagnostic["system_components_comparable"] is False
        assert diagnostic["components_unavailable_reason"] == "text_protocol_prompt"
        public = public_cache_diagnostic(diagnostic)
        assert {key: public[key] for key in ("request_surface_version", "system_components_comparable",
                                             "components_unavailable_reason")} == {
            "request_surface_version": "v2", "system_components_comparable": False,
            "components_unavailable_reason": "text_protocol_prompt"}
        assert "PRIVATE-BODY" not in json.dumps(public, ensure_ascii=False)
        # 不可比的调用不进单组件变化率的分母。
        assert COMPONENT_COMPARABLE_CALLS_CODE not in _add_cache_change_counts({}, diagnostic)


def test_native_prompt_is_comparable_with_named_v3_changes_and_counts_the_denominator():
    before = _render(native=True, components=_components())
    after = _render(native=True, components=_components(owner_scope="fedcba9876543210"))
    assert _prompt_components_unavailable_reason(before) == ""
    old, _ = _surfaces_through_transports(before)
    new, ws_new = _surfaces_through_transports(after)
    assert old["schema"] == new["schema"] == ws_new["schema"] == "request_surface.v3"
    assert "components_unavailable_reason" not in new
    diagnostic = compare_request_surfaces(old, new)
    assert diagnostic["request_surface_version"] == "v3" and diagnostic["system_components_comparable"] is True
    assert diagnostic["system_component_changes"] == ["owner_scope"]
    assert "components_unavailable_reason" not in diagnostic
    public = public_cache_diagnostic(diagnostic)
    assert public["request_surface_version"] == "v3" and public["system_components_comparable"] is True
    assert public["system_component_changes"] == ["owner_scope"] and "components_unavailable_reason" not in public

    counts = _add_cache_change_counts({}, diagnostic)
    counts = _add_cache_change_counts(counts, compare_request_surfaces(new, new))
    assert counts["system_component:owner_scope"] == 1 and counts[COMPONENT_COMPARABLE_CALLS_CODE] == 2
    assert public_cache_change_counts(counts) == counts


@pytest.mark.parametrize(("previous", "reason"), [
    ({}, "baseline_unavailable"),
    ("v2", "baseline_not_v3"),
])
def test_v3_call_without_v3_baseline_names_the_baseline_reason(previous, reason):
    current = request_surface({"model": "m", "messages": []}, "e", system_components=_components())
    if previous == "v2":
        previous = request_surface({"model": "m", "messages": []}, "e")
    diagnostic = compare_request_surfaces(previous, current)
    assert diagnostic["request_surface_version"] == "v3"
    assert diagnostic["system_components_comparable"] is False and diagnostic["components_unavailable_reason"] == reason
    assert public_cache_diagnostic(diagnostic)["components_unavailable_reason"] == reason


def test_legacy_diagnostic_without_comparability_facts_reads_as_not_recorded():
    public = public_cache_diagnostic({"baseline_available": True, "changes": [],
                                      "components_unavailable_reason": "PRIVATE-BODY",
                                      "request_surface_version": "v9"})
    assert public["request_surface_version"] is None and public["system_components_comparable"] is False
    assert public["components_unavailable_reason"] == "not_recorded"
    # 调用方给的原因不在白名单时不落进请求面。
    assert request_surface({"messages": []}, "e", components_unavailable_reason="PRIVATE-BODY")[
        "components_unavailable_reason"] == "components_not_provided"


def test_deployed_qwen_profile_takes_the_native_branch(monkeypatch):
    # 钉住 B10 的前提：部署的 qwen 档位（OpenAI 兼容后端）在 run 开始时冻结原生协议，主回合走 CacheStructuredPrompt
    #   分支（v3，可比）；文本协议已删除，探测不出原生能力时直接报错，不会回落到纯字符串分支。
    backend = OpenAICompatibleBackend(BackendOptions(
        api_base="https://qwen-pin.example.invalid/v1", api_key="synthetic-key", model_name=_DEPLOYED_QWEN_MODEL,
        max_tokens=1024, stream_enabled=True,
    ))
    monkeypatch.setattr(OpenAICompatibleBackend, "_probe_tool_capability_uncached", lambda self: ProviderToolCapability(
        provider="openai_compatible", endpoint=self._tool_endpoint(), model=self.model_name, stream=True,
        native_supported=True, evidence="pinned_deployed_probe"))
    snapshot = backend.probe_tool_protocol_snapshot(run_id="run-qwen-pin")
    assert snapshot.source_protocol == "native" and snapshot.capability.model == _DEPLOYED_QWEN_MODEL
    native = native_tool_use_active(SimpleNamespace(tool_protocol_snapshot=snapshot))
    prompt = _render(native=native, components=_components())
    assert native is True and prompt_cache_layout(prompt) is not None
    assert _prompt_components_unavailable_reason(prompt) == "" and _prompt_system_components(prompt) == _components()
