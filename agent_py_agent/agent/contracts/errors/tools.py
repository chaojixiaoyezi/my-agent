"""工具目录、调用协议、审批声明和工具结果。"""

from ..recovery_actions import RecoveryAction
from .models import ErrorContract, error_entry

CONTRACTS: tuple[ErrorContract, ...] = (
    *(error_entry(
        code, "state",
        RecoveryAction.REPORT_BLOCKER,
        "原来源、宿主或可信读取不可用；保留待恢复工作并核对准确来源及原错误，不把未知当空数据、不补造身份或自动重放写入。",
    )
      for code in (
        "TOOL_REFERENCE_READ_FAILED",
    )),
    error_entry(
        "TOOL_EXECUTION_DENIED", "permission",
        RecoveryAction.REQUEST_PERMISSION,
        "原Broker调用被可信执行器拒绝；核对准确授权与审批回执，不原样重试、不借其他工具或身份绕过。",
    ),
    error_entry(
        "TOOL_EXECUTION_TIMEOUT", "tool",
        RecoveryAction.MANUAL_REVIEW,
        "原Broker调用超时，副作用是否完成尚不能由此确定；核对原调用及退出/提交回执，确认前不自动重放或另起替身调用。",
    ),
    error_entry(
        "TOOL_EXECUTION_ERROR", "tool",
        RecoveryAction.MANUAL_REVIEW,
        "原Broker执行器抛出异常，可能已有局部副作用；保留原调用并核实实际结果，不把异常当未执行或自动重放。",
    ),
    error_entry(
        "TOOL_EXECUTION_INCOMPLETE", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "原执行已暂停等待修复或恢复；读取原运行和断点，沿准确恢复入口处理，不把传输成功当业务完成或从头重跑。",
    ),
    error_entry(
        "TOOL_DISABLED", "permission",
        RecoveryAction.REPORT_BLOCKER,
        "当前 owner 工具策略禁用了该工具，不绕过禁用状态。",
    ),
    error_entry(
        'TOOL_UNAVAILABLE', 'tool', RecoveryAction.CHOOSE_REGISTERED_TOOL,
        '该工具在本轮不可用。调 tool_search(action="catalog") 查找可用替代；子代理确需缺失工具时用 capability_request 申请，其他情况告知本人。',
    ),
    error_entry(
        "TOOL_NOT_ALLOWED", "permission",
        RecoveryAction.REQUEST_CAPABILITY,
        "工具未授权；换用已授权工具，或通过能力/权限链路申请。",
    ),
    error_entry(
        "TOOL_PERMISSION_DENIED", "permission",
        RecoveryAction.CHANGE_STRATEGY,
        (
            "当前工具对象不属于本任务或当前 owner；不得跨任务、跨用户继续访问，"
            "改用本任务返回的结构化引用。"
        ),
    ),
    error_entry(
        'TOOL_NOT_REGISTERED', 'tool', RecoveryAction.CHOOSE_REGISTERED_TOOL,
        '工具名未注册。先查回执中的 suggestions，或用 tool_search(action="catalog") 查准确工具名，再按其 schema 调用。',
    ),
    error_entry(
        "TOOL_INVALID_ARGUMENTS", "tool",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "工具参数不合法；按工具 schema 修参数后可重试。",
        retryable=True,
    ),
    error_entry(
        "TOOL_INVOCATION_VALIDATOR_FAILED", "tool",
        RecoveryAction.REPORT_BLOCKER,
        "工具执行前校验器自身发生故障；本次调用未执行，保留参数和错误码并上报底座修复。",
    ),
    error_entry(
        "TOOL_INVOCATION_VALIDATOR_CONTRACT_BROKEN", "tool",
        RecoveryAction.REPORT_BLOCKER,
        "工具执行前校验器返回了非法合同结果；本次调用未执行，需修复校验器合同。",
    ),
    error_entry(
        "TOOL_INTERNAL_PARAMETER_FORBIDDEN", "tool",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "调用包含仅供宿主注入的内部参数；删除该字段，按模型可见 schema 重新调用。",
        retryable=True,
    ),
    error_entry(
        "TOOL_TRUSTED_PARAMETER_CONFLICT", "permission",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        (
            "模型参数与本 run 的可信宿主绑定冲突；删除冲突字段，"
            "让宿主注入当前 owner、任务或来源范围后重新调用。"
        ),
        retryable=True,
    ),
    error_entry(
        "TOOL_SCHEMA_HASH_MISMATCH", "tool",
        RecoveryAction.REPAIR_TOOL_CALL,
        "调用使用的 schema 与本 run 固定快照不一致；按当前快照重新生成完整调用。",
        retryable=True,
    ),
    error_entry(
        "TOOL_RUN_SNAPSHOT_MISMATCH", "state",
        RecoveryAction.REPAIR_TOOL_CALL_IDENTITY,
        "调用不属于当前 run 的工具快照；不得跨 run 重放，需在当前 run 重新生成调用。",
    ),
    error_entry(
        'TOOL_NOT_IN_RUNTIME_SNAPSHOT', 'permission', RecoveryAction.CHOOSE_REGISTERED_TOOL,
        '该工具在本轮不可用。调 tool_search(action="catalog") 查看当前可见工具，选择有权限的替代；缺少必要能力时告知本人。',
    ),
    error_entry(
        "TOOL_NOT_MODEL_VISIBLE", "permission",
        RecoveryAction.CHANGE_STRATEGY,
        "该工具是宿主内部能力，模型无权直接调用；改用模型可见工具或宿主工作流。",
    ),
    error_entry(
        "TOOL_PROTOCOL_RUN_MISMATCH", "state",
        RecoveryAction.REPAIR_TOOL_CALL_IDENTITY,
        "协议快照与运行时快照不属于同一 run；停止执行并重建当前 run 快照。",
    ),
    error_entry(
        "TOOL_PROTOCOL_CAPABILITY_UNAVAILABLE", "tool",
        RecoveryAction.CHANGE_STRATEGY,
        (
            "当前 provider/endpoint/model/stream 组合未证明支持配置的原生工具协议；"
            "显式改用已验证的 native 部署，或把该部署配置为 text 协议后新建 run。"
        ),
    ),
    error_entry(
        "TOOL_CHOICE_VIOLATION", "tool",
        RecoveryAction.REPAIR_TOOL_CALL,
        "模型调用与宿主固定的 tool_choice 不一致；遵守 none/required/specific 约束重新生成。",
        retryable=True,
    ),
    error_entry(
        "TOOL_GUARDRAIL_DENIED", "tool",
        RecoveryAction.CHANGE_STRATEGY,
        "重复失败或无进展调用已被阻止；必须更换参数、工具或数据来源，不能原样重试。",
    ),
    error_entry(
        "TOOL_RATE_LIMIT_DENIED", "resource",
        RecoveryAction.RETRY_AFTER_BACKOFF,
        "工具调用超过当前速率或预算；等待结构化退避时间后再试，不能用别名绕过。",
        retryable=True,
    ),
    error_entry(
        "TOOL_PARAMETER_REQUIRED", "tool",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "缺少必填参数；按 findings 里列出的参数名补齐后重试。",
        retryable=True,
    ),
    error_entry(
        "TOOL_PARAMETER_TYPE_INVALID", "tool",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "参数类型不符；按 findings 里的 名:期望类型 改成正确类型后重试。",
        retryable=True,
    ),
    error_entry(
        "TOOL_PROTOCOL_SCHEMA_VERSION_MISMATCH", "tool",
        RecoveryAction.REPAIR_TOOL_CALL,
        "工具调用协议版本不匹配；按当前 schema_version 重新构造完整调用。",
        retryable=True,
    ),
    error_entry(
        "TOOL_PROTOCOL_OPERATION_ID_REQUIRED", "tool",
        RecoveryAction.REPAIR_TOOL_CALL_IDENTITY,
        "工具调用缺少 operation_id；补齐稳定的调用身份后重试。",
        retryable=True,
    ),
    error_entry(
        "TOOL_PROTOCOL_TOOL_NAME_REQUIRED", "tool",
        RecoveryAction.REPAIR_TOOL_CALL,
        "工具调用缺少工具名；从当前注册清单选择工具并重建调用。",
        retryable=True,
    ),
    error_entry(
        "TOOL_PROTOCOL_IDEMPOTENCY_KEY_REQUIRED", "tool",
        RecoveryAction.REPAIR_TOOL_CALL_IDENTITY,
        "工具调用缺少框架生成的操作身份；重建 typed tool envelope，模型不得自行猜幂等键。",
        retryable=True,
    ),
    error_entry(
        "TOOL_PROTOCOL_STATUS_INVALID", "tool",
        RecoveryAction.REPAIR_TOOL_CALL,
        "工具调用状态不是协议允许值；按当前协议重建调用。",
        retryable=True,
    ),
    error_entry(
        "TOOL_PROTOCOL_ERROR_REQUIRED_FOR_FAILED_RESULT", "tool",
        RecoveryAction.REPAIR_TOOL_CALL,
        "失败的工具结果缺少结构化 error；补齐错误类型、消息和恢复提示后重新提交结果。",
        retryable=True,
    ),
    error_entry(
        "TOOL_PROTOCOL_ARTIFACT_REF_INVALID", "tool",
        RecoveryAction.REPAIR_TOOL_CALL,
        "工具调用中的 artifact_ref 不完整；按 finding 指出的索引补齐 artifact_id 和 path。",
        retryable=True,
    ),
    error_entry(
        "TOOL_CALL_UNCLOSED", "tool",
        RecoveryAction.REPAIR_TOOL_CALL,
        "工具调用协议未闭合；重新输出一个完整工具调用，避免在 JSON 外混入正文。",
        retryable=True,
    ),
    error_entry(
        "TOOL_INLINE_CONTENT_STREAM_ABORTED", "tool",
        RecoveryAction.REPAIR_TOOL_CALL,
        "流式工具调用里的 inline content 过长并被提前截断；改用 write_file append 小块、data_base64 或 apply_patch。",
        retryable=True,
    ),
    error_entry(
        'TOOL_TIMEOUT', 'tool', RecoveryAction.MANUAL_REVIEW,
        '工具异常或超时。先看 effect_outcome；unknown 时只读核实原操作，勿重放。只读查询或明确 not_started 时才可修正原因后再试一次。',
        retryable_before_start=True, read_retry_action=RecoveryAction.RETRY,
    ),
    error_entry(
        'TOOL_GUARDRAIL_REPEAT_FAILURE_BLOCKED', 'tool', RecoveryAction.CHANGE_STRATEGY,
        '同一调用反复失败，已拦截。核对先前错误，修正参数或换可用工具；仍受阻就告知本人具体阻塞原因。',
    ),
    error_entry(
        'TOOL_GUARDRAIL_NO_PROGRESS_BLOCKED', 'tool', RecoveryAction.CHANGE_STRATEGY,
        '相同读取一直没有新结果，已拦截。复用已有结果或改查询范围，仍无法前进时告知本人缺哪项信息。',
    ),
    error_entry(
        "TOOL_OUTPUT_REQUIRES_READ_ARTIFACT", "artifact",
        RecoveryAction.READ_ARTIFACT_REF,
        "这是已外置工具输出；停止重试 read_file，照抄 suggested_tool_call 改用 read_artifact。",
    ),
    error_entry(
        "TOOL_AUTHORITY_FENCE", "orchestration",
        RecoveryAction.STOP,
        "权威 fence 在 handler 前拒绝本次工具调用（attempt 已不是 current pointer 或代数失配）；本次调用不执行，等待权威链确认当前 attempt 后重试。",
    ),
    error_entry(
        "TOOL_RESULT_MISSING", "tool",
        RecoveryAction.REPAIR_TOOL_CALL,
        "工具结果缺失来自结构化执行记录；重读工具记录或重新执行未完成工具。",
        retryable=True,
    ),
    error_entry(
        "TOOL_ERROR", "tool",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "工具错误来自结构化工具结果；按 error_code 和参数修复，不要从输出正文猜状态。",
        retryable=True,
    ),
    error_entry(
        "TOOL_FAILURE", "tool",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "工具失败来自结构化工具结果；修正参数、路径或工具选择后再试。",
        retryable=True,
    ),
    error_entry(
        "TOOL_OUTPUT_CONTEXT_OVERFLOW", "compact",
        RecoveryAction.RECOVER_FROM_CHECKPOINT,
        "工具输出超过上下文来自结构化记录；使用 artifact/chunk/cursor 继续读取，不要整块塞回模型。",
        retryable=True,
    ),
    error_entry(
        "TOOL_OUTPUT_ARCHIVE_FAILED", "persistence",
        RecoveryAction.REPORT_BLOCKER,
        "工具已经运行但输出归档失败；保留 operation 状态并报告阻塞，不要盲目重放可能产生副作用的调用。",
    ),
    error_entry(
        "TOOL_PERSISTENCE_FAILED", "persistence",
        RecoveryAction.REPORT_BLOCKER,
        "工具业务动作已进入持久化阶段但未能证明完整落盘；保留 operation 状态并核对后再决定，不要盲目重放。",
    ),
    error_entry(
        "TOOL_ONE_SHOT_ALREADY_EXECUTED", "tool",
        RecoveryAction.CONTINUE,
        (
            "同一轮（含子代理唤醒后的续跑）的一次性工具已经执行；读取前一个配对 ToolResult 继续，不要重复调用；"
            "确需接替已有子代理时在 replacement_for_run_ids 里写明被接替的 run_id。"
        ),
    ),
    error_entry(
        "TOOL_ONE_SHOT_HISTORY_INCOMPLETE", "tool",
        RecoveryAction.CONTINUE,
        (
            "本轮（含子代理唤醒后的续跑）的工具历史没有读全，无法证明同内容派工没有做过；不要重复派工。"
            "确需接替已有子代理时在 replacement_for_run_ids 里写明被接替的 run_id。"
        ),
    ),
    error_entry(
        "TOOL_CALL_MARKER_MALFORMED", "tool",
        RecoveryAction.REPAIR_TOOL_CALL,
        "工具调用标记损坏（标签/分隔符不完整或未闭合）；重新输出一个完整、闭合的工具调用，JSON 之外不要混入正文。",
        retryable=True,
    ),
    error_entry(
        "TOOL_CALL_JSON_INVALID", "tool",
        RecoveryAction.REPAIR_TOOL_CALL,
        "工具调用 JSON 无法解析（语法错误或被截断）；重新输出语法完整的 JSON，确保引号、括号、转义都正确。",
        retryable=True,
    ),
    error_entry(
        "TOOL_CALL_JSON_NOT_OBJECT", "tool",
        RecoveryAction.REPAIR_TOOL_CALL,
        '工具调用 JSON 顶层不是对象；用 {"tool":...,参数...} 形式的 JSON 对象重新表达，不要用数组或裸值。',
        retryable=True,
    ),
    error_entry(
        "TOOL_CALL_PAYLOAD_INVALID", "tool",
        RecoveryAction.REPAIR_TOOL_CALL,
        "工具调用 payload 结构不合法（缺 tool 名或字段类型错）；按工具 schema 重新构造一个完整调用。",
        retryable=True,
    ),
    error_entry(
        'TOOL_EXECUTION_FAILED', 'tool', RecoveryAction.MANUAL_REVIEW,
        '工具异常或超时。先看 effect_outcome；unknown 时只读核实原操作，勿重放。只读查询或明确 not_started 时才可修正原因后再试一次。',
        retryable_before_start=True, read_retry_action=RecoveryAction.RETRY,
    ),
    error_entry(
        "TOOL_GUARDRAIL_REPEAT_FAILURE_HINT", "tool",
        RecoveryAction.CHANGE_STRATEGY,
        "相同工具调用已重复失败；先修正参数或换工具，不要原样重试。",
    ),
    error_entry(
        "TOOL_GUARDRAIL_NO_PROGRESS_WARNING", "tool",
        RecoveryAction.CHANGE_STRATEGY,
        "相同只读调用没有新增信息；复用已有结果、改变查询范围或推进下一步。",
    ),
    error_entry(
        "TOOL_REPEATED_SUCCESS_OBSERVATION", "tool",
        RecoveryAction.REUSE_PREVIOUS_RESULT,
        "相同参数已成功执行且结果相同；结果相同不代表完成，先复用已有结果或换能提供新信息的步骤。",
        retryable=True,
    ),
    error_entry(
        "TOOL_RATE_LIMIT_IDENTITY_MISSING", "tool",
        RecoveryAction.REPAIR_TOOL_CALL_IDENTITY,
        "限流账本缺少工具名或参数哈希；重建带完整调用身份的工具调用。",
        retryable=True,
    ),
    error_entry(
        "TOOL_CIRCUIT_OPEN", "tool",
        RecoveryAction.RETRY_AFTER_BACKOFF,
        "相同调用连续失败后临时熔断；按 retry_after 等待，并先修正上次失败原因或换方案。",
        retryable=True,
    ),
    error_entry(
        "TOOL_RATE_LIMIT_EXCEEDED", "tool",
        RecoveryAction.RETRY_AFTER_BACKOFF,
        "相同调用超过频率上限；按 retry_after 等待，不要原地轮询。",
        retryable=True,
    ),
    error_entry(
        "TOOL_OPERATION_STORE_UNAVAILABLE", "tool",
        RecoveryAction.RETRY_AFTER_BACKOFF,
        "权威副作用账本未能在执行前建立占位；本次工具没有运行，待存储恢复后可重试。",
        retryable=True,
    ),
    error_entry(
        "TOOL_RESOURCE_SCOPE_RESOLUTION_FAILED", "tool",
        RecoveryAction.MANUAL_REVIEW,
        "工具的资源作用域在 claim 前解析失败（实现缺陷），本次工具没有运行；上报该故障，禁止自行降级或无保护重试。",
    ),
    error_entry(
        "TOOL_AUTHORITY_CONTEXT_MISSING", "tool",
        RecoveryAction.MANUAL_REVIEW,
        "MANAGED 权威链缺失（无权威库/run 未登记/attempt 为空），本次工具没有运行；修复装配后重试，禁止自行降级。",
    ),
    error_entry(
        "TOOL_ACTION_NOT_REQUIRED", "permission",
        RecoveryAction.MANUAL_REVIEW,
        (
            "宿主评估本条消息为信息性陈述(requires_action=false)，执行层拒绝执行工具调用；"
            "如需执行请由用户明确指示后重新发起。"
        ),
    ),
    error_entry(
        "TOOL_OPERATION_BUSY_CONFLICT", "tool",
        RecoveryAction.RETRY_AFTER_BACKOFF,
        "另一执行者正在处理同一操作（执行权/资源锁冲突），稍后重试或等待其完成。",
        retryable=True,
    ),
    error_entry(
        "TOOL_OPERATION_IDENTITY_CONFLICT", "tool",
        RecoveryAction.REPAIR_TOOL_CALL_IDENTITY,
        "同一 operation_id 绑定了不同结构化输入；修复调用身份，不能用新参数覆盖旧操作。",
        retryable=True,
    ),
    error_entry(
        "TOOL_OPERATION_OUTCOME_UNKNOWN", "tool",
        RecoveryAction.MANUAL_REVIEW,
        "先前操作可能已产生副作用但终态缺失；先核对外部事实，禁止自动重复执行。",
    ),
    error_entry(
        "TOOL_OPERATION_OUTCOME_UNKNOWN_READ_ONLY", "tool",
        RecoveryAction.CHANGE_STRATEGY,
        "本轮已有结果未确认的操作，只允许只读核查，这次调用未执行；整理已核实的事实如实汇报，并请用户选择收口方式。",
    ),
    error_entry(
        "TOOL_OPERATION_CANCELLED_NOT_STARTED", "tool",
        RecoveryAction.CONTINUE,
        "操作从未启动(not_started, G.5 CANCELLED)，无副作用；任务层面可继续/重发。",
    ),
    error_entry(
        "TOOL_OPERATION_IN_FLIGHT", "tool",
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        "同一 operation 仍在执行；等待并读取其终态，不要启动第二份副作用。",
        retryable=True,
    ),
    error_entry(
        'TOOL_MANIFEST_IDEMPOTENCY_POLICY_MISSING', 'tool', RecoveryAction.CHANGE_STRATEGY,
        '工具清单未声明幂等策略，本次未执行。调 tool_search(action="catalog") 查等价且获准的工具；无替代时报告配置缺项，改参数无效。',
    ),
    error_entry(
        "TOOL_MANIFEST_EFFECT_MISSING", "tool",
        RecoveryAction.CHANGE_STRATEGY,
        "该工具清单缺少 effect 声明被运行时门拦下(工具配置问题)；换等价工具或换参数继续,不要放弃任务。",
        retryable=True,
    ),
    error_entry(
        "TOOL_MANIFEST_EFFECT_INVALID", "tool",
        RecoveryAction.CHANGE_STRATEGY,
        "该工具清单 effect 取值非法被运行时门拦下(工具配置问题)；换等价工具或换参数继续,不要放弃任务。",
        retryable=True,
    ),
    error_entry(
        "TOOL_MANIFEST_SCHEMA_MISSING", "tool",
        RecoveryAction.CHANGE_STRATEGY,
        "该工具清单缺少参数 schema 被运行时门拦下(工具配置问题)；换等价工具或换参数继续,不要放弃任务。",
        retryable=True,
    ),
    error_entry(
        "TOOL_MANIFEST_TIMEOUT_INVALID", "tool",
        RecoveryAction.CHANGE_STRATEGY,
        "该工具清单 timeout 非法被运行时门拦下(工具配置问题)；换等价工具或换参数继续,不要放弃任务。",
        retryable=True,
    ),
    error_entry(
        "TOOL_MANIFEST_NAME_MISSING", "tool",
        RecoveryAction.CHANGE_STRATEGY,
        "该工具清单缺少名称被运行时门拦下(工具配置问题)；换等价工具或换参数继续,不要放弃任务。",
        retryable=True,
    ),
    error_entry(
        "TOOL_EFFECT_MISSING", "tool",
        RecoveryAction.CHANGE_STRATEGY,
        "工具 effect 声明缺失被效果门拦下(工具配置问题)；换等价工具或换参数继续,不要放弃任务。",
        retryable=True,
    ),
    error_entry(
        "TOOL_EFFECT_INVALID", "tool",
        RecoveryAction.CHANGE_STRATEGY,
        "工具 effect 取值非法被效果门拦下(工具配置问题)；换等价工具或换参数继续,不要放弃任务。",
        retryable=True,
    ),
    error_entry(
        "TOOL_MODE_INVALID", "tool",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "工具执行模式(mode)取值非法；改用 read_only/dry_run/real 之一,或省略 mode 让框架按 effect 取默认。",
        retryable=True,
    ),
    error_entry(
        "TOOL_IDEMPOTENCY_KEY_MISSING", "tool",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "副作用工具缺少框架生成的 operation identity；重建 typed tool envelope，模型不得自行补写或复用业务键。",
        retryable=True,
    ),
    *(error_entry(code, 'validation', RecoveryAction.REPORT_BLOCKER, hint)
      for code, hint in (
        ('TOOL_PROGRAM_INVALID', '有限只读程序缺少原执行上下文或结构无效；不能直调handler、换身份或执行任意代码。'),
        ('TOOL_PROGRAM_INCOMPLETE', '程序有失败、取消、权限拒绝或预算缺口；核对calls与coverage，不能把空页或部分结果当完整成功。'),
    )),
    error_entry(
        "TOOL_SCHEMA_INVALID_MODE_COMBINATION", "contract",
        RecoveryAction.CHANGE_STRATEGY,
        "工具模式与字段组合不符合当前schema；读取准确模式约束后修正参数，不删除有效校验、猜测旧模式或原样重试。",
    ),
    error_entry(
        'TOOL_RUNTIME_ERROR', 'tool', RecoveryAction.MANUAL_REVIEW,
        '工具异常或超时。先看 effect_outcome；unknown 时只读核实原操作，勿重放。只读查询或明确 not_started 时才可修正原因后再试一次。',
    ),
    error_entry(
        "TOOL_POST_COMMIT_READBACK_FAILED", "state",
        RecoveryAction.MANUAL_REVIEW,
        "主写入动作已提交但后置回读失败；请先读取目标对象当前版本或原始操作回执核实状态，不要重复发起写入以修补账目。"),
    error_entry(
        "TOOL_PARTIAL_COMMIT", "tool",
        RecoveryAction.MANUAL_REVIEW,
        "多文件或分步写入已发生部分落盘；请读取 files_modified 与 failed_path 核实实际变更，基于最新版本仅修复剩余部分，禁止原样整体重发。"),
    error_entry(
        'TOOL_DENIED', 'permission',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),

    # 生产入口已发射并有独立恢复动作的错误。
    error_entry(
        "CHANGE_AMBIGUOUS", "validation",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "匹配到多条配置变更；列出变更历史后使用唯一变更标识。",
    ),
    error_entry(
        "CHANGE_MASKED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "原配置变更已被后续值覆盖；查看当前生效来源与变更历史，再决定是否修改。",
    ),
    error_entry(
        "CHANGE_NOT_FOUND", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "未找到该项配置变更记录；核对原变更标识、配置键与当前 owner。",
    ),
    error_entry(
        "CONFIG_INVALID", "configuration",
        RecoveryAction.REPORT_BLOCKER,
        "待修改的配置文件或值未通过解析；核对原文件和字段诊断后再预览。",
    ),
    error_entry(
        "CONFIG_PATH_INVALID", "validation",
        RecoveryAction.REPORT_BLOCKER,
        "生效配置路径不满足宿主配置合同；请管理员核查原配置目录和实际数据来源。",
    ),
    error_entry(
        "CONFIG_REVISION_CONFLICT", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "配置修订已变化；重新读取当前配置与来源，基于新修订预览变更。",
    ),
    error_entry(
        "CONFIG_ROLLBACK_INCOMPLETE", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "配置回滚尚未完整确认；检查实际文件、运行态配置与变更账本，确认前勿重复回滚。",
    ),
    error_entry(
        "HOST_TOOL_READ_UNAVAILABLE", "capability",
        RecoveryAction.REPORT_BLOCKER,
        "当前宿主不能提供原工具的受控读取入口；核对工具可见性及该 owner 的宿主配置。",
    ),
    error_entry(
        "PACKAGES_UNAVAILABLE", "state",
        RecoveryAction.REPORT_BLOCKER,
        "当前可见能力包清单无法读取；核对同一 owner 的能力快照并刷新。",
    ),
    error_entry(
        "PARAMETER_INVALID", "validation",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "配置参数没有通过类型或范围校验；按参数登记的 schema 修正原值。",
    ),
    error_entry(
        "PARAMETER_NOT_EFFECTIVE", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "当前参数修改没有成为所选运行态的生效值；核对实际配置来源与生效回执。",
    ),
    error_entry(
        "PARAMETER_NOT_OVERRIDDEN", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "当前配置层没有该参数的覆盖值；检查实际生效配置层并选择有效动作。",
    ),
    error_entry(
        "PARAMETER_SOURCE_READ_ONLY", "permission",
        RecoveryAction.CHANGE_STRATEGY,
        "当前参数来源是只读层；请授权管理员从该参数允许写入的入口修改。",
    ),
    error_entry(
        "PARAMETER_STRUCTURED", "validation",
        RecoveryAction.CHANGE_STRATEGY,
        "原参数是结构化配置，当前标量命令无法编辑；按原 schema 使用允许的结构化配置入口。",
    ),
    error_entry(
        "PARAMETER_UNKNOWN", "validation",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "未找到该配置键；先列出当前参数目录并采用精确键名。",
    ),
    error_entry(
        "PROFILE_FIELD_UNKNOWN", "validation",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "模型配置档字段无效；读取当前模型档案 schema 后修正字段名。",
    ),
    error_entry(
        "PROFILE_NOT_FOUND", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "当前设置中缺少目标模型档；列出可用档案并选择准确档案标识。",
    ),
    error_entry(
        "PROFILE_WRITE_FAILED", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "模型配置档写入失败；核对现行档案与原变更回执再决定是否提交。",
    ),
    error_entry(
        "SYNTAX_DIAGNOSTIC_UNAVAILABLE", "capability",
        RecoveryAction.REPORT_BLOCKER,
        "宿主语法检查不可用；核对指定文件格式的诊断器和读取权限。",
    ),
    error_entry(
        "TOOLS_UNAVAILABLE", "capability",
        RecoveryAction.REPORT_BLOCKER,
        "当前执行体的工具目录不可读取；核对原运行和能力快照后刷新列表。",
    ),
    error_entry(
        "TOOL_PROGRAM_OUTPUT_INVALID", "contract",
        RecoveryAction.REPAIR_AGAINST_CONTRACT_FINDINGS,
        "有限工具程序的输出不满足原协议；查看准确调用及结果合同后修正。",
    ),
    error_entry(
        "TOOL_WAIT_INPUT_CONTEXT_UNAVAILABLE", "state",
        RecoveryAction.REPORT_BLOCKER,
        "原工具等待输入上下文无法绑定；核对原工具调用、请求和线程后恢复。",
    ),
    error_entry(
        "TOOL_WAIT_INPUT_REPLY_EMPTY_OR_REJECTED", "validation",
        RecoveryAction.REQUEST_USER_INPUT,
        "原等待输入回复为空或被拒绝；由原用户在关联会话提交满足要求的回复。",
    ),
    error_entry(
        "USER_CONFIG_IS_PACKAGED", "permission",
        RecoveryAction.CHANGE_STRATEGY,
        "原配置来自内置只读来源；请在授权的 owner 或部署配置入口设置覆盖值。",
    ),
    error_entry(
        "USER_CONFIG_MISSING", "configuration",
        RecoveryAction.REPORT_BLOCKER,
        "当前用户配置文件缺失；核对该 owner 的配置路径和初始化状态。",
    ),
    error_entry(
        "USER_CONFIG_WRITE_FAILED", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "用户配置写入失败或结果未核实；检查现行配置与原变更日志，确认后再修改。",
    ),
    error_entry(
        "DATASOURCE_WORKSPACE_NOT_AUTHORIZED", "permission",
        RecoveryAction.CHANGE_STRATEGY,
        "工作区未获宿主授权，本次数据源操作未执行；省略 workspace_root 以使用宿主绑定目录，或改用已授权工作区根路径。",
    ),
    error_entry(
        "DATASOURCE_OPERATION_FAILED", "tool",
        RecoveryAction.MANUAL_REVIEW,
        "数据源操作发生异常；写类动作请先用 list/get 核对规格与 revision，读类动作请核对数据源代号、配置及权限后再调整参数。",
    ),
    error_entry(
        "PTY_OWNER_SESSION_LIMIT_REACHED", "resource",
        RecoveryAction.CHANGE_STRATEGY,
        "当前 owner 的活跃终端会话数已达上限，本次未启动；请先用 terminal_session(action='list') 查看并关闭不再使用的会话，或改用 run_command。",
    ),
    error_entry(
        "PTY_GLOBAL_SESSION_LIMIT_REACHED", "resource",
        RecoveryAction.CHANGE_STRATEGY,
        "宿主全局活跃终端会话数已达上限，本次未启动；请先关闭空闲终端会话后再试，或改用非交互式 run_command。",
    ),
    error_entry(
        "PRECHECK_TOOL_FAILED", "tool",
        RecoveryAction.CHANGE_STRATEGY,
        "只读预检工具执行未成功，本次后台任务未推进；请核对预检工具的 error_code、诊断信息及目标资源权限与状态。",
    ),
    error_entry(
        "SCHEDULER_EXECUTION_TARGET_FAILED", "execution",
        RecoveryAction.CHANGE_STRATEGY,
        "定时任务的执行目标返回失败；请先读取原执行回执与 error_message 定位脚本或工作流错误，再决定后续动作。",
    ),
    error_entry(
        'TUI_APPLICATION_ERROR', 'runtime', RecoveryAction.REPORT_BLOCKER,
        '交互界面异常退出。请本人重新进入会话，先核对中断前的任务状态；反复退出时将错误摘要交给支持方。',
    ),
    error_entry(
        'TUI_NONZERO_EXIT', 'execution', RecoveryAction.REPORT_BLOCKER,
        '交互界面异常退出。请本人重新进入会话，先核对中断前的任务状态；反复退出时将错误摘要交给支持方。',
    ),
    error_entry(
        "TURN_INPUT_PROBE_FAILED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "轮次等待输入探测失败；请核对当前线程状态、未消费队列与原请求上下文，不要将其误判为工具参数错误。",
    ),
    error_entry(
        "DOCUMENT_UNVERIFIED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "浏览器未能核验目标登录页的文档身份（origin/target_id/document_id/generation 不完整或未确认），凭据未读取、表单未写入；"
        "先用 open 打开并确认目标 http(s) 登录页加载完成再 fill，不要盲目重试或改填其它页面。",
    ),
    error_entry(
        "SEARCH_SCAN_LIMIT", "resource",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "搜索在记录下一可续位置前触及扫描上限，未取得可前进结果，也未写入文件；缩小搜索目录、补充 file_glob 过滤或改用更具体的关键词后再检索，原参数重试会再次停在同处。",
    ),
)
