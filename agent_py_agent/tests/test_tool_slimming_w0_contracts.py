"""W0 runtime contracts: effect recovery, validator diagnostics, alias migration, action ceilings, native recommendation dedup, and O(1) snapshot index."""
from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.action_protocol import RunScope
from agent_py_agent.agent.agent_core._tool_loop_service import (
    _dedup_native_recommendations_section,
    _mark_unknown_outcome_halt,
)
from agent_py_agent.agent.agent_core.orchestration.tool_grants import (
    CODING_SUBAGENT_TOOLS,
    READ_ONLY_SUBAGENT_TOOLS,
    subagent_allowed_tools,
)
from agent_py_agent.agent.agent_core.parameters import ONE_SHOT_TOOL_NAMES
from agent_py_agent.agent.agent_core.planner_service import PARENT_PLANNER_READ_TOOLS
from agent_py_agent.agent.contracts.error_taxonomy import error_contract as get_error_contract
from agent_py_agent.agent.local_storage import LocalStore
from agent_py_agent.agent.local_storage.tool_operations import (
    TOOL_OPERATION_RUNNING,
    TOOL_OPERATION_SUCCEEDED,
    TOOL_OPERATION_UNKNOWN,
    ToolOperationClaimRequest,
    ToolOperationCompletionRequest,
    new_tool_operation_holder,
)
from agent_py_agent.agent.prompting_parts.builder import PromptBuildRequest, ToolSections
from agent_py_agent.agent.subagents.capability_scope import (
    DIRECT_PARENT_TOOL_AUTHORITY_ATTR,
    creation_tool_authority_snapshot,
    direct_parent_tool_authority,
)
from agent_py_agent.agent.subagents.model_task import SubAgentTask
from agent_py_agent.agent.subagents.role_contracts import apply_role_contract_to_create_params
from agent_py_agent.agent.subagents.role_templates import COORDINATOR_TOOLS
from agent_py_agent.agent.subagents.services.hierarchy.tool_policy import (
    ToolPolicyRequest,
    scheduled_child_tools,
)
from agent_py_agent.agent.tooling import registry as registry_module
from agent_py_agent.agent.tooling.executor import (
    ToolExecutor,
    ToolExecutorRequest,
    _operation_from_outcome,
)
from agent_py_agent.agent.tooling.models import (
    BaseTool,
    EffectResolverPolicy,
    IdempotencyPolicy,
    ToolAvailability,
    ToolHandlerOutcome,
    ToolInputPolicy,
    ToolInvocationContext,
    ToolModelHints,
    ToolModelSpec,
    ToolRuntime,
    ToolRuntimePolicy,
    ToolRuntimeSnapshot,
    TrustedParameterBinding,
)
from agent_py_agent.agent.tooling.registry import ToolRegistry, ToolRegistryParams
from agent_py_agent.agent.tooling.registry_auth import (
    action_ceilings,
    creation_snapshot_tool_grants,
    intersect_tool_grants,
    normalize_tool_grants,
    snapshot_tool_grants,
)
from agent_py_agent.agent.tooling.runtime_contracts import (
    ProviderToolCapability,
    ToolCall,
    ToolProtocolSnapshot,
    ToolResult,
)
from agent_py_agent.tests._tool_runtime_harness import (
    canonical_test_call,
    make_test_model_spec,
    make_test_runtime_policy,
)


def _make_registry(
    tmp_path: Path,
    *,
    store: LocalStore | None = None,
    disabled_tools: list[str] | None = None,
    deferred_categories: list[str] | None = None,
) -> ToolRegistry:
    return ToolRegistry(
        ToolRegistryParams(
            workspace_root=tmp_path,
            max_chars=10000,
            max_entries=100,
            max_matches=100,
            web_max_chars=10000,
            http_timeout=1,
            catalog_limit=100,
            retrieval_limit=10,
            vector_search_enabled=False,
            disabled_tools=disabled_tools or [],
            catalog_deferred_categories=deferred_categories or [],
            operation_store=store,
            operation_store_required=store is not None,
            operation_owner_id="owner-w0",
        )
    )


class _MutatingProbeTool(BaseTool):
    def __init__(
        self,
        name: str = "mutating_probe",
        *,
        outcome: ToolHandlerOutcome | Exception | None = None,
        validator: object | None = None,
        internal_parameters: tuple[str, ...] = (),
    ) -> None:
        self.calls = 0
        self._outcome = outcome
        self._validator = validator
        props: dict[str, object] = {
            "target_id": {"type": "string"},
            "run_id": {"type": "string"},
        }
        if "_internal_token" not in internal_parameters:
            props["_internal_token"] = {"type": "string"}
        self.model_spec = make_test_model_spec(
            name,
            description="执行受控写入探针并返回结构化回执。",
            input_schema={
                "type": "object",
                "properties": props,
                "required": ["target_id"],
                "additionalProperties": False,
            },
        )
        base_policy = make_test_runtime_policy("mutating")
        self.runtime_policy = replace(
            base_policy,
            idempotency_policy=IdempotencyPolicy(scope="operation"),
            input_policy=ToolInputPolicy(
                internal_parameters=internal_parameters,
                trusted_parameter_bindings=(
                    (
                        "run_id",
                        TrustedParameterBinding(
                            source_refs=("run_scope.run_id",),
                            authority="must_match",
                        ),
                    ),
                ),
            ),
        )

    def validate_invocation(
        self,
        params: dict[str, object],
        context: ToolInvocationContext,
    ) -> ToolHandlerOutcome | None:
        if callable(self._validator):
            return self._validator(params, context)
        return None

    def execute(self, params: dict[str, object]) -> ToolHandlerOutcome:
        self.calls += 1
        if isinstance(self._outcome, Exception):
            raise self._outcome
        if self._outcome is not None:
            return self._outcome
        return ToolHandlerOutcome(
            self.model_spec.name,
            True,
            json.dumps({"saved": params["target_id"]}),
        )


class _TransientReadProbeTool(BaseTool):
    runtime_policy = make_test_runtime_policy("read_only")

    def __init__(self, name: str, codes: list[str]) -> None:
        self.calls = 0
        self._codes = list(codes)
        self.model_spec = make_test_model_spec(
            name,
            description="读取受控快照状态。",
            input_schema={
                "type": "object",
                "properties": {"key": {"type": "string"}},
                "required": ["key"],
                "additionalProperties": False,
            },
        )

    def execute(self, params: dict[str, object]) -> ToolHandlerOutcome:
        idx = min(self.calls, len(self._codes) - 1)
        self.calls += 1
        code = self._codes[idx]
        if not code:
            return ToolHandlerOutcome(self.model_spec.name, True, f"ok:{params['key']}")
        effect = "unknown" if code == "TOOL_OPERATION_OUTCOME_UNKNOWN" else "not_started"
        return ToolHandlerOutcome(
            self.model_spec.name,
            False,
            f"simulated read error: {code}",
            error_code=code,
            effect_outcome=effect,
            retryable=True,
        )




def test_unknown_effect_blocks_retry_every_projection(tmp_path: Path) -> None:
    outcome = ToolHandlerOutcome(
        "mutating_probe",
        False,
        "state uncertain after simulated I/O error",
        error_code="TOOL_OPERATION_OUTCOME_UNKNOWN",
        reported_error_code="TOOL_TIMEOUT",
        effect_outcome="unknown",
        retryable=True,
    )
    assert outcome.retryable is False

    store = LocalStore(tmp_path / "ops.db", enable_fts=False)
    probe = _MutatingProbeTool(outcome=outcome)
    registry = _make_registry(tmp_path, store=store)
    registry.register(probe)
    try:
        snapshot = registry.runtime_snapshot(run_id="run-unk")
        call = canonical_test_call(
            snapshot,
            "mutating_probe",
            {"target_id": "item-1"},
            call_id="call-unk-1",
            attempt_id="att-unk",
            operation_id="op-unk-1",
            idempotency_key="idem-unk-1",
        )
        direct_result = ToolResult(
            call_id=call.call_id,
            tool_name=call.tool_name,
            status="failed",
            error_code="TOOL_TIMEOUT",
            effect_outcome="unknown",
            retryable=True,
        )
        assert direct_result.retryable is False
        assert direct_result.to_dict()["retryable"] is False

        first = registry.execute_tool(call, write_boundary=None, runtime_snapshot=snapshot).result
        assert first.effect_outcome == "unknown"
        assert first.retryable is False
        assert first.to_dict()["retryable"] is False
        assert probe.calls == 1

        # Tamper saved SQLite JSON with retryable=True to verify rehydration enforces non-retryable.
        with sqlite3.connect(tmp_path / "ops.db") as conn:
            row = conn.execute(
                "SELECT result_json FROM tool_operations WHERE owner_id=? AND run_id=? AND operation_id=?",
                ("owner-w0", "run-unk", "op-unk-1"),
            ).fetchone()
            saved = json.loads(row[0])
            saved["retryable"] = True
            conn.execute(
                "UPDATE tool_operations SET result_json=? WHERE owner_id=? AND run_id=? AND operation_id=?",
                (json.dumps(saved), "owner-w0", "run-unk", "op-unk-1"),
            )
            conn.commit()

        replayed = registry.execute_tool(call, write_boundary=None, runtime_snapshot=snapshot).result
        assert replayed.retryable is False
        assert probe.calls == 1

        # Read-only retry requires host-typed transient condition; PATH_NOT_FOUND & unknown never auto-retry.
        transient_read = _TransientReadProbeTool("transient_read", ["TOOL_TIMEOUT", ""])
        non_transient_read = _TransientReadProbeTool("non_transient_read", ["PATH_NOT_FOUND", ""])
        unknown_read = _TransientReadProbeTool("unknown_read", ["TOOL_OPERATION_OUTCOME_UNKNOWN", ""])
        for item in (transient_read, non_transient_read, unknown_read):
            registry.register(item)
        snap2 = registry.runtime_snapshot(run_id="run-read-retry")
        r_ok = registry.execute_tool(
            canonical_test_call(snap2, "transient_read", {"key": "a"}),
            write_boundary=None,
            runtime_snapshot=snap2,
        ).result
        assert r_ok.ok is True and transient_read.calls == 2

        r_path = registry.execute_tool(
            canonical_test_call(snap2, "non_transient_read", {"key": "b"}),
            write_boundary=None,
            runtime_snapshot=snap2,
        ).result
        assert r_path.ok is False and non_transient_read.calls == 1

        r_unk = registry.execute_tool(
            canonical_test_call(snap2, "unknown_read", {"key": "c"}),
            write_boundary=None,
            runtime_snapshot=snap2,
        ).result
        assert r_unk.ok is False and r_unk.retryable is False and unknown_read.calls == 1
    finally:
        registry.close_mcp_clients()


def test_validator_specific_codes_and_details(tmp_path: Path) -> None:
    store = LocalStore(tmp_path / "val.db", enable_fts=False)
    returned_fail = _MutatingProbeTool(
        "val_returned_fail",
        validator=lambda params, _ctx: ToolHandlerOutcome(
            "val_returned_fail",
            False,
            f"invalid target_id={params.get('target_id')}",
            error_code="",
            next_action="Supply a non-empty canonical target_id.",
        ),
    )
    raised_fail = _MutatingProbeTool(
        "val_raised_fail",
        validator=lambda _params, _ctx: (_ for _ in ()).throw(
            ValueError("target_id format invalid; token=sk-secret1234567890abcdef")
        ),
    )
    broken_contract = _MutatingProbeTool(
        "val_broken_contract",
        validator=lambda _params, _ctx: "not-a-tool-handler-outcome",
    )
    guarded_inputs = _MutatingProbeTool(
        "val_guarded_inputs",
        internal_parameters=("_internal_token",),
    )
    registry = _make_registry(tmp_path, store=store)
    for item in (returned_fail, raised_fail, broken_contract, guarded_inputs):
        registry.register(item)
    try:
        snapshot = registry.runtime_snapshot(
            allowed_tools=["val_returned_fail", "val_raised_fail", "val_broken_contract", "val_guarded_inputs"],
            run_id="run-val",
        )

        res_ret = registry.execute_tool(
            canonical_test_call(snapshot, "val_returned_fail", {"target_id": "bad"}, operation_id="op-v1"),
            write_boundary=None,
            runtime_snapshot=snapshot,
        ).result
        assert res_ret.error_code == "TOOL_INVOCATION_VALIDATOR_FAILED"
        assert res_ret.retryable is False
        assert res_ret.effect_outcome == "not_started"
        assert returned_fail.calls == 0
        assert res_ret.metadata["next_action"] == "Supply a non-empty canonical target_id."

        res_exc = registry.execute_tool(
            canonical_test_call(snapshot, "val_raised_fail", {"target_id": "bad"}, operation_id="op-v2"),
            write_boundary=None,
            runtime_snapshot=snapshot,
        ).result
        assert res_exc.error_code == "TOOL_INVOCATION_VALIDATOR_FAILED"
        assert res_exc.retryable is False
        assert raised_fail.calls == 0
        assert res_exc.metadata["error_details"]["exception_type"] == "ValueError"
        assert "sk-secret1234567890abcdef" not in json.dumps(res_exc.to_dict(), ensure_ascii=False)

        res_broken = registry.execute_tool(
            canonical_test_call(snapshot, "val_broken_contract", {"target_id": "bad"}, operation_id="op-v3"),
            write_boundary=None,
            runtime_snapshot=snapshot,
        ).result
        assert res_broken.error_code == "TOOL_INVOCATION_VALIDATOR_CONTRACT_BROKEN"
        assert res_broken.retryable is False
        assert broken_contract.calls == 0

        # Forbidden internal parameter & trusted context conflict carry exact field lists.
        res_internal = registry.execute_tool(
            canonical_test_call(
                snapshot,
                "val_guarded_inputs",
                {"target_id": "ok", "_internal_token": "internal"},
            ),
            write_boundary=None,
            runtime_snapshot=snapshot,
        ).result
        assert res_internal.error_code == "TOOL_INTERNAL_PARAMETER_FORBIDDEN"
        assert res_internal.metadata["error_details"]["forbidden_fields"] == ["_internal_token"]

        res_conflict = registry.execute_tool(
            canonical_test_call(
                snapshot,
                "val_guarded_inputs",
                {"target_id": "ok", "run_id": "conflicting-run"},
            ),
            write_boundary=None,
            runtime_snapshot=snapshot,
        ).result
        assert res_conflict.error_code == "TOOL_TRUSTED_PARAMETER_CONFLICT"
        assert res_conflict.metadata["error_details"]["conflict_fields"] == ["run_id"]

        # Decoder error preserved; typo suggests only authorized snapshot tools.
        base_call = canonical_test_call(snapshot, "val_guarded_inputs", {"target_id": "ok"})
        bad_decode_call = replace(base_call, call_id="c-dec")
        res_dec = (
            ToolExecutor()
            .execute(
                ToolExecutorRequest(
                    call=bad_decode_call,
                    runtime_snapshot=snapshot,
                    workspace_root=tmp_path,
                    trusted_run_context={"tool_input_version": 99},
                )
            )
            .result
        )
        assert res_dec.error_code == "TOOL_INVALID_ARGUMENTS"
        assert res_dec.metadata["error_details"]["decoder_error"]["exception_type"] == "ValueError"

        typo_call = replace(
            base_call,
            call_id="c-typo",
            tool_name="val_guarded_input",
            arguments={"target_id": "ok"},
        )
        res_typo = registry.execute_tool(typo_call, write_boundary=None, runtime_snapshot=snapshot).result
        assert res_typo.error_code == "TOOL_NOT_IN_RUNTIME_SNAPSHOT"
        suggested = res_typo.metadata["error_details"]["suggestions"]
        assert "val_guarded_inputs" in suggested
        assert set(suggested) <= set(snapshot.available_tool_names)
    finally:
        registry.close_mcp_clients()


def test_failure_status_does_not_prove_zero_effect(tmp_path: Path) -> None:
    for code in (
        "SERVICE_UNAVAILABLE",
        "CHANNEL_MESSAGES_UNAVAILABLE",
        "TOOL_POST_COMMIT_READBACK_FAILED",
        "TOOL_PARTIAL_COMMIT",
    ):
        contract = get_error_contract(code)
        assert contract.code == code
        assert contract.retryable is False

    store = LocalStore(tmp_path / "fail.db", enable_fts=False)
    raising_mutator = _MutatingProbeTool(
        "raising_mutator",
        outcome=OSError(5, "simulated disk write interruption"),
    )
    partial_mutator = _MutatingProbeTool(
        "partial_mutator",
        outcome=ToolHandlerOutcome(
            "partial_mutator",
            False,
            "primary row written; index update failed",
            error_code="TOOL_PARTIAL_COMMIT",
            reported_error_code="SQLITE_IOERR",
            effect_outcome="failed",
        ),
    )
    registry = _make_registry(tmp_path, store=store)
    registry.register(raising_mutator)
    registry.register(partial_mutator)
    try:
        snapshot = registry.runtime_snapshot(run_id="run-fail")
        call = canonical_test_call(snapshot, "raising_mutator", {"target_id": "t-1"})
        for facts, executed, expected in (
            ({}, True, "unknown"),
            ({"original_tool_execution": {}}, False, "unknown"),
            ({"replayed": True}, False, "unknown"),
            ({"replayed": True, "original_tool_execution": {"handler_executed": False}}, False, "not_started"),
            ({}, False, "not_started"),
        ):
            operation = _operation_from_outcome(call, ToolHandlerOutcome(
                call.tool_name, False, "failed", handler_executed=executed,
                result_envelope={"tool_operation": {"status": "failed", **facts}},
            ))
            assert operation is not None
            assert operation.status == "failed"
            assert operation.effect_outcome == expected

        res_exc = registry.execute_tool(
            canonical_test_call(
                snapshot,
                "raising_mutator",
                {"target_id": "t-1"},
                operation_id="op-raise-1",
                idempotency_key="idem-raise-1",
            ),
            write_boundary=None,
            runtime_snapshot=snapshot,
        ).result
        assert res_exc.effect_outcome == "unknown"
        assert res_exc.retryable is False
        assert res_exc.error_code == "TOOL_OPERATION_OUTCOME_UNKNOWN"
        assert res_exc.metadata["reported_error_code"] == "TOOL_RUNTIME_ERROR"
        saved = store.get_tool_operation(owner_id="owner-w0", run_id="run-fail", operation_id="op-raise-1")
        assert saved is not None and saved.status == TOOL_OPERATION_UNKNOWN

        res_partial = registry.execute_tool(
            canonical_test_call(
                snapshot,
                "partial_mutator",
                {"target_id": "t-2"},
                operation_id="op-part-1",
                idempotency_key="idem-part-1",
            ),
            write_boundary=None,
            runtime_snapshot=snapshot,
        ).result
        assert res_partial.effect_outcome == "failed"
        assert res_partial.error_code == "TOOL_PARTIAL_COMMIT"
        assert res_partial.metadata["reported_error_code"] == "SQLITE_IOERR"
        assert res_partial.retryable is False
    finally:
        registry.close_mcp_clients()


def test_next_action_survives_durable_replay(tmp_path: Path) -> None:
    store = LocalStore(tmp_path / "replay.db", enable_fts=False)
    ok_tool = _MutatingProbeTool(
        "advice_ok_mutator",
        outcome=ToolHandlerOutcome(
            "advice_ok_mutator",
            True,
            json.dumps({"created_id": "item-42"}),
            next_action="Call inspect_item with id=item-42; token=sk-1234567890abcdefghijklmnop " + ("x" * 2400),
        ),
    )
    fail_tool = _MutatingProbeTool(
        "advice_fail_mutator",
        outcome=ToolHandlerOutcome(
            "advice_fail_mutator",
            False,
            "parent container does not exist",
            error_code="PATH_NOT_FOUND",
            effect_outcome="not_started",
            retryable=True,
            next_action="Create the parent directory first before re-issuing with a new operation.",
        ),
    )
    registry = _make_registry(tmp_path, store=store)
    registry.register(ok_tool)
    registry.register(fail_tool)
    try:
        snapshot = registry.runtime_snapshot(run_id="run-adv")
        ok_call = canonical_test_call(
            snapshot,
            "advice_ok_mutator",
            {"target_id": "item-42"},
            operation_id="op-adv-ok",
            idempotency_key="idem-adv-ok",
        )
        first_ok = registry.execute_tool(ok_call, write_boundary=None, runtime_snapshot=snapshot).result
        replayed_ok = registry.execute_tool(ok_call, write_boundary=None, runtime_snapshot=snapshot).result
        assert ok_tool.calls == 1
        advice = first_ok.metadata["next_action"]
        assert len(advice) <= 2048
        assert "sk-1234567890abcdefghijklmnop" not in advice
        assert replayed_ok.metadata["next_action"] == advice
        assert "next_action" not in (first_ok.metadata.get("error_details") or {})
        rendered_ok = replayed_ok.render_for_prompt()
        assert rendered_ok.count("[tool-next-action]") == 1

        fail_call = canonical_test_call(
            snapshot,
            "advice_fail_mutator",
            {"target_id": "missing"},
            operation_id="op-adv-fail",
            idempotency_key="idem-adv-fail",
        )
        first_fail = registry.execute_tool(fail_call, write_boundary=None, runtime_snapshot=snapshot).result
        replayed_fail = registry.execute_tool(fail_call, write_boundary=None, runtime_snapshot=snapshot).result
        assert fail_tool.calls == 1
        assert replayed_fail.metadata["next_action"] == first_fail.metadata["next_action"]
        assert replayed_fail.retryable is False
        assert replayed_fail.metadata.get("replayed_terminal_mutation") is True
        rendered_fail = replayed_fail.render_for_prompt()
        assert rendered_fail.count("[tool-next-action]") == 1
    finally:
        registry.close_mcp_clients()






def test_native_recommendations_exclude_active_schemas(tmp_path: Path) -> None:
    class _KeywordTool(BaseTool):
        runtime_policy = make_test_runtime_policy("read_only")

        def __init__(self, name: str, *, category: str) -> None:
            self.model_spec = make_test_model_spec(
                name,
                category=category,
                description="星河日志归档检索专用工具。",
                keywords=("星河日志", "归档检索", name),
            )

        def execute(self, params: dict[str, object]) -> ToolHandlerOutcome:
            return ToolHandlerOutcome(self.model_spec.name, True, "ok")

    registry = _make_registry(tmp_path, deferred_categories=["deferred_ops"])
    active_tool = _KeywordTool("active_galaxy_probe", category="general")
    deferred_tool = _KeywordTool("deferred_galaxy_probe", category="deferred_ops")
    registry.register(active_tool)
    registry.register(deferred_tool)
    try:
        snapshot = registry.runtime_snapshot(run_id="run-rec")
        query = "请使用星河日志归档检索查看记录"

        native_initial = registry.render_recommended_tools_section(
            query,
            tool_protocol="native",
            runtime_snapshot=snapshot,
        )
        assert "- deferred_galaxy_probe：" in native_initial
        assert "active_galaxy_probe" not in native_initial

        native_after_load = registry.render_recommended_tools_section(
            query,
            loaded_tool_names=("deferred_galaxy_probe",),
            tool_protocol="native",
            runtime_snapshot=snapshot,
        )
        assert "deferred_galaxy_probe" not in native_after_load
        assert "active_galaxy_probe" not in native_after_load

        text_mode = registry.render_recommended_tools_section(
            query,
            tool_protocol="text",
            runtime_snapshot=snapshot,
        )
        assert "active_galaxy_probe" in text_mode

        # Verify active-turn loop dedup drops newly discovered tools without mutating/replacing params.
        protocol = ToolProtocolSnapshot(
            "run-rec",
            "native",
            ProviderToolCapability(
                provider="echo",
                endpoint="local://echo",
                model="echo",
                stream=False,
                native_supported=True,
                evidence="local-contract-test",
            ),
        )
        fake_agent = SimpleNamespace(tools=registry)
        loop_params = SimpleNamespace(
            tool_protocol_snapshot=protocol,
            tool_runtime_snapshot=snapshot,
            allowed_tools=None,
            loaded_tool_names={"deferred_galaxy_probe"},
            live_archive_state={"loaded_tool_order": ["deferred_galaxy_probe"]},
            turn_trigger=None,
            tool_recommendations_section=native_initial + "\n\n# Capability Packages\n- keep-package",
        )
        req = PromptBuildRequest(
            user_prompt=query,
            memories=[],
            tools=ToolSections(
                tool_recommendations_section=loop_params.tool_recommendations_section,
                native_tool_use=True,
            ),
        )
        deduped = _dedup_native_recommendations_section(fake_agent, loop_params, req)
        assert "deferred_galaxy_probe" not in deduped.tools.tool_recommendations_section
        assert "# Capability Packages\n- keep-package" in deduped.tools.tool_recommendations_section
    finally:
        registry.close_mcp_clients()


def test_snapshot_name_lookup_reuses_index(tmp_path: Path) -> None:
    armed = False
    unrelated_touches = 0

    class _CountingRuntimeProxy:
        def __init__(self, inner: ToolRuntime, *, is_target: bool) -> None:
            self._inner = inner
            self._is_target = is_target

        @property
        def model_spec(self) -> ToolModelSpec:
            nonlocal unrelated_touches
            if armed and not self._is_target:
                unrelated_touches += 1
            return self._inner.model_spec

        def __getattr__(self, item: str) -> object:
            return getattr(self._inner, item)

    registry = _make_registry(tmp_path)
    try:
        base_snap = registry.runtime_snapshot(run_id="run-idx")
        all_runtimes = list(base_snap.runtimes)
        assert len(all_runtimes) >= 5
        target_name = all_runtimes[-1].model_spec.name
        wrapped = tuple(
            _CountingRuntimeProxy(rt, is_target=(rt.model_spec.name == target_name))
            for rt in all_runtimes
        )
        indexed_snap = ToolRuntimeSnapshot(
            run_id="run-idx-wrapped",
            runtimes=wrapped,
            available_tool_names=frozenset(rt.model_spec.name for rt in all_runtimes),
            unavailable_tools=(),
            allowed_tools=None,
        )
        armed = True
        for _ in range(50):
            found = indexed_snap.runtime(target_name)
            assert found is not None and found.model_spec.name == target_name
            assert indexed_snap.runtime("definitely_not_registered") is None
        assert unrelated_touches == 0
    finally:
        registry.close_mcp_clients()


def test_mcp_remote_error_contract_and_narrowed_spec_catalog_entry() -> None:
    from agent_py_agent.agent.settings.constants_catalog import load_catalog

    contract = get_error_contract("MCP_REMOTE_ERROR")
    assert contract.code == "MCP_REMOTE_ERROR"
    assert contract.category == "tool"
    assert contract.retryable is False
    assert contract.recommended_action == "change_strategy"
    assert "远端错误文本" in contract.recovery_hint
    assert "核实目标当前状态" in contract.recovery_hint
    assert "禁止原样重复提交" in contract.recovery_hint

    assert registry_module._NARROWED_MODEL_SPEC_MAX_ENTRIES == 128
    matches = [
        entry
        for entry in load_catalog()
        if entry["name"] == "_NARROWED_MODEL_SPEC_MAX_ENTRIES"
    ]
    assert len(matches) == 1
    assert matches[0]["file"] == "agent_py_agent/agent/tooling/registry.py"
    assert matches[0]["value"] == 128
    assert matches[0]["unit"] == "条"
    assert matches[0]["description"]
