# LLM: 客户端只接收结构化错误码对应的安全文案；保留模型截断事实，不公开内部异常或把思考当正文。
# 原请求短事务unknown仅重导出common唯一typed类，operation_entered=False；不能混同旧恢复异常或已进入线程的退出未知。
# 原Call/心跳/runner Thread退出未知只在原出处/lifetime有效时附请求诊断；失效后不重绑或普通失败清账。
# 子代理媒体转交拒绝只公开结构码对应的行动提示，不泄露引用/路径、不建议丢图继续任务。
# 模块用途: 统一 Gateway 请求失败与输入附件错误，区分模型连接、长度限制、会话读写和执行结果未确认。
from __future__ import annotations

"""Shared gateway request error response builders."""

import time
from collections.abc import Mapping
from pathlib import Path

from ..backends.errors import (
    ProviderRequestRejectedError,
    ProviderTransientError,
    provider_error_http_status,
)
from ..backends.rejection_diagnostics import public_rejection_diagnostic
from ..backends.reply_diagnostics import public_user_reply_diagnostic
from ..common.request_execution_ports import (
    RequestExecutionOutcomeUncertainError as RequestExecutionOutcomeUncertainError,
)
from ..contracts.error_taxonomy import error_contract
from ..runtime_errors import runtime_error_report
from ..turn_end import result_turn_end_reason
from .loop_health import sqlite_cause_fields


class ConversationPersistenceError(RuntimeError):
    """结构化会话无法可靠读取或写入时，阻止无上下文继续回答。"""

    error_code = "CONVERSATION_PERSISTENCE_UNAVAILABLE"


class GatewayHistoryRecoveryProofUnavailable(ConversationPersistenceError):
    error_code = "GATEWAY_HISTORY_RECOVERY_PROOF_UNAVAILABLE"


# LLM: 只在已运行模型/工具的同轮重载里使用：历史修复每片都有推进但到时限仍未追平。错误码不变；
#   user_message 是固定公开文案（不含路径/异常正文），告诉用户已做的工作保留、下一条消息会先完成整理。
# 类用途: 区分“仍在推进的历史整理”与真正读写失败，让界面给出可行动的继续提示而不是空回复。
class GatewayHistoryRepairUnsettledError(ConversationPersistenceError):
    user_message = (
        "本轮已执行的步骤和文件都已保存，但会话历史仍在整理，最终回复没能生成。"
        "发送下一条消息即可继续：系统会先完成整理再接着处理；不要重做已完成的操作。"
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


# LLM: 只认common唯一typed事件及原request/attempt/lease严格类型；错误码、文本与别的请求不能阻止当前执行正常收口。
# 函数用途: 核实短操作未进入的事件是否确属当前仍在processing的原执行。
def request_execution_outcome_uncertain(error, payload, expected):
    request_id, attempt, epoch = expected
    if type(error) is not RequestExecutionOutcomeUncertainError or error.operation_entered is not False:
        return False
    identity = {"id": error.request_id, "execution_attempt_id": error.execution_attempt_id,
                "lease_epoch": error.lease_epoch, "lease_owner": error.lease_owner}
    return (all(type(actual) is type(value) and actual == value for actual, value in zip(
                (request_id, attempt, epoch), (error.request_id, error.execution_attempt_id, error.lease_epoch), strict=True))
            and payload.get("status") == "processing"
            and all(type(payload.get(key)) is type(value) and payload.get(key) == value for key, value in identity.items()))


# LLM: 只读取原Call的Context，不运行旧Context；同current C/W对象、PID、活lifetime与完整claim tuple同时匹配才认出处，不证明未执行或退出。
# 函数用途: 把真实有界线程退出未知关联回原请求，拒绝复制错误、旧调用和跨执行重绑。
def bounded_request_execution_outcome_uncertain(error, payload, expected):
    from ..backends.bounded_call import bounded_call_error_origin

    context = bounded_call_error_origin(error)
    return context is not None and _original_execution_claim_matches(context, payload, expected)


# LLM: 原心跳observer只证出处，lease_id仅诊断；活当前C/W原对象和完整claim仍由同一内存核验，不能运行旧Context或补新scope。
# 函数用途: 核实心跳退出未知确属当前原执行，拒绝复制异常、旧scope和跨请求重绑。
def heartbeat_request_execution_outcome_uncertain(error, payload, expected):
    from ..memory_store.curator_lease import lease_heartbeat_error_origin

    origin = lease_heartbeat_error_origin(error)
    return origin is not None and _original_execution_claim_matches(origin[0], payload, expected)



# LLM: common唯一runner Thread锚点只证出处，Context仍须同current原execution/lifetime/完整claim；不按phase/code或run_id字段授权。
# 函数用途: 核实本次runner设施退出未知可由当前原请求观察。
def runner_request_execution_outcome_uncertain(error, payload, expected):
    from ..common.runner_thread_origin import runner_thread_error_origin

    origin = runner_thread_error_origin(error)
    return origin is not None and _original_execution_claim_matches(origin[0], payload, expected)

# LLM: Call与心跳共用原同对象/PID/lifetime/claim核验；这是观察资格，不证明退出或签发任何持久写权，最终写仍在原T内再核。
# 函数用途: 对原设施捕获的Context执行只读身份比较，不重新读取或生成执行来源。
def _original_execution_claim_matches(context, payload, expected):
    import os

    from . import multiprocess_coordinator_execution as coordinator
    from . import multiprocess_execution as worker
    from .multiprocess_execution_lifetime import ExecutionScopeLifetime
    from .queue_service import GatewayClaim

    execution = context.get(worker._EXECUTION) or context.get(coordinator._EXECUTION)
    if (type(execution) not in (worker.WorkerExecution, coordinator.CoordinatorExecution)
            or execution is not worker.current_worker_execution() or execution.creator_pid != os.getpid()
            or type(execution.lifetime) is not ExecutionScopeLifetime):
        return False
    try:
        execution.lifetime.require_original(execution)
    except ValueError:
        return False
    claim = execution.claim if type(execution) is coordinator.CoordinatorExecution else execution.binding.claim
    if type(claim) is not GatewayClaim or claim.path.stem != claim.request_id:
        return False
    identity = {"id": claim.request_id, "execution_attempt_id": claim.execution_attempt_id,
                "lease_epoch": claim.lease_epoch, "lease_owner": claim.lease_owner}
    return (all(type(actual) is type(value) and actual == value for actual, value in zip(
                expected, (claim.request_id, claim.execution_attempt_id, claim.lease_epoch), strict=True))
            and payload.get("status") == "processing"
            and all(type(payload.get(key)) is type(value) and payload.get(key) == value for key, value in identity.items()))


# LLM: 仅原Bounded类型或原心跳/common runner native锚点可保守阻止普通结算；不从字符串/复制marker或失活来源新增unknown事件。
# 函数用途: 识别有真实出处的资源退出未确认，使清理后仍维持原请求未结。
def request_resource_exit_unconfirmed(error):
    from ..backends.bounded_call import BoundedCallExitUnconfirmedError
    from ..common.runner_thread_origin import runner_thread_exit_unconfirmed
    from ..memory_store.curator_lease import lease_heartbeat_error_origin

    return (type(error) is BoundedCallExitUnconfirmedError or lease_heartbeat_error_origin(error) is not None
            or runner_thread_exit_unconfirmed(error))


# LLM: common是未进入短门，Call/心跳/runner是原线程退出未知；各守原typed/同对象出处，同错误码不能互换语义。
# 函数用途: 给请求执行与claim出口提供同一精确未知判定，不写账或授予恢复许可。
def gateway_request_execution_unknown(error, payload, expected):
    return (request_execution_outcome_uncertain(error, payload, expected)
            or bounded_request_execution_outcome_uncertain(error, payload, expected)
            or heartbeat_request_execution_outcome_uncertain(error, payload, expected)
            or runner_request_execution_outcome_uncertain(error, payload, expected))


# LLM: 既存诊断只用于保持当前原tuple未结，不证明Call仍活/已退出或授新写权；没有原位证据也不能为退出未知编造事件。
# 函数用途: 在scope关闭或Call被reap后识别同一请求已有的退出未知观察，避免普通失败覆盖。
def recorded_bounded_request_unknown(error, payload, expected):
    from ..backends.bounded_call import BoundedCallExitUnconfirmedError

    observation = payload.get("execution_outcome")
    if type(error) is not BoundedCallExitUnconfirmedError or type(observation) is not dict:
        return False
    identity = {"id": observation.get("request_id"), "execution_attempt_id": observation.get("execution_attempt_id"),
                "lease_epoch": observation.get("lease_epoch"), "lease_owner": observation.get("lease_owner")}
    return (observation.get("schema_version") == "gateway_execution_outcome.v1"
            and observation.get("status") == "unknown" and payload.get("status") == "processing"
            and observation.get("phase") == "bounded_call_exit" and observation.get("operation_entered", False) is None
            and observation.get("error_code") == BoundedCallExitUnconfirmedError.error_code
            and observation.get("call_id") == error.call_id and observation.get("reason") == error.reason
            and all(type(actual) is type(value) and actual == value for actual, value in zip(
                expected, (identity["id"], identity["execution_attempt_id"], identity["lease_epoch"]), strict=True))
            and all(type(payload.get(key)) is type(value) and payload.get(key) == value for key, value in identity.items()))


# LLM: 只核已有原claim的心跳unknown诊断和原observer捕获lease_id，不重新核租约/授权或创建事件，scope退出不把未知洗成普通失败。
# 函数用途: 在原心跳已清理后维持同一持久未结事实，不为晚到异常补签身份。
def recorded_heartbeat_request_unknown(error, payload, expected):
    from ..memory_store.curator_lease import lease_heartbeat_error_origin

    origin = lease_heartbeat_error_origin(error)
    observation = payload.get("execution_outcome")
    if origin is None or type(observation) is not dict:
        return False
    identity = {"id": observation.get("request_id"), "execution_attempt_id": observation.get("execution_attempt_id"),
                "lease_epoch": observation.get("lease_epoch"), "lease_owner": observation.get("lease_owner")}
    return (observation.get("schema_version") == "gateway_execution_outcome.v1"
            and observation.get("status") == "unknown" and payload.get("status") == "processing"
            and observation.get("phase") == "curator_lease_heartbeat_stop" and observation.get("operation_entered", False) is None
            and observation.get("error_code") == "TASK_RESOURCE_STOP_UNCONFIRMED"
            and type(observation.get("lease_id")) is str and observation["lease_id"] == origin[1]
            and all(type(actual) is type(value) and actual == value for actual, value in zip(
                expected, (identity["id"], identity["execution_attempt_id"], identity["lease_epoch"]), strict=True))
            and all(type(payload.get(key)) is type(value) and payload.get(key) == value for key, value in identity.items()))



# LLM: 仅核同claim已有unknown和common原error锚点诊断，不在失活Context中执行/签权；清理后仍保原P3，不能为旧异常新增事件。
# 函数用途: 让父层维持原child设施已经原位记下的未结事实。
def recorded_runner_request_unknown(error, payload, expected):
    from ..common.runner_thread_origin import runner_thread_error_origin

    origin = runner_thread_error_origin(error)
    observation = payload.get("execution_outcome")
    if origin is None or type(observation) is not dict:
        return False
    identity = {"id": observation.get("request_id"), "execution_attempt_id": observation.get("execution_attempt_id"),
                "lease_epoch": observation.get("lease_epoch"), "lease_owner": observation.get("lease_owner")}
    return (observation.get("schema_version") == "gateway_execution_outcome.v1"
            and observation.get("status") == "unknown" and payload.get("status") == "processing"
            and observation.get("phase") == origin[1] and observation.get("operation_entered", False) is None
            and observation.get("error_code") == "TASK_RESOURCE_STOP_UNCONFIRMED"
            and observation.get("runner_run_id") == origin[2] and observation.get("runner_attempt_id") == origin[3]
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


# LLM: 客户端错误仅按结构化 error_code 映射；未配置模型引导 /model（IM 里可用编号选择共享模型），不虚构默认模型或泄露异常原文。
# COMPACT_REQUEST_NON_TEXT 先于通用 COMPACT_ 前缀匹配：它现在表示"无法摘要的非文本内容"（unknown 块，或 compact_media_policy=off 时的图片），
# 文案要点明这一点并给出可行动的出路；已知图片在 auto/archived_refs 下会走归档引用，不再报这个码。
# COMPACT_VISION_SUMMARY_FAILED 同样先于前缀匹配：随图摘要本次失败，同代次下一次压缩自动改走归档引用，文案说明不必换模型。
# ACTIVE_TURN_OUTCOME_UNCERTAIN 与 RUN_RECOVERY_REQUIRED 都是执行结果未确认的人工恢复点：文案只指向 /recover，重试不会自行解除。
# PROVIDER_REQUEST_SHAPE_INVALID 是出站协议合同在发送前查出的结构违规，请求没有发出；文案不说"服务拒绝"，只请用户反馈诊断。
# PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED 是回合层自动重试到总时长上限的收口码：文案说明本轮已停止、
#   可稍后重试或换模型，不写"系统会自动重试"（那时已不会再有自动重试）。
# COMPACT_OSERROR 表示恢复记录的读取/校验失败，不能向用户承诺换更大窗口可以解决。
# 函数用途: 区分尚未配置、压缩、截断、持久化、媒体转交与请求结构错误，不公开内部细节或建议不安全重放。
def gateway_client_error_message(error_code: object) -> str:
    code = str(error_code or "").strip().upper()
    if code == "COMPACT_REQUEST_NON_TEXT":
        return (
            "会话里有无法摘要的非文本内容（compact_media_policy 为 off 时图片也算），上下文无法压缩，已超出模型可用窗口，本轮没有继续执行；"
            "原始历史和任务文件仍保留。可切换更大上下文的模型后继续原会话，或新开会话继续。"
        )
    if code == "COMPACT_VISION_SUMMARY_FAILED":
        return (
            "本次随图摘要未完成（预算、供应商窗口、媒体拒绝或截断），原始历史和附件仍保留，本轮没有继续执行；"
            "下一次压缩会自动把旧图降级为归档引用后重试，不需要换模型。"
        )
    if code == "COMPACT_OSERROR":
        return (
            "压缩恢复记录读取或校验失败，本轮没有继续执行；原始历史和任务文件仍保留。"
            "请查看压缩诊断并修复读取问题，切换更大上下文的模型不能保证解决。"
        )
    if code == "COMPACT_RECOVERY_EXHAUSTED":
        return (
            "同一请求连续 8 次上下文恢复没有确认的新工具执行进展，仍无法安全继续，本轮已停止；"
            "原历史、已提交检查点与工具记录保留，已有工具操作可能已产生副作用。"
            "请先核对原请求和工具结果，再切换更大上下文的模型继续原任务；不要原样重发或重放已执行操作。"
        )
    if code == "COMPACT_SOURCE_EMPTY":
        return (
            "上下文恢复没有可压缩的新来源或可推进的检查点，本轮已停止；原记录保留，已有工具操作可能已产生副作用。"
            "请先核对压缩诊断及原请求的工具结果，再调整模型容量继续原任务；不要原样重发或重放已执行操作。"
        )
    if code == "COMPACT_CANDIDATE_TOO_LARGE":
        return (
            "压缩候选的完整下一请求仍超过输入上限，候选未提交，本轮已停止；"
            "原历史、已有检查点与工具记录保留，此前工具操作可能已产生副作用。"
            "请查看候选容量、固定开销及保留历史诊断，调整模型容量后继续原任务；不要原样重发或重放已执行操作。"
        )
    if code.startswith("COMPACT_"):
        return (
            "上下文压缩未完成，原始历史和任务文件仍保留，本轮没有继续执行。"
            "请查看压缩诊断；切换更大上下文的模型后可继续原会话。"
        )
    messages = {
        "EXPIRED_TARGET_TURN": "目标回合已被停止，这条补充消息没有送入，也没有开始新回合；如仍需要，请重新发送。",
        "MODEL_NOT_CONFIGURED": (
            "尚未配置模型。请发送 /model 查看并选择可用模型；新增模型需在终端 TUI 的 /model 里操作。"
            "系统不会自动使用其它模型。"
        ),
        "MODEL_RESPONSE_TRUNCATED": (
            "本次模型输出达到上限，尚未形成完整正文；已有工具操作和历史保留。"
        ),
        "MODEL_TOOL_ARGUMENTS_INVALID": (
            "模型返回的工具调用参数不完整或格式无效，本次调用未执行，本轮已停止；已有工具操作和历史保留。"
        ),
        "MODEL_STREAM_INCOMPLETE": "模型响应流未完整结束，本轮已停止；已有工具操作和历史保留。",
        "MODEL_RESPONSE_CONTENT_FILTERED": "模型服务过滤了本次响应，本轮已停止；已有工具操作和历史保留。",
        "PROVIDER_REQUEST_REJECTED": (
            "模型服务拒绝了本次请求，本轮已停止。具体原因请查看请求诊断；此前已执行的工作不会因此撤销。"
        ),
        "PROVIDER_REQUEST_SHAPE_INVALID": (
            "发送前检查发现本次请求的消息结构不合规，请求没有发出，本轮已停止；此前已执行的工作不会因此撤销。"
            "这是请求组装的问题，请把运行诊断反馈给开发者。"
        ),
        "PROVIDER_CONFIGURATION_INVALID": (
            "模型服务配置不可用。请检查接口地址、模型名称和密钥是否属于同一服务后重试。"
        ),
        "MODEL_CAPABILITY_MISMATCH": (
            "所选模型不支持本次思考或工具设置，这次模型请求未发送。"
            "请按诊断调整设置；此前已执行的工作仍保留。"
        ),
        "PROVIDER_CONNECTION_FAILED": "无法连接模型服务，请检查网络、代理和接口地址后重试。",
        "TOOL_PROTOCOL_CAPABILITY_UNAVAILABLE": (
            "模型工具能力检查未通过，当前任务尚未开始。请检查模型是否支持原生工具调用。"
        ),
        "PROVIDER_QUOTA_EXHAUSTED": "模型服务当前没有可用额度，请补充额度或切换可用配置后重试。",
        "PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED": (
            "模型接口持续不可用，已到本轮自动重试的总时长上限，本轮已停止；"
            "可以稍后重试，或改用其它模型。"
        ),
        "PROVIDERTRANSIENTERROR": "模型服务暂时不可用，系统已停止本轮请求，请稍后重试。",
        "PROVIDERTIMEOUTERROR": "模型服务响应超时，系统已停止本轮请求，请稍后重试。",
        "PROVIDERCONNECTIONERROR": "无法连接模型服务，请检查网络、代理和接口地址后重试。",
        "GATEWAY_WORKSPACE_INVALID": (
            "当前工作目录不可用，任务没有开始。请确认目录存在且重新从该目录启动客户端。"
        ),
        "ACTIVE_TURN_OUTCOME_UNCERTAIN": (
            "上一轮有操作已发起，但执行结果尚不能确认。为避免重复写入或重复启动，"
            "已停止自动恢复；请输入 /recover 查看未确认的操作，核对后选择处置，不要直接重做整个任务。"
        ),
        "RUN_RECOVERY_REQUIRED": (
            "上一轮执行结果尚未确认，本会话已暂停自动执行，重试不会自行解除。"
            "请输入 /recover 查看未确认的操作，核对后选择处置。"
        ),
        "CONVERSATION_PERSISTENCE_UNAVAILABLE": (
            "当前会话记录无法可靠读取或保存，本轮已停止，避免在缺少上下文时继续执行。"
            "请查看运行诊断后再恢复。"
        ),
        "INPUT_MEDIA_INVALID": (
            "附件无效、已改变、超过限制，或当前模型不支持这类附件（例如视频），本次没有发给模型。"
            "请重新添加图片/视频，或用 /model 换用支持该类附件的模型。"
        ),
        "SUBAGENT_INPUT_MEDIA_DISABLED": (
            "当前未开启向子代理转交图片/视频，本次未创建子代理。"
            "请联系管理员检查附件转交设置后再继续。"
        ),
        "SUBAGENT_INPUT_MEDIA_INVALID": (
            "图片/视频的转交引用无效或无法读取，本次未创建子代理。请重新添加原附件后再试。"
        ),
        "CONVERSATION_TASK_BINDING_CONFLICT": (
            "当前任务的状态与执行绑定不一致，本轮未继续；不是聊天记录丢失。"
            "请核对运行诊断；确认旧执行已经停止后，可用 /goal resume 显式恢复目标。"
        ),
        "MODEL_PROFILE_UNAVAILABLE": "当前会话绑定的模型档案不可用或已被移除，请使用 /model 切换可用模型后重试。",
        "RUNTIME_DB_RECOVERY_DEFERRED": "运行时数据库正在执行短暂恢复维护，本轮尚未开始执行；请稍后重试。",
        "RUNTIME_DB_RECOVERY_REQUIRED": (
            "运行时数据库发生无法自动完成抢救的结构性异常，系统已保留原始库与备份文件；"
            "重复重试无法成功，请停止写入并通过 scripts/runtime_db_salvage.py 指定 --source 与 --target 全新路径完成离线抢救后再恢复服务。"
        ),
        "AGENTS_WRITE_USER_ONLY": (
            "AGENTS规则修改须由用户通过 /agents 显式预览确认；"
            "请先发送 /agents show 查看当前规则，不借文件、shell或其他身份绕过确认。"
        ),
        "PLUGIN_CONFIRMATION_REQUIRED": (
            "启用前需要你确认插件会运行的程序；这是等待用户确认的预览回执，不是参数错误。"
            "请发送 /plugins 查看待确认插件及预览确认命令，不要重复提交其它参数。"
        ),
        "END_TASK_LIVE_ATTEMPT": (
            "任务的执行树里还有没结束的执行；请先发送 /endtask 或 /status 查看任务编号，"
            "等运行结束后再发起预览，不要强行结束正在跑的工作。"
        ),
        "END_TASK_STATE_CHANGED": (
            "核对之后任务状态被别处改变，/endtask 没有覆盖它；"
            "请发送 /endtask 查看最新状态后再决定。"
        ),
    }
    if code in messages:
        return messages[code]
    contract = error_contract(code)
    if contract.code == code:
        return contract.recovery_hint
    if code.startswith("MODEL_"):
        return "模型本轮响应未完成，具体原因请查看请求诊断；已有工具操作和历史保留。"
    return "任务处理失败，请稍后重试；如持续失败，请查看运行诊断。"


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
def gateway_provider_error_projection(exc: BaseException) -> dict:
    fields = _structured_error_projection(exc)
    report = runtime_error_report(exc)
    fields.update({key: report[key] for key in ('provider_error', 'diagnostic', 'details_truncated') if key in report})
    if isinstance(exc, UserReplyUnavailableError):
        return {**fields, "user_reply_diagnostic": public_user_reply_diagnostic(exc.user_reply_diagnostic)}
    details = getattr(exc, "details", None)
    diagnostic = public_rejection_diagnostic(
        details.get("rejection_diagnostic") if isinstance(details, dict) else None)
    if isinstance(exc, ProviderTransientError) and diagnostic:
        # rejectdiag：429 限流等瞬时族只追加结构化诊断与原因码，不改原有错误文案与恢复语义。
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
        projection["user_error"] = f"模型请求 HTTP {status}：{message}"
    if diagnostic:
        projection["rejection_diagnostic"] = diagnostic
        if diagnostic.get("cause_code"):
            projection["cause_code"] = diagnostic["cause_code"]
    return projection


# LLM: 失败提示（user_error）是 TUI/IM/CLI 共用的展示字段；有拒绝诊断时在文案后追加结构化摘要
#   （原因码 + 白名单编号类字段 + 已清洗的正文摘要）。只读结构化字段、不解析语言；瞬时族的投影键集合
#   不变，本函数只改展示文本，不改异常类型、错误码或恢复语义。调用方：request_execution 失败分支，
#   必须在投影合流之后调用（拒绝族投影会先覆盖 user_error），不另开展示通道。
# 函数用途: 给 provider 拒绝的失败提示补上"原因码 + 请求编号 + 服务端说明"，让用户能对账；无诊断时原样返回。
def provider_rejection_user_notice(user_error: object, projection: object) -> str:
    text = str(user_error or "")
    diagnostic = projection.get("rejection_diagnostic") if isinstance(projection, dict) else None
    provider = projection.get('provider_error') if isinstance(projection, dict) else None
    if not isinstance(diagnostic, dict) and not isinstance(provider, dict):
        return text
    diagnostic = diagnostic if isinstance(diagnostic, dict) else {}
    parts: list[str] = []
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
        from ..contracts.diagnostics import redact_diagnostic_text

        for key in ('code', 'type', 'param', 'request_id', 'message'):
            value = provider.get(key)
            if type(value) is str and value:
                parts.append(f'{key}={redact_diagnostic_text(value)[:500]}')
    if not parts:
        return text
    return f"{text}（{'；'.join(parts)}）"


def gateway_request_load_error_response(
    request_path: Path,
    load_error: dict,
    *,
    started_at: float | None = None,
) -> dict:
    request_id = str(request_path.stem)
    started_at = time.time() if started_at is None else started_at
    return {
        "id": request_id,
        "kind": "unknown",
        "ok": False,
        "status": "failed",
        "created_at": 0,
        "started_at": started_at,
        "ended_at": 0,
        "duration_seconds": 0,
        "response": "",
        "error_code": "GATEWAY_REQUEST_LOAD_ERROR",
        "error": str(load_error.get("message") or "gateway request file could not be read"),
        "request_load_error": load_error,
        "backend": "",
        "used_memories": 0,
        "tool_rounds": 0,
        "prompt": "",
        "request_file": str(request_path),
        "attempts": 0,
        "lease_owner": "",
        "lease_started_at": 0,
        "lease_heartbeat_at": 0,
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
        "id": request_id,
        "kind": str(request.get("kind") or "unknown"),
        "ok": False,
        "status": "failed",
        "created_at": request.get("created_at", 0),
        "started_at": now,
        "ended_at": now,
        "duration_seconds": 0,
        "response": "",
        "error_code": "GATEWAY_REQUEST_IDENTITY_CONFLICT",
        "error": str(
            identity_error.get("message")
            or "gateway request filename and payload identity conflict"
        ),
        "request_identity_error": dict(identity_error),
        "backend": "",
        "used_memories": 0,
        "tool_rounds": 0,
        "prompt": "",
        "request_file": str(request_path),
        "attempts": int(request.get("attempts") or 0),
        "lease_owner": str(request.get("lease_owner") or ""),
        "lease_started_at": request.get("lease_started_at", 0),
        "lease_heartbeat_at": request.get("lease_heartbeat_at", 0),
    }


def gateway_response_load_error_response(
    response_path: Path,
    load_error: dict,
    *,
    request_id: str | None = None,
) -> dict:
    return {
        "id": request_id or response_path.stem,
        "kind": "unknown",
        "ok": False,
        "status": "failed",
        "created_at": 0,
        "started_at": 0,
        "ended_at": time.time(),
        "duration_seconds": 0,
        "response": "",
        "error_code": "GATEWAY_RESPONSE_LOAD_ERROR",
        "error": str(load_error.get("message") or "gateway response file could not be read"),
        "response_load_error": load_error,
        "response_file": str(response_path),
        "backend": "",
        "used_memories": 0,
        "tool_rounds": 0,
        "prompt": "",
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
        "backend": "",
        "used_memories": 0,
        "tool_rounds": 0,
        "prompt": "",
        "request_file": str(request_path),
        "attempts": 0,
        "lease_owner": "",
        "lease_started_at": 0,
        "lease_heartbeat_at": 0,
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
    return {
        "id": request_id,
        "kind": str(request.get("kind") or "ask"),
        "ok": False,
        "status": "failed",
        "created_at": request.get("created_at", 0),
        "started_at": now,
        "ended_at": now,
        "duration_seconds": 0,
        "response": "",
        "error_code": error_code,
        "error": f"{type(error).__name__}: {error}",
        "user_error": gateway_client_error_message(error_code),
        "backend": "",
        "used_memories": 0,
        "tool_rounds": 0,
        "prompt": "",
        "request_file": str(request_path),
        "attempts": int(request.get("attempts") or 0),
        "lease_owner": "",
        "lease_started_at": 0,
        "lease_heartbeat_at": 0,
        **_copy_command_fields(error_code),
    }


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
    return {
        "id": request_id,
        "kind": str(request.get("kind") or "ask"),
        "ok": False,
        "status": "failed",
        "created_at": request.get("created_at", 0),
        "started_at": started_at,
        "ended_at": now,
        "duration_seconds": round(max(0.0, now - started_at), 3),
        "response": "",
        "error_code": error_code,
        "error": f"{type(error).__name__}: {error}",
        "user_error": gateway_client_error_message(error_code),
        "worker_error": report,
        **fields,
        "backend": "",
        "used_memories": 0,
        "tool_rounds": 0,
        "prompt": "",
        "request_file": str(request_path),
        "attempts": int(request.get("attempts") or 0),
        "lease_owner": str(request.get("lease_owner") or ""),
        "lease_started_at": request.get("lease_started_at", 0),
        "lease_heartbeat_at": request.get("lease_heartbeat_at", 0),
        **_copy_command_fields(error_code),
    }
