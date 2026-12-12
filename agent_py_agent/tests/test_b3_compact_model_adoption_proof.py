"""已提交 Compact 在首发选模时的交接、并发失效与最后物理发送边界。"""
from __future__ import annotations

import hashlib
import json
from dataclasses import replace

import pytest

from agent_py_agent.agent import gateway_model_adoption
from agent_py_agent.agent.agent_core import provider_transient_auto_resume, tool_model_generation
from agent_py_agent.agent.agent_core.native_tool_protocol import native_schema_presentation
from agent_py_agent.agent.agent_core.subagent import model_selection
from agent_py_agent.agent.backends import http
from agent_py_agent.agent.backends.errors import ProviderTransientError
from agent_py_agent.agent.common.cancellation import ToolCancelled
from agent_py_agent.agent.conversation import compact
from agent_py_agent.agent.conversation.compact_guard import ConversationCompactError
from agent_py_agent.agent.conversation.tool_discovery import committed_compact_proof
from agent_py_agent.agent.gateway_parts import request_execution
from agent_py_agent.agent.memory_archive import estimate_tokens
from agent_py_agent.agent.model_request_selection import _HOST
from agent_py_agent.tests.test_b3_rework_provider_capability import _Provider
from agent_py_agent.tests.test_gateway_compact_recovery import _history_request
from agent_py_agent.tests.test_gateway_model_adoption import before_final_check, fake_http
from agent_py_agent.tests.test_gateway_model_observation import (
    _optional_admission,  # noqa: F401
    install_backend,
)
from agent_py_agent.tests.test_subagent_first_request_selection import (
    _automatic_child,
    _install_automatic_provider,
)


def _compact_gateway(tmp_path, monkeypatch, *, tools=False):
    fixture = _history_request(tmp_path, mode="apply", tools=tools, original_window=100_000, history_repeat=2500)
    fixture.agent.config.memory_compact_trigger_percent = 50
    install_backend(monkeypatch, fixture)
    return fixture


def _schema_providers(monkeypatch, source, target, *, source_model="original-model", target_model="candidate-large"):
    # 探针走真实适配器：按模型返回其自己的 nonce 证据，业务请求仍走原 Gateway 测试端。
    providers = {source_model: _Provider(shallow=source), target_model: _Provider(shallow=target)}
    send = http.post_json

    def route(request):
        payload = request.payload
        rows = [row.get("function", row) for row in payload.get("tools", ())]
        if [row["name"] for row in rows] == ["my_agent_capability_probe"]:
            path = "/messages" if "input_schema" in rows[0] else "/chat/completions"
            status, body = providers[payload["model"]].reply(path, payload)
            assert status == 200
            return body
        return send(request)

    http.invalidate_capability_probe_memo()
    monkeypatch.setattr(http, "post_json", route)
    return providers


@pytest.mark.parametrize(("source", "target"), [("allow", "flat"), ("flat", "allow")])
def test_compact_adoption_measures_its_own_g1_g2_wire(tmp_path, monkeypatch, source, target):
    fixture = _compact_gateway(tmp_path, monkeypatch, tools=True)
    calls, _ = fake_http(monkeypatch, fixture)
    providers = _schema_providers(monkeypatch, source, target)
    proofs = []

    def inspect(adoption, state):
        recovery = _HOST.get().compact_recovery
        baseline = recovery.committed_request[0]
        old, new = committed_compact_proof(baseline), committed_compact_proof(state.params)
        assert baseline.live_archive_state is not state.params.live_archive_state
        assert baseline.tool_runtime_snapshot is state.params.tool_runtime_snapshot
        assert old.checkpoint == new.checkpoint and old.checkpoint[1:3] == (1, recovery.committed_thread.compact_checkpoint_id)
        assert old.surface.chosen_wire_digest != new.surface.chosen_wire_digest
        assert old.surface.scope_key != new.surface.scope_key
        shown = native_schema_presentation(state.agent, state.params)
        assert (shown.shallow, shown.pin_inline) == (target == "allow", target == "allow")
        assert adoption.validation["input_tokens_estimate"] == estimate_tokens(adoption.expected_payload)
        proofs.append((old, new, adoption.expected_payload))

    before_final_check(monkeypatch, inspect)
    try:
        request_execution._run_gateway_ask(fixture.context)
        assert [wire["model"] for wire, _ in calls] == ["original-model", "candidate-large"]
        old, new, expected = proofs[0]
        assert expected == calls[-1][0]
        assert old.permit is new.permit and old.permit.used
        assert not old.permit.consume_once()
        for name, mode in (("original-model", source), ("candidate-large", target)):
            assert providers[name].probes == (["native", "shallow", "off_list"] if mode == "allow" else ["native", "shallow"])
    finally:
        http.invalidate_capability_probe_memo()


@pytest.mark.parametrize("phase", ["candidate", "physical"])
def test_gateway_rejects_changed_business_payload_at_both_send_boundaries(tmp_path, monkeypatch, phase):
    fixture = _compact_gateway(tmp_path, monkeypatch)
    calls, _ = fake_http(monkeypatch, fixture)
    changed = []

    def mutate(adoption, state):
        assert not adoption.submitted
        state.messages.append({"role": "user", "content": "注入于冻结之后"})
        changed.append(True)

    if phase == "candidate":
        before_final_check(monkeypatch, mutate)
        request_execution._run_gateway_ask(fixture.context)
        assert [wire["model"] for wire, _ in calls] == ["original-model", "original-model"]
        assert "注入于冻结之后" not in str(calls[-1][0]["messages"])
        thread = calls[-1][1]
        assert thread.model_profile_id == fixture.original
        assert gateway_model_adoption.MODEL_ADOPTION_KEY not in thread.metadata
    else:
        physical = tool_model_generation._generate_and_remember

        def alter_after_intent(backend, prompt, state, kwargs):
            if backend.model_name == "candidate-large":
                assert _HOST.get().adoption.submitted
                kwargs["messages"] = [*kwargs["messages"], {"role": "user", "content": "物理调用前变更"}]
                changed.append(True)
            return physical(backend, prompt, state, kwargs)

        monkeypatch.setattr(tool_model_generation, "_generate_and_remember", alter_after_intent)
        with pytest.raises(ConversationCompactError) as error:
            request_execution._run_gateway_ask(fixture.context)
        assert error.value.code == "COMPACT_REQUEST_PROJECTION_CHANGED"
        assert [wire["model"] for wire, _ in calls] == ["original-model"]
        thread = fixture.agent.conversation_store.threads.require(fixture.thread_id)
        assert thread.model_profile_id == fixture.candidate
        assert thread.metadata[gateway_model_adoption.MODEL_ADOPTION_KEY]["status"] == "send_intent_uncertain"
    assert changed == [True] and thread.compact_generation == 1


def test_mutated_source_history_cannot_mint_an_adopted_proof(tmp_path, monkeypatch):
    fixture = _compact_gateway(tmp_path, monkeypatch)
    calls, _ = fake_http(monkeypatch, fixture)
    select = gateway_model_adoption.GatewayModelAdoption.select

    def change(adoption, agent, params, prompt):
        assert committed_compact_proof(params) is not None
        params.provider_history_messages.append({"role": "user", "content": "提交检查点后更换来源"})
        return select(adoption, agent, params, prompt)

    monkeypatch.setattr(gateway_model_adoption.GatewayModelAdoption, "select", change)
    with pytest.raises(ConversationCompactError) as error:
        request_execution._run_gateway_ask(fixture.context)
    assert error.value.code == "COMPACT_REQUEST_PROJECTION_CHANGED"
    assert [wire["model"] for wire, _ in calls] == ["original-model"]
    thread = fixture.agent.conversation_store.threads.require(fixture.thread_id)
    assert thread.compact_generation == 1 and gateway_model_adoption.MODEL_ADOPTION_KEY not in thread.metadata


def test_cancelled_compacted_candidate_leaves_no_send_intent(tmp_path, monkeypatch):
    fixture = _compact_gateway(tmp_path, monkeypatch)
    calls, _ = fake_http(monkeypatch, fixture)
    reached = before_final_check(monkeypatch, lambda _, state: state.params.cancellation_token.cancel("取消已准备的候选"))
    with pytest.raises((InterruptedError, ToolCancelled)):
        request_execution._run_gateway_ask(fixture.context)
    thread = fixture.agent.conversation_store.threads.require(fixture.thread_id)
    assert len(reached) == 1 and thread.compact_generation == 1
    assert [wire["model"] for wire, _ in calls] == ["original-model"]
    assert thread.model_profile_id == fixture.original and gateway_model_adoption.MODEL_ADOPTION_KEY not in thread.metadata


def test_transient_retry_uses_adopted_compacted_request(tmp_path, monkeypatch):
    fixture = _compact_gateway(tmp_path, monkeypatch)
    attempts = []
    monkeypatch.setattr(provider_transient_auto_resume, "_wait_before_retry", lambda *_: None)

    def interrupt_first(wire):
        if wire["model"] == "candidate-large":
            attempts.append(wire)
            if len(attempts) == 1:
                raise ProviderTransientError("已采用后的第一次传输中断")

    calls, _ = fake_http(monkeypatch, fixture, on_business=interrupt_first)
    request_execution._run_gateway_ask(fixture.context)
    assert [wire["model"] for wire, _ in calls] == ["original-model", "candidate-large", "candidate-large"]
    assert attempts[0] == attempts[1] and calls[-1][1].compact_generation == 1


def test_revoked_target_schema_evidence_retains_the_committed_baseline(tmp_path, monkeypatch):
    fixture = _compact_gateway(tmp_path, monkeypatch, tools=True)
    calls, _ = fake_http(monkeypatch, fixture)
    _schema_providers(monkeypatch, "allow", "allow")

    def revoke(adoption, state):
        assert native_schema_presentation(state.agent, state.params).pin_inline
        http.invalidate_capability_probe_memo(state.agent.backend, reason="http_400_tool")
        assert not native_schema_presentation(state.agent, state.params).shallow

    changed = before_final_check(monkeypatch, revoke)
    try:
        request_execution._run_gateway_ask(fixture.context)
        assert len(changed) == 1 and [wire["model"] for wire, _ in calls] == ["original-model", "original-model"]
        assert gateway_model_adoption.MODEL_ADOPTION_KEY not in calls[-1][1].metadata
    finally:
        http.invalidate_capability_probe_memo()


def _seed_child_compact_history(agent, task):
    agent.config.model_context_window_tokens = agent.backend.context_window_tokens = 40_000
    agent.config.memory_compact_trigger_percent = 50
    agent.config.max_tokens = 1024
    for index in range(12):
        agent.conversation_store.messages.append({
            "thread_id": task.agent_thread_id, "role": "user" if index % 2 == 0 else "assistant",
            "content": "已核资料。" * 1300, "metadata": {"conversation_request_id": f"old-{index // 2}"},
        })


@pytest.mark.parametrize("change", ["checkpoint", "exposure", "permissions", "candidate_history"])
def test_child_rechecks_committed_origin_before_reserving_first_request(tmp_path, monkeypatch, change):
    agent, task, candidate_id = _automatic_child(tmp_path)
    _seed_child_compact_history(agent, task)
    summaries = []

    def summarize(*args, **kwargs):
        summaries.append(True)
        return "子代理原检查点摘要"

    monkeypatch.setattr(compact, "_summarize", summarize)
    material = tmp_path / "read-once.txt"
    material.write_text("原始依据", encoding="utf-8")
    calls, _ = _install_automatic_provider(monkeypatch, agent, task, material)
    commit = model_selection._commit_candidate
    conflicts = []

    def interleave(agent, params, candidate):
        assert committed_compact_proof(params) is not None
        if change == "permissions":
            candidate = replace(candidate, params=replace(candidate.params, allowed_tools=()))
        elif change == "candidate_history":
            candidate.params.provider_history_messages.append({"role": "user", "content": "未经准入的候选历史"})
        elif change == "checkpoint":
            agent.conversation_store.threads.update_atomic(task.agent_thread_id, lambda current: replace(
                current, compact_checkpoint_id="concurrently-replaced"))
        else:
            agent.conversation_store.threads.update_atomic(task.agent_thread_id, lambda current: replace(
                current, metadata={**current.metadata, "pending_discovered_tools": ["read_file"]}))
        result = commit(agent, params, candidate)
        conflicts.append(result)
        return result

    monkeypatch.setattr(model_selection, "_commit_candidate", interleave)
    result = agent.run_subagent(task.id, dry_run=False, probe=False)
    thread = agent.conversation_store.threads.require(task.agent_thread_id)
    marker = thread.metadata[model_selection.SUBAGENT_FIRST_REQUEST_KEY]
    assert summaries == [True] and conflicts == ["COMPACT_REQUEST_PROJECTION_CHANGED"]
    assert thread.model_profile_id != candidate_id and thread.compact_generation == 1
    if change in {"permissions", "candidate_history"}:  # 仅候选被拒，原件继续完成一次读取及其后续应答。
        assert result.ok and [wire["model"] for wire, _ in calls] == ["inherited", "inherited"]
        assert marker["status"] == "submitted"
        assert thread.metadata[model_selection.SUBAGENT_MODEL_ADVICE_KEY]["reason"] == conflicts[0]
    else:
        assert not result.ok and not calls
        assert marker["status"] == "preparing" and not marker.get("provider_call_id")


@pytest.mark.parametrize("backend", ["anthropic_compatible", "openai_compatible"])
def test_child_uses_its_own_schema_evidence_with_exact_grants(tmp_path, monkeypatch, backend):
    from agent_py_agent.agent.conversation.decision_policy import decision_owner_ref
    from agent_py_agent.agent.settings.decision_settings import execute_decision_settings_operation
    from agent_py_agent.agent.settings.model_profiles import model_profile_generation
    from agent_py_agent.agent.settings.model_scope import model_dependencies_scope
    from agent_py_agent.agent.settings.thread_model_selection import PendingSubagentModelAdvice
    from agent_py_agent.agent.subagents.services.base import CreateRunParams

    model = "child-with-detail"
    agent, parent, key = _automatic_child(tmp_path, backend=backend, model=model, persist_child=False)
    revision = execute_decision_settings_operation(agent, "read", {}, thread_id=parent.thread_id)["revision"]
    params = CreateRunParams(goal="读取已有材料", thought="", plan=[], allowed_tools=["read_file", "tool_search"],
                             attributes={"conversation_thread_id": parent.thread_id})
    child = agent.subagents.base_service.prepare_run(params=params)
    advice = PendingSubagentModelAdvice(key, "child-schema", decision_owner_ref(agent), parent.thread_id, "", "",
        revision["owner"], revision["thread"], child.task.id, child.task.agent_thread_id,
        source_model_generation=model_profile_generation(agent, key))
    task = agent.subagents.create_run(params=params, prepared=replace(child, model_advice=advice))
    _seed_child_compact_history(agent, task)
    monkeypatch.setattr(compact, "_summarize", lambda *_a, **_k: "交接给首次采用模型的摘要")
    material = tmp_path / "schema-evidence.txt"
    material.write_text("已核对。", encoding="utf-8")
    calls, _ = _install_automatic_provider(monkeypatch, agent, task, material)
    providers = _schema_providers(monkeypatch, "flat", "allow", source_model="inherited", target_model=model)
    commit = model_selection._commit_candidate

    def inspect(agent, original, candidate):
        assert committed_compact_proof(original).checkpoint == committed_compact_proof(candidate.params).checkpoint
        assert original.tool_runtime_snapshot is candidate.params.tool_runtime_snapshot
        with model_dependencies_scope(agent, candidate.dependencies):
            presentation = native_schema_presentation(agent, candidate.params)
            assert presentation.shallow and presentation.pin_inline
        return commit(agent, original, candidate)

    monkeypatch.setattr(model_selection, "_commit_candidate", inspect)
    try:
        result = agent.run_subagent(task.id, dry_run=False, probe=False)
        assert result.ok and [wire["model"] for wire, _ in calls] == [model, model]
        assert providers["inherited"].probes == ["native", "shallow"]
        assert providers[model].probes == ["native", "shallow", "off_list"]
        wire, thread = calls[0]
        names = {row.get("function", row)["name"] for row in wire["tools"]}
        assert names == {"read_file", "tool_search"}
        assert thread.compact_generation == 1 and thread.model_profile_id == key
        assert "read-material" in str(calls[1][0]["messages"])
    finally:
        http.invalidate_capability_probe_memo()


def _business_transport(wire, thread, marker):
    payload = json.dumps(wire, ensure_ascii=False, separators=(",", ":")).encode()
    return {"model": wire["model"], "digest": hashlib.sha256(payload).hexdigest(),
            "checkpoint": thread.compact_checkpoint_id, "generation": thread.compact_generation,
            "intent": thread.metadata.get(marker, {}).get("provider_call_id", "")}


def _retry_entry(tmp_path, monkeypatch, entry, *, followup):
    material = tmp_path / "material.txt"
    material.write_text("核对依据", encoding="utf-8")
    if entry == "child":
        agent, task, selected = _automatic_child(tmp_path)
        _seed_child_compact_history(agent, task)
        monkeypatch.setattr(compact, "_summarize", lambda *_a, **_k: "原检查点摘要")
        _install_automatic_provider(monkeypatch, agent, task, material)
        return (agent, task.agent_thread_id, "MiniMax-M3", selected, model_selection.SUBAGENT_FIRST_REQUEST_KEY,
                lambda: agent.run_subagent(task.id, dry_run=False, probe=False))

    fixture = _compact_gateway(tmp_path, monkeypatch, tools=followup)
    fake_http(monkeypatch, fixture)
    return (fixture.agent, fixture.thread_id, "candidate-large", fixture.candidate, gateway_model_adoption.MODEL_ADOPTION_KEY,
            lambda: request_execution._run_gateway_ask(fixture.context))


@pytest.mark.parametrize("entry", ["gateway", "child"])
@pytest.mark.parametrize(("change", "reason"), [
    ("normal", ""), ("checkpoint", "CHECKPOINT_CHANGED"), ("exposure", "EXPOSURE_CHANGED"),
    ("permissions", "AUTHORIZATION_CHANGED"), ("wire", "PAYLOAD_CHANGED"), ("cancel", ""),
])
def test_each_compact_retransmission_uses_current_authority_and_wire(tmp_path, monkeypatch, record_property,
                                                                   entry, change, reason):
    agent, thread_id, model, selected, marker_key, run = _retry_entry(tmp_path, monkeypatch, entry, followup=change == "normal")
    rows, target_states, errors, rejected_calls = [], [], [], []
    physical = tool_model_generation._generate_and_remember
    verify = tool_model_generation._verify_committed_compact_tool_wire
    send = http.post_json

    def record_gate(backend, prompt, state, kwargs, *, consume=True):
        try:
            return verify(backend, prompt, state, kwargs, consume=consume)
        except ConversationCompactError as exc:
            errors.append(exc)
            rejected_calls.append(state.call_id)
            raise

    def at_physical(backend, prompt, state, kwargs):
        if backend.model_name == model:
            target_states.append(state)
            if change == "wire" and len(target_states) == 2:
                kwargs["messages"] = [*kwargs["messages"], {"role": "user", "content": "物理重传前变更"}]
        return physical(backend, prompt, state, kwargs)

    def observe(request):
        wire = request.payload
        if [row.get("function", row)["name"] for row in wire.get("tools", [])] == ["my_agent_capability_probe"]:
            return send(request)
        thread = agent.conversation_store.threads.require(thread_id)
        rows.append(_business_transport(wire, thread, marker_key))
        if wire["model"] == model and len(target_states) == 1:
            raise ProviderTransientError("已到达测试传输，供应商结果未知")
        response = send(request)
        if entry == "gateway" and change == "normal" and wire["model"] == model and len(target_states) == 2:
            assert "read_file" in {row.get("function", row)["name"] for row in wire["tools"]}
            response.update(stop_reason="tool_use", content=[{"type": "tool_use", "id": "read-material",
                "name": "read_file", "input": {"path": str(tmp_path / "material.txt")}}])
        return response

    def backoff(*_):
        assert len(target_states) == 1
        params = target_states[0].params
        if change == "checkpoint":
            agent.conversation_store.threads.update_atomic(thread_id, lambda t: replace(t, compact_checkpoint_id="changed-checkpoint"))
        elif change == "exposure":
            agent.conversation_store.threads.update_atomic(thread_id, lambda t: replace(t, metadata={
                **t.metadata, "discovery_exposure_epoch": t.metadata.get("discovery_exposure_epoch", 0) + 1}))
        elif change == "permissions":
            source = params._capability_update_source
            if source is None:
                # 主会话没有子代理订阅，在等待点替换有效工具授权，保持其余冻结字段不变。
                assert params.allowed_tools != ()
                object.__setattr__(params, "allowed_tools", ())
            else:
                epoch = source.current()[0]

                def revoke(task):
                    task.allowed_tools = []
                    task.base_allowed_tools = []
                    task.capability_revision += 1

                agent.subagents.mutate(params.run_id, revoke)
                assert source.current()[0] > epoch
        elif change == "cancel":
            params.cancellation_token.cancel("等待重传时取消")

    monkeypatch.setattr(tool_model_generation, "_verify_committed_compact_tool_wire", record_gate)
    monkeypatch.setattr(tool_model_generation, "_generate_and_remember", at_physical)
    monkeypatch.setattr(http, "post_json", observe)
    monkeypatch.setattr(provider_transient_auto_resume, "_wait_before_retry", backoff)

    if entry == "gateway" and reason:
        with pytest.raises(ConversationCompactError) as raised:
            run()
        assert errors == [raised.value]
        public = {}
        request_execution._apply_gateway_request_failure(agent, {"request": {}}, public, raised.value)
        facts = public["compact_recovery"]
        assert public["error_code"] == raised.value.code and public["retryable"] is False
        assert facts["compact_committed"] is True
        assert not facts["next_request_sent"] and not facts["prior_tools_replayed"]
        assert "前一次已尝试" in public["user_error"]
    elif entry == "gateway" and change == "cancel":
        with pytest.raises((InterruptedError, ToolCancelled)):
            run()
    else:
        result = run()
        if entry == "child":
            assert result.ok == (change == "normal")
            if reason:
                assert errors[0].code in result.message and "本次重传未发出" in result.message

    thread = agent.conversation_store.threads.require(thread_id)
    target = [row for row in rows if row["model"] == model]
    code = errors[0].code if errors else ""
    record_property("compact_transport", json.dumps({"entry": entry, "case": change, "http": rows,
                    "final_checkpoint": thread.compact_checkpoint_id, "error": code}, ensure_ascii=False))
    assert [row["model"] for row in rows if row["model"] != model] == (["original-model"] if entry == "gateway" else [])
    assert thread.compact_generation == 1 and thread.model_profile_id == selected
    assert {row["intent"] for row in target} == {target_states[0].call_id}
    assert thread.metadata[marker_key]["provider_call_id"] == target_states[0].call_id
    if reason:
        assert len(target) == 1 and len(errors) == 1
        assert code == "COMPACT_RETRY_" + reason
        record = target_states[0].ledger.record(rejected_calls[0])
        assert record.metadata["logical_call_id"] == target_states[0].logical_call_id
        assert record.error_code == code and not record.provider_attempt_count
        assert errors[0].details == {"previous_call_id": target_states[0].call_id,
            "logical_call_id": target_states[0].logical_call_id, "previous_attempted": True, "previous_physical_attempts": 1,
            "side_effect_state": "unknown", "next_request_sent": False}
        assert errors[0].provider_retry_eligible is False
    elif change == "cancel":
        assert len(target) == 1 and not errors
        assert target_states[0].compact_proof.permit.attempt is None
    else:
        assert len(target) == len(target_states) == 3 and not errors
        assert target[0] == target[1] and target[2]["digest"] != target[1]["digest"]
        assert len({s.call_id for s in target_states}) == 3
        assert target_states[0].logical_call_id == target_states[1].logical_call_id != target_states[2].logical_call_id
        assert target_states[0].tool_rounds == target_states[1].tool_rounds < target_states[2].tool_rounds
        assert target_states[2].compact_proof is None


def test_only_the_submitted_candidate_can_retry_after_its_physical_call_returns(tmp_path, monkeypatch, record_property):
    fixture = _compact_gateway(tmp_path, monkeypatch)
    physical = tool_model_generation._generate_and_remember
    verify = tool_model_generation._verify_committed_compact_tool_wire
    requests, baseline = [], []
    before_final_check(monkeypatch, lambda adoption, state: baseline.append(adoption.baseline_params))

    def capture(backend, prompt, state, kwargs):
        if backend.model_name == "candidate-large":
            requests.append((backend, prompt, state, kwargs))
        return physical(backend, prompt, state, kwargs)

    def try_send(state, reason):
        backend, prompt, _, kwargs = requests[-1]
        with pytest.raises(ConversationCompactError) as error:
            verify(backend, prompt, state, kwargs)
        assert error.value.code == reason

    def interrupt(wire):
        if wire["model"] == "candidate-large" and len(requests) <= 2:
            state = requests[-1][2]
            try_send(replace(state, call_id="overlap"), "COMPACT_RETRY_ATTEMPT_CONFLICT")
            raise ProviderTransientError("目标调用已尝试")

    def backoff(*_):
        _, _, state, _ = requests[-1]
        try_send(state, "COMPACT_RETRY_ATTEMPT_CONFLICT")
        if len(requests) == 2:
            try_send(requests[0][2], "COMPACT_RETRY_ATTEMPT_CONFLICT")
        contender = replace(state, call_id="contender")
        source = baseline[0]
        recovery = _HOST.get().compact_recovery
        assert recovery.committed_selection(state.agent, replace(state.params, run_id="another-run")) is None
        assert recovery.committed_request[0] is state.params
        assert committed_compact_proof(source).permit is state.compact_proof.permit
        for other in (
            replace(contender, params=source, compact_proof=committed_compact_proof(source)),
            replace(contender, params=replace(state.params, run_id="another-run")),
            replace(contender, logical_call_id="another-logical-call"),
            replace(contender, tool_rounds=state.tool_rounds + 1),
        ):
            try_send(other, "COMPACT_RETRY_IDENTITY_CHANGED")

    calls, _ = fake_http(monkeypatch, fixture, on_business=interrupt)
    monkeypatch.setattr(tool_model_generation, "_generate_and_remember", capture)
    monkeypatch.setattr(provider_transient_auto_resume, "_wait_before_retry", backoff)
    request_execution._run_gateway_ask(fixture.context)
    assert len(requests) == 3 and len({item[2].call_id for item in requests}) == 3
    assert len({item[2].logical_call_id for item in requests}) == 1
    assert [wire["model"] for wire, _ in calls] == ["original-model"] + ["candidate-large"] * 3
    assert calls[1][0] == calls[2][0] == calls[3][0]
    last = requests[-1][2]
    assert last.compact_proof.permit.used and last.compact_proof.permit.attempt is None
    try_send(last, "COMPACT_REQUEST_PROJECTION_CHANGED")
    rows = [_business_transport(wire, thread, gateway_model_adoption.MODEL_ADOPTION_KEY) for wire, thread in calls]
    record_property("compact_transport", json.dumps({"entry": "gateway", "case": "contenders", "http": rows}))


def test_compact_host_keeps_binding_when_retry_params_lose_their_proof(tmp_path, monkeypatch, record_property):
    fixture = _compact_gateway(tmp_path, monkeypatch)
    selected = []
    before_final_check(monkeypatch, lambda _, state: selected.append(state.params))

    def interrupt(wire):
        if wire["model"] == "candidate-large":
            raise ProviderTransientError("目标调用已尝试")

    def lose_binding(*_):
        proof = selected[0].live_archive_state.pop("_admitted_compact_surface")
        assert proof.permit.used and proof.permit.retry_ready

    calls, _ = fake_http(monkeypatch, fixture, on_business=interrupt)
    monkeypatch.setattr(provider_transient_auto_resume, "_wait_before_retry", lose_binding)
    with pytest.raises(ConversationCompactError) as error:
        request_execution._run_gateway_ask(fixture.context)
    assert error.value.code == "COMPACT_RETRY_IDENTITY_CHANGED"
    assert error.value.details["previous_attempted"] and not error.value.details["next_request_sent"]
    assert [wire["model"] for wire, _ in calls] == ["original-model", "candidate-large"]
    rows = [_business_transport(wire, thread, gateway_model_adoption.MODEL_ADOPTION_KEY) for wire, thread in calls]
    record_property("compact_transport", json.dumps({"entry": "gateway", "case": "lost-binding", "http": rows,
                                                     "error": error.value.code}))
