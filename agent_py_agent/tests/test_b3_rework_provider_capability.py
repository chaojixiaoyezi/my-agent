from __future__ import annotations

import json
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core._runtime_params import ToolLoopExecuteParams
from agent_py_agent.agent.agent_core._tool_loop_service import _load_discovered_tools
from agent_py_agent.agent.agent_core.native_tool_protocol import (
    native_schema_presentation,
    native_schema_request_scope,
    native_tool_presentation_scope,
    remember_native_schema_presentation,
    resolve_native_tool_surface,
)
from agent_py_agent.agent.agent_core.runtime.loop_models import RuntimeContextRequest
from agent_py_agent.agent.agent_core.runtime.loop_support import _tool_snapshots_for_run
from agent_py_agent.agent.backends import http
from agent_py_agent.agent.backends.anthropic import AnthropicCompatibleBackend
from agent_py_agent.agent.backends.base import BackendOptions, native_request_wire_view
from agent_py_agent.agent.backends.errors import (
    ProviderQuotaExhaustedError,
    ProviderRequestShapeInvalidError,
    ProviderTransientError,
)
from agent_py_agent.agent.backends.http import invalidate_capability_probe_memo
from agent_py_agent.agent.backends.openai_chat import OpenAICompatibleBackend
from agent_py_agent.agent.common.cancellation import ToolCancelled
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.settings.live_switches import refresh_live_switches, register_live_config
from agent_py_agent.agent.tooling.models import ToolInvocationContext
from agent_py_agent.agent.tooling.runtime_contracts import ToolChoice
from agent_py_agent.tests.test_session_task_real_chain import (
    RealChain,
    _agent_config,
    _ready_gateway_paths,
    _select_scripted_model,
)

_LISTED = "my_agent_capability_probe"


class _Provider:
    def __init__(self, *, shallow="allow", off_list="allow"):
        self.shallow = shallow
        self.off_list = off_list
        self.probes = []
        self.business = []

    def reply(self, path, payload):
        messages = path.endswith("/messages")
        rows = [row.get("function", row) for row in payload.get("tools", [])]
        tool_names = [row["name"] for row in rows]
        if tool_names == [_LISTED]:
            descriptor = rows[0].get("parameters", rows[0].get("input_schema"))
            wire = json.dumps(payload["messages"])
            name, nonce = re.findall(r"Call (\w+) exactly once with nonce ([0-9a-f]+)", wire)[-1]
            args = {"nonce": nonce}
            if name != _LISTED:
                self.probes.append("off_list")
                assert name not in tool_names
                assert any(row["role"] == ("user" if messages else "tool")
                           and "Synthetic no-op" in str(row["content"]) for row in payload["messages"])
                if self.off_list == "reject":
                    return 400, {"error": {"code": "OFF_LIST_TOOL_REJECTED", "message": "tool not listed"}}
                if self.off_list == "wrong_nonce":
                    args["nonce"] += "0"
            elif "detail" in descriptor["properties"]:
                self.probes.append("shallow")
                assert descriptor["properties"]["detail"] == {"type": "object"}
                if self.shallow == "reject":
                    return 422, {"error": {"code": "INVALID_SCHEMA", "message": "shallow schema rejected"}}
                # 照抄探针要求的参数；empty_as_string 模拟 MiniMax（12-11 实测）：浅表下嵌套的空数组、空对象交成 ""。
                asked = json.loads(re.findall(r"Pass these exact arguments: (\{.*?\})\. Do not answer",
                                              json.dumps(payload["messages"], ensure_ascii=False).replace('\\"', '"'))[-1])
                if self.shallow == "allow":
                    args = asked
                if self.shallow == "empty_as_string":
                    args = {**asked, "detail": {key: "" if value in ([], {}) else value
                                                for key, value in asked["detail"].items()}}
            else:
                self.probes.append("native")
            return 200, _response(messages, name, args, len(self.probes))
        self.business.append(payload)
        step = len(self.business)
        if step == 1:
            return 200, _response(messages, "tool_search", {"names": ["schedule"]}, step)
        if step == 2:
            return 200, _response(messages, "schedule", {"action": "list"}, step)
        return 200, _response(messages, "", {}, step)


def _response(messages, name, args, sequence):
    call_id = f"toolu_{sequence}"
    if messages:
        content = ([{"type": "tool_use", "id": call_id, "name": name, "input": args}] if name
                   else [{"type": "text", "text": "检查完成。"}])
        return {"content": content, "stop_reason": "tool_use" if name else "end_turn",
                "usage": {"input_tokens": 20, "output_tokens": 5}}
    message = {"role": "assistant", "content": "" if name else "检查完成。"}
    if name:
        message["tool_calls"] = [{"id": call_id, "type": "function",
                                  "function": {"name": name, "arguments": json.dumps(args)}}]
    return {"choices": [{"message": message, "finish_reason": "tool_calls" if name else "stop"}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25}}


@contextmanager
def _serve(provider):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            status, response = provider.reply(self.path, payload)
            body = json.dumps(response).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1"
        finally:
            server.shutdown()
            worker.join(timeout=5)


@pytest.mark.parametrize("backend_type", [OpenAICompatibleBackend, AnthropicCompatibleBackend])
def test_production_defaults_prove_shallow_and_inline_over_local_http(tmp_path, backend_type):
    provider = _Provider()
    with _serve(provider) as endpoint:
        config = _agent_config(tmp_path)
        config.api_base = endpoint
        config.model_backend = backend_type.name
        agent = SimpleAgent(config, tmp_path / "workspace")
        try:
            _select_scripted_model(agent, config)
            assert config.tool_discovery_cache_pin_enabled is True and config.tool_catalog_mode == "compact"
            chain = RealChain(agent, _ready_gateway_paths(agent), provider, {}, scheduler=None)
            chain.open_session("A")
            result = chain.ask("A", "检查目前有哪些定时任务。")
            assert result["ok"], result
            assert provider.probes == ["native", "shallow", "off_list"]
            first, second, final = provider.business
            tools = [row.get("function", row) for row in first["tools"]]
            assert any("嵌套约束请用" in row["description"] for row in tools)  # shallow=True
            assert all(row["name"] != "schedule" for row in tools)
            assert first["tools"] == second["tools"] == final["tools"]  # pin_inline=True
            delivered = json.dumps(second["messages"], ensure_ascii=False)
            assert "callable_by_name" in delivered and "schema_delivery" in delivered
            assert "tool=schedule; status=succeeded; handler_executed=true" in json.dumps(final["messages"], ensure_ascii=False)
        finally:
            agent.tools.close_mcp_clients()


def _agent(tmp_path, endpoint):
    config = AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "owner"), execution_mode="local_unmanaged")
    agent = SimpleAgent(config, tmp_path)
    agent.backend = OpenAICompatibleBackend(BackendOptions(
        api_base=endpoint, api_key="local-test-key", model_name="local-capability", stream_enabled=False,
    ))
    return agent


def _snapshots(agent, *, grants=None, run_id="run"):
    return _tool_snapshots_for_run(
        agent, RuntimeContextRequest("", None, None, allowed_tools=grants, run_id=run_id, request_id=run_id),
    )


def _params(snapshot, protocol):
    return ToolLoopExecuteParams(
        user_prompt="", memories=[], runtime_injections=[], prompt_files=[], tool_catalog_section="",
        tool_recommendations_section="", tool_context=[], effective_on_chunk=None, allowed_tools=None,
        write_boundary=None, task_attributes=None, request_id="run", run_id="run", task_id="",
        one_shot_tool_calls=set(), executed_tools=[], archive_tool_calls=[],
        tool_runtime_snapshot=snapshot, tool_protocol_snapshot=protocol,
    )


def _wire(agent, surface):
    view = native_request_wire_view(agent.backend, "展示检查", tools=surface.materialize(),
                                    messages=None, tool_choice=ToolChoice.auto(), request_options=None)
    assert view is not None
    return view


@pytest.mark.parametrize(("shallow", "off_list", "expected"),
                         [("reject", "allow", ("unsupported", "unknown")),
                          ("flat", "allow", ("unknown", "unknown")),
                          ("empty_as_string", "allow", ("unknown", "unknown")),
                          ("allow", "reject", ("supported", "unsupported")),
                          ("allow", "wrong_nonce", ("supported", "unknown"))])
def test_ordinary_native_survives_optional_proof_rejection_or_missing_evidence(tmp_path, shallow, off_list, expected):
    provider = _Provider(shallow=shallow, off_list=off_list)
    with _serve(provider) as endpoint:
        agent = _agent(tmp_path, endpoint)
        try:
            scope, protocol = _snapshots(agent)
            assert protocol.capability.native_supported
            assert (protocol.capability.shallow_schema, protocol.capability.off_list_calls) == expected
            presentation = native_schema_presentation(agent, _params(scope, protocol))
            assert presentation.shallow is (expected[0] == "supported") and not presentation.pin_inline
            _, repeat = _snapshots(agent, run_id="run-repeat")
            assert repeat.capability is protocol.capability
            assert provider.probes == ["native", "shallow"] + (["off_list"] if shallow == "allow" else [])
        finally:
            agent.tools.close_mcp_clients()


def test_detail_authority_gates_optional_probe_and_explicit_revocation(tmp_path):
    provider = _Provider()
    with _serve(provider) as endpoint:
        agent = _agent(tmp_path, endpoint)
        try:
            restricted, protocol = _snapshots(agent, grants=["tool_search:catalog", "read_file"])
            assert protocol.capability.native_supported and provider.probes == ["native"]
            assert not native_schema_presentation(agent, _params(restricted, protocol)).shallow
            scope, protocol = _snapshots(agent, run_id="allowed")
            params = _params(scope, protocol)
            assert native_schema_presentation(agent, params).pin_inline
            assert provider.probes == ["native", "shallow", "off_list"]
            invalidate_capability_probe_memo(agent.backend, reason="test-route-revocation")
            assert not native_schema_presentation(agent, params).shallow
            scope, new_protocol = _snapshots(agent, run_id="revalidated")
            assert native_schema_presentation(agent, _params(scope, new_protocol)).pin_inline
            assert not native_schema_presentation(agent, params).shallow
            assert provider.probes == ["native", "shallow", "off_list"] * 2
        finally:
            agent.tools.close_mcp_clients()


@pytest.mark.parametrize(("failure", "stops", "shallow"), [
    (ProviderQuotaExhaustedError("optional probe quota"), False, "unknown"),
    (ProviderTransientError("optional probe transport"), False, "unknown"),
    (TimeoutError("optional probe deadline"), False, "unknown"),
    (ProviderRequestShapeInvalidError(protocol="chat", rule="probe-shape", index=0), False, "unsupported"),
    (InterruptedError("stopped"), True, "unknown"),
    (ToolCancelled("cancelled"), True, "unknown"),
])
def test_optional_probe_failures_leave_native_or_propagate_stop(tmp_path, monkeypatch, failure, stops, shallow):
    provider = _Provider()
    with _serve(provider) as endpoint:
        agent = _agent(tmp_path, endpoint)
        try:
            physical = agent.backend._generate_capability_probe
            optional_attempts = []

            def inject(*args, cache_miss_reason, **kwargs):
                if cache_miss_reason == "native_schema_verification":
                    optional_attempts.append(cache_miss_reason)
                    raise failure
                return physical(*args, cache_miss_reason=cache_miss_reason, **kwargs)

            monkeypatch.setattr(agent.backend, "_generate_capability_probe", inject)
            if stops:
                with pytest.raises(type(failure)):
                    _snapshots(agent)
                assert agent.backend.probe_tool_capability().native_supported
            else:
                for index in range(2):
                    scope, protocol = _snapshots(agent, run_id=f"run-{index}")
                    assert protocol.capability.native_supported and protocol.capability.shallow_schema == shallow
                    assert not native_schema_presentation(agent, _params(scope, protocol)).shallow
            assert provider.probes == ["native"] and len(optional_attempts) == 1
        finally:
            agent.tools.close_mcp_clients()


def test_transient_off_list_probe_revalidates_in_bounded_cooldown(tmp_path, monkeypatch):
    provider = _Provider()
    with _serve(provider) as endpoint:
        agent = _agent(tmp_path, endpoint)
        try:
            physical = agent.backend._generate_capability_probe
            observer = OpenAICompatibleBackend(agent.backend.config)
            bare_capability = observer.probe_tool_capability()
            assert bare_capability.native_supported and not bare_capability.schema_evidence
            missed_off_list = False
            now_offset = 0.0

            def fail_first_off_list(*args, **kwargs):
                nonlocal missed_off_list
                if kwargs.get("messages") and not missed_off_list:
                    missed_off_list = True
                    raise ProviderTransientError("failed while checking the off-list call")
                return physical(*args, **kwargs)

            monkeypatch.setattr(agent.backend, "_generate_capability_probe", fail_first_off_list)
            monkeypatch.setattr(http, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + now_offset))
            for index in range(3):
                snapshot, protocol = _snapshots(agent, run_id=f"during-cooldown-{index}")
                presentation = native_schema_presentation(agent, _params(snapshot, protocol))
                assert presentation.shallow and not presentation.pin_inline
            assert provider.probes == ["native", "shallow"]
            now_offset = http._PROBE_SCHEMA_BUDGET_SECONDS + 1
            agent.backend = observer
            snapshot, protocol = _snapshots(agent, run_id="after-cooldown")
            assert native_schema_presentation(agent, _params(snapshot, protocol)).pin_inline
            assert provider.probes == ["native", "shallow", "off_list"]
        finally:
            agent.tools.close_mcp_clients()


def test_live_policy_reprojects_new_request_and_preserves_sent_search(tmp_path):
    with _serve(_Provider()) as endpoint:
        agent = _agent(tmp_path, endpoint)
        try:
            snapshot, protocol = _snapshots(agent)
            params = _params(snapshot, protocol)
            path = tmp_path / "settings.yaml"
            path.write_text("tool_discovery_cache_pin_enabled: true\n")
            agent.config.config_path = str(path)
            register_live_config(agent.config)
            search = agent.tools.tools["tool_search"]
            spec = max(snapshot.specs, key=lambda item: len(json.dumps(item.input_schema)))
            context = ToolInvocationContext(snapshot)

            with native_schema_request_scope(agent, params):
                initial = resolve_native_tool_surface(agent, params)
                assert initial is not None and initial.presentation.shallow and initial.presentation.pin_inline
                path.write_text("tool_discovery_cache_pin_enabled: false\n")
                assert "tool_discovery_cache_pin_enabled" in refresh_live_switches(agent.config, force=True)
                agent.config.tool_catalog_mode = "full"
                agent.config.tool_output_preview_chars = 2048
                assert resolve_native_tool_surface(agent, params) is initial
                projected = replace(params, _native_tools_memo={})
                with native_schema_request_scope(agent, projected):
                    preview = resolve_native_tool_surface(agent, projected)
                    assert preview is not None and preview.presentation == initial.presentation
                    assert preview.materialize() == initial.materialize()
                params.live_archive_state["_current_model_turn_id"] = "sent-1"
                remember_native_schema_presentation(params, initial)
            with native_tool_presentation_scope(agent, params, turn_id="sent-1"):
                found = search.execute_scoped({"names": ["schedule"]}, context)
                detail = search.execute_scoped({"schema_request": {"name": spec.name}}, context)
            assert found.result_envelope["tool_search"]["schema_delivery"] == "inline"
            assert len(detail.output.encode("utf-8")) > 2048
            _load_discovered_tools(params, {"tool": "tool_search", "tool_result_envelope": found.result_envelope})

            with native_schema_request_scope(agent, params):
                full = resolve_native_tool_surface(agent, params)
                assert full is not None and not full.presentation.shallow and not full.presentation.pin_inline
                assert full.presentation.page_bytes == 2048 and full.ordered_names == initial.ordered_names
                assert _wire(agent, full).tools_digest != _wire(agent, initial).tools_digest
                params.live_archive_state["_current_model_turn_id"] = "sent-2"
                remember_native_schema_presentation(params, full)
            with native_tool_presentation_scope(agent, params, turn_id="sent-2"):
                found = search.execute_scoped({"names": ["schedule"]}, context)
                detail = search.execute_scoped({"schema_request": {"name": spec.name}}, context)
            assert found.result_envelope["tool_search"]["schema_delivery"] == "native_reload"
            assert len(detail.output.encode("utf-8")) <= 2048
            _load_discovered_tools(params, {"tool": "tool_search", "tool_result_envelope": found.result_envelope})
            with native_schema_request_scope(agent, params):
                expanded = resolve_native_tool_surface(agent, params)
                assert expanded is not None
                assert _wire(agent, expanded).tool_names == (*full.ordered_names, "schedule")

            path.write_text("tool_discovery_cache_pin_enabled: true\n")
            assert "tool_discovery_cache_pin_enabled" in refresh_live_switches(agent.config, force=True)
            agent.config.tool_catalog_mode = "compact"
            agent.config.tool_output_preview_chars = 4000
            with native_schema_request_scope(agent, params):
                restored = resolve_native_tool_surface(agent, params)
                assert restored is not None and restored.presentation.pin_inline
                params.live_archive_state["_current_model_turn_id"] = "sent-3"
                remember_native_schema_presentation(params, restored)
            assert tuple(restored.materialize()[:-1]) == tuple(initial.materialize())
            pending = min((item for item in snapshot.specs if item.name not in restored.ordered_names),
                          key=lambda item: len(json.dumps(item.input_schema))).name
            with native_tool_presentation_scope(agent, params, turn_id="sent-3"):
                found = search.execute_scoped({"names": [pending]}, context)
            assert found.result_envelope["tool_search"]["schema_delivery"] == "inline"
            _load_discovered_tools(params, {"tool": "tool_search", "tool_result_envelope": found.result_envelope})
            next_surface = resolve_native_tool_surface(agent, params)
            assert next_surface is not None and _wire(agent, next_surface).tools_digest == _wire(agent, restored).tools_digest
        finally:
            agent.tools.close_mcp_clients()
