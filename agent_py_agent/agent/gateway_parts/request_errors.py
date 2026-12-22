# LLM: 客户端只接收结构化错误码对应的安全文案；保留模型截断事实，不公开内部异常或把思考当正文。
# 子代理媒体转交拒绝只公开结构码对应的行动提示，不泄露引用/路径、不建议丢图继续任务。
# 模块用途: 统一 Gateway 请求失败与输入附件错误，区分模型连接、长度限制、会话读写和执行结果未确认。
from __future__ import annotations

"""Shared gateway request error response builders."""

import logging
import time
from collections.abc import Mapping
from pathlib import Path

from ..backends.errors import (
    ProviderRequestRejectedError,
    ProviderTimeoutError,
    ProviderTransientError,
    provider_error_http_status,
)
from ..backends.rejection_diagnostics import public_rejection_diagnostic
from ..backends.reply_diagnostics import public_user_reply_diagnostic
from ..contracts.diagnostics import redact_diagnostic_text
from ..contracts.error_taxonomy import error_contract
from ..conversation.turn_resume_notice import TURN_RESUME_LIMIT_NOTICE
from ..runtime_errors import runtime_error_report
from ..turn_end import result_turn_end_reason
from .loop_health import sqlite_cause_fields


class ConversationPersistenceError(RuntimeError):
    """结构化会话无法可靠读取或写入时，阻止无上下文继续回答。"""

    error_code = "CONVERSATION_PERSISTENCE_UNAVAILABLE"


class GatewayHistoryRecoveryProofUnavailable(ConversationPersistenceError):
    error_code = "GATEWAY_HISTORY_RECOVERY_PROOF_UNAVAILABLE"


class GatewayStoppedBeforeRuntimeBinding(InterruptedError):
    """原运输尚未发布执行权，在原回合锁内见到已提交的停止围栏。"""

    def __init__(self, request_id: str, execution_attempt_id: str, lease_epoch: int, stop_operation_id: str):
        super().__init__("此请求已由停止回执冻结，尚未进入模型或工具")
        self.request_id = request_id
        self.execution_attempt_id = execution_attempt_id
        self.lease_epoch = lease_epoch
        self.stop_operation_id = stop_operation_id


# LLM: 只在已运行模型/工具的同轮重载里使用：历史修复每片都有推进但到时限仍未追平。错误码不变；
#   user_message 是固定公开文案（不含路径/异常正文），告诉用户已做的工作保留、下一条消息会先完成整理。
# 类用途: 区分“仍在推进的历史整理”与真正读写失败，让界面给出可行动的继续提示而不是空回复。
class GatewayHistoryRepairUnsettledError(ConversationPersistenceError):
    user_message = (
        "本轮已执行的步骤和文件都已保存，但会话历史仍在整理，最终回复没能生成。"
        "想接着做就回复“继续”，下次处理前会先整理记录，请不要重做已完成的操作。"
    )


class GatewayHistoryPreparationPending(RuntimeError):
    """用户回合正文执行前，严格去重索引已推进但本片尚未追平。"""

    error_code = 'GATEWAY_HISTORY_INDEX_PENDING'
    operation_entered = False

    def __init__(self, request, thread_id, progress):
        self.request_id = str(request.get('id') or '')
        self.execution_attempt_id = str(request.get('execution_attempt_id') or '')
        self.lease_epoch = request.get('lease_epoch')
        self.thread_id = thread_id
        self.progress = dict(progress)
        super().__init__('会话历史需要按最新代次重新核验。原请求等待下次认领，本轮模型和工具尚未运行，无需重发')

    @property
    def retryable(self):
        return self.progressed or self.progress.get('preflight_reason') in {
            'canonical_history_changed', 'background_repair_pending',
        }

    @property
    def progressed(self):
        if self.progress.get('repair_error') is True:
            return False
        if any(type(self.progress.get(key)) is int and self.progress[key] > 0
               for key in ('legacy_entries_advanced', 'repairs_imported', 'repairs_consumed')):
            return True
        before, after = self.progress.get('cursor_before'), self.progress.get('cursor_after')
        removed, end = self.progress.get('reset_removed'), self.progress.get('source_end')
        return (type(end) is int and end >= 0 and (
            type(before) is int and type(after) is int and 0 <= before < after <= end
            or type(removed) is int and removed > 0))


# LLM: 任务绑定冲突与历史文件读写故障分别报告；不据此清空历史或自动重放旧操作。
# 类用途: 表示会话任务与执行身份不一致，提供可定位的错误码而不归咎用户聊天记录。
class ConversationTaskBindingError(RuntimeError):
    error_code = "CONVERSATION_TASK_BINDING_CONFLICT"


# LLM: 仅精确恢复返回 operation_outcome_uncertain 时使用；不能靠异常文本推断或扩大到所有持久化错误。
# 类用途: 表示上一轮操作结果未核清，恢复被阻止，避免界面误导用户反复重发任务。
class ActiveTurnOutcomeUncertainError(ConversationPersistenceError):
    error_code = "ACTIVE_TURN_OUTCOME_UNCERTAIN"


# 函数用途: 识别有真实出处的资源退出未确认，使清理后仍维持原请求未结。
def request_resource_exit_unconfirmed(error):
    from ..backends.bounded_call import BoundedCallExitUnconfirmedError
    from ..memory_store.curator_lease import lease_heartbeat_error_origin

    return type(error) is BoundedCallExitUnconfirmedError or lease_heartbeat_error_origin(error) is not None


# LLM: 既存诊断只用于保持当前原tuple未结，不证明Call仍活/已退出或授新写权；没有原位证据也不能为退出未知编造事件。
# 函数用途: 在scope关闭或Call被reap后识别同一请求已有的退出未知观察，避免普通失败覆盖。
def recorded_bounded_request_unknown(error, payload, expected):
    from ..backends.bounded_call import BoundedCallExitUnconfirmedError

    observation = payload.get("execution_outcome")
    if type(error) is not BoundedCallExitUnconfirmedError or type(observation) is not dict:
        return False
    return (observation.get("call_id") == error.call_id and observation.get("reason") == error.reason
            and _matches_recorded_unknown(observation, payload, expected, phase="bounded_call_exit",
                                          error_code=BoundedCallExitUnconfirmedError.error_code))


# LLM: 只核已有原claim的心跳unknown诊断和原observer捕获lease_id，不重新核租约/授权或创建事件，scope退出不把未知洗成普通失败。
# 函数用途: 在原心跳已清理后维持同一持久未结事实，不为晚到异常补签身份。
def recorded_heartbeat_request_unknown(error, payload, expected):
    from ..memory_store.curator_lease import lease_heartbeat_error_origin

    origin = lease_heartbeat_error_origin(error)
    observation = payload.get("execution_outcome")
    if origin is None or type(observation) is not dict:
        return False
    return (type(observation.get("lease_id")) is str and observation["lease_id"] == origin[1]
            and _matches_recorded_unknown(observation, payload, expected, phase="curator_lease_heartbeat_stop",
                                          error_code="TASK_RESOURCE_STOP_UNCONFIRMED"))


def _matches_recorded_unknown(observation, payload, expected, *, phase, error_code):
    identity = {"id": observation.get("request_id"), "execution_attempt_id": observation.get("execution_attempt_id"),
                "lease_epoch": observation.get("lease_epoch"), "lease_owner": observation.get("lease_owner")}
    return (observation.get("schema_version") == "gateway_execution_outcome.v1"
            and observation.get("status") == "unknown" and payload.get("status") == "processing"
            and observation.get("phase") == phase and observation.get("operation_entered", False) is None
            and observation.get("error_code") == error_code
            and all(type(actual) is type(value) and actual == value for actual, value in zip(
                expected, (identity["id"], identity["execution_attempt_id"], identity["lease_epoch"]), strict=True))
            and all(type(payload.get(key)) is type(value) and payload.get(key) == value for key, value in identity.items()))


# LLM: 错误码和交付语义不变；仅附白名单诊断，Gateway失败投影必须同步保留且不能重试。
# 类用途: 表示没有可安全交付的回复，同时携带无正文的最后调用与循环事实。
class UserReplyUnavailableError(RuntimeError):
    """The model reply phase ended without any text safe for user delivery."""

    error_code = "USER_REPLY_UNAVAILABLE"

    # LLM: 不透明透传调用方字典；新字段只参与结构化请求失败记录，不写客户端提示正文。
    # 函数用途: 创建原空回复错误并复制清洗后的诊断，不改变异常信息。
    def __init__(self, message: str, *, diagnostic: object = None) -> None:
        super().__init__(message)
        self.user_reply_diagnostic = public_user_reply_diagnostic(diagnostic)


class SystemCommandRoutingError(RuntimeError):
    """A slash command reached a model execution queue instead of the control plane."""

    error_code = "SYSTEM_COMMAND_ROUTING_ERROR"


def gateway_quota_message(error=None) -> str:
    """只展示结构化重置提示，不透出供应商原文、接口信息或内部探测冷却时间。"""
    from math import ceil

    from ..backends.errors import is_provider_quota_exhausted_error
    from ..backends.provider_availability import provider_reset_delay

    seconds = 0
    for _ in range(8):
        if error is None:
            break
        if is_provider_quota_exhausted_error(error):
            seconds = provider_reset_delay(error, time.time())
            break
        error = error.__cause__
    if seconds:
        estimate = f" {ceil(seconds / 60)} 分钟后" if seconds >= 60 else f" {ceil(seconds)} 秒后"
        return f"模型服务的额度已用完，预计{estimate}恢复。本轮已停止，已有进度保留。"
    return "模型服务的额度已用完，服务商还没说明何时恢复。本轮已停止，已有进度保留。"


COMPACT_SUPPLY_ENDED = "模型服务一直没恢复，压缩未完成，本轮已停止。已有进度和会话记录保留。"


ADMIN_BINDING_HINT = (
    "如果你是这台电脑的 my-agent 管理员：在与机器人的一对一私聊里发送 /admin <管理员密码>，"
    "验证后本私聊会使用管理员的模型和设置；发完请撤回那条含密码的消息。"
)


# 只展示可由用户在对话中表达的决定。选择由模型理解，不是再试指令或权限依据。
_SWITCH_MODEL = "想换模型就直接说想用哪个。"
_RESUME_OR_SWITCH = "想接着做就回复“继续”，" + _SWITCH_MODEL

# 用户提示和模型恢复合同是两个出口。只按宿主错误码选文案，不读取异常、用户输入或模型生成的提示。
_CLIENT_MESSAGES = {
    "EXPIRED_TARGET_TURN": "目标回合已被停止，这条补充消息没有送入，也没有开始新回合；如仍需要，请重新发送。",
    "MODEL_NOT_CONFIGURED": "尚未配置模型，暂时无法回复，请勿在聊天里发送密钥。",
    "MODEL_PROFILE_UNAVAILABLE": "这个会话原来的模型已不可用；" + _SWITCH_MODEL,
    "MODEL_CONTEXT_WINDOW_EXCEEDED": "内容太长，模型一次处理不完，请告诉我先处理哪一部分。",
    "MODEL_RESPONSE_TRUNCATED": "回复太长没能写完，已有工具操作和历史保留；" + _RESUME_OR_SWITCH,
    "MODEL_TOOL_ARGUMENTS_INVALID": "模型给的参数不完整或格式无效，本次调用未执行，已有工具操作和历史保留；" + _RESUME_OR_SWITCH,
    "MODEL_STREAM_INCOMPLETE": "模型回复中途断了，已有进度保留；" + _RESUME_OR_SWITCH,
    "MODEL_EMPTY_RESPONSE": "模型没有给出有效回复，已有进度保留；" + _RESUME_OR_SWITCH,
    "MODEL_RESPONSE_NOT_DECODABLE": "这次没能读懂模型返回的内容，已有进度保留；" + _RESUME_OR_SWITCH,
    "MODEL_RESPONSE_FAILED": "模型服务没能完成这次请求，已有进度保留；" + _RESUME_OR_SWITCH,
    "MODEL_RESPONSE_INCOMPLETE": "模型没能完成回复，已有进度保留；" + _RESUME_OR_SWITCH,
    "MODEL_SCHEMA_INVALID": "模型给出的结果格式不对，这一步没有执行；" + _RESUME_OR_SWITCH,
    "MODEL_RESPONSE_CONTENT_FILTERED": "模型服务过滤了本次回复，已有进度保留；可以告诉我想调整哪部分要求。",
    "MODEL_ANSWER_TOO_LONG": "模型这次输出超过 400 万字符还没有结束，已在这里停止接收，前面收到的内容保留。"
                             "多半是模型在重复或接口有问题，可以把任务拆小再试；" + _RESUME_OR_SWITCH,
    "PROVIDER_RESPONSE_TOO_LARGE": "模型接口返回的内容太大，已停止接收，这次没有得到回复，已有进度保留；" + _RESUME_OR_SWITCH,
    "PROVIDER_REQUEST_REJECTED": "模型服务拒绝了这次请求，已完成的操作不会撤销；可以告诉我怎么调整任务，" + _SWITCH_MODEL,
    "PROVIDER_REQUEST_SHAPE_INVALID": "这次模型请求格式有误，没有发出，本轮已停止。",
    "PROVIDER_CONFIGURATION_INVALID": "这个模型暂时用不了；" + _SWITCH_MODEL,
    "MODEL_CAPABILITY_MISMATCH": "这个模型不支持当前的思考或工具设置，本次请求未发送；" + _SWITCH_MODEL,
    "PROVIDER_CONNECTION_FAILED": "没能连上模型服务，已有进度保留；" + _RESUME_OR_SWITCH,
    "TOOL_PROTOCOL_CAPABILITY_UNAVAILABLE": "这个模型目前不能使用任务所需的工具，任务还没开始；" + _SWITCH_MODEL,
    "PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED": "模型服务仍不可用，已到自动重试的总时长上限，本轮已停止，已有进度保留；" + _RESUME_OR_SWITCH,
    "PROVIDER_QUEUE_TIMEOUT": "等候模型的时间已用完，本次请求尚未发出，已有进度保留。",
    "TRANSIENT_ERROR": "自动重试后模型服务仍不可用，已有进度保留；" + _RESUME_OR_SWITCH,
    "PROVIDER_TIMEOUT": "等待模型回复超时，已有进度保留；" + _RESUME_OR_SWITCH,
    "PROVIDER_RATE_LIMITED": "模型服务暂时限制了请求，已有进度保留；" + _RESUME_OR_SWITCH,
    "PROVIDER_UNAVAILABLE": "模型服务暂时不可用，已有进度保留；" + _RESUME_OR_SWITCH,
    "GATEWAY_WORKSPACE_INVALID": "当前工作目录不可用，任务还没开始，请告诉我想在哪个目录处理。",
    "ACTIVE_TURN_OUTCOME_UNCERTAIN": "上一次操作可能已生效，已暂停自动执行；请先核对结果，告诉我哪些操作已经完成，不要直接重做。",
    "RUN_RECOVERY_REQUIRED": "上一次的结果还不确定，任务已暂停；请先核对结果，告诉我哪些操作已经完成，不要直接重做。",
    "CONVERSATION_PERSISTENCE_UNAVAILABLE": "这次没能读好或保存会话记录，为避免重复操作，任务已暂停。",
    "INPUT_MEDIA_INVALID": "附件无效、已更改、过大或当前模型不支持这类附件，本次未发送；可重新添加附件，想换用支持它的模型就直接说想用哪个。",
    "SUBAGENT_INPUT_MEDIA_DISABLED": "未开启向子代理转交图片/视频的功能，本次未创建子代理。",
    "SUBAGENT_INPUT_MEDIA_INVALID": "图片/视频的转交引用无效或无法读取，本次未创建子代理，请重新添加原附件。",
    "CONVERSATION_TASK_BINDING_CONFLICT": "这次没能确认正在执行的是哪个任务，为避免重复操作，已暂停处理。",
    "GATEWAY_HISTORY_RECOVERY_PROOF_UNAVAILABLE": "上次操作的结果还不确定，这次没有再次调用模型，请不要重复提交。",
    "LOCAL_MODEL_STORE_BUSY": "本地存储一直繁忙，本次模型请求未发送，已停止等待。",
    "MODEL_CALL_ABANDONED_BEFORE_SEND": "本次模型请求已停止，未发送。之前的操作可能已生效，请不要重复提交。",
    "MODEL_PREFLIGHT_TIMEOUT": "没能及时确认任务状态，本次模型请求未发送，已停止等待。",
    "RUNTIME_DB_RECOVERY_DEFERRED": "服务暂时无法确认任务状态，已暂停处理，请不要重复提交。",
    "RUNTIME_DB_RECOVERY_REQUIRED": "服务没能自动恢复，任务已暂停，请不要重复提交。",
    "RUNTIME_CONFLICT": "任务状态已变化，请先确认最新结果，再告诉我是否调整任务。",
    "AGENTS_WRITE_USER_ONLY": "只有你本人能修改助手规则，可以先说“看一下改动”，预览后再决定是否保存。",
    "PLUGIN_CONFIRMATION_REQUIRED": "插件尚未启用，可以先问“它会运行什么”，预览后再决定是否允许。",
    "END_TASK_LIVE_ATTEMPT": "任务还在运行，暂时不能结束；可以先问“进度如何”，等它停下再决定。",
    "END_TASK_STATE_CHANGED": "任务状态已改变，这次没有结束任务；可以先问“现在是什么状态”，核对后再决定。",
    "GOAL_STATE_CONFLICT": "目标状态已改变，可以先问“现在进度如何”，核对后再决定是否恢复。",
    "REVIEW_REQUIRED": "这项变更还需要你确认，可以先说“看看改动”，预览后再决定是否接受。",
    "GATEWAY_RESTART_NOT_HOSTED": "当前不能自动重启服务，这次没有重启。",
    "TURN_RESUME_LIMIT_EXCEEDED": TURN_RESUME_LIMIT_NOTICE,
    "GATEWAY_WORKER_UNHANDLED_ERROR": "这次处理遇到问题，结果还不能确认，请不要重复提交。",
    "SYSTEM_COMMAND_ROUTING_ERROR": "这次操作没有交给正确的服务，已停止处理。",
    "INTERNAL_ERROR": "服务遇到问题，任务没有完成，请不要重复提交。",
}
_CLIENT_ALIASES = {
    "PROVIDERTRANSIENTERROR": "TRANSIENT_ERROR",
    "PROVIDERTIMEOUTERROR": "PROVIDER_TIMEOUT",
    "PROVIDERCONNECTIONERROR": "PROVIDER_CONNECTION_FAILED",
}

# 仅保存固定运维原因。不得转抄异常、会话正文、凭据或模型返回内容。
_ADMIN_REASONS = {
    "MODEL_NOT_CONFIGURED": "当前会话没有可用模型；核查共享模型授权和默认选择，不自动换用其他模型。",
    "PROVIDER_REQUEST_SHAPE_INVALID": "出站消息结构校验失败，未发送；检查消息组装。",
    "CONVERSATION_TASK_BINDING_CONFLICT": "会话任务与执行身份不一致；核查原执行和绑定，禁止重放。",
    "CONVERSATION_PERSISTENCE_UNAVAILABLE": "会话读写失败；核查存储及原执行回执。",
    "GATEWAY_HISTORY_RECOVERY_PROOF_UNAVAILABLE": "无法核验旧回合证明；核查原回执，禁止重放。",
    "RUNTIME_DB_RECOVERY_REQUIRED": "运行库自动恢复失败；保留原库与回执，核实未决操作。",
    "RUNTIME_DB_RECOVERY_DEFERRED": "运行库恢复暂缓；核查代次和原操作结果。",
    "LOCAL_MODEL_STORE_BUSY": "本地存储持续繁忙；准入读取已用完原期限，本次模型请求未发送。",
    "MODEL_PREFLIGHT_TIMEOUT": "执行状态核验超时；已停止准入，本次模型请求未发送。",
    "SUBAGENT_INPUT_MEDIA_DISABLED": "附件转交未启用；按原策略拒绝，未创建子代理。",
    "GATEWAY_RESTART_NOT_HOSTED": "服务缺少托管重启入口。",
    "GATEWAY_WORKER_UNHANDLED_ERROR": "工作线程异常退出；核查对应工作线程的结构化失败记录。",
    "SYSTEM_COMMAND_ROUTING_ERROR": "控制请求误入执行队列，未交给模型。",
    "INTERNAL_ERROR": "宿主内部执行失败，核查原请求审计记录。",
}


def _client_code(error_code: object) -> str:
    code = str(error_code or "").strip().upper()
    return _CLIENT_ALIASES.get(code, code)


def gateway_plain_failure(error_code: object) -> bool:
    """These human notices are complete; command metadata and diagnostics stay separate."""
    code = _client_code(error_code)
    return code in _CLIENT_MESSAGES or code.startswith(("MODEL_", "COMPACT_")) or code == "PROVIDER_QUOTA_EXHAUSTED"


def _recorded_notice(code: str) -> str:
    if code == "MODEL_NOT_CONFIGURED":
        return "尚未配置模型，问题已记录，请勿在聊天里发送密钥。"
    return _CLIENT_MESSAGES[code].removesuffix("。") + "，问题已记录。"


DIAGNOSTIC_ERROR_CODES = frozenset({
    "UNKNOWN_ERROR",
    "GATEWAY_WORKER_UNHANDLED_ERROR",
    "TRANSIENT_ERROR",
    "PROVIDER_TIMEOUT",
    "PROVIDER_QUEUE_TIMEOUT",
    "PROVIDER_CONNECTION_FAILED",
    "PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED",
    "PROVIDER_RATE_LIMITED",
    "PROVIDER_UNAVAILABLE",
    "PROVIDERTRANSIENTERROR",
    "PROVIDERTIMEOUTERROR",
    "PROVIDERCONNECTIONERROR",
    "MODEL_EMPTY_RESPONSE",
    "MODEL_STREAM_INCOMPLETE",
    "MODEL_RESPONSE_FAILED",
    "MODEL_RESPONSE_NOT_DECODABLE",
    "MODEL_RESPONSE_INCOMPLETE",
})


# LLM: 只消费公开标量；字段独立校验，不泄露raw error、不让控制字符或巨量数字撑坏终端。
# 函数用途: 为通用失败提示生成有界错误码、请求编号、耗时和尝试次数后缀。
def gateway_failure_diagnostics(response: Mapping, *, request_ref: str | None = None, primary: str = "") -> str:
    import math

    parts = []
    error_code = response.get("error_code")
    if isinstance(error_code, str) and error_code.isprintable() and error_code.strip() and error_code.strip() not in primary:
        parts.append(f"错误码 {error_code.strip()[:120]}")
    # 外部 IM 只给与日志同源的匿名短引用，不回显原始编号、内部 id 或本机诊断。
    if request_ref is not None:
        if request_ref and request_ref not in primary:
            parts.append(f"请求参考 {request_ref}")
        return "（" + " · ".join(parts) + "）" if parts else ""
    # 只展示公开的 request_id；记录内部 id 不作为请求编号回显。
    request_id = response.get("request_id")
    if isinstance(request_id, str) and request_id.isprintable() and request_id.strip() and request_id.strip() not in primary:
        parts.append(f"请求 {request_id.strip()[:120]}")
    duration = response.get("duration_seconds")
    if type(duration) in (int, float):
        try:
            seconds = float(duration)
        except (ValueError, OverflowError):
            seconds = -1.0
        if math.isfinite(seconds) and seconds >= 0:
            formatted = f"{seconds:.1f}"
            if len(formatted) <= 32:
                parts.append(f"用时 {formatted}s")
    attempts = response.get("attempts")
    if type(attempts) is int and attempts >= 0 and attempts.bit_length() <= 64:
        parts.append(f"尝试 {attempts} 次")
    return "（" + " · ".join(parts) + "）" if parts else ""


def gateway_plain_notice(response: Mapping, user_error: str, *, request_ref: str | None = None) -> str | None:
    """两端共用正文和诊断；从不拼接供模型或控制面使用的 next_action/copy_commands。"""
    code = _client_code(response.get("error_code"))
    if not gateway_plain_failure(code):
        return None
    primary = user_error if user_error.strip() else gateway_client_error_message(code)
    # 旧版数据库恢复文案含离线维护命令。未配置模型时也只展示固定文案与原私聊专属提示；
    # 不拼接异常、第三方文本或任何口令。这里只校验宿主展示模板，不解析用户回复。
    if code in {"RUNTIME_DB_RECOVERY_REQUIRED", "MODEL_NOT_CONFIGURED"}:
        base, recorded = _CLIENT_MESSAGES[code], _recorded_notice(code)
        if primary not in (base, recorded) and not (
            code == "MODEL_NOT_CONFIGURED" and primary in (base + ADMIN_BINDING_HINT, recorded + ADMIN_BINDING_HINT)
        ):
            primary = base
    status = _valid_http_status(response.get("http_status"))
    if status is not None and f"HTTP {status}" not in primary:
        primary = f"HTTP {status}：{primary}"
    if (request_ref is not None or response.get("request_id") or status is not None
            or response.get("retryable") is True or (user_error.strip() and code in DIAGNOSTIC_ERROR_CODES)):
        primary += gateway_failure_diagnostics(response, request_ref=request_ref, primary=primary)
    return primary


def record_gateway_admin_failure(response: dict) -> dict:
    """Only a captured technical failure can add a receipt; text lookups never report."""
    code = _client_code(response.get("error_code"))
    reason = _ADMIN_REASONS.get(code)
    if reason:
        response["admin_diagnostic"] = {"code": code, "reason": reason}
        logger = logging.getLogger(__name__)
        if logger.isEnabledFor(logging.ERROR) and logger.hasHandlers():
            try:
                logger.error("gateway request failure code=%s reason=%s", code, reason)
            except Exception:
                return response
            if response.get("effect_outcome") != "unknown":
                # 只保留入口已经核准的固定提示，不从原始异常或用户消息中提取后缀。
                bound_hint = (code == "MODEL_NOT_CONFIGURED"
                              and response.get("user_error") == _CLIENT_MESSAGES[code] + ADMIN_BINDING_HINT)
                response["user_error"] = _recorded_notice(code) + (ADMIN_BINDING_HINT if bound_hint else "")
    return response


def gateway_client_error_message(error_code: object) -> str:
    code = _client_code(error_code)
    if code in {"PROVIDER_QUOTA_EXHAUSTED", "COMPACT_PROVIDER_QUOTA_EXHAUSTED"}:
        return gateway_quota_message()
    if code in {"COMPACT_PROVIDERUSAGELIMITERROR", "COMPACT_PROVIDERTRANSIENTERROR", "COMPACT_PROVIDERTIMEOUTERROR",
                "COMPACT_PROVIDER_RATE_LIMITED", "COMPACT_PROVIDER_TIMEOUT", "COMPACT_PROVIDER_UNAVAILABLE",
                "COMPACT_PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED", "COMPACT_TRANSIENT_ERROR",
                "COMPACT_TRANSIENT_FAILURE"}:
        return COMPACT_SUPPLY_ENDED
    # tool_discovery._compact_send_error：首发已尝试、这次没有重发，不能误报成摘要失败。
    if code in {
        "COMPACT_RETRY_ATTEMPT_CONFLICT", "COMPACT_RETRY_IDENTITY_CHANGED",
        "COMPACT_RETRY_AUTHORIZATION_CHANGED", "COMPACT_RETRY_SURFACE_CHANGED",
        "COMPACT_RETRY_CHECKPOINT_CHANGED", "COMPACT_RETRY_EXPOSURE_CHANGED",
        "COMPACT_RETRY_SCOPE_CHANGED", "COMPACT_RETRY_PAYLOAD_CHANGED",
    }:
        return "前一次已尝试向模型发送请求，结果还没确认。为避免重复操作，这次没有重发，已有记录保留。"
    if code == "COMPACT_REQUEST_NON_TEXT":
        return "会话里有图片等内容暂时无法压缩，已经超过模型一次能处理的长度。本轮已停止，原始历史和任务文件仍保留。"
    if code == "COMPACT_VISION_SUMMARY_FAILED":
        return "这次没能整理好图片，本轮已停止，原始历史和附件仍保留。下次压缩时会自动改用旧图的归档引用。"
    if code == "COMPACT_OSERROR":
        return "暂时读不到完整的会话记录，本轮已停止，原始历史和任务文件仍保留。"
    if code in {"COMPACT_RECOVERY_EXHAUSTED", "COMPACT_LOCAL_RECOVERY_EXHAUSTED", "COMPACT_SOURCE_EMPTY"}:
        return "会话无法再缩短，本轮已停止。已有记录保留，之前的操作可能已生效，请不要重复提交。"
    if code in {"COMPACT_CANDIDATE_TOO_LARGE", "COMPACT_PREFIX_TOO_LARGE", "COMPACT_BUDGET_EXCEEDED",
                "COMPACT_MODEL_CONTEXT_WINDOW_EXCEEDED", "COMPACT_NO_PROGRESS"}:
        return ("会话内容仍然太长，压缩未完成，本轮已停止。原始历史和已完成的工作仍保留，之前的操作可能已生效，请不要重复提交；"
                "请告诉我先处理哪一小部分。")
    if code.startswith("COMPACT_"):
        return "会话压缩未完成，本轮已停止。原始历史和任务文件仍保留，之前的操作可能已生效。"
    if code in _CLIENT_MESSAGES:
        return _CLIENT_MESSAGES[code]
    if code.startswith("MODEL_"):
        return "模型没有完成回复，已有进度保留；" + _SWITCH_MODEL
    # 恢复合同面向模型，含命令、字段及权限细节；普通界面只取结构化处置类别。
    contract = error_contract(code)
    if contract.code == code:
        if contract.recommended_action == "request_approval":
            return "这一步需要你先确认，暂时没有执行；可以先问“具体要做什么”，再决定是否同意。"
        if contract.category == "permission" or contract.recommended_action == "request_permission":
            return "当前没有执行这一步的权限，已停止处理；可以告诉我是否先做其他部分。"
        if contract.recommended_action == "manual_review":
            return "这一步的结果需要先核对，可以告诉我哪些操作已经完成，请不要重复提交。"
        if contract.recommended_action == "request_user_input":
            return "还缺少必要的信息，你可以在对话中补充。"
        if contract.category == "storage":
            return "暂时无法确认记录是否完整，已暂停处理，请不要重复提交。"
        if contract.category == "model":
            return "模型没有完成这一步；" + _SWITCH_MODEL
    return "任务处理失败，已有操作可能已生效；可以告诉我需要核对什么，请不要重复提交。"


def gateway_im_error_message(error_code: object) -> str:
    return gateway_client_error_message(error_code)


def _clean_single_token(value: object) -> str:
    token = str(value or "").strip()
    return token if token and not any(ch.isspace() for ch in token) else ""


def gateway_client_copy_commands(
    error_code: object,
    *,
    goal_id: object = None,
    task_id: object = None,
    plugin_id: object = None,
    candidate_id: object = None,
) -> list[str]:
    """Return concrete single-line recovery commands for known actionable error codes."""
    code = str(error_code or "").strip().upper()
    if code in {"MODEL_NOT_CONFIGURED", "MODEL_PROFILE_UNAVAILABLE"}:
        return ["/model"]
    if code in {"ACTIVE_TURN_OUTCOME_UNCERTAIN", "RUN_RECOVERY_REQUIRED"}:
        return ["/recover"]
    if code in {"CONVERSATION_TASK_BINDING_CONFLICT", "GOAL_STATE_CONFLICT"}:
        gid = _clean_single_token(goal_id)
        if gid:
            return [f"/goal {gid} resume"]
        return ["/goal resume"] if code == "CONVERSATION_TASK_BINDING_CONFLICT" else ["/goal"]
    if code == "AGENTS_WRITE_USER_ONLY":
        return ["/agents show"]
    if code == "REVIEW_REQUIRED":
        cid = _clean_single_token(candidate_id)
        return [f"/memory candidates preview {cid}"] if cid else ["/memory candidates"]
    if code == "PLUGIN_CONFIRMATION_REQUIRED":
        pid = _clean_single_token(plugin_id)
        return [f"/plugins enable {pid}"] if pid else ["/plugins"]
    if code in {"END_TASK_LIVE_ATTEMPT", "END_TASK_STATE_CHANGED"}:
        tid = _clean_single_token(task_id)
        return [f"/endtask {tid}"] if tid else ["/endtask"]
    return []


def _copy_command_fields(
    error_code: object,
    *,
    goal_id: object = None,
    task_id: object = None,
    plugin_id: object = None,
    candidate_id: object = None,
) -> dict[str, object]:
    commands = gateway_client_copy_commands(
        error_code,
        goal_id=goal_id,
        task_id=task_id,
        plugin_id=plugin_id,
        candidate_id=candidate_id,
    )
    if not commands:
        return {}
    fields: dict[str, object] = {"copy_commands": commands}
    if len(commands) == 1:
        fields["copy_command"] = commands[0]
    return fields


# LLM: PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED 的状态行短句与上面 gateway_client_error_message 里
#   同一码的长文案同源登记；状态行（前台/后台 main 活动行）只允许引用这个常量，不许在显示层另写一套。
PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED_STATUS_TEXT = "已到自动重试总时长上限，已停止重试"


# LLM: 允许“回合级供应商故障自动续跑”的结构化错误码白名单（集中常量）：MODEL_STREAM_INCOMPLETE 只在
#   本回合已有已完成工具往返时生效（零产出走响应级重试）；请求拒绝类一律不续跑。未来码表映射落地后
#   补 TRANSIENT_ERROR 与 PROVIDER_TIMEOUT 两个登记码。改动同步 request_execution 的判定与
#   test_provider_transient_turn_resume。放在 gateway 层是为了守住 import 边界（gateway_parts 不能
#   导入 agent_core）；码值本身与 provider_transient_auto_resume 的常量一致。
# 函数用途: 供 Gateway 失败收口判定哪些错误码可以自动重排续跑。
PROVIDER_TRANSIENT_TURN_RESUME_CODES = frozenset({
    "MODEL_STREAM_INCOMPLETE",
    "MODEL_EMPTY_RESPONSE",
    "MODEL_RESPONSE_NOT_DECODABLE",
    "PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED",
    "PROVIDER_RATE_LIMITED",
    "PROVIDER_UNAVAILABLE",
    "TRANSIENT_ERROR",
    "PROVIDER_TIMEOUT",
})


# LLM: 只投影宿主 typed provider error 或空正文截断；显式完成优先，不解析正文/思考、不修改结果或启动重试。
# 函数用途: 防止模型有半句正文就掩盖坏工具参数等错误；保留本轮真实技术终态，不否认已有工作。
def gateway_model_response_error_projection(result: object) -> dict:
    field = result.get if isinstance(result, Mapping) else lambda key: getattr(result, key, "")
    status, code = field("runtime_status"), str(field("runtime_reason") or "")
    end = result_turn_end_reason(result)
    empty_truncated = (
        not str(field("response") or "").strip() and status == "unfinished"
        and code == "MODEL_RESPONSE_TRUNCATED" and end == "max-tokens"
    )
    provider_error = (
        status == "error" and end == "error" and code.startswith("MODEL_")
        and field("runtime_source") == "model_provider"
    )
    if not (empty_truncated or provider_error):
        return {}
    return {
        "ok": False,
        "status": "failed",
        "error_code": code,
        "turn_end_reason": end,
        "user_error": gateway_client_error_message(code),
        **_structured_error_projection(result),
        **_copy_command_fields(code),
    }


# LLM: 仅复制明确结构字段，False/0 也是事实；detail/message 永不参与分类或重试判定。
# 函数用途: 将已有错误合同及诊断引用原样交给展示层，未知码不被显示表改写。
def _structured_error_projection(source: object) -> dict:
    field = source.get if isinstance(source, Mapping) else lambda key: getattr(source, key, None)
    projection = {key: value for key in ("error_code", "category", "request_id", "diagnostic_ref")
                  if isinstance(value := field(key), str)}
    # 无有效错误码等于缺失，不能覆盖调用方已经选定的非空兜底码；其它原生 False/0 仍保留。
    if not projection.get("error_code", "").strip():
        projection.pop("error_code", None)
    if type(value := field("retryable")) is bool:
        projection["retryable"] = value
    if type(value := field("retry_after_ms")) is int:
        projection["retry_after_ms"] = value
    if isinstance(source, BaseException):
        projection.update(sqlite_cause_fields(source))
    return projection


# LLM: 仅 typed 请求拒绝追加来源和 HTTP 白名单；不公开 details/body/headers，也不凭文本把主请求归咎子代理。
#   rejectdiag：只从 typed details 的 rejection_diagnostic 键读已白名单化的拒绝诊断（状态码/白名单头/体量/
#   摘要/原因码），不透明透传 details；cause_code 是给用户看的可行动方向，判定不读语言。
# 函数用途: 原样透传已有错误合同与 SQLite 显式根因，再补 typed provider 白名单诊断，不从 detail 猜类别。
#   空回复错误额外携带已白名单化的诊断，不更改状态/文案，不把其他异常归成空回复。
def _valid_http_status(value: object) -> int | None:
    return value if type(value) is int and 100 <= value <= 599 else None


def _extract_provider_failure_fields(exc: BaseException) -> dict[str, object]:
    details = getattr(exc, "details", None)
    details_map = details if isinstance(details, dict) else {}
    extracted: dict[str, object] = {}
    status = provider_error_http_status(exc)
    if status is None:
        for key in ("status_code", "http_status"):
            status = _valid_http_status(details_map.get(key))
            if status is not None:
                break
    if status is not None:
        extracted["http_status"] = status
    last_status = _valid_http_status(getattr(exc, "last_http_status", None))
    if last_status is None:
        last_status = _valid_http_status(details_map.get("last_http_status"))
    if last_status is not None:
        extracted["last_http_status"] = last_status
    last_error_type = getattr(exc, "last_error_type", None) or details_map.get("last_error_type")
    if isinstance(last_error_type, str) and last_error_type.strip():
        extracted["last_error_type"] = redact_diagnostic_text(last_error_type.strip())[:80]
    timeout_stage = (
        getattr(exc, "stage", None)
        if isinstance(exc, ProviderTimeoutError)
        else details_map.get("timeout_stage") or details_map.get("stage") or getattr(exc, "last_error_stage", None) or details_map.get("last_error_stage")
    )
    if isinstance(timeout_stage, str) and timeout_stage.strip():
        extracted["timeout_stage"] = redact_diagnostic_text(timeout_stage.strip())[:64]
    wait_phase = getattr(exc, "wait_phase", None) or details_map.get("wait_phase")
    if isinstance(wait_phase, str) and wait_phase.strip():
        extracted["wait_phase"] = redact_diagnostic_text(wait_phase.strip())[:40]
    timeout_seconds = details_map.get("timeout_seconds")
    if not isinstance(timeout_seconds, bool) and isinstance(timeout_seconds, (int, float)) and timeout_seconds > 0:
        extracted["timeout_seconds"] = round(float(timeout_seconds), 1)
    host = details_map.get("host") or details_map.get("last_host") or getattr(exc, "last_host", None)
    if isinstance(host, str) and host.strip():
        extracted["host"] = redact_diagnostic_text(host.strip())[:120]
    errno_name = (
        details_map.get("socket_errno_name")
        or details_map.get("errno_name")
        or details_map.get("last_errno_name")
        or getattr(exc, "last_errno_name", None)
    )
    if isinstance(errno_name, str) and errno_name.strip():
        extracted["errno_name"] = redact_diagnostic_text(errno_name.strip())[:40]
    close_detail = details_map.get("close_detail")
    if isinstance(close_detail, str) and close_detail.strip():
        extracted["close_detail"] = redact_diagnostic_text(close_detail.strip())[:160]
    attempts = getattr(exc, "attempts", None)
    if attempts in (None, 0):
        attempts = details_map.get("attempts")
    if type(attempts) is int and attempts > 0:
        extracted["attempts"] = attempts
    elapsed = getattr(exc, "elapsed_seconds", None)
    if elapsed in (None, 0, 0.0):
        elapsed = details_map.get("elapsed_seconds")
    if not isinstance(elapsed, bool) and isinstance(elapsed, (int, float)) and elapsed > 0:
        extracted["elapsed_seconds"] = round(float(elapsed), 1)
    return extracted


def gateway_provider_error_projection(exc: BaseException) -> dict:
    fields = _structured_error_projection(exc)
    report = runtime_error_report(exc)
    fields.update({key: report[key] for key in ('provider_error', 'diagnostic', 'details_truncated') if key in report})
    if isinstance(exc, UserReplyUnavailableError):
        return {**fields, "user_reply_diagnostic": public_user_reply_diagnostic(exc.user_reply_diagnostic)}
    failure_fields = _extract_provider_failure_fields(exc)
    fields.update(failure_fields)
    details = getattr(exc, "details", None)
    diagnostic = public_rejection_diagnostic(
        details.get("rejection_diagnostic") if isinstance(details, dict) else None)
    if isinstance(exc, ProviderTransientError) and diagnostic:
        # rejectdiag：429 限流等瞬时族只追加结构化诊断、状态码与原因码，不覆盖/添加 user_error。
        projection = {**fields, "rejection_diagnostic": diagnostic}
        if diagnostic.get("cause_code"):
            projection["cause_code"] = diagnostic["cause_code"]
        return projection
    if not isinstance(exc, ProviderRequestRejectedError):
        return fields
    status = provider_error_http_status(exc)
    message = gateway_client_error_message(exc.error_code)
    projection = {
        **fields,
        "error_origin": "model_provider",
        "user_error": message,
        **_copy_command_fields(exc.error_code),
    }
    if status is not None:
        projection["http_status"] = status
    if diagnostic:
        projection["rejection_diagnostic"] = diagnostic
        if diagnostic.get("cause_code"):
            projection["cause_code"] = diagnostic["cause_code"]
    return projection


def provider_rejection_user_notice(user_error: object, projection: object) -> str:
    text = str(user_error or "")
    if not isinstance(projection, dict):
        return text
    diagnostic = projection.get("rejection_diagnostic")
    provider = projection.get('provider_error')
    diagnostic = diagnostic if isinstance(diagnostic, dict) else {}
    parts: list[str] = []
    http_status = _valid_http_status(projection.get("http_status"))
    if http_status is not None and f"HTTP {http_status}" not in text:
        parts.append(f"HTTP {http_status}")
    last_http_status = _valid_http_status(projection.get("last_http_status"))
    if last_http_status is not None:
        parts.append(f"最近失败=HTTP {last_http_status}")
    else:
        last_error_type = str(projection.get("last_error_type") or "").strip()
        if last_error_type:
            parts.append(f"最近异常={last_error_type}")
    stage = str(projection.get("timeout_stage") or "").strip()
    if stage:
        stage_labels = {
            "first_event": "等待首包超时",
            "stream_idle": "流式空闲超时",
            "wall_clock": "请求总超时",
            "provider_declared": "网络读写超时",
            "provider_wall": "请求超时",
        }
        label = stage_labels.get(stage, stage)
        timeout_seconds = projection.get("timeout_seconds")
        if not isinstance(timeout_seconds, bool) and isinstance(timeout_seconds, (int, float)) and timeout_seconds > 0:
            parts.append(f"阶段={label}({float(timeout_seconds):g}s)")
        else:
            parts.append(f"阶段={label}")
    host = str(projection.get("host") or "").strip()
    if host:
        parts.append(f"主机={host}")
    errno_name = str(projection.get("errno_name") or "").strip()
    if errno_name:
        parts.append(f"错误码={errno_name}")
    close_detail = str(projection.get("close_detail") or "").strip()
    if close_detail:
        parts.append(close_detail)
    attempts = projection.get("attempts")
    elapsed = projection.get("elapsed_seconds")
    if type(attempts) is int and attempts > 0:
        if not isinstance(elapsed, bool) and isinstance(elapsed, (int, float)) and elapsed > 0:
            parts.append(f"已尝试 {attempts} 次、耗时 {float(elapsed):g}s")
        else:
            parts.append(f"已尝试 {attempts} 次")
    elif not isinstance(elapsed, bool) and isinstance(elapsed, (int, float)) and elapsed > 0:
        parts.append(f"耗时 {float(elapsed):g}s")
    cause = str(diagnostic.get("cause_code") or "")
    if cause:
        parts.append(f"原因码：{cause}")
    headers = diagnostic.get("headers")
    if isinstance(headers, dict):
        identifiers = [
            f"{name}={headers[name]}"
            for name in ("x-request-id", "cf-ray")
            if headers.get(name)
        ]
        if identifiers:
            parts.append("请求编号：" + "、".join(identifiers))
        retry_after = str(headers.get("retry-after") or "")
        if retry_after:
            parts.append(f"retry-after={retry_after}")
    excerpt = str(diagnostic.get("body_excerpt") or "")
    if excerpt:
        parts.append(f"服务端说明：{excerpt}")
    if type(provider) is dict:
        for key in ('code', 'type', 'param', 'request_id', 'message'):
            value = provider.get(key)
            if type(value) is str and value:
                parts.append(f'{key}={redact_diagnostic_text(value)[:500]}')
    if not parts:
        return text
    return f"{text}（{'；'.join(parts)}）"


def _failed_response_header(
    request_id: str,
    kind: str,
    created_at: object,
    started_at: float,
    ended_at: float,
    *,
    duration_seconds: float = 0,
) -> dict:
    return {
        "id": request_id,
        "kind": kind,
        "ok": False,
        "status": "failed",
        "created_at": created_at,
        "started_at": started_at,
        "ended_at": ended_at,
        "duration_seconds": duration_seconds,
        "response": "",
    }


def _failed_response_defaults() -> dict:
    return {"backend": "", "used_memories": 0, "tool_rounds": 0, "prompt": ""}


def _failed_request_fields(
    request_path: Path, *,
    attempts: int = 0,
    lease_owner: str = "",
    lease_started_at: object = 0,
    lease_heartbeat_at: object = 0,
) -> dict:
    return {
        **_failed_response_defaults(),
        "request_file": str(request_path),
        "attempts": attempts,
        "lease_owner": lease_owner,
        "lease_started_at": lease_started_at,
        "lease_heartbeat_at": lease_heartbeat_at,
    }


def gateway_request_load_error_response(
    request_path: Path,
    load_error: dict,
    *,
    started_at: float | None = None,
) -> dict:
    request_id = str(request_path.stem)
    started_at = time.time() if started_at is None else started_at
    return {
        **_failed_response_header(request_id, "unknown", 0, started_at, 0),
        "error_code": "GATEWAY_REQUEST_LOAD_ERROR",
        "error": str(load_error.get("message") or "gateway request file could not be read"),
        "request_load_error": load_error,
        **_failed_request_fields(request_path),
    }


# LLM: The queue filename is the canonical request id. This builder exposes payload-id corruption
# as a structured terminal failure and never echoes the conflicting id as a response authority.
# 函数用途: 请求文件名和正文 ID 冲突时生成失败答复，阻止它串到别的回合或调用模型。
def gateway_request_identity_error_response(
    request_path: Path,
    request: dict,
    identity_error: dict,
    *,
    request_id: str,
) -> dict:
    now = time.time()
    return {
        **_failed_response_header(
            request_id, str(request.get("kind") or "unknown"), request.get("created_at", 0), now, now,
        ),
        "error_code": "GATEWAY_REQUEST_IDENTITY_CONFLICT",
        "error": str(
            identity_error.get("message")
            or "gateway request filename and payload identity conflict"
        ),
        "request_identity_error": dict(identity_error),
        **_failed_request_fields(
            request_path,
            attempts=int(request.get("attempts") or 0),
            lease_owner=str(request.get("lease_owner") or ""),
            lease_started_at=request.get("lease_started_at", 0),
            lease_heartbeat_at=request.get("lease_heartbeat_at", 0),
        ),
    }


def gateway_response_load_error_response(
    response_path: Path,
    load_error: dict,
    *,
    request_id: str | None = None,
) -> dict:
    return {
        **_failed_response_header(request_id or response_path.stem, "unknown", 0, 0, time.time()),
        "error_code": "GATEWAY_RESPONSE_LOAD_ERROR",
        "error": str(load_error.get("message") or "gateway response file could not be read"),
        "response_load_error": load_error,
        "response_file": str(response_path),
        **_failed_response_defaults(),
    }


def gateway_request_processing_state_error_response(
    request_path: Path,
    processing_error: dict,
    *,
    request_id: str,
    started_at: float | None = None,
) -> dict:
    started_at = time.time() if started_at is None else started_at
    return {
        "id": request_id,
        "kind": "unknown",
        "ok": False,
        "status": "failed",
        "created_at": 0,
        "started_at": started_at,
        "ended_at": time.time(),
        "duration_seconds": 0,
        "response": "",
        "error_code": "GATEWAY_REQUEST_PROCESSING_STATE_WRITE_ERROR",
        "error": str(processing_error.get("message") or "gateway request processing state could not be written"),
        "processing_state_error": processing_error,
        **_failed_request_fields(request_path),
    }


def gateway_owner_scope_error_response(
    request_path: Path,
    request: dict,
    error: BaseException,
    *,
    request_id: str,
) -> dict:
    """远程请求无法建立隔离 owner 时的终态响应；不得留 processing 重试或共享回退。"""
    now = time.time()
    error_code = str(getattr(error, "error_code", "") or "OWNER_SCOPE_UNAVAILABLE")
    return record_gateway_admin_failure({
        **_failed_response_header(
            request_id, str(request.get("kind") or "ask"), request.get("created_at", 0), now, now,
        ),
        "error_code": error_code,
        "error": f"{type(error).__name__}: {error}",
        "user_error": gateway_client_error_message(error_code),
        **_failed_request_fields(request_path, attempts=int(request.get("attempts") or 0)),
        **_copy_command_fields(error_code),
    })


# LLM: 原请求时间与 id 保持；worker 报告只追加明确错误合同与 SQLite 原因，不修改执行或重试状态。
# 函数用途: 为回合处理器外的 worker 异常构造可诊断的终态响应。
def gateway_unhandled_worker_error_response(
    request_path: Path,
    request: dict,
    error: BaseException,
    *,
    request_id: str,
) -> dict:
    """Build a terminal response when a worker fails outside the turn handler.

    Normal model/tool failures are handled by ``_handle_gateway_request``.  This
    boundary covers earlier failures such as thread-local agent construction;
    leaving those requests in ``processing`` would make status and recovery lie
    until the lease timeout expires.
    """

    now = time.time()
    try:
        started_at = float(request.get("lease_started_at") or now)
    except (TypeError, ValueError):
        started_at = now
    fields = _structured_error_projection(error)
    report = {**runtime_error_report(error, context="gateway.worker.unhandled"), **fields}
    error_code = str(
        getattr(error, "error_code", "") or "GATEWAY_WORKER_UNHANDLED_ERROR"
    )
    return record_gateway_admin_failure({
        **_failed_response_header(
            request_id, str(request.get("kind") or "ask"), request.get("created_at", 0), started_at, now,
            duration_seconds=round(max(0.0, now - started_at), 3),
        ),
        "error_code": error_code,
        "error": f"{type(error).__name__}: {error}",
        "user_error": gateway_client_error_message(error_code),
        "worker_error": report,
        **fields,
        **_failed_request_fields(
            request_path,
            attempts=int(request.get("attempts") or 0),
            lease_owner=str(request.get("lease_owner") or ""),
            lease_started_at=request.get("lease_started_at", 0),
            lease_heartbeat_at=request.get("lease_heartbeat_at", 0),
        ),
        **_copy_command_fields(error_code),
    })
