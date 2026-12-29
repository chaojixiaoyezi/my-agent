
# LLM: 工具回执、文件引用及删除记录进入同一 exact run 账本；不从正文提取路径或完成状态。
# 模块用途: 归档输出、调用身份和文件交接；首次认证拒绝仅保留typed安全义务，秘密与HTTP正文不进入通知事实。
from __future__ import annotations

import base64
import errno
import json
import logging
from operator import attrgetter
from pathlib import Path
from types import SimpleNamespace

_LOGGER = logging.getLogger(__name__)

from ..artifacts.registry import (
    ARTIFACT_ROLE_METADATA_KEY,
    ARTIFACT_ROLE_TOOL_OUTPUT_ARCHIVE,
    SHELL_PREIMAGE_POLICY_EXCLUDE,
    SHELL_PREIMAGE_POLICY_METADATA_KEY,
    ArtifactRegistration,
    register_artifact,
)
from ..capability.package_output_projection import preserve_package_page_view
from ..common import hot_json
from ..common.fast_dataclass import fast_replace
from ..common.log_redaction import redact_sensitive_text, redact_sensitive_value
from ..common.nofollow_fs import resolve_owner_path
from ..conversation.input_media import (
    import_input_media_bytes,
    input_media_root,
    model_accepts_images,
)
from ..memory_archive import (
    ExternalizeToolOutputRequest,
    estimate_tokens,
    externalize_tool_output_record,
)
from ..plugin_events.decision_ledger import PLUGIN_GATE_DECISION_EVIDENCE_KEY
from ..settings.defaults import default_config_int
from ..tooling.executor import ToolOutputProjection
from ..tooling.models import ToolHandlerOutcome, output_policy_for_outcome
from ..tooling.output_projection import project_tool_output_body
from ..tooling.runtime_contracts import ToolCall, ToolContentBlock, ToolResultRef
from ..tooling.runtime_facts import project_host_shutdown_facts, project_process_runtime_facts
from .run_task_workspace_writer import (
    current_run_artifact_registry_root,
    current_run_tool_output_archive_root,
)
from .tool_loop.recovery import runtime_run_scope
from .tool_loop.round_execution import ToolCallRecordParams
from .tool_output_failsafe import write_tool_output_fail_safe_checkpoint

# 模型摘要存档的最大字符数。
_MODEL_SUMMARY_MAX_CHARS = 12_000
# 工具外置回执预览的最大字符数；完整正文与哈希仍保存在原归档中。
TOOL_PREVIEW_CHAR_LIMIT_CHARS = 1200
# 任务指定的接口名沿同一权威常数取值；目录按带单位后缀的定义投影，避免新增不合规常数。
TOOL_PREVIEW_CHAR_LIMIT = TOOL_PREVIEW_CHAR_LIMIT_CHARS


# LLM: 原始输出按owner/run/attempt/turn归档；在JSON截断前生成同一脱敏结构摘要，外部数据仍不生成可信摘要。
# 读取器有界正文与包页面模型视图分别保留；capability适配只改归档展示元数据，原文/信封/哈希不变。
# 函数用途: 按真实调用身份归档并预留同批内联预算，日志预览不能代替有界正文。
def archive_tool_output_projection(
    agent: object,
    params: object,
    call: ToolCall,
    outcome: ToolHandlerOutcome,
    *,
    model_call: ToolCall | None = None,
) -> ToolOutputProjection:
    """Archive the raw handler body before any model-facing projection is applied."""

    outcome, observation_screenshot = extract_observation_screenshot(agent, outcome)
    runtime_snapshot = getattr(params, "tool_runtime_snapshot", None)
    runtime = runtime_snapshot.runtime(call.tool_name) if runtime_snapshot is not None else None
    output_policy = (
        output_policy_for_outcome(runtime.runtime_policy, outcome)
        if runtime is not None
        else None
    )
    trust = output_policy.trust if output_policy is not None else "runtime"
    redaction = output_policy.redaction if output_policy is not None else "default"
    envelope = _archive_result_envelope(outcome.result_envelope, outcome)
    policy = (
        dict(envelope.get("tool_output_policy") or {})
        if isinstance(envelope.get("tool_output_policy"), dict)
        else {}
    )
    policy.update({"trust": trust, "redaction": redaction})
    envelope["tool_output_policy"] = policy
    settled_effect = _settled_effect_outcome(outcome, envelope)
    settled_source_ref = _settled_effect_source_ref(outcome, envelope)
    next_action = _sanitized_next_action(outcome, envelope=envelope)
    error_details = _sanitized_error_details_dict(envelope.get("error_details"))
    request = ExternalizeToolOutputRequest(
        root=_tool_output_archive_root(agent, params),
        tool=call.tool_name,
        call_id=call.call_id,
        output=outcome.output,
        ok=outcome.ok,
        error_code=str(outcome.error_code or ""),
        reported_error_code=str(outcome.reported_error_code or ""),
        effect_outcome=settled_effect,
        effect_source_ref=settled_source_ref,
        request_id=str(getattr(params, "request_id", "") or ""),
        conversation_request_id=_conversation_request_id(params),
        run_id=call.run_id,
        attempt_id=call.attempt_id,
        turn_id=call.turn_id,
        task_id=str(getattr(params, "task_id", "") or ""),
        min_chars=_config_int(agent, "tool_output_externalize_min_chars"),
        force_externalize=_headroom_forces_externalize(agent, params, outcome.output, call=call),
        preview_chars=_config_int(agent, "tool_output_preview_chars"),
        parameters=dict(call.arguments),
        model_parameters=dict((model_call or call).arguments),
        result_envelope=envelope,
    )
    output_record = externalize_tool_output_record(request)
    output_record.update(write_tool_output_fail_safe_checkpoint(request))
    summary_metadata: dict[str, object] = {"handler_details": envelope}
    if next_action:
        summary_metadata["next_action"] = next_action
    if error_details is not None:
        summary_metadata["error_details"] = error_details
    _attach_model_summary(output_record, SimpleNamespace(
        tool_name=call.tool_name, output=outcome.output, ok=outcome.ok,
        error_code=outcome.error_code, reported_error_code=outcome.reported_error_code,
        recommended_action=outcome.recommended_action,
        recovery_hint=outcome.recovery_hint,
        retryable=bool(outcome.retryable) if not outcome.ok else None,
        failure_stage=outcome.failure_stage,
        effect_outcome=settled_effect,
        effect_source_ref=settled_source_ref,
        next_action=next_action,
        output_trust=trust, output_redaction=redaction,
        metadata=summary_metadata))
    _cap_output_preview(agent, output_record)
    preserve_package_page_view(outcome, output_record)
    # 读取工具已限制单页大小，output_externalized=false 是归档层的明确内联裁决。
    # 日志 output_preview 无论是否外置都会缩短，不能用它作为所有模型回执的正文。
    use_preview = bool(output_record.get("output_externalized")) and not bool(
        policy.get("preserve_prompt_output")
    )
    from .tool_context.live_summary import archive_output_preview

    body = project_tool_output_body(
        tool=call.tool_name,
        output=archive_output_preview(call.tool_name, outcome.output, output_record,
                                      outcome.result_envelope) if use_preview else outcome.output,
        trust=trust,
        redaction=redaction,
    )
    refs = _projection_refs(output_record, outcome)
    blocks: list[ToolContentBlock] = []
    if body:
        blocks.append(ToolContentBlock("text", text=body))
    blocks.extend(ToolContentBlock("ref", ref=ref.ref) for ref in refs)
    metadata: dict[str, object] = {
        "archive_output_record": output_record,
        "raw_output_chars": len(str(outcome.output or "")),
        "raw_output_bytes": int(output_record.get("output_size_bytes") or 0),
        "raw_output_sha256": str(output_record.get("output_hash") or ""),
        "projection_truncated": use_preview,
    }
    if observation_screenshot:
        metadata["observation_screenshot"] = observation_screenshot
    return ToolOutputProjection(content_blocks=tuple(blocks), refs=refs, metadata=metadata)


# LLM: 观察截图（J16 第 9 节）是宿主补充的临时视觉事实。只处理宿主核验过的观察结果：结果信封里有
#   observation_binding.attach 写入的 observation（核验通过）或 observation_rejected（核验拒绝）才动；其它工具的
#   image 块保持原样，不能被当成观察截图注入。核验通过且档案声明含 image 时把 MCP image 内容块落盘成 owner 附件引用；
#   其它情况（拒绝、没声明、坏数据、落盘失败）一律剥离图片块并返回 None，绝不影响观察结果本身。
#   剥离后的 outcome 继续走归档与模型投影，保证 base64 不进归档正文、不进模型可见结果。
#   档案判定复用 conversation.input_media.model_accepts_images（与观察协商、注入前复核同源，vision2）。
# 函数用途: 从观察工具结果里取出截图：按核验结果和档案模态决定是否落盘，返回（剥离图片块后的结果，附件引用或 None）。
def extract_observation_screenshot(agent: object, outcome: ToolHandlerOutcome) -> tuple[ToolHandlerOutcome, dict | None]:
    envelope = outcome.result_envelope if isinstance(outcome.result_envelope, dict) else {}
    if not any(key in envelope for key in _OBSERVATION_ENVELOPE_KEYS):
        return outcome, None
    output = str(outcome.output or "")
    if '"image"' not in output:
        return outcome, None
    try:
        payload = json.loads(output)
    except (TypeError, ValueError):
        return outcome, None
    blocks = payload.get("content") if isinstance(payload, dict) else None
    if not isinstance(blocks, list):
        return outcome, None
    images = [block for block in blocks if isinstance(block, dict) and block.get("type") == "image"]
    if not images:
        return outcome, None
    kept = [block for block in blocks if block not in images]
    stripped = fast_replace(outcome, output=hot_json.dumps({**payload, "content": kept}, ensure_ascii=False))
    if not isinstance(envelope.get("observation"), dict) or not model_accepts_images(agent):
        return stripped, None
    return stripped, _store_observation_screenshot(agent, images[0])


# 观察绑定写进结果信封的核验事实键：observation = 核验通过的观察记录，observation_rejected = 核验拒绝码。
_OBSERVATION_ENVELOPE_KEYS = ("observation", "observation_rejected")


# LLM: 落盘复用入站附件的同一 owner 私有内容寻址目录与导入函数；base64 坏数据、缺 owner home、写盘失败
#   都返回 None（fail-open），观察结果照常返回，只是没有附图。
# 函数用途: 把 image 内容块解码并保存为 owner 附件引用；失败返回 None。
def _store_observation_screenshot(agent: object, block: dict) -> dict | None:
    data = block.get("data")
    if not isinstance(data, str) or not data:
        return None
    try:
        raw = base64.b64decode(data, validate=True)
        if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
            return None
        media_type = str(block.get("mimeType") or block.get("mime_type") or "image/png")
        return import_input_media_bytes(raw, input_media_root(agent), media_type=media_type,
                                        name="observation-screenshot.png")
    except Exception:  # noqa: BLE001 截图只是增强，任何失败都不影响工具结果
        return None


def _projection_refs(
    output_record: dict[str, object],
    outcome: ToolHandlerOutcome,
) -> tuple[ToolResultRef, ...]:
    refs: list[ToolResultRef] = []
    seen: set[str] = set()

    def append(kind: object, value: object, *, summary: object = "") -> None:
        ref = str(value or "").strip()
        if not ref or ref in seen:
            return
        seen.add(ref)
        refs.append(
            ToolResultRef(
                kind=str(kind or "artifact"),
                ref=ref,
                sha256=str(output_record.get("output_hash") or ""),
                size_bytes=int(output_record.get("output_size_bytes") or 0),
                summary=str(summary or "").strip(),
            )
        )

    append(
        "tool_output",
        output_record.get("output_path")
        or output_record.get("artifact_ref")
        or output_record.get("source_artifact_ref"),
        summary="complete raw tool output",
    )
    envelope = outcome.result_envelope if isinstance(outcome.result_envelope, dict) else {}
    for key in ("tool_result_refs", "artifact_refs", "output_refs"):
        values = envelope.get(key)
        for item in values if isinstance(values, list) else ():
            if not isinstance(item, dict):
                continue
            append(
                item.get("kind") or "artifact",
                item.get("ref") or item.get("path") or item.get("uri"),
                summary=item.get("summary"),
            )
    return tuple(refs)


# LLM: The canonical archive row must reuse output already externalized with the executed call's
# identity; direct callers must persist that same identity before index creation.
# 函数用途: 汇总一次工具调用记录；未缓存输出沿同一真实turn/call身份预留并归档。
def archive_tool_call_record(agent: object, record: ToolCallRecordParams) -> dict[str, object]:
    call_id = record.call.call_id
    cached = record.result.metadata.get("archive_output_record")
    if isinstance(cached, dict):
        output_record = dict(cached)
    elif (record.result.failure_stage == 'persistence'
          and record.result.metadata.get('projection_error_code') == 'TOOL_OUTPUT_ARCHIVE_FAILED'):
        # 第一次归档的首因已在原执行器取出；这里不能重入坏盘，更不能用第二个故障覆盖它。
        output_record = {'tool': record.result.tool_name, 'call_id': call_id,
                         'output_externalized': False, 'archive_status': 'unavailable',
                         'output_preview': record.result.output,
                         **{key: record.result.metadata[key] for key in (
                             'diagnostic', 'diagnostic_ref', 'diagnostic_storage', 'archive_diagnostic',
                             'raw_output_chars', 'raw_output_bytes', 'raw_output_sha256')
                            if key in record.result.metadata}}
    else:
        fallback_envelope = _archive_result_envelope(
            _result_details(record.result),
            record.result,
        )
        request = ExternalizeToolOutputRequest(
            root=_tool_output_archive_root(agent, record.params),
            tool=record.result.tool_name,
            call_id=call_id,
            output=record.result.output,
            ok=record.result.ok,
            error_code=record.result.error_code,
            reported_error_code=record.result.reported_error_code,
            effect_outcome=_settled_effect_outcome(record.result, fallback_envelope),
            effect_source_ref=_settled_effect_source_ref(record.result, fallback_envelope),
            request_id=record.params.request_id,
            conversation_request_id=_conversation_request_id(record.params),
            run_id=record.call.run_id,
            attempt_id=record.call.attempt_id,
            turn_id=record.call.turn_id,
            task_id=record.params.task_id,
            min_chars=_config_int(agent, "tool_output_externalize_min_chars"),
            force_externalize=_headroom_forces_externalize(agent, record.params, record.result.output, call=record.call),
            preview_chars=_config_int(agent, "tool_output_preview_chars"),
            parameters=dict(record.call.arguments),
            model_parameters=dict(record.model_visible_call.arguments),
            result_envelope=fallback_envelope,
        )
        try:
            output_record = externalize_tool_output_record(request)
            output_record.update(write_tool_output_fail_safe_checkpoint(request))
        except (InterruptedError, KeyboardInterrupt):
            raise
        except (OSError, TypeError, ValueError) as exc:
            _LOGGER.warning("failed to externalize tool output record: %s", exc, exc_info=True)
            output_record = {
                "output": str(getattr(record.result, "output", ""))[:1000],
                "archive_write_error": type(exc).__name__,
            }
    _cap_output_preview(agent, output_record)
    output_record["parameters"] = dict(record.call.arguments)
    output_record["model_parameters"] = dict(record.model_visible_call.arguments)
    # The round/index pair is runtime authority for ephemeral tool discovery:
    # a tool loaded by tool_search is pending only until the next model turn.
    # Persist it on the carried record so a compact continuation can distinguish
    # an unconsumed search from a search consumed by later rounds.
    output_record["tool_round"] = max(0, int(record.tool_rounds or 0))
    output_record["tool_index"] = max(0, int(record.idx or 0))
    output_record["source_protocol"] = record.call.source_protocol
    output_record["schema_hash"] = record.call.schema_hash
    output_record["turn_id"] = record.call.turn_id
    output_record["attempt_id"] = record.call.attempt_id
    output_record["required_action_id"] = record.call.required_action_id
    output_record["operation_id"] = record.call.operation_id
    output_record["idempotency_key"] = record.call.idempotency_key
    output_record["execution_states"] = list(record.execution_states)
    # 缓存的输出或工具返回的键不能覆盖本次宿主观测。
    for name, observed in (("settled_at", getattr(record, "settled_at", None)),
                           ("resumed_at", getattr(record, "resumed_at", None))):
        if observed is None:
            output_record.pop(name, None)
        else:
            output_record[name] = observed
    # 发起者是宿主结构化事实（model / decision），决策发起的调用另带决策结果编号；工具账与决策账靠它互查
    output_record["actor"] = str(record.actor or "model")
    output_record["decision_ref"] = str(record.decision_ref or "")
    _attach_run_scope(output_record, agent, record)
    _attach_gate_and_refs(output_record, record.result, record=record)
    _attach_model_summary(output_record, record.result)
    _register_tool_result_artifacts(agent, output_record, record)
    return output_record


# LLM: canonical结果的宿主信任/脱敏裁决优先于原handler信封；早期适配器沿已合并的策略生成同一有界摘要。
# 函数用途: 保存模型结构摘要，不把外部数据或原信封的宽松策略升级为可信回执。
def _attach_model_summary(output_record: dict[str, object], result: object) -> None:
    """Persist the same bounded structured projection used by the live model."""

    from ..tooling.output_projection import (
        redact_tool_output_text,
        tool_output_projection_policy,
    )

    details = _result_details(result)
    metadata = getattr(result, "metadata", None)
    metadata = metadata if isinstance(metadata, dict) else {}
    trust, redaction = tool_output_projection_policy(details)
    trust = getattr(result, "output_trust", trust)
    redaction = getattr(result, "output_redaction", redaction)
    _preserve_archive_passthrough_fields(output_record, result, metadata, details)
    if trust == "external_data":
        return
    from .orchestration.context.live_summary import orchestration_live_summary
    from .tool_context.action_summary import actionable_tool_result_summary

    policy = details.get("tool_output_policy")
    live_prompt_output = (
        str(policy.get("live_prompt_output") or "").strip()
        if isinstance(policy, dict)
        else ""
    )
    summary = live_prompt_output or orchestration_live_summary(result, output_record)
    if not summary:
        summary = actionable_tool_result_summary(result, output_record)
    if not summary:
        return
    redacted = redact_tool_output_text(summary, redaction=redaction)
    output_record["model_summary"] = _bounded_model_summary(redacted)


def _settled_effect_outcome(target: object, envelope: object = None) -> str:
    explicit = str(getattr(target, "effect_outcome", "") or "").strip().lower()
    if explicit:
        return explicit
    if isinstance(envelope, dict):
        op = envelope.get("tool_operation")
        if isinstance(op, dict):
            op_effect = str(op.get("effect_outcome") or "").strip().lower()
            if op_effect:
                return op_effect
    status = str(getattr(target, "status", "") or "").strip().lower()
    error_code = str(getattr(target, "error_code", "") or "").strip().upper()
    if getattr(target, "ok", False) is True or status == "succeeded":
        return "confirmed"
    if status == "cancelled" or error_code == "CANCELLED":
        return "cancelled"
    return ""


def _settled_effect_source_ref(target: object, envelope: object = None) -> str:
    direct = str(getattr(target, "effect_source_ref", "") or "").strip()
    if direct:
        return direct
    operation = getattr(target, "operation", None)
    if operation is not None:
        op_ref = str(getattr(operation, "effect_source_ref", "") or "").strip()
        if op_ref:
            return op_ref
    if isinstance(envelope, dict):
        op = envelope.get("tool_operation")
        if isinstance(op, dict):
            ref = str(op.get("effect_source_ref") or op.get("reconciliation_source_ref") or "").strip()
            if ref:
                return ref
    return ""


def _sanitized_error_details_dict(raw: object) -> dict[str, object] | None:
    if not isinstance(raw, dict) or not raw:
        return None
    cleaned = redact_sensitive_value(dict(raw))
    return cleaned if isinstance(cleaned, dict) and cleaned else None


def _sanitized_next_action(target: object, *, metadata: dict[str, object] | None = None,
                           envelope: dict[str, object] | None = None) -> str:
    for candidate in (
        getattr(target, "next_action", ""),
        metadata.get("next_action") if isinstance(metadata, dict) else "",
        envelope.get("next_action") if isinstance(envelope, dict) else "",
    ):
        if isinstance(candidate, str) and candidate.strip():
            return redact_sensitive_text(candidate.strip())[:2048]
    return ""


def _preserve_archive_passthrough_fields(
    output_record: dict[str, object],
    result: object,
    metadata: dict[str, object],
    details: dict[str, object],
) -> None:
    if not str(output_record.get("effect_outcome") or "").strip():
        effect_outcome = _settled_effect_outcome(result, details)
        if effect_outcome:
            output_record["effect_outcome"] = effect_outcome
    if not str(output_record.get("effect_source_ref") or "").strip():
        effect_source_ref = _settled_effect_source_ref(result, details)
        if effect_source_ref:
            output_record["effect_source_ref"] = effect_source_ref
    for key, direct_value in (
        ("failure_stage", getattr(result, "failure_stage", "")),
        ("recovery_hint", getattr(result, "recovery_hint", "")),
        ("recommended_action", getattr(result, "recommended_action", "")),
    ):
        if not str(output_record.get(key) or "").strip():
            value = str(direct_value or details.get(key) or "").strip()
            if value:
                output_record[key] = value
    if not str(output_record.get("next_action") or "").strip():
        next_action = _sanitized_next_action(result, metadata=metadata, envelope=details)
        if next_action:
            output_record["next_action"] = next_action
    if "retryable" not in output_record:
        retryable = getattr(result, "retryable", None)
        if type(retryable) is bool and (getattr(result, "ok", True) is not True or "retryable" in details):
            output_record["retryable"] = retryable
    if "error_details" not in output_record:
        err_details = _sanitized_error_details_dict(metadata.get("error_details") or details.get("error_details"))
        if err_details is not None:
            output_record["error_details"] = err_details


def _bounded_model_summary(value: str) -> str:
    if len(value) <= _MODEL_SUMMARY_MAX_CHARS:
        return value
    marker = "\n...[middle model summary truncated]...\n"
    budget = _MODEL_SUMMARY_MAX_CHARS - len(marker)
    head = int(budget * 0.6)
    tail = budget - head
    return f"{value[:head]}{marker}{value[-tail:]}"


# LLM: 两个归档返回出口共用1200字符上界，保留更小用户值；原归档请求仍用真实配置，保持外置策略不变。
# 函数用途: 计算模型/日志回执的预览上限，不把展示限制反向变成强制外置条件。
def _tool_preview_chars(agent: object) -> int:
    return min(_config_int(agent, "tool_output_preview_chars"), TOOL_PREVIEW_CHAR_LIMIT)


# LLM: 仅缩短已脱敏的返回预览；不写原文、哈希、索引或output_externalized，内联正文和归档可恢复性不变。
# 函数用途: 给新建与缓存归档回执施加预览上限，保留截断提示而不改变完整输出的传递决策。
def _cap_output_preview(agent: object, record: dict[str, object]) -> None:
    preview = str(record.get("output_preview") or "")
    limit = max(0, _tool_preview_chars(agent))
    if len(preview) <= limit:
        return
    marker = "\n...[preview truncated]"
    record["output_preview"] = (preview[:limit - len(marker)] + marker) if limit >= len(marker) else preview[:limit]


_ARCHIVE_INT_GETTERS = {
    key: attrgetter(key)
    for key in ("tool_output_externalize_min_chars", "tool_output_preview_chars")
}


# LLM: 原用户配置与默认值保持原样，余量短正文判断仍使用实际配置而非展示上限；预览出口另行套硬门。
# 函数用途: 读取整数配置，缺失/错误时沿原默认值，不更改其它策略的配置语义。
def _config_int(agent: object, key: str) -> int:
    try:
        return int(_ARCHIVE_INT_GETTERS[key](agent.config))
    except (AttributeError, TypeError, ValueError):
        return default_config_int(key)


def _externalize_on_low_headroom(agent: object) -> bool:
    value = getattr(getattr(agent, "config", None), "tool_output_externalize_on_low_headroom", None)
    return True if value is None else bool(value)


_HEADROOM_OVERFLOW_REASON = "tool_result_headroom"


# LLM: 硬输入上限复用model_request_input_ceiling并累计未提交IR；软Compact线交给统一预检，不另建策略。
#   关闭开关、全外置/已达配置阈值、短预览、未知或预算错误仍沿原返回；真实硬溢出才登记并归档正文。
# 函数用途: 仅在硬输入容量不足时强制外置，软线仍交给下一轮统一Compact预检。
def _headroom_forces_externalize(agent: object, params: object, output: object, *, call: ToolCall | None = None) -> bool:
    configured = _config_int(agent, "tool_output_externalize_min_chars")
    text = str(output or "")
    if not text or configured == 0 or not _externalize_on_low_headroom(agent):
        return False
    size = max(len(text), len(text.encode("utf-8")))
    if (configured > 0 and size >= configured) or len(text) <= max(0, _config_int(agent, "tool_output_preview_chars")):
        return False
    try:
        from .model.context_pressure import (
            model_request_input_ceiling,
            model_visible_context_budget,
        )

        budget = model_visible_context_budget(agent, params)
    except Exception:  # noqa: BLE001 - 余量未知时回到配置阈值，归档不能因预算计算失败而中断
        return False
    if budget.context_window_tokens <= 0:
        return False
    tokens = estimate_tokens(text)
    ceiling = model_request_input_ceiling(agent, budget.context_window_tokens)
    remaining = _inline_headroom_remaining(params, call, budget.current_tokens, ceiling, tokens)
    if tokens < remaining:
        return False
    _record_headroom_overflow(params, chars=len(text), tokens=tokens, remaining=remaining,
                              soft_remaining=budget.remaining_to_compact_tokens)
    return True


# LLM: 只用原ToolCall/模型turn及typed ToolResult结算；不从预算数值猜批次，不从正文或metadata声称已提交。
# 函数用途: 在请求私有memo中按真实批次预留未提交IR的结果，已提交的调用不重复计费。
def _inline_headroom_remaining(params, call, current, ceiling, tokens):
    from .model.context_estimate_cache import estimate_memo_for

    memo = estimate_memo_for(params)
    if memo is None:
        return max(0, ceiling - current)
    state = getattr(params, "live_archive_state", None)
    state = state if isinstance(state, dict) else {}
    turn = getattr(call, "turn_id", "") or state.get("_current_model_turn_id") or ("round", getattr(params, "tool_rounds", 0))
    scope = (
        str(getattr(params, "run_id", "") or ""),
        str(getattr(params, "request_id", "") or ""),
        str(getattr(params, "attempt_id", "") or ""),
    )
    committed = _committed_inline_call_ids(getattr(params, "tool_ir_history", None) or [], turn, call)
    return memo.reserve_inline_headroom(current, ceiling, tokens, batch_key=(scope, turn),
                                       call_id=getattr(call, "call_id", None), committed_ids=committed)


# LLM: ToolResult不携turn，须按当前AssistantTurn的原ToolCall配对；旧turn同裸ID不得结算新预留，metadata不作证明。
# 函数用途: 从canonical IR中提取本批真正提交的调用ID。
def _committed_inline_call_ids(history, turn, call):
    from ..backends.tool_ir import AssistantTurn, ToolResult

    active, committed = set(), set()
    for item in history:
        if isinstance(item, AssistantTurn):
            active = {entry.call_id for entry in item.tool_calls if isinstance(entry, ToolCall)
                      and entry.turn_id == turn and (call is None or
                      (entry.run_id, entry.attempt_id) == (call.run_id, call.attempt_id))}
        elif isinstance(item, ToolResult) and item.call_id in active:
            committed.add(item.call_id)
    return committed


# LLM: 与 tool_context_window 的溢出登记同键同形（omitted_count/original_chars/preserved_count），preflight 按
#   allow_persistent_apply 单次消费；同一轮多条累加，reason 固定 tool_result_headroom，不写任何正文。
# 函数用途: 记录实际硬余量并保留独立软线字段，供下一请求统一压缩和诊断。
def _record_headroom_overflow(params: object, *, chars: int, tokens: int, remaining: int, soft_remaining: int | None = None) -> None:
    state = getattr(params, "live_archive_state", None)
    if not isinstance(state, dict):
        return
    prior = state.get("tool_context_window_overflow")
    prior = prior if isinstance(prior, dict) else {}
    state["tool_context_window_overflow"] = {
        "omitted_count": int(prior.get("omitted_count") or 0) + 1,
        "original_chars": int(prior.get("original_chars") or 0) + int(chars),
        "preserved_count": int(prior.get("preserved_count") or 0),
        "reason": _HEADROOM_OVERFLOW_REASON,
        "estimated_tokens": int(tokens),
        "remaining_hard_headroom_tokens": int(remaining),
        "remaining_to_compact_tokens": int(remaining if soft_remaining is None else soft_remaining),
    }


# LLM: Delegate to the per-run cached root; recomputing from a newly promoted task would orphan
# refs written earlier in the same active turn.
# 函数用途: 返回本轮固定不漂移的工具输出归档目录。
def _tool_output_archive_root(agent: object, params: object) -> Path:
    return current_run_tool_output_archive_root(agent, params)


# LLM: Tool archive rows need the originating ordinary conversation turn even when a
# background slice has a different request_id; task_id is a durable task, not a turn id.
# 函数用途: 从结构化运行参数读取工具所属用户回合编号，旧调用方缺字段时回退当前请求编号。
def _conversation_request_id(params: object) -> str:
    attributes = getattr(params, "task_attributes", None)
    if isinstance(attributes, dict):
        from ..conversation.authority import CONVERSATION_REQUEST_ID_ATTR

        value = str(attributes.get(CONVERSATION_REQUEST_ID_ATTR) or "").strip()
        if value:
            return value
    return str(getattr(params, "request_id", "") or "").strip()


def _attach_gate_and_refs(
    output_record: dict[str, object], result: object, *, record: ToolCallRecordParams | None = None,
) -> None:
    output_record.update(_tool_execution_facts_from_result(result))
    metadata = getattr(result, 'metadata', None)
    if isinstance(metadata, dict) and metadata.get('projection_error_code') == 'TOOL_OUTPUT_ARCHIVE_FAILED':
        output_record.update({key: metadata[key] for key in (
            'diagnostic', 'diagnostic_ref', 'diagnostic_storage', 'archive_diagnostic') if key in metadata})
    approval = _applied_tool_approval_from_result(result)
    if approval:
        output_record["tool_approval"] = approval
        output_record["approval_id"] = approval["permission_id"]
    runtime_gate = _runtime_gate_from_result(result)
    if runtime_gate:
        output_record["runtime_gate"] = runtime_gate
    error_facts = _error_facts_from_result(result)
    if error_facts:
        output_record.update(error_facts)
    operation_facts = _operation_facts_from_result(result)
    if operation_facts:
        output_record.update(operation_facts)
    result_refs = _tool_result_refs_from_result(result)
    if result_refs:
        output_record["tool_result_refs"] = result_refs
    result_envelope = _compact_result_envelope(result, record=record)
    if result_envelope:
        output_record["tool_result_envelope"] = result_envelope
    else:
        output_record.pop("tool_result_envelope", None)


# LLM: Durable approval evidence may only come from the typed host-owned ToolResult field.
# Generic handler metadata and output prose are deliberately ignored to prevent forged approval facts.
# 函数用途: 把已经应用到同一次调用的用户批准写入工具账本，并给运行时门账本提供批准编号。
def _applied_tool_approval_from_result(result: object) -> dict[str, object]:
    approval = getattr(result, "applied_approval", None)
    if approval is None or not hasattr(approval, "to_dict"):
        return {}
    value = approval.to_dict()
    return dict(value) if isinstance(value, dict) else {}


# LLM: 实际文件和显式已删除引用复用原 registry；删除须文件当前不存在，同一次回执同一路径状态只落一次。
# 函数用途: 登记工具返回的文件引用，并给完整工具回执标明“可读取但不属于用户交付物”的结构化角色。
def _register_tool_result_artifacts(
    agent: object,
    output_record: dict[str, object],
    record: ToolCallRecordParams,
) -> None:
    output_record.pop("artifact_registration_failures", None)
    refs = output_record.get("tool_result_refs")
    if not isinstance(refs, list):
        return
    scope = output_record.get("run_scope")
    scope = scope if isinstance(scope, dict) else {}
    workspace_root = current_run_artifact_registry_root(agent, record.params)
    seen: set[tuple[Path, str]] = set()
    for index, ref in enumerate(refs):
        if not isinstance(ref, dict):
            continue
        deleted = ref.get("status") == "deleted"
        path = _existing_file_ref(ref.get("ref") or ref.get("path"), allow_deleted=deleted)
        if path is None:
            continue
        status = "deleted" if deleted and not path.exists() else ""
        kind = str(ref.get("kind") or "")
        metadata = {"call_id": str(output_record.get("call_id") or "")}
        if kind == "tool_output":
            metadata.update(
                {
                    ARTIFACT_ROLE_METADATA_KEY: ARTIFACT_ROLE_TOOL_OUTPUT_ARCHIVE,
                    SHELL_PREIMAGE_POLICY_METADATA_KEY: SHELL_PREIMAGE_POLICY_EXCLUDE,
                }
            )
        try:
            resolved = resolve_owner_path(path)
            if (resolved, status) in seen:
                continue
            seen.add((resolved, status))
            registered = register_artifact(
                ArtifactRegistration(
                    workspace_root=workspace_root,
                    path=resolved,
                    run_id=str(scope.get("run_id") or record.params.run_id or ""),
                    task_id=str(scope.get("task_id") or record.params.task_id or ""),
                    agent_id=str(scope.get("owner_id") or scope.get("run_id") or record.params.run_id or ""),
                    kind=kind,
                    source="tool_result",
                    created_by_tool=record.result.tool_name,
                    status=status,
                    metadata=metadata,
                )
            )
            ref["artifact_id"] = registered.artifact_id
            output_record.setdefault("artifact_registry_refs", [])
            if isinstance(output_record["artifact_registry_refs"], list):
                output_record["artifact_registry_refs"].append(registered.to_dict())
        except (InterruptedError, KeyboardInterrupt):
            raise
        except (OSError, TypeError, ValueError) as exc:
            # keep: 只报告登记阶段的首因，不能让上游重放已经完成的追加或删除。
            number = exc.errno if isinstance(exc, OSError) else None
            failure = {
                "error_code": "ARTIFACT_REGISTRATION_FAILED", "ref_index": index,
                "error_type": type(exc).__name__, "errno": number,
                "reason": errno.errorcode.get(number, type(exc).__name__),
                "effect_outcome": _registration_effect(record.result, output_record, path, status),
                "registration": "unconfirmed",
            }
            output_record.setdefault("artifact_registration_failures", []).append(failure)
            _LOGGER.warning("ARTIFACT_REGISTRATION_FAILED %s", failure)


def _registration_effect(result, archive, path: Path, status: str) -> str:
    # 同一回执可以既含来源又含写入目标。路径存在、引用类型和整次调用成功都不能证明写了它。
    target = str(path)
    if (archive.get("output_externalized") is True and archive.get("output_path") == target
            or archive.get("source_output_archived") is True and archive.get("source_output_path") == target):
        return "file_written"
    if not result.handler_executed or result.effect_outcome == "not_started":
        return "reference_only"
    if status == "deleted":
        return "deleted"
    details = _result_details(result)
    if details.get("target_path") == target:
        written, replaced = details.get("bytes_written"), details.get("replacement_count")
        if type(written) is int and written >= 0 or type(replaced) is int and replaced > 0:
            return "file_written"
    return "reference_only"


# LLM: 删除记录只接受绝对路径且当前确实缺失；普通引用继续要求实际文件，不把失败正文当文件。
# 函数用途: 检查要登记的文件路径，允许显式删除墓碑更新旧交接记录。
def _existing_file_ref(value: object, *, allow_deleted: bool = False) -> Path | None:
    text = str(value or "").strip()
    if not text or "://" in text:
        return None
    try:
        path = Path(text).expanduser()
        if allow_deleted and not path.is_absolute():
            return None
        path = path.absolute()
    except OSError:
        return None
    return path if path.is_file() or (allow_deleted and not path.exists() and not path.is_symlink()) else None


def _attach_run_scope(output_record: dict[str, object], agent: object, record: ToolCallRecordParams) -> None:
    scope = _scope_from_result(record.result) or runtime_run_scope(agent, record.params).to_dict()
    output_record["run_scope"] = scope
    _copy_text_fact(output_record, "parent_run_id", scope.get("parent_run_id"))
    _copy_text_fact(output_record, "root_run_id", scope.get("root_run_id"))
    _copy_text_fact(output_record, "root_task_id", scope.get("root_task_id"))
    output_record["depth"] = _int_value(scope.get("depth"))
    _copy_text_fact(output_record, "agent_kind", scope.get("agent_kind"))


def _result_details(result: object) -> dict[str, object]:
    """Read handler details from canonical ToolResult metadata."""

    metadata = getattr(result, "metadata", None)
    if isinstance(metadata, dict):
        details = metadata.get("handler_details")
        if isinstance(details, dict):
            return dict(details)
    return {}


# LLM: This envelope is the sole pre-externalization lifecycle projection. It may copy typed
# ToolResult/ToolHandlerOutcome fields, but must never infer execution or operation state from output text.
# 函数用途: 给耐久工具索引补齐宿主确认的执行层级和副作用操作终态，供后台续接原样恢复。
def _archive_result_envelope(
    value: object,
    result: object,
) -> dict[str, object]:
    envelope = dict(value) if isinstance(value, dict) else {}
    envelope["tool_execution"] = _tool_execution_facts_from_result(result)
    operation_value = getattr(result, "operation", None)
    if operation_value is not None and hasattr(operation_value, "to_dict"):
        typed_operation = operation_value.to_dict()
        operation = (
            dict(envelope.get("tool_operation") or {})
            if isinstance(envelope.get("tool_operation"), dict)
            else {}
        )
        for key in (
            "operation_id",
            "result_ref",
            "status",
            "replayed",
            "effect_outcome",
            "effect_source_ref",
        ):
            if key not in operation and key in typed_operation:
                operation[key] = typed_operation[key]
        if operation:
            envelope["tool_operation"] = operation
    return envelope


def _scope_from_result(result: object) -> dict[str, object]:
    scope = _result_details(result).get("scope")
    return dict(scope) if isinstance(scope, dict) else {}


def _runtime_gate_from_result(result: object) -> dict[str, object]:
    gate = _result_details(result).get("runtime_gate")
    if isinstance(gate, dict):
        return dict(gate)
    approval = _applied_tool_approval_from_result(result)
    if not approval:
        return {}
    return {
        "gate": "tool_approval",
        "status": "APPROVED",
        "allowed": True,
        "source": str(approval.get("schema_version") or "tool_approval_result.v1"),
        "evidence": {"approval_id": str(approval.get("permission_id") or "")},
    }


def _error_facts_from_result(result: object) -> dict[str, object]:
    facts: dict[str, object] = {}
    _copy_text_fact(facts, "error_code", getattr(result, "error_code", ""))
    _copy_text_fact(facts, "reported_error_code", getattr(result, "reported_error_code", ""))
    _copy_text_fact(facts, "error_category", getattr(result, "error_category", ""))
    _copy_text_fact(facts, "recommended_action", getattr(result, "recommended_action", ""))
    _copy_text_fact(facts, "recovery_hint", getattr(result, "recovery_hint", ""))
    retryable = getattr(result, "retryable", None)
    if retryable is not None:
        facts["retryable"] = bool(retryable)
    return facts


# LLM: archive 的执行层级只能投影 typed result，不能从 output_preview 或错误文案反推。宿主停机没启动的调用
#   （round_execution._host_shutdown_result）把 metadata.host_shutdown 经 project_host_shutdown_facts 清洗后一并落盘，
#   事后能和模型调用账本逐字段对账；索引侧用同一个清洗函数。
# 函数用途: 让成功、门前拒绝和 handler 后失败都能按同一字段快速定位。
def _tool_execution_facts_from_result(result: object) -> dict[str, object]:
    facts: dict[str, object] = {
        "handler_executed": bool(getattr(result, "handler_executed", False)),
        "duration_ms": max(0, _int_value(getattr(result, "duration_ms", 0))),
    }
    _copy_text_fact(facts, "failure_stage", getattr(result, "failure_stage", ""))
    metadata = getattr(result, "metadata", None)
    shutdown = project_host_shutdown_facts(metadata.get("host_shutdown") if isinstance(metadata, dict) else None)
    if shutdown:
        facts["host_shutdown"] = shutdown
    return facts



# LLM: archive 顶层的操作事实来自 typed result/envelope；不得从 output 正文解析状态。
# 函数用途: 提取 compact、重启续跑和审计都需要的操作终态与副作用引用。
def _operation_facts_from_result(result: object) -> dict[str, object]:
    details = _result_details(result)
    facts: dict[str, object] = {}
    _copy_text_fact(facts, "effect_outcome", getattr(result, "effect_outcome", ""))
    _copy_text_fact(facts, "effect_source_ref", getattr(result, "effect_source_ref", ""))
    operation_value = getattr(result, "operation", None)
    if operation_value is not None and hasattr(operation_value, "to_dict"):
        operation = operation_value.to_dict()
        _copy_text_fact(facts, "operation_id", operation.get("operation_id"))
        _copy_text_fact(facts, "result_ref", operation.get("result_ref"))
        _copy_text_fact(facts, "idempotency_key", operation.get("idempotency_key"))
        _copy_text_fact(facts, "tool_operation_status", operation.get("status"))
        facts["tool_operation_replayed"] = operation.get("replayed") is True
        facts["tool_operation_attempt_count"] = max(
            0, _int_value(operation.get("attempt_count"))
        )
    _copy_text_fact(facts, "operation_id", details.get("operation_id"))
    operation = details.get("tool_operation")
    if isinstance(operation, dict):
        _copy_text_fact(facts, "operation_id", operation.get("operation_id"))
        _copy_text_fact(facts, "result_ref", operation.get("result_ref"))
        _copy_text_fact(facts, "tool_operation_status", operation.get("status"))
        _copy_text_fact(facts, "tool_operation_action", operation.get("action"))
        _copy_text_fact(
            facts,
            "tool_operation_idempotency_scope",
            operation.get("idempotency_scope"),
        )
        _copy_text_fact(
            facts,
            "tool_operation_reconciliation_source_ref",
            operation.get("reconciliation_source_ref"),
        )
        if "replayed" in operation:
            facts["tool_operation_replayed"] = operation.get("replayed") is True
    return facts


def _copy_text_fact(target: dict[str, object], key: str, value: object) -> None:
    text = str(value or "").strip()
    if text:
        target[key] = text


def _int_value(value: object) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _tool_result_refs_from_result(result: object) -> list[dict[str, object]]:
    typed_refs = getattr(result, "refs", ()) or ()
    refs = [
        item.to_dict()
        for item in typed_refs
        if hasattr(item, "to_dict")
    ]
    details = _result_details(result)
    _append_refs(refs, details)
    output = details.get("output")
    if isinstance(output, dict):
        _append_refs(refs, output)
    return refs


# LLM: 只保留恢复所需结构字段；认证通知义务仅由已执行typed工具结果生成，不接受任意metadata、正文或模型dict。
# 函数用途: 保留核验、清理、输入等待和首次认证拒绝的安全事实，供同片与恢复共用，不复制秘密或改变执行状态。
def _compact_result_envelope(
    result: object, *, record: ToolCallRecordParams | None = None,
) -> dict[str, object]:
    envelope = _result_details(result)
    # B5 第 5 段：插件门决定由 executor 写在 ToolResult 的 metadata 顶层（不在 handler_details 里）；
    # 只有这一个键走 metadata 顶层，其余仍只从 handler_details 白名单读，避免任意 metadata 越过归档白名单。
    metadata = getattr(result, "metadata", None)
    metadata = metadata if isinstance(metadata, dict) else {}
    gate_decisions = metadata.get(PLUGIN_GATE_DECISION_EVIDENCE_KEY)
    keys = (
        "artifact_ref",
        "source_ref",
        "path",
        "target_path",
        "output_path",
        "session_id",
        "action",
        "status",
        "read_window",
        "decode_checkpoint",
        "page_window",
        "requested_path",
        "resolved_path",
        "workspace_ref",
        "landing",
        "schedule_lifecycle",
        "verification_evidence",
        "verification_evidence_chain",
        "verification_state",
        "tool_search",
        "input_sources",
        "input_coercions",
        "input_facts",
        "effect_outcome",
        "effect_source_ref",
        "failure_stage",
        "recovery_hint",
        "recommended_action",
        # 插件观察候选：plugin_observation.parse_observation 已按形状与数量夹过界，归档是它的唯一权威位置
        "observation",
        "observation_rejected",
        # 动作工具按候选发送后的事实（观察/候选编号、工具名）：自动执行幂等与“模型已动作”判定只读它
        "observation_action",
        # 能力包宿主核验的有界摘要：pack_verification_service 已按条数和码数夹过界，恢复/续跑重渲染回执时要读它
        "pack_verification",
        # B5 第 5 段：插件门决定的结构化事实；persist_tool_runtime_ledger 据它写 plugin_gate.decided，
        # 只含设计第 9 节的字段（无 message、无工具参数），B6 按同一白名单读取。
        PLUGIN_GATE_DECISION_EVIDENCE_KEY,
    )
    compact = {key: envelope[key] for key in keys if key in envelope}
    if progress := _compact_progress_observation(envelope.get("progress_observation"), record):
        compact["progress_observation"] = progress
    if gate_decisions:
        compact[PLUGIN_GATE_DECISION_EVIDENCE_KEY] = list(gate_decisions)
    if process := project_process_runtime_facts(envelope.get("process")):
        compact["process"] = process
    artifact_integrity = _compact_artifact_integrity(envelope.get("artifact_integrity"))
    if artifact_integrity:
        compact["artifact_integrity"] = artifact_integrity
    delivery_evidence = _compact_delivery_evidence(envelope.get("delivery_evidence"))
    if delivery_evidence:
        compact["delivery_evidence"] = delivery_evidence
    tool_operation = _compact_tool_operation(envelope.get("tool_operation"))
    if tool_operation:
        compact["tool_operation"] = tool_operation
    reported_result = _compact_reported_tool_result(envelope.get("reported_tool_result"))
    if reported_result:
        compact["reported_tool_result"] = reported_result
    execution = _compact_tool_execution(envelope.get("tool_execution"))
    if execution:
        compact["tool_execution"] = execution
    for key, direct_value in (
        ("effect_outcome", getattr(result, "effect_outcome", "")),
        ("effect_source_ref", getattr(result, "effect_source_ref", "")),
        ("failure_stage", getattr(result, "failure_stage", "")),
        ("recovery_hint", getattr(result, "recovery_hint", "")),
        ("recommended_action", getattr(result, "recommended_action", "")),
    ):
        if key not in compact:
            text = str(direct_value or "").strip()
            if text:
                compact[key] = text
    next_action = _sanitized_next_action(result, metadata=metadata, envelope=envelope)
    if next_action:
        compact["next_action"] = next_action
    if "retryable" in envelope and type(envelope["retryable"]) is bool:
        compact["retryable"] = envelope["retryable"]
    elif getattr(result, "ok", True) is not True:
        retryable_flag = getattr(result, "retryable", None)
        if type(retryable_flag) is bool:
            compact["retryable"] = retryable_flag
    err_details = _sanitized_error_details_dict(metadata.get("error_details") or envelope.get("error_details"))
    if err_details is not None:
        compact["error_details"] = err_details
    if (getattr(result, "tool_name", "") == "web_fetch" and getattr(result, "ok", False) is True
            and getattr(result, "handler_executed", False) is True):
        from ..conversation.lifecycle_wake_event import validate_protected_resource_check

        proof = validate_protected_resource_check(envelope.get("protected_resource_check"))
        if proof is not None:
            compact["protected_resource_check"] = proof
    from ..conversation.input_tool_boundary import input_archive_facts
    compact.update(input_archive_facts(envelope))
    from ..conversation.required_user_action import required_action_from_result
    if action := required_action_from_result(result):
        compact['required_user_action'] = action
    output = envelope.get("output")
    if isinstance(output, dict):
        compact["output"] = {key: output[key] for key in keys if key in output}
    return compact


def _compact_progress_observation(value: object, record: ToolCallRecordParams | None) -> dict[str, object]:
    """从本次绑定的宿主只读工具回执保存进展摘要。"""
    if not isinstance(value, dict) or record is None:
        return {}
    digest, pending = value.get("sha256"), value.get("pending")
    if (type(pending) is not bool or not isinstance(digest, str) or len(digest) != 64
            or any(char not in "0123456789abcdef" for char in digest)):
        return {}
    call, result = record.call, record.result
    if (not result.ok or result.handler_executed is not True or result.call_id != call.call_id
            or result.tool_name != call.tool_name or (result.operation is not None and result.operation.replayed)):
        return {}
    from ..tooling.models import ToolRuntimeSnapshot, tool_effect_for_runtime_policy
    from ..tooling.process_sessions import ProcessSessionTool
    from .orchestration.tools.list_agents import ListAgentsTool

    snapshot = getattr(record.params, "tool_runtime_snapshot", None)
    runtime = snapshot.runtime(call.tool_name) if isinstance(snapshot, ToolRuntimeSnapshot) else None
    # 两个宿主实现显式生成此字段。进程日志本身可含外部数据，仍按原正文信任策略处理。
    if (runtime is None or type(runtime.handler) not in (ProcessSessionTool, ListAgentsTool)
            or runtime.model_spec.schema_hash != call.schema_hash
            or tool_effect_for_runtime_policy(runtime.runtime_policy, call.arguments) != "read_only"):
        return {}
    return {"sha256": digest, "pending": pending}


# LLM: compact 只携带执行生命周期字段；诊断详情和任意扩展字段不能借 envelope 越过归档白名单。
# 函数用途: 保存操作身份、终态、动作与核对引用，让重启后的模型仍能区分成功、失败和未知。
def _compact_tool_operation(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        return {}
    compact: dict[str, object] = {}
    for key in (
        "schema_version",
        "operation_id",
        "status",
        "action",
        "idempotency_scope",
        "reconciliation_source_ref",
        "effect_outcome",
        "effect_source_ref",
    ):
        _copy_text_fact(compact, key, value.get(key))
    if "replayed" in value:
        compact["replayed"] = value.get("replayed") is True
    original_execution = _compact_tool_execution(value.get("original_tool_execution"))
    if original_execution:
        compact["original_tool_execution"] = original_execution
    return compact


# LLM: 原工具报告是 unknown 的旁证而非权威终态；只保留布尔、错误码和副作用引用。
# 函数用途: 在不复制工具正文的前提下，解释为何系统把一次表面成功或超时降级为 unknown。
def _compact_reported_tool_result(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        return {}
    compact: dict[str, object] = {}
    if "ok" in value:
        compact["ok"] = value.get("ok") is True
    for key in (
        "error_code",
        "reported_error_code",
        "effect_outcome",
        "effect_source_ref",
        "failure_stage",
    ):
        _copy_text_fact(compact, key, value.get(key))
    if "handler_executed" in value:
        compact["handler_executed"] = value.get("handler_executed") is True
    if "duration_ms" in value:
        compact["duration_ms"] = max(0, _int_value(value.get("duration_ms")))
    return compact


def _compact_tool_execution(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        return {}
    compact: dict[str, object] = {
        "handler_executed": value.get("handler_executed") is True,
        "duration_ms": max(0, _int_value(value.get("duration_ms"))),
    }
    _copy_text_fact(compact, "failure_stage", value.get("failure_stage"))
    shutdown = project_host_shutdown_facts(value.get("host_shutdown"))
    if shutdown:
        compact["host_shutdown"] = shutdown
    return compact


# LLM: 原发送回执只带有界安全身份，不读正文猜槽位；来源绑定留给finalizer与canonical操作账核验。
# 函数用途: 保留原成功投递内容、附件及真实回复来源，供本回合通知去重。
def _compact_delivery_evidence(value: object) -> dict[str, object]:
    """Keep only the typed current-owner delivery facts needed by finalization."""
    if not isinstance(value, dict):
        return {}
    if str(value.get("delivery_status") or "").strip().lower() != "sent":
        return {}
    if value.get("source_owner_delivery") is not True:
        return {}
    evidence: dict[str, object] = {
        "schema_version": str(value.get("schema_version") or "message_tool_delivery.v1"),
        "delivery_status": "sent",
        "source_owner_delivery": True,
        "channel": str(value.get("channel") or ""),
        "content": str(value.get("content") or ""),
        "receipt_id": str(value.get("receipt_id") or ""),
        "deduplicated": value.get("deduplicated") is True,
    }
    binding = value.get("reply_binding")
    fields = ('owner_id', 'owner_home', 'request_id', 'run_id', 'task_id', 'attempt_id',
              'thread_id', 'source_thread_id', 'entry_request_id', 'conversation_id', 'actor_id', 'channel', 'target')
    if isinstance(binding, dict) and set(binding) == set(fields) and all(
            isinstance(binding[key], str) and binding[key] for key in fields):
        evidence['reply_binding'] = dict(binding)
    attachments = value.get("attachments")
    if isinstance(attachments, list):
        evidence["attachments"] = [
            {
                key: item[key]
                for key in (
                    "artifact_id",
                    "path",
                    "name",
                    "kind",
                    "sha256",
                    "size_bytes",
                    "ok",
                )
                if key in item
            }
            for item in attachments
            if isinstance(item, dict)
        ]
    refs = value.get("evidence_refs")
    if isinstance(refs, list):
        # Preserve only typed references: the archive may prove which durable
        # records supported a delivery, but it must not copy their payloads.
        evidence["evidence_refs"] = [
            str(item)
            for item in refs
            if isinstance(item, str) and str(item).strip()
        ]
    return evidence


def _compact_artifact_integrity(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        return {}
    keys = ("kind", "path", "ok", "blocker_codes", "warning_codes")
    compact = {key: value[key] for key in keys if key in value}
    issues = value.get("issues")
    if isinstance(issues, list):
        compact["issues"] = [
            {
                key: item[key]
                for key in ("code", "severity", "count", "examples")
                if isinstance(item, dict) and key in item
            }
            for item in issues[:12]
            if isinstance(item, dict)
        ]
    return compact


# LLM: 仅消费工具结构化 refs；保留删除状态给 registry，不通过 files_modified 展示名猜物理路径。
# 函数用途: 汇入多文件补丁等工具的精确引用，同时保留已有单文件回执格式。
def _append_refs(refs: list[dict[str, object]], payload: dict[str, object]) -> None:
    for key in ("tool_result_refs", "artifact_refs", "output_refs"):
        values = payload.get(key)
        if isinstance(values, list):
            refs.extend(dict(item) for item in values if isinstance(item, dict))
    for key in ("artifact_ref", "source_ref", "path", "target_path", "output_path"):
        for value in _ref_values(payload.get(key)):
            _append_ref(refs, key, value)


def _ref_values(value: object) -> list[object]:
    if not isinstance(value, dict):
        return [value]
    return [value.get(key) for key in ("resolved", "raw", "path", "artifact_ref")]


def _append_ref(refs: list[dict[str, object]], kind: str, value: object) -> None:
    text = str(value or "").strip()
    if text:
        refs.append({"kind": kind, "path": text})


__all__ = ["archive_tool_call_record"]
