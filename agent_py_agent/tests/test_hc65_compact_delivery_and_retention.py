from __future__ import annotations

import json

import pytest

from agent_py_agent.agent.backends.base import ModelResponse
from agent_py_agent.agent.backends.errors import ProviderContextWindowError
from agent_py_agent.agent.conversation import compact_request_budget as compact
from agent_py_agent.agent.conversation.compact_guard import ConversationCompactError
from agent_py_agent.agent.gateway_parts import request_execution
from agent_py_agent.agent.model_request_selection import _HOST
from agent_py_agent.tests.test_gateway_compact_recovery import _history_request
from agent_py_agent.tests.test_gateway_model_adoption import fake_http
from agent_py_agent.tests.test_memory_retention_wave5 import NOW, old_file, runtime


@pytest.mark.parametrize("provider_rejected", [False, True])
def test_gateway_budget_failure_preserves_checkpoint_and_wire_history(tmp_path, monkeypatch, provider_rejected):
    fixture = _history_request(tmp_path, original_window=100_000, history_repeat=2_500)
    if not provider_rejected:
        fixture.agent.config.memory_compact_trigger_percent = 50
    store = fixture.agent.conversation_store
    before = store.threads.require(fixture.thread_id)
    summary_calls, main_calls, recovered = [], [], []

    def empty_auxiliary(request):
        summary_calls.append(request)
        return ModelResponse("", "fixture")

    def business(wire):
        main_calls.append(wire)
        if provider_rejected:
            raise ProviderContextWindowError("fixture provider rejected current full input")
        host = _HOST.get().compact_recovery
        assert host.degraded and not host.committed
        assert host.resolved_input
        assert host.render_params.compact_degradation_stubs == {}
        recovered.append(host.degraded_recovery_facts)

    monkeypatch.setattr(compact, "generate_auxiliary_model_response", empty_auxiliary)
    fake_http(monkeypatch, fixture, on_business=business)
    if provider_rejected:
        with pytest.raises(ConversationCompactError) as error:
            request_execution._run_gateway_ask(fixture.context)
        assert error.value.code == "COMPACT_EMPTY_BUDGET_EXHAUSTED"
        attempt = compact.public_compact_attempt_facts(error.value)
        assert attempt["empty_count"] == len(summary_calls)
    else:
        result = request_execution._run_gateway_ask(fixture.context)
        assert result.response == "资料整理完成。"
        assert result.tool_runtime_evidence["declared_file_delivery"]["acceptance_state"] == "not_declared"
        assert result.tool_runtime_evidence["declared_file_delivery"]["target_delivered"] is None
        assert result.tool_runtime_evidence["completion_gate"]["completed"] is True
        assert recovered and recovered[0].compact_committed is False
    assert summary_calls and len(main_calls) == 1
    messages = main_calls[0]["messages"]
    original = "之前核对过的原始资料" * 2_500
    assert sum(original in json.dumps(message, ensure_ascii=False) for message in messages) == 2
    after = store.threads.require(fixture.thread_id)
    assert after.compact_generation == before.compact_generation
    assert after.compact_checkpoint_id == before.compact_checkpoint_id
    assert after.compacted_through_message_id == before.compacted_through_message_id


@pytest.mark.parametrize("kind, code", [
    ("missing", "MEMORY_RETENTION_POLICY_MISSING"),
    ("malformed", "MEMORY_RETENTION_POLICY_UNREADABLE"),
    ("invalid", "MEMORY_RETENTION_POLICY_INVALID"),
    ("foreign_link", "MEMORY_RETENTION_POLICY_UNREADABLE"),
])
def test_retention_rejects_only_this_owner_and_preserves_old_cache(tmp_path, kind, code):
    home, _, service = runtime(tmp_path / "this-owner")
    foreign, _, _ = runtime(tmp_path / "foreign-owner")
    cache = old_file(home.owner_cache_dir / "old-cache", "retain my cache")
    foreign_before = foreign.owner_retention_json.read_bytes()
    home.owner_retention_json.unlink()
    if kind == "malformed":
        home.owner_retention_json.write_text("{", encoding="utf-8")
    elif kind == "invalid":
        home.owner_retention_json.write_text("{}", encoding="utf-8")
    elif kind == "foreign_link":
        home.owner_retention_json.symlink_to(foreign.owner_retention_json)
    paths_before = set(home.owner_home_dir.iterdir())

    plan = service.plan(now=NOW)
    assert set(home.owner_home_dir.iterdir()) == paths_before
    for report in (plan, service.apply(now=NOW)):
        assert report.applied is False and report.actions == ()
        assert [item.error_code for item in report.errors] == [code]
        assert report.errors[0].path == str(home.owner_retention_json)
    assert cache.read_text() == "retain my cache"
    assert foreign.owner_retention_json.read_bytes() == foreign_before
    if kind == "missing":
        assert not home.owner_retention_json.exists()
        assert home.owner_retention_json not in paths_before


def test_declared_file_acceptance_uses_readback(tmp_path):
    from agent_py_agent.agent.agent_core.tool_loop.deliverable_closeout import (
        deliverable_closeout_block,
        deliverable_report,
    )
    from agent_py_agent.tests.test_deliverable_closeout_gate import _params

    target = tmp_path / "required.txt"
    params = _params(tmp_path, scope="default", declared=[str(target)])
    assert deliverable_closeout_block(params)
    assert deliverable_report(params)["acceptance_state"] == "missing"
    target.write_text("actual deliverable")
    assert deliverable_closeout_block(params) is None
    assert deliverable_report(params)["acceptance_state"] == "accepted"


def test_round_continues_with_full_tool_results_without_replaying_writes(tmp_path, monkeypatch):
    from agent_py_agent.agent.agent_core import _tool_loop_service as service
    from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.tooling.runtime_contracts import ProviderToolCapability

    class NativeBackend:
        name = "fixture-native"
        max_tokens = 1_024

        def __init__(self):
            self.calls = []

        def probe_tool_capability(self):
            return ProviderToolCapability(self.name, "local://fixture", "fixture", False, True, "test-native")

        def generate(self, _prompt, on_chunk=None, **options):
            self.calls.append(options.get("messages"))
            index = len(self.calls)
            if index <= 2:
                return ModelResponse("", self.name, tool_use_blocks=[{
                    "id": f"write-{index}", "name": "write_file",
                    "input": {"path": f"effect-{index}.txt", "content": f"original committed effect {index}"},
                }])
            return ModelResponse("两次文件写入完成。", self.name, stop_reason="end_turn")

    agent = SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home"),
                                   model_context_window_tokens=100_000, auto_save_memory=False), tmp_path)
    backend = NativeBackend()
    agent.backend = backend
    cwd = agent.effective_workspace_root.resolve()
    assert cwd.is_relative_to(tmp_path.resolve())
    exhausted = compact.CompactAttemptBudget(0, {"cached": 1, "auxiliary": 1}, empty_count=2)
    failures = []

    def prepare(_agent, params, _prompt, **_kwargs):
        if len(params.executed_tools) == 2:
            failures.append(params)
            raise compact.CompactAttemptExhausted(exhausted, "cached_empty_no_variant")
        return None

    monkeypatch.setattr(service, "_prepare_native_compact_plan", prepare)
    result = agent.run(
        "把两条原始记录分别写入两个文件并收口。",
        params=RunParams(save=False, allowed_tools=["write_file"],
                         write_boundary={"execution_cwd": str(cwd), "allowed_write_roots": [str(cwd)]}),
    )
    assert result.response == "两次文件写入完成。"
    assert len(failures) == 1 and len(backend.calls) == 3
    assert failures[0].compact_degradation_stubs == {}
    assert len(result.executed_tools) == 2
    for index in (1, 2):
        assert (cwd / f"effect-{index}.txt").read_text() == f"original committed effect {index}"
    wire = json.dumps(backend.calls[-1], ensure_ascii=False)
    assert all(wire.count(f"original committed effect {index}") == 1 for index in (1, 2))


def test_missing_delivery_keeps_genuine_model_turn_end(tmp_path):
    from agent_py_agent.agent.agent_core.tool_loop.response_decision import (
        ToolLoopRepairCounters,
        _no_tool_calls_decision,
        _NoToolCallsRequest,
    )
    from agent_py_agent.tests.test_deliverable_closeout_gate import _params

    params = _params(tmp_path, scope="default", declared=[str(tmp_path / "never-written")])
    params.tool_context = []
    params.executed_tools = []
    request = _NoToolCallsRequest(
        agent=None, params=params, response=ModelResponse("文件已交付。", "fixture", stop_reason="end_turn"),
        counters=ToolLoopRepairCounters(), has_protected_marker=False,
    )
    assert [_no_tool_calls_decision(request).action for _ in range(2)] == ["continue", "continue"]
    decision = _no_tool_calls_decision(request)
    assert decision.action == "break"
    assert decision.response.turn_end_reason == "completed"
    assert decision.response.runtime_reason == "DECLARED_DELIVERABLE_MISSING"
    assert params.live_archive_state["declared_file_delivery"]["target_delivered"] is False
