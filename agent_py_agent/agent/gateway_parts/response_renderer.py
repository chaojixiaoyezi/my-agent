"""Response rendering and canonical-terminal polling for gateway CLI output.

Human status lines show cumulative context pressure when available, while JSON
mode preserves the raw fields. Client polling also lives here so chat/TUI/gateway
ask share one response-file load-error path and one stat-based "read only when
changed" check.

Stat-based change detection compares the full file identity
(dev/inode/size/mtime/ctime) and distrusts any file whose mtime is inside the
coarse 2-second trust window: a same-tick atomic replace must never be mistaken
for "unchanged" (see ``common/cache_freshness``).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from ..common.cache_freshness import cache_entry_trustworthy, cache_stat_signature
from ..contracts.error_taxonomy import error_contract
from ..conversation.user_visible_text import sanitize_user_visible_text
from ..runtime_errors import DataCorruptionError, runtime_error_report
from .io import (
    GatewayJsonReadReport,
    gateway_response_path,
    read_json_snapshot,
    validated_gateway_request_fingerprint,
)
from .paths import GatewayPaths
from .request_errors import (
    gateway_client_error_message,
    gateway_model_response_error_projection,
    gateway_response_load_error_response,
)

OPERATION_VERIFICATION_FAILED = "OPERATION_VERIFICATION_FAILED"


# LLM: 轮询去重的唯一状态：stat_signature 是上次已读回的完整文件代次指纹，
#   类型为 cache_freshness.cache_stat_signature 的五元组；None 表示这个文件还没读过。
# 类用途: 保存客户端轮询一个响应/终态文件时“上次读到哪一代”的事实，供去重判断使用。
@dataclass
class GatewayResponsePollState:
    stat_signature: tuple[int, int, int, int, int] | None = None


class StreamEventDisposition(Enum):
    """显式拒绝不能降为不支持事件；falsey仍保消费者原布尔查询语义。"""

    REJECTED = "rejected"

    def __bool__(self) -> bool:
        return False


def project_gateway_stream_chunk(payload: dict[str, Any]) -> tuple[str, bool]:
    """Project one typed stream row and identify terminal response text.

    Provider deltas are tentative and never reach this boundary.  Commentary
    may be shown while work continues, but only an explicit ``assistant_final``
    event (or a legacy untyped row) can prove that the final response was
    already streamed and therefore suppress response-file rendering.
    Unknown typed rows fail closed instead of exposing internal protocol text.
    """
    text = str(payload.get("text", "") or "")
    kind = str(payload.get("kind", "") or "").strip()
    if not text:
        return "", False
    if not kind:
        return text, True
    if kind == "assistant_final":
        return text, True
    if kind == "assistant_commentary":
        return text, False
    level = str(payload.get("verbose_level") or "off").strip().lower()
    if kind == "tool_progress":
        return (text, False) if level in {"on", "full"} else ("", False)
    if kind == "runtime_progress":
        return (text, False) if level in {"normal", "on", "full"} else ("", False)
    return "", False


def current_context_token_estimate(payload: Any) -> int:
    """Return the token estimate humans expect for current context pressure."""
    for key in (
        "current_context_token_estimate",
        "prompt_token_estimate",
        "turn_token_estimate",
        "cumulative_token_estimate",
    ):
        value = _int_value(payload, key)
        if value > 0:
            return value
    return 0


# LLM: 用户停止和原输入退休/后继接管是不同的typed控制结果；后者必须同时匹配input_dependency来源与准确reason，不能互作状态别名。
# 函数用途: 判断应静默的当前执行片控制结果；不取消TaskLink、父兄弟或其它输入，不匹配自然语言正文。
def is_silent_user_stop(payload: Any) -> bool:
    """Keep typed silent controls out of chat history; retain the historical entry name."""
    if isinstance(payload, dict):
        status = str(payload.get("status", "") or "").strip().lower()
        error_code = str(payload.get("error_code", "") or "").strip().upper()
        return status == "interrupted" and error_code == "INTERRUPTED"
    runtime_status = str(getattr(payload, "runtime_status", "") or "").strip().lower()
    runtime_reason = str(getattr(payload, "runtime_reason", "") or "").strip().lower()
    runtime_source = str(getattr(payload, "runtime_source", "") or "").strip()
    return runtime_status == "cancelled" and (
        runtime_reason == "user_stop" or (
            runtime_source == 'input_dependency'
            and runtime_reason in {'task_input_cancelled', 'task_input_superseded'}
        )
    )


_UNCERTAIN_OPERATION_STATUSES = frozenset({"unknown", "unverified", "incomplete"})


def _has_operation_verification_metadata(verification: Any) -> bool:
    return (
        isinstance(verification, dict)
        and verification.get("schema") in ("operation_verification.v1", "operation_verification.public.v1")
    )


def gateway_operation_verification_failed(verification: Any) -> bool:
    if not _has_operation_verification_metadata(verification):
        return False
    overall = str(verification.get("status") or "").strip().lower()
    if overall == "uncertain":
        return True
    counts = verification.get("counts")
    if isinstance(counts, dict) and any(
        isinstance(counts.get(key), int)
        and not isinstance(counts.get(key), bool)
        and counts.get(key) > 0
        for key in _UNCERTAIN_OPERATION_STATUSES
    ):
        return True
    rows = verification.get("operations")
    if not isinstance(rows, list):
        rows = verification.get("groups")
    if isinstance(rows, list):
        for item in rows:
            if not isinstance(item, dict):
                continue
            item_status = str(item.get("verification_status") or item.get("status") or "").strip().lower()
            if item_status in _UNCERTAIN_OPERATION_STATUSES:
                return True
    return False


def project_gateway_run_terminal_outcome(result: object, *, public_response: str, channel_delivery: dict) -> dict:
    """用同一原生结果判定历史提交和 Gateway 响应的终态。"""
    response = {
        "ok": True,
        "status": "done",
        "response": public_response,
        "runtime_status": str(getattr(result, "runtime_status", "ok") or "ok"),
        "runtime_reason": str(getattr(result, "runtime_reason", "") or ""),
        "runtime_source": str(getattr(result, "runtime_source", "") or ""),
        "turn_end_reason": str(getattr(result, "turn_end_reason", "") or ""),
        "channel_delivery": channel_delivery,
    }
    evidence = getattr(result, "tool_runtime_evidence", None)
    if isinstance(evidence, dict) and isinstance(evidence.get("foreground_work"), dict):
        response["foreground_work"] = evidence["foreground_work"]
    verification = getattr(result, "operation_verification", None)
    if _has_operation_verification_metadata(verification) and (
        _int_value(verification, "operation_count") > 0
        or gateway_operation_verification_failed(verification)
    ):
        response["operation_verification"] = verification
    if is_silent_user_stop(result):
        return response  # 停止仍由原控制响应出口提交。
    response.update(gateway_model_response_error_projection(result))
    return project_gateway_result_for_delivery(response)


def project_gateway_terminal_outcome(response: dict) -> dict:
    """解释本轮冻结证据，供原终态生产和旧回执展示使用。"""
    if response.get("status") not in ("done", "completed") or response.get("ok") is not True or response.get("error_code"):
        return response
    if technical_failure := gateway_model_response_error_projection(response):
        return {**response, **technical_failure, "status_phase": "failed", "status_message": "执行失败"}
    verification = response.get("operation_verification")
    if not (isinstance(verification, dict) and verification.get("schema") == "operation_verification.v1"):
        delivery = response.get("channel_delivery")
        verification = delivery.get("operation_verification") if isinstance(delivery, dict) else None
    if gateway_operation_verification_failed(verification):
        contract = error_contract(OPERATION_VERIFICATION_FAILED)
        counts = verification.get("counts")
        count = verification.get("operation_count")
        not_started = counts.get("not_started") if isinstance(counts, dict) else None
        no_effect = (
            type(count) is int and count > 0 and type(not_started) is int and not_started == count
            and all(key == "not_started" or (type(value) is int and value == 0) for key, value in counts.items())
        )
        effect = "not_started" if no_effect else "unknown"
        effect_message = "操作核验记录显示各项均未开始。" if no_effect else "整轮副作用尚未确认。"
        return {
            **response, "ok": False, "status": "failed", "status_phase": "failed", "status_message": "操作核验失败",
            "error_code": contract.code, "category": contract.category, "retryable": contract.retryable,
            "effect_outcome": effect, "next_action": contract.recovery_hint,
            "error": f"{contract.code}（effect_outcome={effect}）。{contract.recovery_hint}",
            "user_error": f"操作核验失败。{effect_message}{contract.recovery_hint}",
        }
    work = response.get("foreground_work")
    root = work.get("wakeable_root") if isinstance(work, dict) else None
    if (isinstance(root, str) and root and root == root.strip()
            and work.get("foreground_ended") is True and work.get("work_pending") is True):
        return {
            **response, "ok": False, "status": "work_pending", "turn_phase": "closed",
            "status_phase": "work_pending", "status_message": "前台回合结束，后台工作待续",
            "error_code": "", "error": "",
        }
    return response


def project_gateway_result_for_delivery(response: dict) -> dict:
    """读取原终态的可交付副本，原历史和后续恢复仍读取原快照。"""
    response = project_gateway_terminal_outcome(response)
    text = response.get("response")
    projection = sanitize_user_visible_text(text) if isinstance(text, str) else None
    if projection is not None and projection.removed_protocol:
        response = {**response, "response": projection.content}
    delivery = response.get("channel_delivery")
    if isinstance(delivery, dict) and isinstance(content := delivery.get("content"), str):
        if content != text or projection is None:
            projection = sanitize_user_visible_text(content)
        if projection.removed_protocol:
            response = {**response, "channel_delivery": {**delivery, "content": projection.content}}
    return response


def _int_value(payload: Any, key: str) -> int:
    raw = payload.get(key) if isinstance(payload, dict) else getattr(payload, key, 0)
    try:
        return max(0, int(raw or 0))
    except (TypeError, ValueError):
        return 0


def print_gateway_response(
    payload: dict,
    *,
    json_mode: bool = False,
    show_prompt: bool = False,
    suppress_response: bool = False,
) -> int:
    payload = project_gateway_result_for_delivery(payload)
    work_pending = payload.get("status") == "work_pending"
    exit_code = 0 if payload.get("ok") or work_pending else 2
    if json_mode:
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
        return exit_code

    if show_prompt and payload.get("prompt"):
        print("===== FINAL PROMPT =====")
        print(payload.get("prompt", ""))
        print("===== RESPONSE =====")

    operation_failed = payload.get("error_code") == OPERATION_VERIFICATION_FAILED
    if not suppress_response and not is_silent_user_stop(payload):
        response = str(payload.get("response", "") or "")
        if response:
            print(response)
        elif not work_pending and not operation_failed:
            print(
                str(
                    payload.get("user_error")
                    or gateway_client_error_message(payload.get("error_code"))
                )
            )
    if operation_failed:
        print(str(payload.get("user_error") or error_contract(OPERATION_VERIFICATION_FAILED).recovery_hint))

    # Human CLI status uses cumulative context pressure; JSON mode keeps both token fields.
    status_line = (
        f"request_id={payload.get('id', '-')}; "
        f"status={payload.get('status', '-')}; "
        f"backend={payload.get('backend', '-')}; "
        f"tool_rounds={payload.get('tool_rounds', 0)}; "
        f"ctx_tokens≈{current_context_token_estimate(payload)}; "
        f"prompt_tokens≈{payload.get('prompt_token_estimate', 0)}; "
        f"resume_context={1 if payload.get('memory_resume_context_injected') else 0}"
    )
    print(f"\n[{status_line}]")
    return exit_code


def read_gateway_response(paths: GatewayPaths, request_id: str) -> dict[str, Any]:
    return read_gateway_response_file(
        gateway_response_path(paths, request_id),
        request_id=request_id,
        context="gateway.response_renderer.response.read",
    )


def read_gateway_response_file(
    response_path,
    *,
    request_id: str | None = None,
    context: str = "gateway.response.read",
) -> dict[str, Any]:
    report = read_json_snapshot(response_path, context=context)
    if report.load_error is not None:
        return gateway_response_load_error_response(response_path, report.load_error, request_id=request_id)
    return report.payload


# LLM: 去重判定 = 完整文件代次指纹相同且这一代已离开粗 mtime 信任窗口。窗口内一律重读并当“变了”返回，
#   否则同时间片的原子替换会被漏掉；调用方（CLI 轮询循环）对同内容重复只做覆盖，不会重复展示。
# 函数用途: 未处理的响应文件刚建好或刚换过时读回结构化响应，其余情况返回空字典表示“这轮不用读”。
def read_gateway_response_file_when_ready(
    response_path,
    *,
    state: GatewayResponsePollState,
    request_id: str | None = None,
    context: str = "gateway.response.read",
) -> dict[str, Any]:
    path = Path(response_path)
    try:
        stat = path.stat()
    except FileNotFoundError:
        return {}
    except OSError:
        return read_gateway_response_file(path, request_id=request_id, context=context)

    signature = cache_stat_signature(stat)
    if state.stat_signature == signature and cache_entry_trustworthy(stat.st_mtime_ns):
        return {}
    state.stat_signature = signature
    return read_gateway_response_file(path, request_id=request_id, context=context)


# LLM: This is the shared canonical-envelope validator for HTTP, worker, CLI, TUI, and projectors.
# It verifies schema, filename/inner ids, and every present immutable request fingerprint.
# 函数用途: 读取并校验 Gateway 唯一终态归档，返回带结构化错误的报告。
def read_gateway_terminal_envelope_report(
    terminal_path: Path,
    *,
    request_id: str | None = None,
    context: str = "gateway.terminal.read",
    include_sealed: bool = False,
    blocking: bool = True,
) -> GatewayJsonReadReport:
    path = Path(terminal_path)
    loose = path.exists()
    # 默认原件缺失即“无终态”，轮询热路径不打开封存索引；历史读口显式include_sealed才经同一读口回读封存段。
    if not loose and not include_sealed:
        # 默认即时结果也须看见刚封段的终态；在途轮询继续走已有热路径。
        if path.parent.name != "terminal" or path.parent.parent.name != "requests":
            return GatewayJsonReadReport({})
        root = path.parent.parent.parent
        if (not (root / "archive" / "segments").exists()
                or any((root / "requests" / area / path.name).exists() for area in ("pending", "processing"))):
            return GatewayJsonReadReport({})
    report = read_json_snapshot(path, context=context)
    if report.load_error is None and not report.payload and not loose:
        return GatewayJsonReadReport({})
    expected_id = str(request_id or path.stem).strip()
    if report.load_error is not None:
        return report
    validated = validate_gateway_terminal_envelope_report(report.payload, request_id=expected_id, context=context)
    if loose and validated.load_error is None:
        from .durable_commit import TERMINAL_COMMIT_TOKEN, terminal_confirmation_path

        token = validated.payload.get(TERMINAL_COMMIT_TOKEN)
        if token:
            confirmation = read_json_snapshot(terminal_confirmation_path(path),
                                              context="gateway.terminal_durability.confirmation")
            if confirmation.load_error is not None or confirmation.payload.get(TERMINAL_COMMIT_TOKEN) != token:
                return GatewayJsonReadReport(validated.payload, durability_pending=True)
    return validated


_TERMINAL_PHASE_MESSAGES = {
    "completed": "已完成",
    "failed": "执行失败",
    "interrupted": "已停止",
    "work_pending": "前台回合结束，后台工作待续",
}
_TERMINAL_DISPLAY_FIELDS = ("status_phase", "status_message", "foreground_work")


def project_gateway_terminal_display(payload: dict) -> dict:
    """只从已建立的规范终态响应更新外层展示，不改原响应或后台账。"""
    response = payload.get("terminal_response")
    if not isinstance(response, dict):
        return dict(payload)
    projected = {key: value for key, value in payload.items() if key not in _TERMINAL_DISPLAY_FIELDS}
    phase = response.get("status_phase")
    message = response.get("status_message")
    if not isinstance(phase, str) or phase not in _TERMINAL_PHASE_MESSAGES:
        if phase is not None:
            message = ""
        status = response.get("status")
        if status in ("cancelled", "stopped", "interrupted"):
            phase = "interrupted"
        elif status == "work_pending":
            phase = "work_pending"
        elif status == "failed" or (not status and response.get("ok") is False):
            phase = "failed"
        elif status in ("done", "completed") or (not status and response.get("ok") is True):
            phase = "completed"
        else:
            phase = ""
    if phase:
        projected["status_phase"] = phase
        projected["status_message"] = message if isinstance(message, str) and message else _TERMINAL_PHASE_MESSAGES[phase]
    # 此快照指向后台账在前台结束时仍有的义务；展示完成不会关闭它。
    work = response.get("foreground_work")
    if isinstance(work, dict):
        projected["foreground_work"] = dict(work)
    return projected


def validate_gateway_terminal_envelope_report(
    payload: dict, *, request_id: str, context: str = "gateway.terminal.read",
) -> GatewayJsonReadReport:
    """复用同一终态纯校验，允许已锚定、有界读取的原字节进入正式读口。"""
    expected_id = request_id
    terminal_response = payload.get("terminal_response") if isinstance(payload, dict) else None
    actual_id = str(payload.get("id") or "").strip() if isinstance(payload, dict) else ""
    response_id = (
        str(terminal_response.get("id") or "").strip()
        if isinstance(terminal_response, dict)
        else ""
    )
    try:
        valid = (
            payload.get("schema_version") == "gateway_terminal_request.v1"
            and bool(expected_id)
            and actual_id == expected_id
            and isinstance(terminal_response, dict)
            and bool(terminal_response)
            and response_id == expected_id
        )
        if not valid:
            raise DataCorruptionError("gateway canonical terminal response is invalid")
        validated_gateway_request_fingerprint(payload, expected_id)
    except DataCorruptionError as exc:
        return GatewayJsonReadReport(
            {},
            runtime_error_report(exc, context=context),
        )
    # 无任何展示字段的旧信封仍按既有读合同返回。新写和后台修复显式采用规范展示。
    if any(key in payload or key in terminal_response for key in _TERMINAL_DISPLAY_FIELDS):
        payload = project_gateway_terminal_display(payload)
    return GatewayJsonReadReport(dict(payload))


# LLM: Only a validated canonical envelope may be unwrapped as a response. Load/corruption errors
# remain typed client failures rather than being mistaken for missing or successful completion.
# 函数用途: 读取唯一终态；仅显式要求已存在时报告归档丢失，默认保留轮询等待语义。
def read_gateway_terminal_response_file(
    terminal_path: Path,
    *,
    request_id: str | None = None,
    context: str = "gateway.terminal.read",
    require_exists: bool = False,
    include_sealed: bool = False,
) -> dict[str, Any]:
    path = Path(terminal_path)
    expected_id = str(request_id or path.stem).strip()
    report = read_gateway_terminal_envelope_report(
        path,
        request_id=expected_id,
        context=context,
        include_sealed=include_sealed,
    )
    return _project_gateway_terminal_response(path, report, expected_id, require_exists=require_exists)


def _read_gateway_terminal_response_file_for_wait(
    path: Path,
    *,
    request_id: str | None,
    context: str,
    include_sealed: bool,
) -> dict[str, Any]:
    expected_id = str(request_id or path.stem).strip()
    report = read_gateway_terminal_envelope_report(
        path,
        request_id=expected_id,
        context=context,
        include_sealed=include_sealed,
    )
    if report.load_error is not None and (report.lock_busy or report.transient):
        return {}
    return _project_gateway_terminal_response(path, report, expected_id, require_exists=False)


def _project_gateway_terminal_response(
    path: Path,
    report: GatewayJsonReadReport,
    expected_id: str,
    *,
    require_exists: bool,
) -> dict[str, Any]:
    if report.load_error is not None:
        return gateway_response_load_error_response(
            path,
            report.load_error,
            request_id=expected_id,
        )
    if report.durability_pending:
        return {}
    if require_exists and not report.payload:
        return {
            "id": expected_id, "ok": False, "status": "state_lost",
            "error_code": "GATEWAY_TERMINAL_STATE_LOST",
            "user_error": "Gateway 终态归档已丢失，无法读取最终结果；请核对归档或备份，不要自动重放请求。",
        }
    terminal_response = report.payload.get("terminal_response")
    return dict(terminal_response) if isinstance(terminal_response, dict) else {}


# LLM: Stat caching is only an IO optimization; a changed canonical terminal file is still fully
# schema/identity validated before the caller can observe completion. Same identity is only trusted
# once the file left the coarse mtime window, so a same-tick atomic replace is re-read.
# 函数用途: 只在唯一终态归档新建或真的换过代时读取完整答复；窗口内重复读取作为幂等覆盖，不重复收口。
def read_gateway_terminal_response_file_when_ready(
    terminal_path: Path,
    *,
    state: GatewayResponsePollState,
    request_id: str | None = None,
    context: str = "gateway.terminal.read",
) -> dict[str, Any]:
    path = Path(terminal_path)
    try:
        stat = path.stat()
    except FileNotFoundError:
        state.stat_signature = None
        if path.parent.name != "terminal" or path.parent.parent.name != "requests":
            return {}
        from .paths import gateway_paths_from_root

        paths = gateway_paths_from_root(path.parent.parent.parent)
        # 在途轮询只检查热运输，冷终态沿原只读规范封存入口，避免请求删除与定位之间假空。
        if (paths.processing / path.name).exists() or (paths.inbox / path.name).exists():
            return {}
        return _read_gateway_terminal_response_file_for_wait(
            path, request_id=request_id, context=context, include_sealed=True,
        )
    except OSError:
        state.stat_signature = None
        return _read_gateway_terminal_response_file_for_wait(
            path, request_id=request_id, context=context, include_sealed=False,
        )
    signature = cache_stat_signature(stat)
    if state.stat_signature == signature and cache_entry_trustworthy(stat.st_mtime_ns):
        return {}
    response = _read_gateway_terminal_response_file_for_wait(
        path, request_id=request_id, context=context, include_sealed=False,
    )
    # 持久化确认可以独立于原终态文件发表，空结果必须允许同一代文件再次读取。
    state.stat_signature = signature if response else None
    return response
