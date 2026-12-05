"""B1 subagent guidance: stale capability blockers, read-only guidance, TOOL_UNAVAILABLE receipts."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration.tool_grants import (
    CODING_SUBAGENT_TOOLS,
    READ_ONLY_SUBAGENT_TOOLS,
)
from agent_py_agent.agent.agent_core.runner.prompts import _build_subagent_runner_prompt
from agent_py_agent.agent.agent_core.tool_loop.response_decision import (
    ToolLoopRepairCounters,
    _protocol_violation_decision,
)
from agent_py_agent.agent.backends.tool_protocol_adapter import ToolProtocolViolation
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.manager_runner_result_payload import RecordRunnerResultParams
from agent_py_agent.agent.subagents.model_capabilities import CapabilityRequest
from agent_py_agent.agent.subagents.models import (
    SubAgentExecutionContext,
    SubAgentParsedOutput,
    SubAgentTask,
)
from agent_py_agent.agent.subagents.role_templates import role_template_snapshot_for_role
from agent_py_agent.agent.subagents.runner_result_state import (
    RunnerResultFieldParams,
    apply_runner_result_fields,
)

_OPEN_BLOCKER = "已有 OPEN capability_request，等待父级 route_capability_request。"
_WAIT_BLOCKER = "runner 已提交 capability_request，等待直接父级裁决"


# ---------------------------------------------------------------- item 1


def _request(request_id: str, status: str, run_id: str = "run-1") -> CapabilityRequest:
    return CapabilityRequest(
        id=request_id,
        from_run_id=run_id,
        problem="need write",
        needed_capability="write_file",
        requested_tools=["write_file"],
        status=status,
    )


def _blocked_child(*statuses: str, extra_blockers: tuple[str, ...] = ()) -> SubAgentTask:
    task = SubAgentTask(id="run-1", goal="g", thought="t", plan=["p"])
    task.capability_requests = [_request(f"capreq-{index}", status) for index, status in enumerate(statuses)]
    task.blockers = [_OPEN_BLOCKER, _WAIT_BLOCKER, *extra_blockers]
    task.status = "RUNNING"
    task.failure_type = "capability_request"
    return task


def _settle_unstructured(task: SubAgentTask, *, status: str = "DONE", ok: bool = True,
                         turn_end_reason: str = "completed", failure_type: str = "") -> None:
    apply_runner_result_fields(
        RunnerResultFieldParams(
            task=task,
            result_meta={"ok": ok, "message": "", "response": "done", "dry_run": False},
            status_context={
                "status": status,
                "verification_status": "",
                "failure_type": failure_type,
                "turn_end_reason": turn_end_reason,
                "actual_tools": ["read_file"],
            },
            parsed=SubAgentParsedOutput(found=False, ok=False),
            now=123.0,
        )
    )


def test_unstructured_done_clears_handled_capability_blockers() -> None:
    task = _blocked_child("GAP", "GAP", "CLOSED")

    _settle_unstructured(task)

    assert task.status == "DONE"
    assert task.failure_type == ""
    assert task.blockers == []
    assert [request.status for request in task.capability_requests] == ["GAP", "GAP", "CLOSED"]


def test_unstructured_done_with_open_request_stays_blocked() -> None:
    task = _blocked_child("GAP", "OPEN")

    _settle_unstructured(task)

    assert task.status == "BLOCKED"
    assert task.failure_type == "capability_request"
    assert _OPEN_BLOCKER in task.blockers
    assert task.capability_requests[1].status == "OPEN"


def test_unstructured_done_with_granted_and_open_requests_stays_blocked() -> None:
    task = _blocked_child("GRANTED", "OPEN")

    _settle_unstructured(task)

    assert task.status == "BLOCKED"
    assert _OPEN_BLOCKER in task.blockers
    assert [request.status for request in task.capability_requests] == ["GRANTED", "OPEN"]


_FUSE_BLOCKER = "no_progress_fuse: 连续恢复没有进展，已停止自动重试和扩容。"


def test_unstructured_done_clears_every_stale_blocker() -> None:
    # A structured DONE already clears the whole list; the unparsed DONE follows the same rule.
    task = _blocked_child("GRANTED", extra_blockers=(_FUSE_BLOCKER, "模型写的 blocked_reason"))

    _settle_unstructured(task)

    assert task.status == "DONE"
    assert task.blockers == []
    assert task.capability_requests[0].status == "GRANTED"


@pytest.mark.parametrize("status,failure_type,turn_end_reason", [
    ("FAILED", "runner_error", "error"),
    ("BLOCKED", "status_blocked", "blocked"),
    ("BLOCKED", "", ""),
    ("TIMEOUT", "", ""),
])
def test_unstructured_failure_status_keeps_blockers(status: str, failure_type: str, turn_end_reason: str) -> None:
    task = _blocked_child("GAP", extra_blockers=(_FUSE_BLOCKER,))

    _settle_unstructured(task, status=status, ok=False, turn_end_reason=turn_end_reason, failure_type=failure_type)

    assert task.status == status
    assert task.blockers == [_OPEN_BLOCKER, _WAIT_BLOCKER, _FUSE_BLOCKER]


def test_plain_done_after_result_block_wait_clears_model_blocker(tmp_path) -> None:
    # Real entry, two attempts on one task: a result block with blocked_reason while a request is
    # OPEN, the parent answers GAP, then the same run finishes with plain text.
    manager = SubAgentManager(tmp_path / "subagents")
    task = manager.create_run(goal="复核并写 verify.jsonl", thought="沿原工作继续", plan=["复核"])
    task.capability_requests = [_request("capreq-1", "OPEN", run_id=task.id)]
    task.status = "RUNNING"
    manager.save(task)
    reason = "缺少写入 verify.jsonl 的权限，已提交 capability_request"
    manager.runner_result.record_runner_result(RecordRunnerResultParams(
        run_id=task.id, dry_run=False, ok=False, message="runner 本轮结束: blocked",
        status="BLOCKED", turn_end_reason="blocked", failure_type="status_blocked",
        structured_output=SubAgentParsedOutput(found=True, ok=True, status="BLOCKED", blocked_reason=reason),
    ))
    blocked = manager.load(task.id)
    assert blocked.status == "BLOCKED"
    assert reason in blocked.blockers and _OPEN_BLOCKER in blocked.blockers
    blocked.capability_requests[0].status = "GAP"
    blocked.status = "RUNNING"
    manager.save(blocked)

    manager.runner_result.record_runner_result(RecordRunnerResultParams(
        run_id=task.id, dry_run=False, ok=True, message="runner 本轮结束: completed",
        status="DONE", turn_end_reason="completed", failure_type="",
    ))

    saved = manager.load(task.id)
    assert saved.status == "DONE"
    assert saved.failure_type == ""
    assert saved.blockers == []
    assert saved.capability_requests[0].status == "GAP"
    assert json.loads(Path(saved.output_json).read_text())["blockers"] == []


# ---------------------------------------------------------------- item 2


def _child_context(tools: list[str]) -> SubAgentExecutionContext:
    return SubAgentExecutionContext(
        run_id="child-ro",
        generated_at=1.0,
        goal="只读复核 5 个文件并汇报",
        thought="",
        plan=[],
        role="worker",
        parent_id="parent-1",
        root_id="parent-1",
        depth=1,
        allowed_tools=list(tools),
        role_template=role_template_snapshot_for_role("worker"),
        write_boundary={
            "allowed_write_roots": ["/owner/runs/run-dir", "/owner/home"],
            "role": "worker",
        },
    )


def _line_with(prompt: str, marker: str) -> str:
    return next(line for line in prompt.splitlines() if marker in line)


def test_read_only_child_prompt_does_not_advertise_write_tools() -> None:
    context = _child_context(READ_ONLY_SUBAGENT_TOOLS)
    boundary_before = dict(context.write_boundary)

    prompt = _build_subagent_runner_prompt(context)

    assert "write_file 的 content 字段完整写入" not in prompt
    assert "write_file 会自动创建父目录" not in prompt
    notice = _line_with(prompt, "本轮工具快照只读")
    assert "self_map" in notice and "allowed_write_roots" in notice
    assert "capability_request" in notice
    assert "交回父级" in notice
    role_line = _line_with(prompt, "当前角色行为")
    assert "不适用" in role_line
    # Enforcement facts stay intact: the host still passes write roots to the Tool Gateway.
    assert context.write_boundary == boundary_before
    assert '"allowed_write_roots"' in prompt


def test_read_only_child_without_capability_request_returns_to_parent() -> None:
    tools = [name for name in READ_ONLY_SUBAGENT_TOOLS if name != "capability_request"]

    prompt = _build_subagent_runner_prompt(_child_context(tools))

    notice = _line_with(prompt, "本轮工具快照只读")
    assert "capability_request" not in notice
    assert "交回父级" in notice


def test_writable_child_prompt_keeps_write_guidance() -> None:
    prompt = _build_subagent_runner_prompt(_child_context(CODING_SUBAGENT_TOOLS))

    assert "write_file 的 content 字段完整写入" in prompt
    assert "write_file 会自动创建父目录" in prompt
    assert "本轮工具快照只读" not in prompt
    assert "不适用" not in _line_with(prompt, "当前角色行为")


# ---------------------------------------------------------------- item 3


class _Snapshot:
    def __init__(self, names: set[str]) -> None:
        self._names = set(names)
        self.allowed_tools = tuple(sorted(names))
        self.available_tool_names = frozenset(names)
        self.snapshot_hash = "h"

    def runtime(self, name: str) -> object | None:
        return object() if name in self._names else None


def _decision_request(snapshot_names: set[str], *, repairs: int) -> SimpleNamespace:
    params = SimpleNamespace(
        live_archive_state={},
        tool_context=[],
        max_protocol_repairs=2,
        run_id="",
        attempt_id="",
        tool_runtime_snapshot=_Snapshot(snapshot_names),
    )
    return SimpleNamespace(
        response=SimpleNamespace(text="执行 Step 4: write_file 追加", backend="native"),
        turn_id="t1",
        params=params,
        counters=ToolLoopRepairCounters(protocol_repairs=repairs),
        agent=None,
    )


def _unavailable(name: str) -> ToolProtocolViolation:
    return ToolProtocolViolation(
        "TOOL_UNAVAILABLE",
        "native block 1 names a tool outside the run snapshot. "
        "Use an exact tool name from this request or reply without tools.",
        "native",
        name,
    )


_FORMAT_HINT = "不要用 args/arguments/param_name 包裹参数"


def test_tool_unavailable_repair_names_tool_and_snapshot_options() -> None:
    request = _decision_request({"read_file", "capability_request"}, repairs=0)

    decision = _protocol_violation_decision(request, (_unavailable("write_file"),))

    assert decision.action == "continue"
    repair = request.params.tool_context[-1]
    guidance = repair.split("\n", 2)[2]
    assert '"write_file"' in guidance
    assert "不在本轮" in guidance and "不是格式问题" in guidance
    assert "capability_request" in guidance
    assert _FORMAT_HINT not in guidance
    assert decision.counters.protocol_repairs == 1


def test_tool_unavailable_repair_omits_capability_request_outside_snapshot() -> None:
    request = _decision_request({"read_file"}, repairs=0)

    _protocol_violation_decision(request, (_unavailable("write_file"),))

    guidance = request.params.tool_context[-1].split("\n", 2)[2]
    assert "capability_request" not in guidance
    assert '"write_file"' in guidance


def test_tool_unavailable_blocked_receipt_names_tool_and_next_action() -> None:
    request = _decision_request({"read_file", "capability_request"}, repairs=2)

    decision = _protocol_violation_decision(
        request, (_unavailable("write_file"), _unavailable("write_file")),
    )

    assert decision.action == "break"
    assert decision.response.runtime_status == "blocked"
    assert decision.response.runtime_reason == "PROTOCOL_VIOLATION"
    text = decision.response.text
    assert text.count('"write_file"') == 1
    assert "capability_request" in text
    assert "改用当前模型真实支持的工具协议" not in text


def test_mixed_violations_keep_format_guidance() -> None:
    request = _decision_request({"read_file", "capability_request"}, repairs=0)
    malformed = ToolProtocolViolation("PROTOCOL_VIOLATION", "native block 2 is not an object", "native")

    _protocol_violation_decision(request, (_unavailable("grep_search"), malformed))

    guidance = request.params.tool_context[-1].split("\n", 2)[2]
    assert '"grep_search"' in guidance
    assert _FORMAT_HINT in guidance


def test_format_only_violation_text_is_unchanged() -> None:
    request = _decision_request({"read_file"}, repairs=2)
    malformed = ToolProtocolViolation("PROTOCOL_VIOLATION", "native block 1 is not an object", "native")

    decision = _protocol_violation_decision(request, (malformed,))

    guidance = request.params.tool_context[-1].split("\n", 2)[2]
    assert guidance.startswith("上一轮没有形成可执行工具调用（工具协议格式无效")
    assert "不在本轮" not in guidance
    # W3: 纯格式类协议违规（含 native）降级为可续跑 unfinished，收口文案随之统一；上方引导文案不变。
    assert decision.response.text == (
        "本轮工具协议连续不符合运行约定(未闭合或格式异常)，系统没有执行任何正文或伪工具块。"
        "请改用结构化工具调用(tool_use)重新发起请求。"
    )
    assert decision.response.runtime_status == "unfinished"
    assert decision.response.runtime_reason == "PROTOCOL_VIOLATION"
