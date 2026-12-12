"""工作流、业务空间、调度、审核及脚本。"""

from ..recovery_actions import RecoveryAction
from .models import ErrorContract, error_entries_with_hint, error_entry

_REDO_DECISION_HINT = (
    '向用户说明原运行 ID、步骤 ID 和可能已发生的效果，请本人选择「重做一次」「标记完成（已发生）」或「放弃（接受不确定）」。'
    '仅在本人明确要求重做本次运行后，才调 workflows(action="settle_run", workflow_run_id=..., decision="redo", expected_revision=..., step_ids=[...])，'
    '宿主会请本人确认。选择分支或说「继续」不构成重做授权。'
)


def closed_workflow_run_hint(awaiting_decision: bool | None = None) -> str:
    inspect = '先调 workflows(action="inspect_run", workflow_run_id=...) 核对原运行。'
    closed = '原运行已关闭，无需裁决；仅在本人要求时另开新运行。'
    if awaiting_decision is False:
        return inspect + closed
    if awaiting_decision is True:
        return inspect + _REDO_DECISION_HINT
    return inspect + '仅在步骤仍待裁决时，' + _REDO_DECISION_HINT + '否则' + closed


CONTRACTS: tuple[ErrorContract, ...] = (
    error_entry(
        "WORKFLOW_RUN_BUSY", "resource",
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        "原运行仍被执行者持有，本次控制未开始；先读原快照，需停止时只用原会话/stop或已绑定取消入口，等待终态证明，不重开同一运行。",
    ),
    error_entry(
        "WORKFLOW_REVIEW_PATCH_FORBIDDEN", "contract",
        RecoveryAction.REQUEST_APPROVAL,
        "原待审步骤尚未执行，不能用修复输出冒充审核通过；按原候选版本完成独立审核后再恢复，不补造执行结果。",
    ),
    error_entry(
        "WORKFLOW_NOTIFICATION_RECEIPT_STORE_UNAVAILABLE", "execution",
        RecoveryAction.MANUAL_REVIEW,
        "通知去重收据读写未获确认；核对原认领与实际投递回执，保留queued/dispatching/unknown事实，未核实前不能重新发送。",
    ),
    error_entry(
        "WORKFLOW_SCOPE_REMOVE_REQUIRES_BOUND_SPACES", "contract",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "清空空间绑定要求工作流当前确有spaces绑定；核对原scope，显式孤立应提交unassigned及空space_ids，不把空数组解释为全局授权。",
    ),
    error_entry(
        "WORKFLOW_RESOLUTION_UNAVAILABLE", "capability",
        RecoveryAction.MANUAL_REVIEW,
        "宿主没有可信核验入口；保留原operation及prior_effect_outcome并核对目标结果，不生成新键重做或由模型补签核验。",
    ),
    error_entry(
        "WORKFLOW_TOOL_PRECONDITION_UNAVAILABLE", "capability",
        RecoveryAction.REPORT_BLOCKER,
        "原执行宿主缺少审核资源只读器；在同一Owner和原任务恢复可信调度器后重新审核，不能用无内容钉子的旧票执行。",
    ),
    error_entry(
        "WORKFLOW_REVIEW_PRECONDITION_MISSING", "contract",
        RecoveryAction.REPAIR_AGAINST_ACCEPTANCE_FINDINGS,
        "旧待审记录缺少资源钉子；不补签旧票，由原任务显式返工修订实际候选、绑定新版本并重新独立审核。",
    ),
    error_entry(
        "WORKFLOW_REVIEW_PRECONDITION_CHANGED", "contract",
        RecoveryAction.REPAIR_AGAINST_ACCEPTANCE_FINDINGS,
        "资源内容或实参与受审钉子已不一致；保留原候选和票据，显式修订候选后重新审核，不覆盖旧摘要或原样恢复。",
    ),
    error_entry(
        "WORKFLOW_REVIEW_HISTORY_INCOMPLETE", "resource",
        RecoveryAction.REPAIR_AGAINST_ACCEPTANCE_FINDINGS,
        "同候选审核历史覆盖不完整，不能据截断窗口声称全部通过；由原任务绑定新候选版本重新独立审核，不追加替票或盲目恢复。",
    ),
    error_entry(
        "CASE_OWNER_MISMATCH", "permission",
        RecoveryAction.CHANGE_STRATEGY,
        "当前运行来源不属于本Owner，本次未创建协作单。改在本人实际已授权的原任务中操作，或联系原主处理；不能改owner参数、借ticket或替换来源绕过。",
    ),
    error_entry(
        "CASE_SCOPE_MISMATCH", "contract",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "显式thread_id/task_id与当前宿主canonical绑定不一致，本次未创建协作单。省略这两个可选字段并沿原运行绑定，不要填写其它线程或任务冒充来源；保留原协作需求。",
    ),
    error_entry(
        "WORKFLOW_ARTIFACT_RUN_LOCATOR_INCOMPLETE", "resource",
        RecoveryAction.READ_ARTIFACT_REF,
        "产物运行定位索引尚未覆盖完整；使用已有精确run_id读取原归档，不能据缺定位宣称无产物。无法确认时保留partial，勿重新执行工作流。",
    ),
    error_entry(
        "WORKFLOW_RUN_INDEX_RECOVERY_PENDING", "resource",
        RecoveryAction.WAIT_FOR_LOCAL_PROGRESS,
        "运行列表投影仍在恢复，可能已推进部分索引；稍后重新读取列表或按精确run_id读取规范记录，不重启或重做工作流。",
        retryable=True,
    ),
    error_entry(
        "WORKFLOW_COMPLETION_CLOCK_FAILED", "execution",
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        "工作流完成计时失败；先核原终态及terminal_committed，仅沿原运行和原幂等键修复完成计时，不重新执行节点或发送产物。",
    ),
    error_entry(
        "WORKFLOW_ISOLATION_UNAVAILABLE", "capability",
        RecoveryAction.CHANGE_STRATEGY,
        "当前没有具备只读效果核验和真实期限的研判执行器；改用原无状态stateless_skill，取数放在有权限的前置tool_call，不把任意callable或模型声明当隔离证明。",
    ),
    error_entry(
        "WORKFLOW_REPLAN_READY", "state",
        RecoveryAction.REPAIR_AGAINST_ACCEPTANCE_FINDINGS,
        "已完成一轮重新规划，计划仅供修订；修改真实候选并重新独立审核，原待审步骤未执行，不能把规划完成当作批准或重播已成功步骤。",
    ),
    error_entry(
        "WORKFLOW_REWORK_LIMIT_REACHED", "state",
        RecoveryAction.REQUEST_USER_INPUT,
        "重新规划达到冻结策略上限；保留原运行、计数和审核门，修订候选或请用户调整后续计划，不清零计数、放宽策略或原样自动重试。",
    ),
    error_entry(
        "WORKFLOW_REWORK_NO_PROGRESS", "state",
        RecoveryAction.REQUEST_USER_INPUT,
        "重新规划连续没有进展，已到冻结策略边界；保留原计数与候选，请用户确认实质修订或后续计划，不换键重复相同规划。",
    ),
    error_entry(
        "WORKFLOW_REPLAN_FAILED", "execution",
        RecoveryAction.REPORT_BLOCKER,
        "本轮重新规划失败；核对原rework_state的error_code、error_type和analysis_attempts，保留已消耗轮数及审核门，不重播原业务步骤或把失败规划当候选批准。",
    ),
    error_entry(
        "WORKFLOW_OWNER_MISMATCH", "permission",
        RecoveryAction.REPAIR_TOOL_CALL_IDENTITY,
        "工作流Owner与当前宿主不一致；回到原Owner及原运行核对身份，不能改actor、Owner参数或临时属性冒认。",
    ),
    error_entry(
        "WORKFLOW_TOOL_PRECONDITION_PERMISSION_DENIED", "permission",
        RecoveryAction.REQUEST_PERMISSION,
        "审核资源尚未读取；原副作用入口必须非拒绝，对应只读入口必须明确许可。核对原工具、业务及路径授权后重新审核，不绕过审核门。",
    ),
    error_entry(
        "WORKFLOW_TOOL_PRECONDITION_READ_FAILED", "execution",
        RecoveryAction.REPAIR_EVIDENCE_REFS,
        "审核资源读取未成功；按原source_error_code和exception_type核对权限及资源状态，取得受审版本证据后重新审核，不沿旧票盲重试。",
    ),
    error_entry(
        "WORKFLOW_TOOL_PRECONDITION_ARGUMENTS_INVALID", "contract",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "原工具调用参数未通过审核前校验；按原工具Schema修正候选参数并重新审核，不能跳过校验执行。",
    ),
    error_entry(
        "WORKFLOW_TOOL_PRECONDITION_CONFLICT", "contract",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "显式参数与当前资源摘要冲突；核对preview后修订候选并重新审核，不覆盖宿主约束钉子或复用旧票。",
    ),
    error_entry(
        "WORKFLOW_TOOL_PRECONDITION_INVALID", "contract",
        RecoveryAction.REPORT_BLOCKER,
        "宿主审核钩子返回了无效约束；保留原候选并由宿主修复该工具的约束适配，不能由模型补造钉子或继续执行。",
    ),
    error_entry(
        "WORKFLOW_TOOL_PRECONDITION_READ_ACTION_MISSING", "contract",
        RecoveryAction.REPORT_BLOCKER,
        "该工具缺少审核所需的只读动作投影；由宿主补齐原工具适配或选择已支持的合法工具，不改用副作用动作读取材料。",
    ),
    error_entry(
        "WORKFLOW_TOOL_PRECONDITION_READ_ACTION_INVALID", "contract",
        RecoveryAction.REPORT_BLOCKER,
        "宿主只读动作投影不是有效参数对象；修复原工具适配后重新审核，不执行原副作用动作或猜造权限。",
    ),
    error_entry(
        "WORKFLOW_FOREACH_INVALID", "contract",
        RecoveryAction.CHANGE_STRATEGY,
        "foreach声明不满足合同；核对原输入数组、批次边界及准确schema，修正原定义，不去掉断言或重跑已有副作用。",
    ),
    error_entry(
        "WORKFLOW_BATCH_FAILED", "execution",
        RecoveryAction.MANUAL_REVIEW,
        "批次按fail_fast策略失败；查看原批次结果及已执行事实，修复准确断点，不从头重放成功批次或忽略失败。",
    ),
    *(error_entry(
        code, "contract",
        RecoveryAction.CHANGE_STRATEGY,
        "原参数或能力声明不满足合同；核对结构化错误及准确schema，修正后沿原入口提交，不删约束、改身份或盲目重试。",
    )
      for code in (
        "WORKFLOW_CONCURRENCY_UNSUPPORTED",
        "WORKFLOW_FOREACH_AGENT_TASK_UNSUPPORTED",
        "WORKFLOW_INPUT_BUDGET_INVALID",
    )),
    *(error_entry(
        code, "state",
        RecoveryAction.CHANGE_STRATEGY,
        "原状态、版本或目标与当前请求不一致；读取准确记录并保留已有执行事实，修正后由原入口继续，不补造状态或重放旧控制。",
    )
      for code in (
        "SCHEDULER_MISFIRE_GRACE_EXPIRED",
        "SCHEDULER_TASK_UNAVAILABLE",
        "WORKFLOW_RUN_SKIPPED_ALREADY_RUNNING",
    )),
    *(error_entry(
        code, "resource",
        RecoveryAction.CHANGE_STRATEGY,
        "原资源或输入预算已达上限；核对当前用量与真实运行，按既有策略等待或缩小工作，不拆身份、修改策略或重放已开始业务。",
    )
      for code in (
        "WORKFLOW_ANALYSIS_INPUT_OVER_BUDGET",
        "WORKFLOW_RUN_QUEUE_FULL",
    )),
    *(error_entry(
        code, "execution",
        RecoveryAction.MANUAL_REVIEW,
        "原执行、投递、写入或退出结果需要核实；沿准确调用读取原回执及实际状态，确认前不重放、补写成功或擅自释放资源。",
    )
      for code in (
        "SCRIPT_CLEANUP_ERROR",
    )),
    *(error_entry(
        code, "state",
        RecoveryAction.REPORT_BLOCKER,
        "原来源、宿主或可信读取不可用；保留待恢复工作并核对准确来源及原错误，不把未知当空数据、不补造身份或自动重放写入。",
    )
      for code in (
        "WORKFLOW_CONCURRENCY_IDENTITY_UNAVAILABLE",
    )),
    error_entry(
        'SCHEDULER_EXECUTION_TARGET_UNAVAILABLE', 'state',
        RecoveryAction.REPORT_BLOCKER,
        '定时执行目标工具或资产当前不可用；核对原 workflow/script 是否存在并启用，不改走模型执行，也不重放已开始的业务。',
    ),
    error_entry(
        'SCHEDULER_EXECUTION_DEFINITION_STALE', 'state',
        RecoveryAction.CHANGE_STRATEGY,
        '计划固定的资产定义已变化；需显式更新计划的执行定义引用后再运行，不自动采用新定义。',
    ),
    error_entry(
        'WORKFLOW_EXECUTION_FAILED', 'execution', RecoveryAction.MANUAL_REVIEW,
        '先调 workflows(action="inspect_run", workflow_run_id=...) 查看断点、步骤效果和恢复选项。效果未知时勿续跑或重跑，待本人裁决；确定失败才按断点 resume，改定义须有修改授权。',
    ),
    error_entry(
        'SCHEDULER_DEFINITION_GENERATION_CONFLICT', 'state',
        RecoveryAction.CHANGE_STRATEGY,
        '当前定义已换代；旧运行仅收自身历史，不改新定义的启停、下一次时间、结果、检查点或退避，也不重放已开始的业务。',
    ),
    *(error_entry(
        code, 'contract',
        RecoveryAction.CHANGE_STRATEGY,
        hint,
    )
      for code, hint in (
        ('SCRIPT_WORK_CONTEXT_MISSING', '宿主没有注入脚本工作上下文；由原启动器绑定规范工作区及有效范围，不使用临时 cwd 猜业务根。'),
        ('SCRIPT_WORK_CONTEXT_INVALID', '脚本工作上下文版本、路径或范围不合法；修复原宿主冻结输入，不回退当前目录或扩大范围。'),
        ('SCRIPT_WORKSPACE_PATH_INVALID', 'SDK 只接受有效的工作区相对路径；修正原路径，不用绝对路径或上级跳转绕过。'),
        ('SCRIPT_DELIVERY_REQUEST_INVALID', '投递意向须有稳定非空 request_key 和原合同产物引用；只构造 requested，不宣称宿主已受理或发送。'),
    )),
    error_entry(
        "SCHEDULER_HISTORY_INDEX_PENDING", "state",
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        "历史索引尚未验证当前来源，原运行继续保留；沿已保存的索引续点推进，再读取原运行状态。",
    ),
    error_entry(
        "SCHEDULER_STORE_CHANGED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "本次预约尚未开始，调度账本已经换代；保留候选，按当前账本复核身份和状态后重新准备预约。",
    ),
    error_entry(
        "SCHEDULER_HISTORY_READ_FAILED", "state",
        RecoveryAction.REPORT_BLOCKER,
        "调度历史不可读取，无法完成去重核验；保留当前状态并报告阻塞，核对原错误和历史源后再恢复，不把未知当作未执行而重放任务。",
    ),
    error_entry(
        "SCHEDULER_ASSET_RECOVERY_REQUIRED", "state",
        RecoveryAction.MANUAL_REVIEW,
        "原调度资产事务持续变化或恢复尚未完成；核对原事务及任务版本，由宿主恢复一致状态，不删锁、另建任务或自动重放调度动作。",
    ),
    error_entry(
        "SCRIPT_REVISION_DRIFT", "state",
        RecoveryAction.REQUEST_USER_INPUT,
        "依赖脚本已偏离原固定版本；核对变更与原断点，取得显式漂移确认后沿原工作流恢复，不自动接受新脚本或重新运行整条链。",
    ),
    error_entry(
        "WORKFLOW_OUTPUT_CONTRACT_VIOLATION", "contract",
        RecoveryAction.CHANGE_STRATEGY,
        "原工作流输出未满足声明合同；核对缺失字段和类型并修复原断点，保留已执行步骤事实，不删除合同要求或从头重放副作用。",
    ),
    error_entry(
        "DECISION_SETTINGS_CONFLICT", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "决策设置版本已变化；重新读取当前生效值和 revision，再按新版本提交修改，不重放旧覆盖。",
        retryable=True,
    ),
    error_entry(
        "NAMED_WORK_NOT_FOUND", "orchestration",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        (
            "当前 owner/thread 中没有这个命名 Audit 或 Goal；读取 /status 或 get_goal 的"
            "结构化名称后再精确选择，不得猜测其他会话。"
        ),
    ),
    error_entry(
        "NAMED_WORK_CONFLICT", "orchestration",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        (
            "名称同时匹配多个持久工作项；明确选择要停止的工作种类后重试，"
            "不得批量停止或按自然语言猜测。"
        ),
    ),
    error_entry(
        "SCHEDULE_DELIVERY_TARGET_UNAUTHORIZED", "permission",
        RecoveryAction.REQUEST_PERMISSION,
        "通知目标未在当前用户的认证绑定中；读取schedule delivery_targets并选准确引用，不猜地址或跨用户投递。",
    ),
    error_entry(
        "SCHEDULE_DELIVERY_UPDATE_FIELDS_INVALID", "tool",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "update_delivery只接受通知策略与版本条件；其它监控字段请单独使用update并重新读取版本。",
        retryable=True,
    ),
    error_entry(
        "SCHEDULER_INVALID_SCHEDULE", "tool",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "定时表达式、时间或时区无效；按 schedule 工具 schema 修正后重试。",
        retryable=True,
    ),
    error_entry(
        "SCHEDULER_THREAD_REQUIRED", "state",
        RecoveryAction.REPORT_BLOCKER,
        "当前请求没有可信会话绑定；不能猜测或新建目标会话。请从真实用户会话重新登记计划。",
    ),
    # 资产描述（R2）与"一次需求一个监控"（R1）：描述由 agent 自己维护，补描述或改用 update 后重试，不需要用户确认。
    # 脚本副作用声明：新建或改逻辑时必须声明 effects；宿主登记为 undeclared（按 external 对待）。
    error_entry(
        "SCRIPT_EFFECTS_REQUIRED", "tool",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "新建或修改脚本逻辑时缺少 effects 声明；本次未写入。在最外层 effects 里填 read_only（除自身输出外什么都不改）、"
        "idempotent（重复执行结果相同）或 external（可能产生不能安全重复的外部效果）后重试。",
        retryable=True,
    ),
    error_entry(
        "SCRIPT_EFFECTS_INVALID", "tool",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "effects 只能是 read_only、idempotent 或 external；本次未写入，改成允许值后重试。",
        retryable=True,
    ),
    # 结果未确认运行的显式收口（settle_run / schedule settle / /schedule settle）。
    error_entry(
        "WORKFLOW_SETTLE_DECISION_INVALID", "tool",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        'decision 只接受 confirm_done（已发生）、confirm_not_done（未发生或接受不确定）或 redo（另起新运行重做一次）。'
        + _REDO_DECISION_HINT,
        retryable=True,
    ),
    error_entry(
        "WORKFLOW_SETTLE_DECISION_NOT_PERMITTED", "permission",
        RecoveryAction.REQUEST_APPROVAL,
        _REDO_DECISION_HINT,
    ),
    error_entry(
        "WORKFLOW_RUN_NOT_UNSETTLED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        '该运行无需裁决。调 workflows(action="inspect_run", workflow_run_id=...) 查看原记录。',
    ),
    error_entry(
        "WORKFLOW_SETTLE_RUN_EXECUTING", "resource",
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        "原运行仍在执行，不能收口；等它结束（或用原取消入口停止）后再收口。",
    ),
    error_entry(
        "WORKFLOW_BATCH_PARTIAL_FAILURE", "state",
        RecoveryAction.REPORT_BLOCKER,
        "foreach 按 continue/collect_errors 跑完但有批失败：运行记为失败，不算成功；成功项结果在步骤输出里，失败项见 escalation_result.partial_failure。把失败项和原因告诉用户；修好原因后用 workflows inspect_run 核对，再 resume 只重跑失败批。",
    ),
    error_entry(
        'WORKFLOW_RUN_CLOSED_BY_NEWER_RUN', 'state', RecoveryAction.CHANGE_STRATEGY,
        closed_workflow_run_hint(),
    ),
    error_entry(
        "SCHEDULE_NO_UNSETTLED_OCCURRENCE", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "没有匹配的待确认轮次。用 schedule get 查看 unsettled，不要改选其他轮次或自动补跑。",
    ),
    error_entry(
        "ASSET_DESCRIPTION_STALE", "tool",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "改了逻辑却没有同步给出描述；在同一次提交里带上修改后的完整 description 重试，描述由 agent 维护，不需要用户确认。",
        retryable=True,
    ),
    # 12-11 用户决定：无人值守轮次（没有用户在场）不能改或删已有固定脚本/工作流、不能改监控的 allow_self_repair；
    #   监控开了 allow_self_repair 时可自修。前台轮不再要求引用用户原话。
    error_entry(
        "ASSET_CHANGE_APPROVAL_REQUIRED", "permission",
        RecoveryAction.REQUEST_APPROVAL,
        "无人值守轮次（监控轮次、后台任务、修复唤醒）不能改或删用户已有的固定脚本/工作流，也不能改监控的 allow_self_repair，"
        "本次未写入；把诊断和修改方案写进本轮结果告诉用户，等用户在会话里同意后再改；不要另建绕过用的资产。",
    ),
    # 12-11 用户决定：删除正被工作流或监控使用的固定脚本/工作流前先告诉用户，用户回答后再删；不是资产之间的绑定。
    error_entry(
        "ASSET_IN_USE_ASK_USER", "permission",
        RecoveryAction.REQUEST_APPROVAL,
        "要删的固定脚本/工作流正被工作流或监控使用，本次没有删除；先用大白话告诉用户删了以后会怎样（用它的监控每一轮都会"
        "失败告警），问用户要不要删、用它的监控要不要一起删掉或先暂停；用户回答后在下一轮再删。",
    ),
    error_entry(
        "ASSET_DESCRIPTION_INVALID", "tool",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "description 必须是非空文本且不超过 4000 字；修正后重试。",
        retryable=True,
    ),
    error_entry(
        "ASSET_KIND_INVALID", "tool",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "资产类型只能是 monitor、workflow、script 或 skill（uses 只接受 workflow、script、skill）；修正 kind 后重试。",
        retryable=True,
    ),
    error_entry(
        "SCHEDULER_RECENT_MONITOR_EXISTS", "tool",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "同一会话近期已新建监控，本次未新建；按回执候选改用 update 给该监控加规则并更新描述，"
        "或在用户明确要求另建时带 new_monitor_basis 原样引用用户原话后重试。",
        retryable=True,
    ),
    error_entry(
        "SCHEDULER_NO_EARLIER_CHANGE", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "这个监控建好后还没改过，没有可恢复的上一版。告诉用户这一点，问他想怎样（比如停掉或删掉刚建的监控），"
        "得到明确答复前不要删除或暂停任何东西。",
    ),
    error_entry(
        "SCHEDULER_UNDO_HISTORY_INVALID", "state",
        RecoveryAction.MANUAL_REVIEW,
        "本次逻辑修改未开始。请在会话里核对旧逻辑，修复这份监控的历史快照后再试。",
    ),
    # 监控影子运行（S6）：全部由 agent 自行修正或换策略，不需要用户确认。
    error_entry(
        "SCHEDULER_SHADOW_INVALID", "tool",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "影子运行参数无效（候选版本、一致性规格或逐步策略）；按错误说明修正后重试 shadow_start。",
        retryable=True,
    ),
    error_entry(
        "SCHEDULER_SHADOW_CANDIDATE_UNSUPPORTED", "tool",
        RecoveryAction.CHANGE_STRATEGY,
        "影子运行只支持已发布的工作流候选；先用 workflows 把逻辑做成工作流并 publish，再用返回的版本号 shadow_start。",
    ),
    error_entry(
        "SCHEDULER_SHADOW_UNSUPPORTED", "tool",
        RecoveryAction.CHANGE_STRATEGY,
        "多规则监控暂不支持影子切换；只对单任务监控使用影子运行。",
    ),
    error_entry(
        "SCHEDULER_SHADOW_SANDBOX_UNAVAILABLE", "tool",
        RecoveryAction.CHANGE_STRATEGY,
        "当前平台没有可用的执行沙箱，不能使用 run 策略；把该步骤改为 replay 或 block 后重试。",
        retryable=True,
    ),
    error_entry(
        "SCHEDULER_SHADOW_EXISTS", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "该监控已有进行中的影子或仍在回退保留期的切换；先 shadow_status 查看，需要换候选时先 shadow_stop。",
    ),
    error_entry(
        "SCHEDULER_SHADOW_NOT_FOUND", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "该监控没有影子运行记录；需要时先 shadow_start。",
    ),
    error_entry(
        "SCHEDULER_SHADOW_NOT_ACTIVE", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "影子运行已不在进行中，不需要停止；用 shadow_status 查看当前状态。",
    ),
    error_entry(
        "SCHEDULER_SHADOW_ROLLBACK_UNAVAILABLE", "state",
        RecoveryAction.REPORT_BLOCKER,
        "没有可回退的影子切换（未切换、已回退或归档已过保留期）；如需改回请用 update 显式修改监控。",
    ),
    error_entry(
        "SCHEDULER_SHADOW_ROLLBACK_REFUSED", "state",
        RecoveryAction.REPORT_BLOCKER,
        "切换后监控已被修改，不能一步回退；先确认当前逻辑，再用 update 显式修改。",
    ),
    # 资产视图、资产图接口、自动固化与修复任务（Wave 1/2）：都由 agent 自行修正或换做法，不需要用户确认。
    error_entry(
        "ASSET_VIEW_USAGE", "tool",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "用法：/script、/skill 不带参数列出清单，带一个 ID 查看详情；修正后重试。",
        retryable=True,
    ),
    error_entry(
        "ASSET_VIEW_UNAVAILABLE", "resource",
        RecoveryAction.RETRY_AFTER_BACKOFF,
        "资产清单暂时读取失败，未做任何修改；稍后重试，持续失败时检查对应资产文件。",
        retryable=True,
    ),
    error_entry(
        'ASSET_READ_ONLY', 'permission', RecoveryAction.CHANGE_STRATEGY,
        '资产在当前入口只读。内置 Skill 保留原件，若本人需要定制可另建本人资产；插件只读视图请从对应的本人资产工具处理。',
    ),
    error_entry(
        "ASSET_DEFINITION_INVALID", "tool",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "资产定义没通过校验；按错误说明修正工作流或脚本定义后重新保存。",
        retryable=True,
    ),
    error_entry(
        "ASSET_REF_NOT_FOUND", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "引用的资产当前不在本空间；声明已保存，资产建好后连线自动生效；ID 写错时修正 uses。",
    ),
    error_entry(
        "DESCRIPTION_REF_MISSING", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "描述提到了某个资产，但结构化引用里没有它；需要连线时把它加进 uses，否则改写描述。",
    ),
    error_entry(
        "DECLARED_NOT_OBSERVED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "监控声明使用了这个资产，但近期运行里没有观察到调用；核对声明是否过时，必要时更新 uses 与描述。",
    ),
    error_entry(
        "OBSERVED_NOT_DECLARED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "运行里观察到调用了这个资产，但监控没有声明；由 agent 把它补进 uses 并同步描述。",
    ),
    error_entry(
        "FLOW_ROOT_UNSUPPORTED", "tool",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "流程图起点只能是 monitor 或 workflow；修正 root 后重试。",
        retryable=True,
    ),
    error_entry(
        "FLOW_TRUNCATED", "resource",
        RecoveryAction.CHANGE_STRATEGY,
        "流程图超过节点或连线上限，只返回了前面的部分；改从更小的起点（单个工作流或监控）查询。",
    ),
    error_entry(
        "SUBWORKFLOW_CYCLE", "contract",
        RecoveryAction.CHANGE_STRATEGY,
        "子工作流互相引用形成环，流程图对同一工作流只展开一次；修正子工作流引用。",
    ),
    error_entry(
        "SUBWORKFLOW_DEPTH_LIMIT", "resource",
        RecoveryAction.CHANGE_STRATEGY,
        "子工作流嵌套超过展开层数上限，更深的层级没有画出；从更深的子工作流单独查询。",
    ),
    error_entry(
        "CANDIDATE_NOT_FOUND", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "固化候选不存在；先列出候选核对编号。",
    ),
    error_entry(
        "CANDIDATE_ALREADY_SETTLED", "state",
        RecoveryAction.REUSE_PREVIOUS_RESULT,
        "候选已经固化或已被拒绝；直接使用返回的已有资产，不要重复批准或拒绝。",
    ),
    error_entry(
        "CANDIDATE_PATH_INVALID", "tool",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "只能固化当前工作区内存在的 .py/.sh/.bash 脚本或 .md/.txt 文档；改用工作区内的路径后重试。",
        retryable=True,
    ),
    error_entry(
        "SCRIPT_INTERPRETER_UNSUPPORTED", "tool",
        RecoveryAction.CHANGE_STRATEGY,
        "只支持把 .py/.sh/.bash 文件固化成脚本；其它类型的文件不能固化成脚本。",
    ),
    error_entry(
        "SCRIPTS_NOT_PROMOTED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "工作流候选里的脚本还没有固化；先固化序列中的脚本，再固化工作流。",
    ),
    error_entry(
        "ASSET_ID_UNAVAILABLE", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "找不到可用的资产 ID（同名 ID 都已被占用）；换一个 name 再固化，或拒绝该候选。",
    ),
    error_entry(
        "SOURCE_SECRET_PATH", "permission",
        RecoveryAction.CHANGE_STRATEGY,
        "疑似凭据文件不能登记成资产；不要固化含凭据的文件。",
    ),
    error_entry(
        "SOURCE_UNAVAILABLE", "state",
        RecoveryAction.RETRY_AFTER_BACKOFF,
        "来源文件或来源数据暂时不可读；确认文件仍在原位置后稍后重试。",
        retryable=True,
    ),
    error_entry(
        "PROMOTION_FAILED", "state",
        RecoveryAction.RETRY_AFTER_BACKOFF,
        "自动固化时发生意外错误；候选保持待处理，维护拍会按退避时间自动重试，持续失败时查看候选的 blocked 原因。",
        retryable=True,
    ),
    error_entry(
        "REPAIR_NOT_FOUND", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "修复任务不存在；先列出修复任务核对编号。",
    ),
    error_entry(
        "REPAIR_FIX_NOT_PUBLISHED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "这个资产还没有发布修复后的新版本；先修好并 publish，再关闭修复任务。",
    ),
    error_entry(
        "SCHEDULER_QUEUE_EXPIRED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "本次定时运行尚未开始就超过计划的队列期限，已跳过；可调整执行模式或期限，后续周期使用新配置。",
    ),
    error_entry(
        'SCHEDULER_WAKE_QUARANTINED', 'state', RecoveryAction.CHANGE_STRATEGY,
        '本轮反复唤醒失败，已隔离，后续轮次照常。调 schedule(action="history", job_id=...) 查原因；本人要暂停时调 schedule(action="pause", job_id=...)，不用传版本号。',
    ),
    error_entry(
        "SCHEDULER_PRECHECK_FAILED", "tool",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "只读预检失败，未推进检查点；核对原工具账、权限和 JSON 指针，修改计划后由后续周期或显式运行再检查。",
    ),
    error_entry(
        "SCHEDULER_ORIGIN_BINDING_CHANGED", "state",
        RecoveryAction.REPORT_BLOCKER,
        "独立定时执行的原会话绑定已变化；保留冻结答复，不猜测新接收者，也不重跑模型工作。",
    ),
    error_entry(
        "SCHEDULER_TASK_BINDING_INVALID", "state",
        RecoveryAction.REPORT_BLOCKER,
        (
            "定时运行无法确认准确的任务绑定，未进入模型；核对原 run/thread/task 记录及领取结算结果。"
            "不要重建缺失的旧任务、覆盖损坏记录或原样重放。"
        ),
    ),
    error_entry(
        "SCHEDULER_NOT_FOUND", "state",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "当前 owner 中没有该计划编号；先用 schedule action=list 核对本人清单，不探测其它 owner。",
        retryable=True,
    ),
    error_entry(
        "SCHEDULER_CONFLICT", "state",
        RecoveryAction.RETRY,
        "计划版本或运行 claim 已变化；重新 get/list 取得当前 version 后再操作。",
        retryable=True,
    ),
    error_entry(
        "SCHEDULER_UNAVAILABLE", "state",
        RecoveryAction.RETRY_AFTER_BACKOFF,
        "当前 owner 的持久 scheduler 存储不可用；不要改用临时 sleep，稍后重试或如实报告。",
        retryable=True,
    ),
    error_entry(
        "SCHEDULER_SKILL_NOT_AVAILABLE", "permission",
        RecoveryAction.CHANGE_STRATEGY,
        "指定 Skill 对当前 owner 不可见或已禁用；移除它或改用当前 owner 可见的 Skill。",
    ),
    error_entry(
        "SCHEDULER_SKILL_SNAPSHOT_UNAVAILABLE", "state",
        RecoveryAction.RETRY_AFTER_BACKOFF,
        "无法固定当前 Skill 版本；不要创建不可复现的计划，待 Skill catalog 恢复后重试。",
        retryable=True,
    ),
    error_entry(
        "DECISION_PROBE_FAILED", "model",
        RecoveryAction.CHANGE_STRATEGY,
        "决策模型连接测试未通过；读取结构化测试报告修复配置，普通模型任务继续使用原链路。",
    ),
    error_entry(
        "DECISION_RESPONSE_INVALID", "model",
        RecoveryAction.CHANGE_STRATEGY,
        "决策模型响应不符合协议；本次建议失效并保留原方案，核对后端协议后再测试。",
    ),
    error_entry(
        "SCHEDULED_TASK_FOLLOW_UP_UNREADABLE", "state",
        RecoveryAction.MANUAL_REVIEW,
        "定时执行停在等待状态，判断后续工作所需的记录（唤醒、进度策略、后台命令或子代理）长期读不出来，"
                      "这一轮已按受阻结算；先检查并修复损坏的记录，再决定是否重做这一轮。",
    ),
    *(error_entry(code, "permission", RecoveryAction.REPORT_BLOCKER, "只允许准确原创建者管理；本群代清理还需要完整实时成员证明。查询失败不代表离开，不能改用名字、模型声明或其它owner绕过。")
      for code in (
        "SCHEDULER_MEMBERSHIP_UNAVAILABLE",
        "SCHEDULER_CURRENT_MEMBER_REQUIRED",
        "SCHEDULER_CREATOR_STILL_MEMBER",
    )),
    error_entry(
        "SCHEDULER_NOT_AUTHORIZED", "permission",
        RecoveryAction.REPORT_BLOCKER,
        "此计划不属于当前已认证发起人，本次未查询或改变任务；只能由原创建者或正式接管流程管理，不能换子代理冒充。"),
    error_entry(
        "DECISION_TIMEOUT_OUT_OF_BOUNDS", "validation",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        (
            "决策等待时间超出 my-agent 可自调的范围，设置未修改；按结果里的 agent_timeout_bounds 选范围内的秒数，"
            "重新 decision_read 取 revision 后提交。确需范围外的值，请用户在 /model 决策设置里修改或由管理员调整上下限。"
        ),
        retryable=True,
    ),
    error_entry(
        "SCHEDULER_CONDITION_UNMET", "state",
        RecoveryAction.NONE,
        "本轮规则的结构化依赖未完成、已过期或条件未满足，按计划跳过，不重试模型或补造依赖结果。"),
    error_entry(
        "SCHEDULED_DELETED_JOB_TASK_ABSENT", "state",
        RecoveryAction.NONE,
        "已删除计划的原运行已取消，终态回执仍保留。可按原运行编号查看历史。",
    ),
    error_entry(
        "SCHEDULER_TICK_BUDGET_EXHAUSTED", "resource",
        RecoveryAction.WAIT_FOR_LOCAL_PROGRESS,
        "当前调度分片期限已到，本次账本变更尚未开始。等待调度宿主下一拍从原续点继续。",
    ),
    *(error_entry(code, 'state', RecoveryAction.REPORT_BLOCKER, '监控存储或控制不可验证；按诊断编号核查原账本，不能删除锁、换 owner 或重放已经开工的动作。')
      for code in (
        'SCHEDULER_STORE_UNREADABLE',
        'SCHEDULER_STORE_INVALID_CONTENT',
        'SCHEDULER_STORE_SCHEMA_MISMATCH',
        'SCHEDULER_STORE_OWNER_MISMATCH',
        'SCHEDULER_OWNER_MISMATCH',
        'SCHEDULER_PERMISSION_DENIED',
        'SCHEDULER_READ_ONLY',
        'SCHEDULER_STORE_MISSING',
        'SCHEDULER_RESOURCE_EXHAUSTED',
        'SCHEDULER_CONTROL_FAILED',
        'SCHEDULER_CREATOR_UNRESOLVED',
    )),
    error_entry(
        'SCHEDULER_RUN_OUTCOME_UNKNOWN', 'state', RecoveryAction.MANUAL_REVIEW,
        '本轮外部效果未确认，勿自动补跑。先调 schedule(action="history", job_id=...)。系统仅提醒一次，后续轮次照常；等本人决定后调 schedule(action="settle", job_id=..., decision=...)，已发生用 done，未发生用 not_done，明确要求重做一次才用 redo。',
    ),
    error_entry('SCHEDULER_STORE_BUSY', 'state', RecoveryAction.RETRY_AFTER_BACKOFF, '只读快照持续变化，稍后重试同一查询；此事实不允许重新执行写控制或未知结果的运行。', retryable=True),
    error_entry('SCHEDULER_ARGUMENTS_INVALID', 'validation', RecoveryAction.REPAIR_TOOL_ARGUMENTS, '本次未改变监控。核对 schedule 参数，多轮待确认时先问本人，再带准确 run_id 调 settle。'),
    *(error_entry(code, 'state', RecoveryAction.CHANGE_STRATEGY, '原事件监控已经暂停、取消、更新或无法确认准确运行；本次副作用没有获准开始。读取原监控和执行状态，不自动重放或改用其它会话。')
      for code in (
        'SCHEDULER_EVENT_EFFECT_RETIRED',
        'SCHEDULER_EFFECT_SOURCE_UNAVAILABLE',
    )),
    *(error_entry(code, category, action, hint, retryable=retryable)
      for code, category, retryable, action, hint in (
        ("REVIEW_PENDING_BINDING_STALE", "state", False, RecoveryAction.CHANGE_STRATEGY,
         "评审派工尚未开始。重新读取原工作流的当前步骤、候选版本和待评审绑定后再安排独立评审。"),
        ("REVIEW_DISPATCH_CHILD_STATUS_UNKNOWN", "state", False, RecoveryAction.MANUAL_REVIEW,
         "读取原派工操作及返回的子运行 ID，核实父子归属与终态，再决定是否继续派工。"),
        ("REVIEW_DISPATCH_HISTORY_LIMIT", "state", False, RecoveryAction.MANUAL_REVIEW,
         "派工历史达到本次检查上限。核对原操作链，在原任务下安排独立评审。"),
        ("WORKFLOW_QUEUE_AUTHORIZATION_CHANGED", "permission", False, RecoveryAction.REPORT_BLOCKER,
         "排队运行在启动前复核时已跳过。核对原运行的资源授权和启用状态后再决定是否发起新运行。"),
        ("WORKFLOW_QUEUE_TICKET_UNCONFIRMED", "state", False, RecoveryAction.MANUAL_REVIEW,
         "本次恢复未启动执行。核对原运行 ID、队列票据与持有者，再根据原队列状态处理。"),
        ("WORKFLOW_QUEUE_START_EFFECT_UNCONFIRMED", "state", False, RecoveryAction.MANUAL_REVIEW,
         "已排队运行缺少未启动或已结算证明。先核实原执行体和回执，避免重放已有副作用。"),
        ("WORKFLOW_QUEUED_INITIAL_START_CANNOT_BE_REPLACED", "validation", False, RecoveryAction.CHANGE_STRATEGY,
         "本次恢复未启动。初次排队项只接受冻结的原参数，按原运行和票据检查版本后恢复。"),
        ("WORKFLOW_QUEUE_RECOVERY_UNAVAILABLE", "storage", False, RecoveryAction.MANUAL_REVIEW,
         "该队列项已延后。核对原运行、准入回执及诊断记录后恢复原票据。"),
        ("SCRIPT_WINDOWS_PROCESS_TREE_UNOBSERVED", "runtime", False, RecoveryAction.MANUAL_REVIEW,
         "Windows 已观察到主进程退出。需要确认清理时，核对原租约及其子进程树后再释放资源。"),
    )),
    error_entry(
        "WORKFLOW_RECONCILIATION_REQUIRED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        '不要原样重试。核对原操作和目标结果，核验须对应同一运行、步骤、版本和尝试。效果仍未确认时，' + _REDO_DECISION_HINT,
    ),
    error_entry(
        "WORKFLOW_REVIEW_SERVICE_UNAVAILABLE", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "本次未执行：冻结工作流声明审核策略，但宿主审核服务不可用。请由原Owner和任务恢复原审核服务；不要删除策略、新建无关空间或原样重试副作用。",
    ),
    error_entry(
        "WORKFLOW_REVIEW_REQUIRED", "permission",
        RecoveryAction.REQUEST_APPROVAL,
        "该步骤需要独立审核。请有权的另一位执行者核对本次候选并登记审核，通过后恢复同一工作流运行。",
    ),
    error_entry(
        "WORKFLOW_REVIEW_STALE", "state",
        RecoveryAction.REQUEST_APPROVAL,
        "已有审核与当前候选不符。请核对步骤、版本和尝试，取得对应候选的独立审核后恢复原运行。",
    ),
    error_entry(
        "WORKFLOW_REVIEW_CHANGES_REQUESTED", "state",
        RecoveryAction.REPAIR_AGAINST_ACCEPTANCE_FINDINGS,
        "审核要求修改。请处理该候选的评审意见，再对修订版本提交独立审核。",
    ),
    error_entry(
        "WORKFLOW_SUBWORKFLOW_CHILD_MISSING", "state",
        RecoveryAction.MANUAL_REVIEW,
        "原子工作流编号或运行记录缺失，执行结果未知。核对原步骤收据并恢复原子运行记录，禁止重新派发。",
    ),
    error_entry(
        "WORKFLOW_CONDITION_SUBJECT_TRUNCATED", "contract",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "正则输入超出字符预算，条件未知且步骤尚未执行。请缩短输入或由部署方调整字符预算后重跑。",
    ),
    error_entry(
        "WORKFLOW_CONDITION_INVALID", "contract",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "工作流步骤分支条件表达式结构不合法；请按受支持的结构化条件语法修正定义后再保存或预览。",
    ),
    error_entry(
        "WORKFLOW_ISOLATION_TOOL_FORBIDDEN", "permission",
        RecoveryAction.CHANGE_STRATEGY,
        "只读分析隔离步骤禁止调用具有变更副作用的工具；请改用只读查询工具或移至受控执行步骤。",
    ),
    error_entry(
        "WORKFLOW_NOTIFICATION_DELIVERY_FAILED", "network",
        RecoveryAction.RETRY_AFTER_BACKOFF,
        "工作流通知投递未成功；请先核对通道适配器回执与目标会话状态，避免重复发送通知。",
        retryable=True,
    ),
    error_entry(
        "WORKFLOW_NOTIFICATION_RESULT_UNRECOGNIZED", "state",
        RecoveryAction.MANUAL_REVIEW,
        "已调用通知发送端，但返回值无法确认投递。请按原去重键核对投递收据和目标渠道，核对前禁止重发。",
    ),
    error_entry(
        "WORKFLOW_NOTIFICATION_SPEC_INVALID", "contract",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "工作流通知步骤定义缺少必填字段或参数格式无效；请修正通知步骤规格后再执行。",
    ),
    error_entry(
        "WORKFLOW_NOTIFICATION_TARGET_FORBIDDEN", "permission",
        RecoveryAction.REQUEST_PERMISSION,
        "工作流通知目标不在当前所有者或已绑定通道允许范围内；请核对受管投递目标配置。",
    ),
    error_entry(
        "WORKFLOW_TOOL_EXECUTOR_UNAVAILABLE", "state",
        RecoveryAction.REPORT_BLOCKER,
        "当前工作流运行上下文未挂载受控工具执行器；请通过正式宿主工作流运行入口执行。",
    ),
    error_entry(
        "WORKFLOW_TOOL_PERMISSION_DENIED", "permission",
        RecoveryAction.REQUEST_PERMISSION,
        "工作流工具步骤请求的工具或范围未被当前运行策略允许；请收敛步骤工具白名单或由有权用户授权。",
    ),
    error_entry(
        "WORKFLOW_TOOL_SCHEMA_INVALID", "contract",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "工作流工具步骤传入的参数不符合目标工具的输入 Schema；请核对工具参数定义后修正。",
    ),
    error_entry(
        "WORKFLOW_TOOL_SPEC_INVALID", "contract",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "工作流工具步骤定义不合法或引用了未知工具名；请核对步骤规格与可用工具目录。",
    ),
    error_entry(
        'SPACE_MISMATCH', 'state', RecoveryAction.CHANGE_STRATEGY,
        '空间与原受理目标不符。用 business_space(action="spaces.get", params={"space_id":...}, request_id=...) 与 business_execution 的 background_agents.get 核对后修正，勿跨空间重投。',
    ),
    error_entry(
        "BUSINESS_ACCESS_DENIED", "permission",
        RecoveryAction.REQUEST_PERMISSION,
        "当前操作者对该业务动作或准确目标没有有效授权，本次未开始；核对原登录身份、目标与授权状态，请原操作者授权后再调用，不能改 owner_id 或借其它客户端绕过。"),
    error_entry(
        "SPACE_SCOPE_MISMATCH", "permission",
        RecoveryAction.REQUEST_PERMISSION,
        "操作者或目标不属于本次已授权业务范围，本次未开始；使用原会话查询当前空间及准确目标，核对授权后再调用，不扩大owner或空间范围。"),
    error_entry(
        'SPACE_NOT_FOUND', 'state', RecoveryAction.CHANGE_STRATEGY,
        '当前授权范围读不到目标。调 business_space(action="spaces.list", params={}, request_id=...) 核对可见 space_id，勿换身份或猜目标。',
    ),
    error_entry(
        'SPACE_NAME_CONFLICT', 'state', RecoveryAction.CHANGE_STRATEGY,
        '同范围已有此名称。调 business_space(action="spaces.list", params={}, request_id=...) 核对；确需新建才选新名称和新幂等键，勿覆盖原空间。',
    ),
    error_entry(
        "SPACE_ARCHIVED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "目标空间已归档，当前动作要求活动空间；先读原空间状态，选择活动空间，或由有权用户明确还原后再操作，不能自动还原绕过状态。"),
    error_entry(
        "BUSINESS_NOT_ENABLED", "configuration",
        RecoveryAction.CHANGE_STRATEGY,
        "当前宿主未启用业务空间能力；停止重试，请宿主核对原功能配置后重新发起，不改身份或绕到其它入口写入。"),
    error_entry(
        'BUSINESS_CONTEXT_UNAVAILABLE', 'runtime',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    *error_entries_with_hint(
        (
            'BUSINESS_EXECUTION_CONTEXT_REQUIRED',
            'BUSINESS_UI_ASSET_INVALID',
            'BUSINESS_UI_ASSET_MISSING',
        ),
        'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'BUSINESS_UI_ASSET_UNREADABLE', 'runtime',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    *error_entries_with_hint(
        (
            'BUSINESS_WORKFLOW_ACCESS_DENIED',
            'BUSINESS_WORKFLOW_RUN_ACCESS_DENIED',
        ),
        'permission',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    error_entry(
        'DECISION_CALL_FAILED', 'runtime',
        RecoveryAction.CHANGE_STRATEGY,
        '执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
    ),
    error_entry(
        'DECISION_CANCELLED', 'runtime',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'DECISION_CAPACITY_EXHAUSTED', 'resource',
        RecoveryAction.REPORT_BLOCKER,
        '触及配额或容量上限；请清理过期产物、缩小批次规模或向调用方上报资源限制。',
    ),
    error_entry(
        'DECISION_CONFIGURATION_INVALID', 'configuration',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'DECISION_INPUT_INVALID', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'DECISION_RESOURCE_BUSY', 'transient',
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        '相关资源或任务正在执行；请等待现有操作释放后再检查状态并决定是否继续。',
        retryable=True,
    ),
    error_entry(
        'DECISION_SEND_REFUSED', 'runtime',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'MONITOR_COMPOSITION_CONFLICTING_PINS', 'state',
        RecoveryAction.REQUEST_USER_INPUT,
        '需要当前用户本人输入或交互确认；请向用户说明所需信息并等待本人操作。',
    ),
    error_entry(
        'MONITOR_COMPOSITION_ID_CONFLICT', 'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'MONITOR_COMPOSITION_INVALID_PINS', 'validation',
        RecoveryAction.REQUEST_USER_INPUT,
        '需要当前用户本人输入或交互确认；请向用户说明所需信息并等待本人操作。',
    ),
    error_entry(
        'MONITOR_COMPOSITION_SCRIPT_PIN_UNAVAILABLE', 'execution',
        RecoveryAction.REQUEST_USER_INPUT,
        '需要当前用户本人输入或交互确认；请向用户说明所需信息并等待本人操作。',
    ),
    error_entry(
        'REVIEW_FEEDBACK_REQUIRED', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    *error_entries_with_hint(
        (
            'REVIEW_NOT_FOUND',
            'SCHEDULED_TASK_CANCELLED',
        ),
        'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    *error_entries_with_hint(
        ('SCHEDULED_TASK_ERROR', 'SCHEDULED_TASK_FAILED',),
        'orchestration', RecoveryAction.CHANGE_STRATEGY,
        '定时轮次失败或超时。调 schedule(action="history", job_id=...) 看错误与效果回执；结果未知时等本人在会话中决定后调 schedule(action="settle", job_id=..., decision=...)。改绑定资产前核对 allow_self_repair 或请本人批准。',
    ),
    error_entry(
        'SCHEDULED_TASK_INTERRUPTED', 'orchestration', RecoveryAction.MANUAL_REVIEW,
        '网关停止时本轮中断，勿自动补跑。先调 schedule(action="history", job_id=...)。后续轮次照常；沿原提醒等本人决定后调 schedule(action="settle", job_id=..., decision=...)，已发生用 done，未发生用 not_done，明确要求重做一次才用 redo。',
    ),
    error_entry(
        'SCHEDULED_TASK_TIMEOUT', 'network', RecoveryAction.CHANGE_STRATEGY,
        '定时轮次失败或超时。调 schedule(action="history", job_id=...) 看错误与效果回执；结果未知时等本人在会话中决定后调 schedule(action="settle", job_id=..., decision=...)。改绑定资产前核对 allow_self_repair 或请本人批准。',
    ),
    error_entry(
        'SCHEDULER_DEGRADED', 'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'SCHEDULER_WATCHDOG_STOP_IN_PROGRESS', 'state',
        RecoveryAction.REPORT_BLOCKER,
        '调度器正在停止这一轮。此次结清未执行，请等本轮结束后再查清理状态。',
    ),
    error_entry(
        'SCHEDULER_EVENT_KEY_INVALID', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'SCHEDULER_EVENT_KEY_MISSING', 'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'SCHEDULER_HISTORY_TRUNCATED', 'orchestration',
        RecoveryAction.RECOVER_FROM_CHECKPOINT,
        '检测到状态不完整或数据校验异常；请从检查点恢复或只读重建权威状态后核对，禁止盲目覆盖。',
    ),
    error_entry(
        'SCHEDULER_JOB_INVALID', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'SCHEDULER_SOURCE_MISSING', 'source',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'SCRIPT_CONFIGURATION_ERROR', 'configuration',
        RecoveryAction.CHANGE_STRATEGY,
        '执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
    ),
    error_entry(
        'SCRIPT_ENVIRONMENT_LIMIT', 'resource',
        RecoveryAction.REPORT_BLOCKER,
        '触及配额或容量上限；请清理过期产物、缩小批次规模或向调用方上报资源限制。',
    ),
    error_entry(
        'SCRIPT_EXIT_NONZERO', 'execution', RecoveryAction.MANUAL_REVIEW,
        '脚本退出异常或超时。查看 exit_code、stderr_tail、effect_outcome，用 scripts(action="view", script_id=...) 看代码。外部写入或效果未知时先核实，勿盲目重跑。改脚本须有修改授权。',
    ),
    *error_entries_with_hint(
        (
            'SCRIPT_INPUT_PROTOCOL_INVALID',
            'SCRIPT_INPUT_PROTOCOL_REQUIRED',
            'SCRIPT_MAIN_REQUIRED',
        ),
        'execution',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'SCRIPT_INVALID_JSON', 'execution',
        RecoveryAction.CHANGE_STRATEGY,
        '修正脚本，让 stdout 只输出一个 JSON 对象，日志写到 stderr。再次运行前先核对原脚本可能已产生的副作用。',
    ),
    error_entry(
        'SCRIPT_OUTPUT_LIMIT', 'execution', RecoveryAction.CHANGE_STRATEGY,
        '脚本输出超限。先查 stdout、stderr 摘要和外部效果，勿直接重跑。经原修改授权精简日志，stdout 只留约定的 JSON 对象；工作流交付的大文件写入 MY_AGENT_RUN_OUT。',
    ),
    error_entry(
        'SCRIPT_RESULT_UNAVAILABLE', 'execution', RecoveryAction.MANUAL_REVIEW,
        '任务已结束但缺少可核验的脚本结果。调 business_activity(action="tool_calls.list", params={"filter":{"task_id":...}}, request_id=...) 核对 scripts 运行回执，再只读核实外部效果；仍未知时告知本人，勿重跑。',
    ),
    error_entry(
        'SCRIPT_RUN_OUT_HARVEST_FAILED', 'execution',
        RecoveryAction.CHANGE_STRATEGY,
        '执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
    ),
    error_entry(
        'SCRIPT_RUN_OUT_LIMIT_EXCEEDED', 'resource',
        RecoveryAction.REPORT_BLOCKER,
        '触及配额或容量上限；请清理过期产物、缩小批次规模或向调用方上报资源限制。',
    ),
    error_entry(
        'SCRIPT_RUN_OUT_LINK_REJECTED', 'execution',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'SCRIPT_RUN_OUT_QUOTA_EXCEEDED', 'resource',
        RecoveryAction.REPORT_BLOCKER,
        '触及配额或容量上限；请清理过期产物、缩小批次规模或向调用方上报资源限制。',
    ),
    error_entry(
        'SCRIPT_TASK_FAILED', 'execution', RecoveryAction.MANUAL_REVIEW,
        '承载脚本的业务任务已失败或取消。调 business_execution(action="tasks.get", params={"task_id":...}, request_id=...) 核对任务与实际脚本回执；外部效果未确认前勿重跑。',
    ),
    error_entry(
        'SCRIPT_TIMEOUT', 'network', RecoveryAction.MANUAL_REVIEW,
        '脚本退出异常或超时。查看 exit_code、stderr_tail、effect_outcome，用 scripts(action="view", script_id=...) 看代码。外部写入或效果未知时先核实，勿盲目重跑。改脚本须有修改授权。',
    ),
    error_entry(
        'SPACE_UNAVAILABLE', 'runtime',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    *error_entries_with_hint(
        (
            'STEP_EXECUTION_ERROR',
            'STEP_FAILED',
            'SUBSCRIPTION_CURSOR_COMMIT_FAILED',
        ),
        'runtime',
        RecoveryAction.CHANGE_STRATEGY,
        '执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
    ),
    error_entry(
        'SUBSCRIPTION_NOT_ACTIVE', 'runtime',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'SUBSCRIPTION_NOT_FOUND', 'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'SUBSCRIPTION_REMOVED', 'runtime',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'SUBSCRIPTION_SCAN_FAILED', 'runtime',
        RecoveryAction.CHANGE_STRATEGY,
        '执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
    ),
    error_entry(
        'WORKFLOW_AGENT_ACTOR_REQUIRED', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'WORKFLOW_AGENT_COMPLETION_HOST_ONLY', 'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'WORKFLOW_AGENT_COMPLETION_IDENTITY_MISMATCH', 'authorization',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    error_entry(
        'WORKFLOW_AGENT_COMPLETION_INVALID', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'WORKFLOW_AGENT_COMPLETION_UNRESOLVED', 'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'WORKFLOW_AGENT_CONFIG_INVALID', 'configuration',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'WORKFLOW_AGENT_CONTEXT_REQUIRED', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'WORKFLOW_AGENT_DISPATCH_CONTEXT_MISMATCH', 'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'WORKFLOW_AGENT_DISPATCH_IDENTITY_MISMATCH', 'authorization',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    error_entry(
        'WORKFLOW_AGENT_EXECUTOR_UNAVAILABLE', 'execution',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'WORKFLOW_AGENT_FAILED', 'orchestration',
        RecoveryAction.CHANGE_STRATEGY,
        '执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
    ),
    error_entry(
        'WORKFLOW_AGENT_OUTPUT_INVALID', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'WORKFLOW_AGENT_OWNER_MISMATCH', 'state',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    error_entry(
        'WORKFLOW_AGENT_SUBMISSION_INVALID', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    *error_entries_with_hint(
        (
            'WORKFLOW_AGENT_SUBMISSION_KEY_MISMATCH',
            'WORKFLOW_ALREADY_EXISTS',
        ),
        'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'WORKFLOW_ARTIFACT_ATTEMPT_NOT_FOUND', 'artifact',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'WORKFLOW_ARTIFACT_BATCH_READ_BUDGET', 'resource',
        RecoveryAction.REPORT_BLOCKER,
        '触及配额或容量上限；请清理过期产物、缩小批次规模或向调用方上报资源限制。',
    ),
    error_entry(
        'WORKFLOW_ARTIFACT_BATCH_SOURCE_INVALID', 'artifact',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'WORKFLOW_ARTIFACT_CONTENT_PATH_REJECTED', 'path',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'WORKFLOW_ARTIFACT_CONTEXT_UNREADABLE', 'artifact',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    *error_entries_with_hint(
        (
            'WORKFLOW_ARTIFACT_ID_INVALID',
            'WORKFLOW_ARTIFACT_MANIFEST_INVALID',
        ),
        'artifact',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'WORKFLOW_ARTIFACT_MANIFEST_READ_BUDGET', 'resource',
        RecoveryAction.REPORT_BLOCKER,
        '触及配额或容量上限；请清理过期产物、缩小批次规模或向调用方上报资源限制。',
    ),
    error_entry(
        'WORKFLOW_ARTIFACT_NOT_FORMAL', 'artifact',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'WORKFLOW_ARTIFACT_NOT_FOUND', 'artifact',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'WORKFLOW_ARTIFACT_NOT_IN_MANIFEST', 'artifact',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    *error_entries_with_hint(
        (
            'WORKFLOW_ARTIFACT_OUTPUT_ROOT_MISMATCH',
            'WORKFLOW_ARTIFACT_OWNER_RUN_MISMATCH',
        ),
        'artifact',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'WORKFLOW_ARTIFACT_PATH_INVALID', 'path',
        RecoveryAction.FIX_PATH_WITHIN_ALLOWED_ROOTS,
        '路径范围校验未通过；操作未执行或已安全中止，请修正为允许写根内的规范路径后重新调用。',
    ),
    error_entry(
        'WORKFLOW_ARTIFACT_PUBLICATION_PENDING', 'artifact',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'WORKFLOW_ARTIFACT_RUN_LOCATOR_CONFLICT', 'artifact',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'WORKFLOW_ARTIFACT_RUN_LOCATOR_INVALID', 'artifact',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'WORKFLOW_ARTIFACT_RUN_LOCATOR_UNAVAILABLE', 'artifact',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'WORKFLOW_ARTIFACT_RUN_NOT_FOUND', 'artifact',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'WORKFLOW_ARTIFACT_SIZE_LIMIT', 'artifact',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'WORKFLOW_ARTIFACT_SOURCE_READ_BUDGET', 'resource',
        RecoveryAction.REPORT_BLOCKER,
        '触及配额或容量上限；请清理过期产物、缩小批次规模或向调用方上报资源限制。',
    ),
    error_entry(
        'WORKFLOW_ARTIFACT_SOURCE_UNREADABLE', 'artifact',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'WORKFLOW_ARTIFACT_STEP_INVALID', 'artifact',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'WORKFLOW_ARTIFACT_STEP_NOT_SUCCEEDED', 'artifact',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'WORKFLOW_ARTIFACT_STEP_READ_BUDGET', 'resource',
        RecoveryAction.REPORT_BLOCKER,
        '触及配额或容量上限；请清理过期产物、缩小批次规模或向调用方上报资源限制。',
    ),
    error_entry(
        'WORKFLOW_ARTIFACT_TASK_SCOPE_MISMATCH', 'artifact',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    error_entry(
        'WORKFLOW_ARTIFACT_TASK_SOURCE_UNAVAILABLE', 'artifact',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'WORKFLOW_ARTIFACT_TASK_SOURCE_UNREADABLE', 'artifact',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'WORKFLOW_ARTIFACT_THREAD_OWNER_MISMATCH', 'artifact',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    error_entry(
        'WORKFLOW_ARTIFACT_THREAD_SOURCE_UNREADABLE', 'artifact',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'WORKFLOW_BUSINESS_AUTHORIZATION_UNAVAILABLE', 'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'WORKFLOW_BUSINESS_HOST_UNAVAILABLE', 'state',
        RecoveryAction.CHANGE_STRATEGY,
        '当前会话未接入业务空间宿主；请改用不带点号的宿主本地 workflows 动作，或调用 self_map(section="business") 核实业务空间状态，勿重复尝试点号业务动作。',
    ),
    error_entry(
        'WORKFLOW_BUSINESS_EFFECT_INVALID', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'WORKFLOW_BUSINESS_ENGINE_UNAVAILABLE', 'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'WORKFLOW_BUSINESS_RECYCLE_REQUIRED', 'validation',
        RecoveryAction.RECOVER_FROM_CHECKPOINT,
        '检测到状态不完整或数据校验异常；请从检查点恢复或只读重建权威状态后核对，禁止盲目覆盖。',
    ),
    error_entry(
        'WORKFLOW_CANCELLED', 'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    *error_entries_with_hint(
        (
            'WORKFLOW_CLEANUP_BLOCKED',
            'WORKFLOW_COMPLETION_LOCK_FRAME_CLOSED',
        ),
        'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'WORKFLOW_COMPLETION_LOCK_FRAME_MISSING', 'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'WORKFLOW_COMPLETION_SNAPSHOT_ID_MISMATCH', 'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'WORKFLOW_COMPLETION_SNAPSHOT_SOURCE_INVALID', 'source',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'WORKFLOW_COMPLETION_SNAPSHOT_SOURCE_MISMATCH', 'source',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'WORKFLOW_CONCURRENCY_CLAIM_BUSY', 'transient',
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        '相关资源或任务正在执行；请等待现有操作释放后再检查状态并决定是否继续。',
        retryable=True,
    ),
    error_entry(
        'WORKFLOW_CONCURRENCY_CLAIM_MISMATCH', 'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'WORKFLOW_CONCURRENCY_RELEASE_UNCONFIRMED', 'orchestration',
        RecoveryAction.MANUAL_REVIEW,
        '操作或状态结果尚未确认；请先只读查询权威状态或回执核实实际结果，严禁直接原样重试。',
    ),
    error_entry(
        'WORKFLOW_CONTEXT_MISMATCH', 'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'WORKFLOW_CONTEXT_ORIGIN_INVALID', 'source',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'WORKFLOW_EXECUTION_LOCK_HELD', 'transient',
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        '相关资源或任务正在执行；请等待现有操作释放后再检查状态并决定是否继续。',
        retryable=True,
    ),
    error_entry(
        'WORKFLOW_EXECUTION_REENTRANT', 'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    *error_entries_with_hint(
        (
            'WORKFLOW_FAILURE_NOTIFICATION_ERROR',
        ),
        'orchestration',
        RecoveryAction.CHANGE_STRATEGY,
        '执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
    ),
    error_entry(
        'WORKFLOW_FAILED', 'orchestration', RecoveryAction.MANUAL_REVIEW,
        '先调 workflows(action="inspect_run", workflow_run_id=...) 查看断点、步骤效果和恢复选项。效果未知时勿续跑或重跑，待本人裁决；确定失败才按断点 resume，改定义须有修改授权。',
    ),
    error_entry(
        'WORKFLOW_GOVERNANCE_UNAVAILABLE', 'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'WORKFLOW_HEALTH_READ_FAILED', 'orchestration',
        RecoveryAction.CHANGE_STRATEGY,
        '执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
    ),
    error_entry(
        'WORKFLOW_HOST_FIELDS_FORBIDDEN', 'permission',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    error_entry(
        'WORKFLOW_INDEPENDENT_REVIEWS_REQUIRED', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'WORKFLOW_INDEX_UNREADABLE', 'persistence',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'WORKFLOW_LEGACY_OUTPUT_CONTRACT_UNVERIFIED', 'contract',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'WORKFLOW_MAINTENANCE_INVALID', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'WORKFLOW_MAINTENANCE_PENDING', 'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    *error_entries_with_hint(
        (
            'WORKFLOW_MAINTENANCE_UNAVAILABLE',
            'WORKFLOW_NOTIFICATION_CHANNEL_UNAVAILABLE',
        ),
        'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'WORKFLOW_NOTIFICATION_NO_CHANNEL', 'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    *error_entries_with_hint(
        (
            'WORKFLOW_NOT_ACTIVE',
            'WORKFLOW_OWNER_OR_COMPLETION_LINK_MISMATCH',
            'WORKFLOW_OWNER_OR_REFERENCE_MISMATCH',
            'WORKFLOW_PAUSED',
        ),
        'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'WORKFLOW_READ_ONLY', 'permission',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    error_entry(
        'WORKFLOW_RECONCILIATION_CONFLICT', 'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'WORKFLOW_RECYCLED', 'state', RecoveryAction.REQUEST_USER_INPUT,
        '工作流已回收，本次未执行。先调 workflows(action="workflows.get", workflow_ref=...) 核对所属范围；本人确认恢复及范围后用 workflows.restore，读回仍停用时再按批准启用。恢复时携 scope、当前 expected_revision 和 idempotency_key。勿直接 toggle。',
    ),
    error_entry(
        'WORKFLOW_REFERENCED_OR_COVERAGE_UNKNOWN', 'orchestration',
        RecoveryAction.MANUAL_REVIEW,
        '操作或状态结果尚未确认；请先只读查询权威状态或回执核实实际结果，严禁直接原样重试。',
    ),
    error_entry(
        'WORKFLOW_REFERENCE_BLOCKERS_TRUNCATED', 'orchestration',
        RecoveryAction.RECOVER_FROM_CHECKPOINT,
        '检测到状态不完整或数据校验异常；请从检查点恢复或只读重建权威状态后核对，禁止盲目覆盖。',
    ),
    *error_entries_with_hint(
        (
            'WORKFLOW_REFERENCE_CURSOR_CAPACITY',
            'WORKFLOW_REFERENCE_DEFINITION_UNREADABLE',
        ),
        'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'WORKFLOW_REFERENCE_DISCOVERY_INCOMPLETE', 'orchestration',
        RecoveryAction.RECOVER_FROM_CHECKPOINT,
        '检测到状态不完整或数据校验异常；请从检查点恢复或只读重建权威状态后核对，禁止盲目覆盖。',
    ),
    error_entry(
        'WORKFLOW_REFERENCE_DISCOVERY_LIMIT_INVALID', 'resource',
        RecoveryAction.REPORT_BLOCKER,
        '触及配额或容量上限；请清理过期产物、缩小批次规模或向调用方上报资源限制。',
    ),
    error_entry(
        'WORKFLOW_REFERENCE_INDEX_MISSING', 'persistence',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'WORKFLOW_REFERENCE_INDEX_SCHEMA_INVALID', 'persistence',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'WORKFLOW_REFERENCE_INDEX_STALE', 'persistence',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'WORKFLOW_REFERENCE_MISMATCH', 'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'WORKFLOW_REFERENCE_PAGE_INCOMPLETE', 'orchestration',
        RecoveryAction.RECOVER_FROM_CHECKPOINT,
        '检测到状态不完整或数据校验异常；请从检查点恢复或只读重建权威状态后核对，禁止盲目覆盖。',
    ),
    *error_entries_with_hint(
        (
            'WORKFLOW_REFERENCE_PUBLICATION_PENDING',
            'WORKFLOW_REPLAN_REQUIRES_UNGATED_STATELESS_ANALYSIS',
        ),
        'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'WORKFLOW_REVIEW_AUTHORIZER_RUN_MISMATCH', 'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'WORKFLOW_REVIEW_AUTHORIZER_SCOPE_INVALID', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'WORKFLOW_REVIEW_AUTHOR_UNAVAILABLE', 'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'WORKFLOW_REVIEW_NOT_CURRENT_OR_INDEPENDENT', 'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'WORKFLOW_REVIEW_POLICY_INVALID', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'WORKFLOW_REVIEW_RECEIPT_INVALID', 'evidence',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    *error_entries_with_hint(
        (
            'WORKFLOW_REWORK_POLICY_INVALID',
            'WORKFLOW_REWORK_STATE_INVALID',
        ),
        'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'WORKFLOW_RUN_BINDING_IMMUTABLE', 'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'WORKFLOW_RUN_REVISION_CONFLICT', 'state', RecoveryAction.CHANGE_STRATEGY,
        '运行记录已变更。先调 workflows(action="inspect_run", workflow_run_id=...) 核对步骤，仍需原操作时用读到的 revision 填 expected_revision。',
    ),
    error_entry(
        'WORKFLOW_RUN_SCAN_FAILED', 'orchestration',
        RecoveryAction.CHANGE_STRATEGY,
        '执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
    ),
    error_entry(
        'WORKFLOW_RUN_TERMINAL', 'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'WORKFLOW_RUN_UNREADABLE', 'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'WORKFLOW_RUN_WINDOW_TRUNCATED', 'orchestration',
        RecoveryAction.RECOVER_FROM_CHECKPOINT,
        '检测到状态不完整或数据校验异常；请从检查点恢复或只读重建权威状态后核对，禁止盲目覆盖。',
    ),
    *error_entries_with_hint(
        (
            'WORKFLOW_SPACE_MISMATCH',
            'WORKFLOW_TEMPLATE_DIGEST_MISMATCH',
        ),
        'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'WORKFLOW_TEMPLATE_INVALID', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'WORKFLOW_TEMPLATE_RESERVED_FIELD', 'contract',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'WORKFLOW_TEMPLATE_SOURCE_HOST_ONLY', 'source',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'WORKFLOW_TEMPLATE_SOURCE_MISMATCH', 'source',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'WORKFLOW_TEMPLATE_TARGET_EXISTS', 'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'WORKFLOW_TEMPLATE_TARGET_IS_SOURCE', 'source',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'WORKFLOW_TEMPLATE_TOO_LARGE', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    *error_entries_with_hint(
        (
            'WORKFLOW_TERMINAL_PUBLICATION_MISMATCH',
            'WORKFLOW_TERMINAL_PUBLICATION_ONLY',
        ),
        'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'WORKFLOW_TOOL_EXECUTION_FAILED', 'orchestration',
        RecoveryAction.CHANGE_STRATEGY,
        '执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
    ),
    error_entry(
        'WORKFLOW_UNASSIGNED', 'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        "SCHEDULER_LEASE_ACTIVE", "state",
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        "原定时运行租约仍有效，未结算其能力请求；等待准确 lease 终结并复读持久执行事实，不能按时间猜测僵尸。",
    ),
    error_entry(
        'SCHEDULER_OUTPUT_STALLED', 'business', RecoveryAction.MANUAL_REVIEW,
        '轮次停滞或产物过期。调 schedule(action="history", job_id=...) 查 postcheck_checks 和补跑回执。确认无外部效果时系统至多补跑一次；效果未知时等本人裁决。连续停滞可请本人决定是否暂停。',
    ),
    error_entry(
        'SCHEDULER_POSTCHECK_FAILED', 'business', RecoveryAction.CHANGE_STRATEGY,
        '产物未通过断言。调 schedule(action="history", job_id=...) 查 postcheck_checks，核实外部效果再处理。要改绑定资产，先报方案等本人批准，除非引用它的监控均已开启 allow_self_repair。',
    ),
    error_entry(
        "INVESTIGATION_READ_ONLY_REJECTED", "permission",
        RecoveryAction.CHANGE_STRATEGY,
        "调查只允许已确认的只读操作，工具未执行。请在独立的用户授权回合处理修复提案。",
    ),
    error_entry(
        'SCHEDULER_POSTCHECK_UNAVAILABLE', 'storage', RecoveryAction.MANUAL_REVIEW,
        '路径不可读、越界或超限，本轮产物未能核验。先调 schedule(action="history", job_id=...) 查 postcheck_checks；有待裁决轮次时等本人在会话中决定后调 schedule(action="settle", job_id=..., decision=...)，勿自动重跑。',
    ),
    error_entry(
        "SCRIPT_CREDENTIAL_ARTIFACT_BLOCKED", "permission",
        RecoveryAction.CHANGE_STRATEGY,
        "携卡运行的脚本在 run_out 产出了隐藏项、符号链接、二进制、会话或调试类受限产物，归档已被阻断；修改脚本仅写出已净化的 UTF-8 纯业务文本结果，不输出凭据、会话或二进制文件。",
    ),
    error_entry(
        "SCHEDULER_BACKGROUND_TARGET_RETIRED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "目标正在退役或已退役，未写入调度；请选择原 owner 下明确可用的背景目标再提交。",
    ),
    error_entry(
        "SCHEDULER_BACKGROUND_TARGET_UNVERIFIED", "permission",
        RecoveryAction.MANUAL_REVIEW,
        "计划的后台目标无法核验，未写入调度；按原 owner 与 thread_id 核对目标身份后重试。",
    ),
    error_entry(
        "SCHEDULER_CLAIM_CLOCK_READ_FAILED", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "调度续租时钟不可读，本次操作未开始；核对原 owner 的时钟文件及 sqlite_error，再查询对应租期。",
    ),
    error_entry(
        "WORKFLOW_DEADLINE_EXCEEDED", "execution",
        RecoveryAction.MANUAL_REVIEW,
        "原工作流达到执行期限；先核对同一运行的已完成步骤、效果记录及退出证明，再恢复未完成部分。",
    ),
    error_entry(
        "WORKFLOW_EFFECT_CLEANUP_PENDING", "execution",
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        "原工作流尝试的退出或效果仍待清理；查询同一运行及 attempt 的真实状态，等待收敛后再下一步。",
    ),
    error_entry(
        "BUSINESS_ACTION_FAILED", "business",
        RecoveryAction.MANUAL_REVIEW,
        "业务动作未给出精确成功凭据。按原操作编号、结构化详情和效果记录核验，再继续未完成的动作。",
    ),
    error_entry(
        "WORKFLOW_EFFECT_CLEANUP_EVIDENCE_CAPACITY", "resource",
        RecoveryAction.MANUAL_REVIEW,
        "清理证据记录容量达到上限，当前回执尚未保存。保留原清理义务，核对原工作流、步骤和效果预约编号。",
    ),
    error_entry(
        "WORKFLOW_RUN_INDEX_GENERATION_CHANGED", "state",
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        "索引候选与已发表运行快照版本不一致，本页覆盖不全。等待运行索引发布后重读原状态页。",
    ),
    error_entry(
        "WORKFLOW_RUN_INDEX_UNAVAILABLE", "storage",
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        "原工作流运行索引无法读取，未取得完整状态页。核对原索引维护后刷新同一工作流。",
    ),
    error_entry(
        "WORKFLOW_RUN_SNAPSHOT_READ_BUDGET", "resource",
        RecoveryAction.CHANGE_STRATEGY,
        "已发表运行快照超出单次读取预算。按原运行和步骤定位读取所需状态，保留本页覆盖缺口。",
    ),
    error_entry(
        "WORKFLOW_RUN_SNAPSHOT_UNAVAILABLE", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "工作流运行快照无法核验。核对原 run_id 和返回的 error_type，再读同一状态页。",
    ),

    # 生产入口已发射并有独立恢复动作的错误。
    error_entry(
        "EVENT_SOURCE_BACKPRESSURE", "resource",
        RecoveryAction.RETRY_AFTER_BACKOFF,
        "待处理队列或去重回执已满，发生背压的 owner 这一段未登记或排入新事件。"
                      "保留原请求的 message_id、ingress_id、正文及已有的 source_owner_cursor，有界退避重投。"
                      "已受理或达到重投上限时停止重投，按原编号核对回执。",
        retryable=True,
    ),
    error_entry(
        "EVENT_SOURCE_INDEX_EPOCH_CHANGED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "事件来源索引已换代；从同一授权范围重新建立快照与游标后读取。",
    ),
    error_entry(
        "EVENT_SOURCE_INDEX_EPOCH_UNKNOWN", "state",
        RecoveryAction.REPORT_BLOCKER,
        "无法核验事件来源索引的代次；核查原事件源索引和宿主状态，再读取原范围。",
    ),
    error_entry(
        "EVENT_SOURCE_TIMESTAMP_INVALID", "validation",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "事件时间无法验证；按原事件 schema 修正时间和必要单位后再提交。",
    ),
    error_entry(
        "FROZEN_SCRIPT_BLOB_MISSING", "source",
        RecoveryAction.REPORT_BLOCKER,
        "审核引用的冻结脚本正文缺失；核对原脚本版本与审核材料，重新生成有完整证据的预览。",
    ),
    error_entry(
        "FROZEN_SCRIPT_HASH_MISMATCH", "state",
        RecoveryAction.MANUAL_REVIEW,
        "冻结脚本正文与审核绑定摘要不符；保留原候选并核对版本和审核记录。",
    ),
    error_entry(
        "FROZEN_SCRIPT_HASH_MISSING", "contract",
        RecoveryAction.REPORT_BLOCKER,
        "原审核缺少冻结脚本的摘要；在可信来源重新生成完整审核材料。",
    ),
    error_entry(
        "INVALID_ALERT_TIME", "validation",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "告警观测时间参数无效；按原 schema 修正时间范围或时区后查询。",
    ),
    error_entry(
        "INVALID_ASSET_ID", "validation",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "资产标识格式不合法；先在授权范围列出准确 asset_id，再发起原查询。",
    ),
    error_entry(
        "INVALID_ASSET_KIND", "validation",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "当前入口不支持给定资产类型；按该动作的 schema 使用准确 asset_kind。",
    ),
    error_entry(
        "INVALID_INPUTS", "validation",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "资产执行 inputs 缺失或类型不符；先查看已绑定版本的输入 schema，修正字段后提交。",
    ),
    error_entry(
        "INVALID_RULE_ID", "validation",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "规则标识格式无效；在授权范围列出当前规则，选取准确 rule_id。",
    ),
    error_entry(
        "REVIEW_BINDING_UNPROVEN", "state",
        RecoveryAction.REPORT_BLOCKER,
        "审核与原运行或候选版本的绑定尚未证明；核对同一原候选和受信审核记录。",
    ),
    error_entry(
        "REVIEW_CANDIDATE_CHANGED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "审核候选在核验期变化；从新版本生成审核材料并重新审核。",
    ),
    error_entry(
        "REVIEW_CANDIDATE_SCOPE_MISMATCH", "permission",
        RecoveryAction.REPORT_BLOCKER,
        "审核候选不在当前授权范围；核对原 owner、运行和候选版本。",
    ),
    error_entry(
        "REVIEW_MATERIAL_CHANGED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "审核材料已变化，旧分页状态失效；重新读取当前候选材料并使用新游标。",
    ),
    error_entry(
        "REVIEW_MATERIAL_CURSOR_INVALID", "validation",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "审核材料游标无效；从当前审核标识重新取首屏并使用返回的游标。",
    ),
    error_entry(
        "REVIEW_MATERIAL_OFFSET_INVALID", "validation",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "审核材料分页偏移不在当前材料范围；刷新材料范围后按接口修正偏移。",
    ),
    error_entry(
        "REVIEW_MATERIAL_PAGE_BUDGET_TOO_SMALL", "resource",
        RecoveryAction.CHANGE_STRATEGY,
        "审核材料页预算低于可返回记录需要的大小；调整该次页预算后继续读取原材料。",
    ),
    error_entry(
        "REVIEW_PENDING_BINDING_UNPROVEN", "state",
        RecoveryAction.MANUAL_REVIEW,
        "审核材料无法绑定到原待决步骤；核对当前走查记录和冻结候选，按原步骤重建审核材料。",
    ),
    error_entry(
        "REVIEW_RECEIPT_CONFLICT", "state",
        RecoveryAction.MANUAL_REVIEW,
        "审核回执与原候选结果冲突；核对先前审核回执、实际候选版本及原处理记录。",
    ),
    error_entry(
        "REVIEW_RECEIPT_IDENTITY_MISMATCH", "permission",
        RecoveryAction.REPORT_BLOCKER,
        "审核回执身份与本次执行不符；从原 owner、原步骤和审核代次重读准确回执。",
    ),
    error_entry(
        "REVIEW_REQUIRED", "permission",
        RecoveryAction.REQUEST_APPROVAL,
        "当前动作依赖原独立审核；提交候选与准确证据后等待审核结果。",
    ),
    error_entry(
        "REVIEW_STEP_DEFINITION_MISSING", "contract",
        RecoveryAction.REPORT_BLOCKER,
        "当前工作流缺少待审步骤定义；检查原工作流版本与审核绑定并重新生成审核上下文。",
    ),
    error_entry(
        "RULE_NOT_FOUND", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "当前授权范围没有目标规则；在原资产范围重新列出规则并确认 rule_id。",
    ),
    error_entry(
        "SCHEDULER_ARCHIVE_SEGMENT_CONFLICT", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "调度历史归档分片与现行记录冲突；核对原分片、游标和覆盖区间。",
    ),
    error_entry(
        "SCHEDULER_ARCHIVE_SLICE_FAILED", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "调度历史归档切片未完成；按原游标核对归档结果，再恢复未提交区间。",
    ),
    error_entry(
        "SCHEDULER_ARCHIVE_SOURCE_CHANGED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "调度历史归档来源变化；从现行源代次重新读取覆盖和原游标。",
    ),
    error_entry(
        "SCHEDULER_ARCHIVE_SOURCE_UNREADABLE", "storage",
        RecoveryAction.REPORT_BLOCKER,
        "调度历史归档来源不可读；核对原历史记录和归档权限后继续。",
    ),
    error_entry(
        "SCHEDULER_BUSINESS_OWNER_MISMATCH", "permission",
        RecoveryAction.REPORT_BLOCKER,
        "调度执行主体与业务来源 owner 不符；核对原调度记录及资产授权后处理。",
    ),
    error_entry(
        "SCHEDULER_BUSINESS_RUN_UNCLAIMED", "state",
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        "调度运行尚未获得当前执行认领；核对原运行状态，由调度宿主完成认领。",
    ),
    error_entry(
        "SCHEDULER_BUSINESS_SOURCE_CONFLICT", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "调度请求与已绑定业务来源不一致；从准确调度记录重读来源，不补造归属。",
    ),
    error_entry(
        "SCHEDULER_BUSINESS_SOURCE_INVALID", "contract",
        RecoveryAction.REPORT_BLOCKER,
        "调度业务来源缺少可信字段或类型不符；由原调度宿主修复来源绑定并核对原运行。",
    ),
    error_entry(
        "SCHEDULER_PHASE_FAILED", "execution",
        RecoveryAction.MANUAL_REVIEW,
        "调度执行阶段失败；查看该次运行及阶段回执，确认副作用后按原定义恢复。",
    ),
    error_entry(
        "WORKFLOW_BUSINESS_EFFECT_SCOPE_REQUIRED", "permission",
        RecoveryAction.REQUEST_PERMISSION,
        "当前工作流缺少业务副作用的执行范围；查看原动作所需许可，由授权主体确认准确范围。",
    ),
    error_entry(
        "WORKFLOW_SCHEMA_INVALID", "validation",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "工作流定义未通过原 schema；根据错误字段修复定义，验证后再保存。",
    ),
    error_entry(
        "WORKFLOW_TEMPLATE_DEFINITION_INVALID", "contract",
        RecoveryAction.REPAIR_AGAINST_CONTRACT_FINDINGS,
        "模板定义不满足当前工作流合同；核对原来源和字段诊断，修正定义后再验证。",
    ),
    error_entry(
        "WORKFLOW_TEMPLATE_SAVE_ONLY", "permission",
        RecoveryAction.CHANGE_STRATEGY,
        "这个模板入口只支持保存工作流定义；先保存和验证，用原工作流执行入口按授权启动。",
    ),
    error_entry(
        "WORKFLOW_TEMPLATE_SOURCE_UNAVAILABLE", "source",
        RecoveryAction.REPORT_BLOCKER,
        "工作流模板的原来源不可读取或版本不可核验；核对原来源引用和当前 owner。",
    ),
)
