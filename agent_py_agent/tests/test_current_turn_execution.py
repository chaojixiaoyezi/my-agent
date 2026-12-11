from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace

from agent_py_agent.agent.backends.base import ModelResponse
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.prompting_parts import PromptBuilder, ToolSections
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling import BaseTool, ToolHandlerOutcome
from agent_py_agent.agent.tooling.operation_verification import (
    build_operation_verification,
    public_operation_verification,
    redact_executed_operation_labels,
    render_current_turn_execution_facts,
)
from agent_py_agent.tests._tool_runtime_harness import (
    make_test_model_spec,
    make_test_runtime_policy,
    runtime_snapshot_for_tools,
)


class _ProjectionTool(BaseTool):
    def __init__(
        self,
        *,
        name: str,
        mutating: bool,
        mutates_workspace: bool = False,
    ) -> None:
        properties = {}
        required = []
        effect_by_parameter = ()
        if name == "remember":
            properties = {
                "action": {
                    "type": "string",
                    "enum": ["add", "list", "replace", "remove"],
                }
            }
            required = ["action"]
            effect_by_parameter = (("action", (("list", "read_only"),)),)
        self.model_spec = make_test_model_spec(
            name,
            input_schema={
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
        )
        self.runtime_policy = replace(
            make_test_runtime_policy(
                "mutating" if mutating else "read_only",
                effect_by_parameter=effect_by_parameter,
            ),
            mutates_workspace=mutates_workspace,
        )

    def execute(self, params):
        return ToolHandlerOutcome(self.model_spec.name, True, str(params))


def _agent() -> SimpleNamespace:
    tools = {
        "remember": _ProjectionTool(name="remember", mutating=True),
        "read_file": _ProjectionTool(name="read_file", mutating=False),
        "write_file": _ProjectionTool(
            name="write_file",
            mutating=True,
            mutates_workspace=True,
        ),
    }
    snapshot = runtime_snapshot_for_tools(tools)
    return SimpleNamespace(
        tools=SimpleNamespace(runtime_snapshot=lambda: snapshot),
    )


def _payload(rendered: str) -> dict[str, object]:
    body = rendered.split("```json\n", 1)[1].split("\n```", 1)[0]
    return json.loads(body)


def test_native_execution_facts_append_only_latest_batch_without_mutating_records():
    records = [
        {"tool": "write_file", "call_id": f"call-{i}", "turn_id": f"turn-{i // 2}",
         "tool_round": i // 2, "ok": True, "status": "ok", "handler_executed": True,
         "operation_id": f"operation-{i}", "tool_operation_status": "succeeded"}
        for i in range(40)
    ]
    before = deepcopy(records)
    native = render_current_turn_execution_facts(_agent(), records)
    payload = _payload(native)
    assert payload["schema"] == "tool_batch_execution.v1"
    assert payload["turn_id"] == "turn-19"
    assert payload["request_call_count"] == 40 and payload["batch_call_count"] == 2
    assert [call["call_id"] for call in payload["calls"]] == ["call-38", "call-39"]
    assert payload["omitted_batch_call_count"] == 0
    assert records == before
    assert len(native) < 1400


def test_native_execution_facts_keep_failure_unknown_and_bounded_batch():
    records = [
        {"tool": "write_file", "call_id": f"call-{i}", "tool_round": 8,
         "ok": False, "handler_executed": True, "effect_outcome": "unknown",
         "status": "error", "error_code": "TOOL_EXECUTION_FAILED"}
        for i in range(9)
    ]
    payload = _payload(render_current_turn_execution_facts(_agent(), records))
    assert payload["tool_round"] == 8 and payload["omitted_batch_call_count"] == 3
    assert len(payload["calls"]) == 6 and payload["batch_call_count"] == 9
    assert all(call["effect_outcome"] == "unknown" and not call["ok"] for call in payload["calls"])
    assert all(call["verification_status"] != "succeeded" for call in payload["calls"])


def test_native_execution_facts_use_turn_identity_across_round_resets():
    records = [
        {"tool": "read_file", "call_id": "old", "turn_id": "before-compact", "tool_round": 1},
        {"tool": "read_file", "call_id": "new", "turn_id": "after-compact", "tool_round": 1},
    ]
    payload = _payload(render_current_turn_execution_facts(_agent(), records))
    assert payload["batch_call_count"] == 1 and payload["calls"][0]["call_id"] == "new"
    assert payload["turn_id"] == "after-compact"
    for record in records:
        record.pop("turn_id")
        record.pop("tool_round")
    unknown_batch = _payload(render_current_turn_execution_facts(_agent(), records))
    assert unknown_batch["batch_call_count"] == 1
    assert "turn_id" not in unknown_batch and "tool_round" not in unknown_batch
    assert render_current_turn_execution_facts(_agent(), []) == ""


def test_empty_current_turn_has_no_authorized_mutating_claims() -> None:
    rendered = render_current_turn_execution_facts(_agent(), [])
    assert rendered == ""
    assert build_operation_verification(_agent(), [])["operation_count"] == 0


def test_current_turn_projects_typed_success_failure_and_refs() -> None:
    rendered = render_current_turn_execution_facts(
        _agent(),
        [
            {
                "tool": "remember",
                "call_id": "call-ok",
                "tool_round": 1,
                "ok": True,
                "status": "ok",
                "handler_executed": True,
                "operation_id": "operation-ok",
                "tool_operation_status": "succeeded",
                "parameters": {"action": "remove"},
                "effect_source_ref": "memory-entry-1",
            },
            {
                "tool": "remember",
                "call_id": "call-no",
                "tool_round": 1,
                "ok": False,
                "status": "error",
                "error_code": "MEMORY_TRANSIENT_CREDENTIAL",
                "failure_stage": "handler",
                "handler_executed": True,
            },
            {
                "tool": "read_file",
                "call_id": "call-read",
                "tool_round": 1,
                "ok": True,
                "status": "ok",
                "handler_executed": True,
            },
        ],
    )
    payload = _payload(rendered)

    assert payload["request_call_count"] == payload["batch_call_count"] == 3
    calls = payload["calls"]
    assert [item["call_id"] for item in calls] == ["call-ok", "call-no", "call-read"]
    assert calls[0]["action"] == "remove" and calls[0]["refs"] == ["memory-entry-1"]
    assert calls[1]["error_code"] == "MEMORY_TRANSIENT_CREDENTIAL"
    assert calls[2]["effect"] == "read_only"
    assert [item["verification_status"] for item in calls] == ["succeeded", "unverified", "succeeded"]


def test_externalized_output_refs_are_the_logical_ref_not_the_blob_path() -> None:
    # MiniMax 第 5 轮：模型照抄这里的 blob 路径去 read_artifact，7 次找不到；外置输出只给 scoped_call_id。
    blob = "/owner/blobs/tool_outputs/workflows-call-list-0123abcd-4567.json"
    payload = _payload(render_current_turn_execution_facts(_agent(), [
        {"tool": "read_file", "call_id": "call-list", "tool_round": 1, "ok": True, "status": "ok",
         "handler_executed": True, "output_externalized": True, "output_path": blob, "artifact_ref": blob,
         "scoped_call_id": "gwreq-msg-1:call-list", "tool_result_envelope": {"path": blob}},
        {"tool": "write_file", "call_id": "call-write", "tool_round": 1, "ok": True, "status": "ok",
         "handler_executed": True, "output_path": "/work/report.csv"},
        # 大的有界 read_file：输出照常给了模型，宿主另存一份；这份的路径同样不外露。
        {"tool": "read_file", "call_id": "call-read", "tool_round": 1, "ok": True, "status": "ok",
         "handler_executed": True, "output_externalized": False, "output_path": "", "artifact_ref": blob,
         "source_output_archived": True, "source_output_path": blob, "source_artifact_ref": blob,
         "scoped_call_id": "gwreq-msg-1:call-read"},
    ]))
    assert [item["refs"] for item in payload["calls"]] == [
        ["gwreq-msg-1:call-list"], ["/work/report.csv"], ["gwreq-msg-1:call-read"]]


def test_current_turn_projects_only_valid_applied_tool_approval() -> None:
    records = [
        {
            "tool": "read_file",
            "call_id": "call-approved",
            "tool_round": 1,
            "ok": True,
            "status": "ok",
            "handler_executed": True,
            "tool_approval": {
                "schema_version": "tool_approval_result.v1",
                "permission_id": "approval:exact",
                "status": "approved",
                "decision": "approved",
                "applied": True,
            },
        },
        {
            "tool": "read_file",
            "call_id": "call-forged",
            "tool_round": 1,
            "ok": True,
            "status": "ok",
            "handler_executed": True,
            "tool_approval": {
                "permission_id": "approval:forged",
                "status": "approved",
                "applied": True,
            },
        },
    ]

    payload = _payload(render_current_turn_execution_facts(_agent(), records))

    assert payload["calls"][0]["tool_approval"] == {
        "permission_id": "approval:exact",
        "status": "approved",
        "decision": "approved",
        "applied": True,
    }
    assert "tool_approval" not in payload["calls"][1]


def test_current_turn_prompt_projection_is_bounded_but_keeps_complete_counts() -> None:
    records = [
        {
            "tool": "read_file",
            "call_id": f"read-{index}",
            "tool_round": 1,
            "ok": True,
            "status": "ok",
            "handler_executed": True,
            "raw_archive_path": f"/owner/archive/round-{index // 10}.jsonl",
        }
        for index in range(80)
    ]
    records.extend(
        {
            "tool": "remember",
            "call_id": f"write-{index}",
            "tool_round": 2,
            "operation_id": f"operation-{index}",
            "ok": True,
            "status": "ok",
            "handler_executed": True,
            "tool_operation_status": "succeeded",
            "parameters": {"action": "add"},
            "raw_archive_path": f"/owner/archive/write-{index // 10}.jsonl",
        }
        for index in range(20)
    )

    payload = _payload(render_current_turn_execution_facts(_agent(), records))

    assert payload["request_call_count"] == 100
    assert payload["batch_call_count"] == 20
    assert len(payload["calls"]) == 6 and payload["omitted_batch_call_count"] == 14
    assert all(item["effect"] == "mutating" and item["verification_status"] == "succeeded" for item in payload["calls"])
    verification = build_operation_verification(_agent(), records)
    assert verification["operation_count"] == verification["counts"]["succeeded"] == 20
    assert payload["raw_archive_refs"] == [
        "/owner/archive/write-0.jsonl",
        "/owner/archive/write-1.jsonl",
    ]


def test_mutating_ok_without_operation_terminal_is_not_verified_success() -> None:
    payload = _payload(
        render_current_turn_execution_facts(
            _agent(),
            [
                {
                    "tool": "remember",
                    "call_id": "call-no-ledger",
                    "ok": True,
                    "handler_executed": True,
                    "parameters": {"action": "remove"},
                }
            ],
        )
    )

    assert payload["calls"][0]["verification_status"] == "unverified"


def test_final_operation_verification_stays_structured_and_hides_protocol_labels() -> None:
    verification = build_operation_verification(
        _agent(),
        [
            {
                "tool": "remember",
                "call_id": "call-list",
                "operation_id": "operation-list",
                "ok": True,
                "handler_executed": True,
                "tool_operation_status": "succeeded",
                "parameters": {"action": "list"},
            },
            {
                "tool": "remember",
                "call_id": "call-remove",
                "operation_id": "operation-remove",
                "ok": False,
                "handler_executed": False,
                "failure_stage": "runtime_gate",
                "effect_outcome": "not_started",
                "tool_operation_status": "failed",
                "parameters": {"action": "remove"},
            },
        ],
    )
    rendered = redact_executed_operation_labels(
        "remember/list 已完成，remember/remove 没有执行。",
        verification,
    )

    assert verification["status"] == "not_started"
    assert verification["counts"]["succeeded"] == 0
    assert verification["counts"]["not_started"] == 1
    assert "remember/list" in rendered
    assert "remember/remove" not in rendered
    assert rendered == "remember/list 已完成，相关操作 没有执行。"


def test_final_operation_verification_deduplicates_replayed_operation() -> None:
    records = [
        {
            "tool": "remember",
            "call_id": call_id,
            "operation_id": "same-operation",
            "ok": True,
            "handler_executed": handler_executed,
            "tool_operation_status": "succeeded",
            "tool_operation_replayed": replayed,
            "parameters": {"action": "add"},
        }
        for call_id, handler_executed, replayed in (
            ("call-original", True, False),
            ("call-replay", False, True),
        )
    ]

    verification = build_operation_verification(_agent(), records)
    assert verification["operation_count"] == 1
    assert verification["operations"][0]["attempt_count"] == 2
    assert verification["operations"][0]["replayed"] is True


def test_public_operation_verification_omits_internal_ids_and_refs() -> None:
    verification = build_operation_verification(
        _agent(),
        [
            {
                "tool": "remember",
                "call_id": "private-call",
                "operation_id": "private-operation",
                "ok": False,
                "handler_executed": True,
                "effect_outcome": "unknown",
                "effect_source_ref": "/private/owner/memory.jsonl",
                "tool_operation_status": "unknown",
                "parameters": {"action": "remove"},
            }
        ],
    )

    public = public_operation_verification(verification)
    serialized = json.dumps(public, ensure_ascii=False)

    assert public["status"] == "uncertain"
    assert public["groups"][0] == {
        "tool": "remember",
        "action": "remove",
        "label": "remember/remove",
        "status": "unknown",
        "count": 1,
        "replayed": False,
    }
    assert "private-call" not in serialized
    assert "private-operation" not in serialized
    assert "/private/owner" not in serialized


def test_public_operation_verification_is_idempotent() -> None:
    verification = build_operation_verification(
        _agent(),
        [
            {
                "tool": "remember",
                "call_id": "private-call",
                "operation_id": "private-operation",
                "ok": True,
                "handler_executed": True,
                "effect_outcome": "succeeded",
                "tool_operation_status": "succeeded",
                "parameters": {"action": "remove"},
            }
        ],
    )

    first = public_operation_verification(verification)
    second = public_operation_verification(first)

    assert second == first
    assert second["groups"][0]["label"] == "remember/remove"


def test_operation_verification_bounds_detail_without_losing_totals() -> None:
    records = [
        {
            "tool": "remember",
            "call_id": f"call-{index}",
            "operation_id": f"operation-{index}",
            "ok": True,
            "handler_executed": True,
            "effect_outcome": "succeeded",
            "tool_operation_status": "succeeded",
            "parameters": {"action": "add"},
        }
        for index in range(70)
    ]

    verification = build_operation_verification(_agent(), records)
    assert verification["operation_count"] == 70
    assert verification["omitted_operation_count"] == 6
    assert len(verification["operations"]) == 64


def test_plain_chat_without_operations_is_unchanged() -> None:
    verification = build_operation_verification(_agent(), [])

    assert redact_executed_operation_labels("只是聊聊天。", verification) == "只是聊聊天。"


class _AlwaysFailMutationTool(BaseTool):
    model_spec = make_test_model_spec(
        "always_fail_mutation",
        description="Fail one mutation for response-integrity testing.",
    )
    runtime_policy = make_test_runtime_policy("mutating")

    def execute(self, params):
        assert params == {}
        return ToolHandlerOutcome(
            self.model_spec.name,
            False,
            '{"ok":false}',
            error_code="COMMAND_FAILED",
            effect_outcome="failed",
        )


# LLM: This successful tool is offered beside the failing tool so the model may
# choose a repair naturally; the host must not manufacture a repair turn.
# 类用途: 模拟模型看见失败回执后自主选择的修复动作。
class _RepairMutationTool(BaseTool):
    model_spec = make_test_model_spec(
        "repair_mutation",
        description="Repair one failed mutation for completion-conflict testing.",
    )
    runtime_policy = make_test_runtime_policy("mutating")

    def execute(self, params):
        assert params == {}
        return ToolHandlerOutcome(self.model_spec.name, True, '{"ok":true}')


# LLM: The backend deliberately requests a command-style failure and then
# reports it as the requested observation. A third model call is a regression.
# 类用途: 复现真 TUI 的预期非零退出码场景，验证模型最终回复不被机器验收覆盖。
class _ExpectedFailureReportBackend:
    name = "expected-failure-report"
    context_window_tokens = 200_000

    def probe_tool_capability(self):
        from agent_py_agent.agent.backends.base import ProviderToolCapability, _utc_now_iso

        return ProviderToolCapability(
            provider=str(self.name or "test"), endpoint="local://test-backend",
            model="", stream=False, native_supported=True,
            evidence="test_backend_declares_native_tools",
            observed_at=_utc_now_iso(),
        )

    def __init__(self) -> None:
        self.calls = 0

    # LLM: Call one emits the typed failure; call two is the plain final that must end the turn.
    # 函数用途: 依次返回失败工具调用和如实汇报，任何额外调用都会让测试失败。
    def generate(self, prompt: str, on_chunk=None, tools=None, messages=None, **kwargs) -> ModelResponse:
        del prompt, on_chunk, tools, messages, kwargs
        self.calls += 1
        if self.calls == 1:
            return ModelResponse(
                text="",
                backend=self.name,
                tool_use_blocks=[{
                    "id": "call-mutation-1",
                    "name": "always_fail_mutation",
                    "input": {},
                }],
            )
        assert self.calls == 2
        return ModelResponse(
            text="命令按要求执行并返回退出码 7；这是被观察结果，不是模型服务失败。",
            backend=self.name,
        )


# LLM: A typed failure remains in operation_verification, but plain final is the
# 会话运行时 turn boundary and must not be converted into OPERATION_INCOMPLETE.
# 函数用途: 验证预期失败只需一次工具轮和一次最终回复，不再触发五轮机器返工。
def test_expected_failed_operation_keeps_model_natural_final(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            prompt_files=[],
            my_agent_home=str(tmp_path / "home"),
        ),
        tmp_path / "workspace",
    )
    agent.tools.register(_AlwaysFailMutationTool())
    backend = _ExpectedFailureReportBackend()
    agent.backend = backend

    result = agent.run(
        "执行一次测试修改。",
        save=False,
        request_id="request-failed-mutation",
        run_id="run-failed-mutation",
        task_id="task-failed-mutation",
    )

    assert backend.calls == 2
    assert result.response == "命令按要求执行并返回退出码 7；这是被观察结果，不是模型服务失败。"
    assert result.runtime_status == "ok"
    assert result.runtime_reason == ""
    assert result.operation_verification["status"] == "partial"


# LLM: This backend proves natural model autonomy: after seeing the failed tool
# result it may choose another tool itself, without host-injected conflict text.
# 类用途: 模拟模型自主换方法修复，然后正常最终汇报。
class _NaturalRepairBackend(_ExpectedFailureReportBackend):
    name = "natural-repair"

    # LLM: The second call directly chooses repair; no completion-conflict packet may be needed.
    # 函数用途: 依次返回失败调用、修复调用和最终回复。
    def generate(self, prompt: str, on_chunk=None, tools=None, messages=None, **kwargs) -> ModelResponse:
        del prompt, on_chunk, tools, messages, kwargs
        self.calls += 1
        if self.calls == 1:
            return ModelResponse(
                text="",
                backend=self.name,
                tool_use_blocks=[{
                    "id": "call-mutation-failed",
                    "name": "always_fail_mutation",
                    "input": {},
                }],
            )
        if self.calls == 2:
            return ModelResponse(
                text="",
                backend=self.name,
                tool_use_blocks=[{
                    "id": "call-mutation-repair",
                    "name": "repair_mutation",
                    "input": {},
                }],
            )
        assert self.calls == 3
        return ModelResponse(text="修复和复验已经完成。", backend=self.name)


# LLM: Natural repair remains possible because ordinary tool results continue
# sampling the same active turn; only the post-final machine loop was removed.
# 函数用途: 验证删掉机器验收后，模型仍能自己看到失败、换工具并完成修复。
def test_failed_operation_can_still_be_repaired_naturally(tmp_path) -> None:
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            prompt_files=[],
            my_agent_home=str(tmp_path / "home"),
        ),
        tmp_path / "workspace",
    )
    agent.tools.register(_AlwaysFailMutationTool())
    agent.tools.register(_RepairMutationTool())
    backend = _NaturalRepairBackend()
    agent.backend = backend

    result = agent.run(
        "执行一次测试修改，失败后自行修复。",
        save=False,
        request_id="request-failed-mutation-repair",
        run_id="run-failed-mutation-repair",
        task_id="task-failed-mutation-repair",
    )

    assert backend.calls == 3
    assert result.response == "修复和复验已经完成。"
    assert result.runtime_status == "ok"
    assert result.operation_verification["status"] == "partial"
    assert result.operation_verification["counts"]["succeeded"] == 1
    assert result.operation_verification["counts"]["failed"] == 1


class _RememberListThenFalseClaimBackend:
    name = "remember-list-then-false-claim"
    context_window_tokens = 200_000

    def probe_tool_capability(self):
        from agent_py_agent.agent.backends.base import ProviderToolCapability, _utc_now_iso

        return ProviderToolCapability(
            provider=str(self.name or "test"), endpoint="local://test-backend",
            model="", stream=False, native_supported=True,
            evidence="test_backend_declares_native_tools",
            observed_at=_utc_now_iso(),
        )

    def __init__(self) -> None:
        self.calls = 0

    def generate(self, _prompt: str, on_chunk=None, tools=None, messages=None, **kwargs) -> ModelResponse:
        del on_chunk, tools, messages
        self.calls += 1
        if self.calls == 1:
            return ModelResponse(
                text="",
                tool_use_blocks=[{
                    "id": "call-remember-list-1",
                    "name": "remember",
                    "input": {"action": "list"},
                }],
                backend=self.name,
            )
        return ModelResponse(text="我已经删除了记忆。", backend=self.name)


def test_agent_run_keeps_operation_proof_out_of_model_authored_prose(
    tmp_path,
) -> None:
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            prompt_files=[],
            my_agent_home=str(tmp_path / "home"),
        ),
        tmp_path / "workspace",
    )
    backend = _RememberListThenFalseClaimBackend()
    agent.backend = backend

    result = agent.run(
        "只列出记忆，不要删除。",
        save=False,
        request_id="request-operation-verification",
        run_id="run-operation-verification",
        task_id="task-operation-verification",
    )

    assert backend.calls == 2
    assert result.response == "我已经删除了记忆。"
    assert "操作核验" not in result.response
    assert result.operation_verification["status"] == "none"
    assert result.operation_verification["operations"] == []


def test_execution_facts_are_after_active_user_task(tmp_path) -> None:
    facts = render_current_turn_execution_facts(_agent(), [{"tool": "read_file", "call_id": "one"}])
    rendered = PromptBuilder(AgentConfig(prompt_files=[]), tmp_path).build(
        user_prompt="请保存这个偏好",
        memories=[],
        tools=ToolSections(
            tool_catalog_section="# Tools\n- remember",
            execution_facts_section=facts,
        ),
    )

    assert rendered.index("# User Task\n请保存这个偏好") < rendered.index(
        "# Tool Batch Execution Facts"
    )


# LLM: 回归（2026-09-11 真机）：label 集来自本轮的 mutation 记录，遮蔽对象只能是内部协议形状
#   "tool/action"。裸工具名（含下划线）是用户可读的功能名，不能一起换掉——真机界面出现过
#   "可以用 相关操作 设置" 与 "相关操作_configured: false"，正是把模型正确的回答改成了读不通的句子。
# 函数用途: 验证裸工具名保留、tool/action 组合仍被遮蔽。
def test_bare_tool_name_survives_protocol_label_hiding() -> None:
    verification = {
        "operations": [
            {"tool": "user_config", "action": "set", "effect": "mutating", "ok": True},
            {"tool": "write_file", "action": "executed", "effect": "mutating", "ok": True},
        ]
    }
    rendered = redact_executed_operation_labels(
        "这个键可以用 user_config 改；user_config/set 这次没有执行。",
        verification,
    )
    assert "可以用 user_config 改" in rendered
    assert "user_config/set" not in rendered
    assert "相关操作 这次没有执行" in rendered
    # 裸的 write_file 也必须保留（用户看得懂的功能名）。
    assert redact_executed_operation_labels("用 write_file 落盘", verification) == "用 write_file 落盘"
