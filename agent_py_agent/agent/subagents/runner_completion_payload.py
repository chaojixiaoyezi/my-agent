# LLM: 子代理完成信封只投影已有结果和精确引用；状态、权限、父级通知和恢复仍由各自权威模块处理。
# 模块用途: 给直属父级和活动回合生成同一份有界完成内容，不发送通知或改任务状态。
from __future__ import annotations

from typing import Any

from ..contracts.subagent_completion import (
    SUBAGENT_COMPLETION_SCHEMA_VERSION,
    completion_lesson_facts,
    completion_takeover_hint_facts,
)
from ..memory_archive.tokens import estimate_tokens
from ..model_visible_refs import current_model_ref, current_model_ref_list
from .context_bundle_contracts import declared_output_refs
from .models import TaskStatus
from .tool_failure_ledger import ledger_tool_failure_halt

# 完成回执消息的最大 token 数；超长截断，保持回执载荷有界。
_COMPLETION_MESSAGE_MAX_TOKENS = 1_000
# 完成回执里最多携带的证据引用条数；防止回执引用列表无限增长。
_COMPLETION_EVIDENCE_REF_COUNT = 20


# LLM: 根父级 wake 与递归父级必须读取同一交接 schema；内容有界且只含当前结果和规范 refs，不授予完成权。
# 函数用途: 生成子代理最终回复与产物位置的统一交接包，长正文保留报告引用。
def completion_handoff_payload(
    task: Any,
    result: Any | None = None,
    output_payload: dict[str, object] | None = None,
) -> dict[str, object]:
    selected_result = result if result is not None else task
    selected_output = output_payload if isinstance(output_payload, dict) else {}
    completion_message, completion_truncated, completion_tokens = _completion_message(
        task,
        selected_result,
        selected_output,
    )
    selected_artifacts = selected_output.get("artifacts")
    artifact_refs: list[str] = []
    if isinstance(selected_artifacts, list):
        for item in selected_artifacts:
            ref = current_model_ref(item.get("path") if isinstance(item, dict) else item)
            if ref and ref not in artifact_refs:
                artifact_refs.append(ref)
    else:
        artifact_refs = current_model_ref_list(
            getattr(task, "artifact_refs", []) or [],
            limit=_COMPLETION_EVIDENCE_REF_COUNT,
        )
    payload: dict[str, object] = {
        "completion_schema_version": SUBAGENT_COMPLETION_SCHEMA_VERSION,
        "completion_message": completion_message,
        "final_report_ref": current_model_ref(
            getattr(task, "agent_run_final_report_md", "")
            or getattr(task, "debrief_file", "")
        ),
        "declared_output_refs": declared_output_refs(task)[:_COMPLETION_EVIDENCE_REF_COUNT],
        "artifact_refs": artifact_refs[:_COMPLETION_EVIDENCE_REF_COUNT],
    }
    # 递归父级没有根会话邮箱，只能从同次收口写回的任务快照读取。
    source = selected_output if output_payload is not None else (getattr(task, "attributes", {}) or {}).get("completion_lessons")
    payload.update(completion_lesson_facts(source))
    if completion_truncated:
        payload["completion_message_truncated"] = True
        payload["completion_message_original_tokens"] = completion_tokens
    if halt := _blocked_tool_failure_halt(task, selected_result):
        payload["tool_failure_halt"] = halt
    payload.update(_exit_takeover_hint(task, selected_result))
    return payload


# LLM: 接替提示由执行器退出收口写进 attributes（executor_recovery.record_takeover_hint），只随 BLOCKED/FAILED 结果交出；
#   之后的受控取消等其它状态的通知不带旧提示。投影走完成合同 completion_takeover_hint_facts，不复制其它键。
# 函数用途: 子代理执行器已退出、宿主附了接替提示时，把它放进给直属父级的完成信封。
def _exit_takeover_hint(task: Any, result: Any) -> dict[str, object]:
    status = str(getattr(result, "status", "") or getattr(task, "status", "") or "").strip().upper()
    if status not in {TaskStatus.BLOCKED.value, TaskStatus.FAILED.value}:
        return {}
    return completion_takeover_hint_facts(getattr(task, "attributes", {}) or {})


# LLM: 收口事实只读本 attempt 写入账本的结构化 halt，且仅在结果状态为 BLOCKED 时附带；
#   后续 attempt 覆盖账本或状态变化后不会把旧事实带进新的完成通知。
# 函数用途: 子代理因授权阶段同码连续失败或同一调用同一失败被停下时，把原因码、工具、错误码、次数和参数名交给直属父级。
def _blocked_tool_failure_halt(task: Any, result: Any) -> dict[str, object]:
    status = str(getattr(result, "status", "") or getattr(task, "status", "") or "").strip().upper()
    if status != TaskStatus.BLOCKED.value:
        return {}
    return ledger_tool_failure_halt(getattr(task, "attributes", {}) or {})


# LLM: 宿主状态仍是完成权威；这里只限制交给父级的模型正文体积，不据正文推断任务终态。
# 函数用途: 从当前结果提取最终回复，超过预算时保留开头、结尾和完整报告引用提示。
def _completion_message(
    task: Any,
    result: Any,
    output_payload: dict[str, object],
) -> tuple[str, bool, int]:
    candidates = (
        getattr(task, "result", ""),
        output_payload.get("response", ""),
        output_payload.get("summary", ""),
        getattr(result, "message", ""),
        getattr(task, "latest_summary", ""),
    )
    text = next((str(value).strip() for value in candidates if str(value or "").strip()), "")
    original_tokens = estimate_tokens(text) if text else 0
    if original_tokens <= _COMPLETION_MESSAGE_MAX_TOKENS:
        return text, False, original_tokens

    marker = "\n...[完成消息已截断；完整内容见 final_report_ref]...\n"
    low = 0
    high = len(text)
    best = marker.strip()
    while low <= high:
        keep = (low + high) // 2
        head_chars = (keep * 3) // 4
        tail_chars = keep - head_chars
        tail = text[-tail_chars:] if tail_chars else ""
        candidate = text[:head_chars] + marker + tail
        if estimate_tokens(candidate) <= _COMPLETION_MESSAGE_MAX_TOKENS:
            best = candidate
            low = keep + 1
        else:
            high = keep - 1
    return best, True, original_tokens


# LLM: 完成引用只是只读交付索引，不能决定状态、验收、权限、重试或根任务收口。
# 函数用途: 从最终报告和已登记产物中生成去重后的规范引用，供原父级通知直接携带。
def completion_evidence_refs(
    task: Any,
    output_payload: dict[str, object],
    metadata: dict[str, object],
) -> list[str]:
    refs = [current_model_ref(metadata.get("final_report_ref"))]
    refs.extend(current_model_ref_list(getattr(task, "artifact_refs", []) or []))
    artifacts = output_payload.get("artifacts")
    if isinstance(artifacts, list):
        for item in artifacts:
            if isinstance(item, dict):
                refs.append(current_model_ref(item.get("path")))
            else:
                refs.append(current_model_ref(item))
    return list(dict.fromkeys(ref for ref in refs if ref))[:_COMPLETION_EVIDENCE_REF_COUNT]
