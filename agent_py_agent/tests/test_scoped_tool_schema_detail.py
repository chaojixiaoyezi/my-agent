from __future__ import annotations

import json
from dataclasses import replace

import pytest

from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling import schema_detail
from agent_py_agent.agent.tooling.models import BaseTool, ToolHandlerOutcome
from agent_py_agent.tests._tool_runtime_harness import (
    canonical_test_call,
    make_test_model_spec,
    make_test_runtime_policy,
)


class UnfamiliarTool(BaseTool):
    runtime_policy = make_test_runtime_policy()

    def __init__(self, schema, *, name="detail_probe_new"):
        self.model_spec = make_test_model_spec(name, input_schema=schema)
        self.executions = 0

    def execute(self, params):
        self.executions += 1
        return ToolHandlerOutcome(self.model_spec.name, True, json.dumps(params, ensure_ascii=False))


@pytest.fixture
def prepared(tmp_path):
    agent = SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "owner"), execution_mode="local_unmanaged"), tmp_path)
    tool = UnfamiliarTool({
        "type": "object", "properties": {
            "long~/field": {"type": "string", "description": '中文😀"\\\n' * 8000},
            "array": {"type": "array", "items": {"type": "string"}, "examples": [["甲", "乙"]]},
        }, "required": ["long~/field"], "additionalProperties": False,
    })
    agent.tools.register(tool)
    snapshot = agent.tools.runtime_snapshot(allowed_tools=["tool_search", tool.model_spec.name], run_id="detail-run")
    yield agent, tool, snapshot
    agent.tools.close_mcp_clients()


def _invoke(agent, snapshot, name, args, *, call_id="call"):
    call = canonical_test_call(snapshot, name, args, call_id=call_id)
    return agent.tools.execute_tool(call, runtime_snapshot=snapshot, write_boundary=None).result


def test_lossless_bounded_utf8_and_no_business_or_discovery_state_write(prepared, monkeypatch):
    agent, tool, snapshot = prepared
    name = tool.model_spec.name
    pointer = "/properties/long~0~1field/description"
    state_before = (snapshot.snapshot_hash, snapshot.loaded_tool_names, snapshot.preloaded_tool_names,
                    snapshot.presentation_deferred_names)
    args = {"name": name, "pointer": pointer}
    fragments = []
    end = 0
    index_calls = 0
    real = schema_detail._source_for

    def counted(snapshot, name):
        nonlocal index_calls
        key = f"{id(snapshot)}:{name}"
        if schema_detail._DETAIL_SOURCE_CACHE.get(key) is None:
            index_calls += 1
        return real(snapshot, name)

    monkeypatch.setattr(schema_detail, "_source_for", counted)
    for number in range(200):
        outcome = _invoke(agent, snapshot, "tool_search", {"schema_request": args}, call_id=f"page-{number}")
        assert outcome.status == "succeeded", outcome
        result = json.loads(outcome.output)
        page = result["tool_schema_detail"]
        assert page["start_byte"] == end < page["end_byte"]
        assert len(outcome.output.encode("utf-8")) <= agent.config.tool_output_preview_chars
        assert page["encoding"] == "json-utf8-fragment" and page["effect_outcome"] == "not_started"
        assert page["schema_hash"] == tool.model_spec.schema_hash
        assert "loaded_tool_names" not in json.dumps(outcome.metadata)
        fragments.append(page["fragment"].encode("utf-8"))
        end = page["end_byte"]
        if not page["next_cursor"]:
            assert end == page["total_bytes"]
            break
        args["cursor"] = page["next_cursor"]
    else:
        pytest.fail("lossless pagination did not finish")
    assert len(fragments) > 10 and index_calls == 1
    assert json.loads(b"".join(fragments)) == tool.model_spec.input_schema["properties"]["long~/field"]["description"]
    assert tool.executions == 0
    assert state_before == (snapshot.snapshot_hash, snapshot.loaded_tool_names, snapshot.preloaded_tool_names,
                            snapshot.presentation_deferred_names)
    good = _invoke(agent, snapshot, name, {"long~/field": "可用"}, call_id="valid-direct")
    bad = _invoke(agent, snapshot, name, {"long~/field": True}, call_id="invalid-direct")
    assert good.status == "succeeded" and bad.error_code == "TOOL_PARAMETER_TYPE_INVALID"
    assert bad.effect_outcome == "not_started"
    assert tool.executions == 1


@pytest.mark.parametrize("pointer", ["properties", "/properties/long~2field", "/properties/array/examples/00"])
def test_invalid_pointer_never_returns_root(prepared, pointer):
    _, tool, snapshot = prepared
    result = schema_detail.read_schema_detail(snapshot, {"name": tool.model_spec.name, "pointer": pointer}, page_bytes=1400)
    assert not result.ok and result.error_code == "TOOL_INVALID_ARGUMENTS"
    assert result.effect_outcome == "not_started" and result.next_action


def test_cursor_revocation_and_order_identity(prepared):
    agent, tool, snapshot = prepared
    name = tool.model_spec.name
    first = schema_detail.read_schema_detail(snapshot, {"name": name}, page_bytes=1400)
    cursor = first.result_envelope["tool_schema_detail"]["next_cursor"]
    assert cursor
    args = {"name": name, "cursor": cursor}
    other_pointer = schema_detail.read_schema_detail(snapshot, {**args, "pointer": "/properties"}, page_bytes=1400)
    assert other_pointer.error_code == "INVALID_CURSOR"
    revoked = agent.tools.runtime_snapshot(allowed_tools=["tool_search"], run_id="detail-run")
    denied = schema_detail.read_schema_detail(revoked, {**args, "cursor": "garbled"}, page_bytes=1400)
    assert denied.error_code == "TOOL_NOT_IN_RUNTIME_SNAPSHOT" and name not in denied.output
    ordered_schema = dict(reversed(tuple(tool.model_spec.input_schema.items())))
    changed = UnfamiliarTool(ordered_schema)
    changed_snapshot = replace(snapshot, snapshot_hash="", runtimes=tuple(
        replace(runtime, model_spec=changed.model_spec, handler=changed) if runtime.model_spec.name == name else runtime
        for runtime in snapshot.runtimes
    ))
    assert changed.model_spec.schema_hash == tool.model_spec.schema_hash
    assert changed_snapshot.snapshot_hash == snapshot.snapshot_hash
    assert schema_detail.read_schema_detail(changed_snapshot, args, page_bytes=1400).error_code == "CURSOR_SOURCE_CHANGED"
    scope_change = replace(snapshot, run_id="another-run", snapshot_hash="")
    assert schema_detail.read_schema_detail(scope_change, args, page_bytes=1400).error_code == "CURSOR_SOURCE_CHANGED"
    surface_change = replace(snapshot, surface="other-surface")
    assert schema_detail.read_schema_detail(surface_change, args, page_bytes=1400).error_code == "CURSOR_SOURCE_CHANGED"
    other_grants = replace(snapshot, allowed_tools=snapshot.allowed_tools | {"extra_scope_grant"})
    assert schema_detail.read_schema_detail(other_grants, args, page_bytes=1400).error_code == "CURSOR_SOURCE_CHANGED"


@pytest.mark.parametrize("count", [15, 32, 66])
def test_detail_sources_share_one_authorized_scope_encoding(prepared, monkeypatch, count):
    agent, _, _ = prepared
    names = [f"detail_scope_{index}" for index in range(count - 1)]
    for name in names:
        agent.tools.register(UnfamiliarTool({
            "type": "object", "properties": {"data": {"type": "string", "description": "要求" * 1024}},
        }, name=name))
    scope_encodings = []
    encode = schema_detail.hot_json.dumps

    def count_scope(value, **kwargs):
        if (isinstance(value, tuple) and len(value) == 3 and isinstance(value[0], str)
                and value[0].startswith("sha256:") and isinstance(value[2], list)):
            scope_encodings.append(value)
        return encode(value, **kwargs)

    monkeypatch.setattr(schema_detail.hot_json, "dumps", count_scope)
    grants = ["tool_search", *names]
    snapshot = agent.tools.runtime_snapshot(allowed_tools=grants, run_id=f"detail-scope-{count}")
    clone = snapshot.with_presentation(loaded_tool_names=tuple(names))
    for target in (snapshot, clone, snapshot):
        for name in names:
            assert schema_detail.schema_detail_source_available(target, name, page_bytes=1400)
    assert scope_encodings == [(snapshot.snapshot_hash, snapshot.surface, sorted(grants))]


def test_catalog_and_mixed_argument_restrictions(prepared):
    agent, tool, snapshot = prepared
    name = tool.model_spec.name
    handler = agent.tools.tools["tool_search"]
    assert handler.execute({"schema_request": {"name": name}}).error_code == "TOOL_UNAVAILABLE"
    detail = {"schema_request": {"name": name}}
    assert _invoke(agent, snapshot, "tool_search", {**detail, "names": [name]}).error_code == "TOOL_INVALID_ARGUMENTS"
    assert _invoke(agent, snapshot, "tool_search", {**detail, "action": "catalog"}).error_code == "TOOL_INVALID_ARGUMENTS"
    catalog = agent.tools.runtime_snapshot(allowed_tools=["tool_search:catalog", name], run_id="detail-run")
    assert schema_detail.read_schema_detail(catalog, {"name": name}, page_bytes=1400).error_code == "TOOL_UNAVAILABLE"
    assert schema_detail.read_schema_detail(snapshot, {"name": name}, page_bytes=0).error_code == "TOOL_UNAVAILABLE"
