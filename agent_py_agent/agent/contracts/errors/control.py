"""会话、Gateway、代理运行、任务控制和恢复回执。"""

from ..recovery_actions import RecoveryAction
from .models import ErrorContract, RecoveryBlockReason, error_entries_with_hint, error_entry

CONTRACTS: tuple[ErrorContract, ...] = (
    *error_entries_with_hint(
        ("COMMAND_REMOVED", "BACKGROUND_THREAD_RETIRED", "BACKGROUND_APPROVAL_VIEW_REMOVED",
         "REMOTE_PUSH_SUBSCRIPTION_REMOVED"),
        "state", RecoveryAction.CHANGE_STRATEGY,
        "原入口已移除，不要重发旧命令。请在普通会话中说明当前任务；旧审批与订阅不自动转移。",
    ),
    error_entry(
        "RECEIPT_INDEX_CAPACITY", "storage",
        RecoveryAction.WAIT_FOR_LOCAL_PROGRESS,
        "控制回执的到期索引已到上限，本轮改为直接核对原回执。原回执不受影响，等待网关下一轮清理，无须重发。",
    ),
    error_entry(
        "RECEIPT_INDEX_GENERATION_CHANGED", "storage",
        RecoveryAction.WAIT_FOR_LOCAL_PROGRESS,
        "控制回执的到期索引属于另一代目录，已忽略并重建。原回执不受影响，无须处理。",
    ),
    error_entry(
        "RECEIPT_INDEX_INCOMPLETE_BLOCK", "storage",
        RecoveryAction.WAIT_FOR_LOCAL_PROGRESS,
        "控制回执的到期索引末尾有一段没写完整，已丢弃这一段并按原回执重建。原回执不受影响，无须处理。",
    ),
    error_entry(
        "STOP_OBLIGATION_SCHEMA_INVALID", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "一条停止登记的内容读不懂，已原样保留并跳过，其它停止照常收尾。按日志里的文件名核对这一条。",
    ),
    error_entry(
        "STOP_QUIET_CALENDAR_CAPACITY", "storage",
        RecoveryAction.WAIT_FOR_LOCAL_PROGRESS,
        "停止登记的复查日程已到上限，超出的部分照旧每轮核对，不会漏停。",
    ),
    error_entry(
        "STOP_QUIET_CHECKSUM_MISMATCH", "storage",
        RecoveryAction.WAIT_FOR_LOCAL_PROGRESS,
        "停止登记的复查日程校验不符，已丢弃这一片并按原登记重建。停止本身不受影响。",
    ),
    error_entry(
        "STOP_QUIET_RECORD_INVALID", "storage",
        RecoveryAction.WAIT_FOR_LOCAL_PROGRESS,
        "停止登记的复查日程有一条不合法，已丢弃并按原登记重建。停止本身不受影响。",
    ),
    error_entry(
        "STOP_QUIET_SCHEMA_MISMATCH", "storage",
        RecoveryAction.WAIT_FOR_LOCAL_PROGRESS,
        "停止登记的复查日程来自另一个版本，已丢弃并按原登记重建。停止本身不受影响。",
    ),
    error_entry(
        "TOOL_RETIRED", "state", RecoveryAction.CHOOSE_REGISTERED_TOOL,
        "原工具或宿主动作已移除，未执行。请在普通会话查询当前授权的工具，不要尝试旧别名。",
    ),
    error_entry(
        "SCHEDULER_SPACE_RETIRED", "state", RecoveryAction.CHANGE_STRATEGY,
        "计划引用已退役的空间，不能沿用原执行范围。请确认是否在普通会话重新建立计划，或保留停用。",
    ),
    *error_entries_with_hint(
        ("REQUEST_SPACE_RETIRED", "BUSINESS_SCOPE_RETIRED"), "permission", RecoveryAction.CHANGE_STRATEGY,
        "原请求范围已退役，不可去掉范围自动执行。先核实原回执；需要继续时请用户在普通会话重新授权。",
    ),
    error_entry(
        "BUSINESS_RETIREMENT_EFFECT_UNKNOWN", "state", RecoveryAction.MANUAL_REVIEW,
        "旧任务的实际效果尚未确认。先核对原任务和外部回执，确认是否已生效前禁止重放。",
    ),
    *error_entries_with_hint(
        ("BUSINESS_RETIREMENT_OWNER_MISMATCH", "BUSINESS_RETIREMENT_TASK_ID_MISMATCH"),
        "permission", RecoveryAction.REPORT_BLOCKER,
        "旧任务与原归属或编号不符。请保留原记录，核对同一用户、线程和任务的权威回执，不可改绑后继续。",
    ),
    *error_entries_with_hint(
        ("BUSINESS_RETIREMENT_RECEIPT_INVALID", "BUSINESS_RETIREMENT_RECORD_INVALID",
         "BUSINESS_RETIREMENT_TASK_UNREADABLE", "BUSINESS_RETIREMENT_THREAD_UNREADABLE"),
        "storage", RecoveryAction.REPORT_BLOCKER,
        "旧任务、线程或退役回执无法验证。保留原件，等待宿主恢复可核实记录后再核对；勿视作已完成或重发。",
    ),
    error_entry(
        "BUSINESS_RETIREMENT_TASK_CHANGED", "state", RecoveryAction.CHANGE_STRATEGY,
        "原任务状态已变，请重新读取同一任务的最新状态和回执。不要用旧快照覆盖新进展。",
    ),
    error_entry(
        "BACKGROUND_ROOTS_CONTINUE", "notice",
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        "旧会话仍有后台工作。可查看 /status，或用会话级停止选择同一会话的后台工作。",
    ),
    error_entry(
        "HISTORY_STORAGE_BUSY", "storage",
        RecoveryAction.RETRY,
        "历史纯读遇到宿主明确SQLite BUSY/LOCKED；保持原owner与scope，短暂等待后有限重试同一只读查询。不要重放写操作或根据异常文字猜测数据库忙。",
        retryable=True,
    ),
    error_entry(
        "HISTORY_SOURCE_CORRUPT", "storage",
        RecoveryAction.CHANGE_STRATEGY,
        "原历史来源被宿主确认为损坏或非有效数据库；保留原来源和待恢复工作，由宿主核对完整性并恢复后再查。不要循环重试、删除原库、改scope或把损坏当空历史。",
    ),
    error_entry(
        "HISTORY_QUERY_UNAVAILABLE", "resource",
        RecoveryAction.CHANGE_STRATEGY,
        "当前历史查询接口或系统依赖不可用；按原request核对安全exception_type与history_query阶段，恢复原接口后在相同授权范围查询。不要猜测异常正文、循环重试或改用其它Owner来源。",
    ),
    error_entry(
        "HISTORY_SCOPE_NOT_VISIBLE", "permission",
        RecoveryAction.CHANGE_STRATEGY,
        "当前历史范围无法核验所请求记录；只使用当前范围检索返回的引用。需要其它记录时，由本人在已授权且范围合适的会话中查询。不能换ID、声明ticket、扩大scope或冒充owner绕过，不能据此判断记录是否存在。",
    ),
    error_entry(
        "GATEWAY_MODEL_WAIT_RECOVERY_UNCONFIRMED", "execution",
        RecoveryAction.MANUAL_REVIEW,
        "模型调用的执行结果待确认；核对原请求领取代次、执行进程身份与退出凭据，沿原请求对账。",
    ),
    error_entry(
        "GATEWAY_TERMINAL_DURABILITY_PENDING", "execution",
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        "终态持久确认或热副本退役尚未完成；读取原请求确认回执，修复读取故障后等待同一执行代次对账。",
    ),
    error_entry(
        "GATEWAY_COHORT_REPLAY_ISOLATED", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "该请求的归档回放已隔离，原热流仍保留。核对原请求的段帧与旧回执定位，修复后由维护任务重新校验发布。",
    ),
    error_entry(
        "GATEWAY_HISTORY_INDEX_PENDING", "resource",
        RecoveryAction.WAIT_FOR_LOCAL_PROGRESS,
        "历史去重索引尚未追平；保留原request/message ID等待宿主有界恢复，不另投新消息或重做工具。是否已写入正文以原回执为准。",
    ),
    error_entry(
        "REQUEST_OUTPUT_BUDGET_UNAVAILABLE", "resource",
        RecoveryAction.CHANGE_STRATEGY,
        "核对reason、完整输入、输出上限和窗口；沿原压缩恢复或修正明确配置，不原样重放、不删除原始来源或伪造一token预算。",
    ),
    error_entry(
        "RUN_INTENT_LOCATOR_MISSING", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "当前owner/task-local的运行意图定位页缺失；核对原运行身份及事实根，按用户原话确认输出位置，不把unknown当作无意图，不枚举历史、补造定位页或自动重放。",
    ),
    error_entry(
        "RUN_INTENT_LOCATOR_INVALID", "storage",
        RecoveryAction.CHANGE_STRATEGY,
        "当前owner/task-local的运行意图定位页读不出或格式不对；核对原运行身份及事实根，按用户原话确认输出位置，不把unknown当作无意图，不枚举历史、补造定位页或自动重放。",
    ),
    error_entry(
        'BACKGROUND_AGENT_LIMIT_REACHED', 'resource', RecoveryAction.CHANGE_STRATEGY,
        '后台身份已满，空闲或暂停也占名额。先调 business_execution(action="background_agents.list", params={}, request_id=...) 找同空间 available 助手，用 tasks.assign 派活。确需退役时用 background_agents.retire(disposition=drain)，不取消在途任务；退役其他会话的助手先征得用户确认。不转前台、换owner或停止无关任务。',
    ),
    error_entry(
        "IM_STATUS_COUNTS_UNAVAILABLE", "state",
        RecoveryAction.REPORT_BLOCKER,
        "当前会话的后台任务计数暂未核验。请查看该会话的计数诊断并保留原任务状态。",
    ),
    error_entry(
        "IM_STATUS_TASKS_PAGE_LIMIT", "resource",
        RecoveryAction.CHANGE_STRATEGY,
        "该会话的后台任务超过本次状态读取的分页上限。请在原会话查询具体任务，计数仍为未知。",
    ),
    error_entry(
        "IM_STATUS_TASKS_UNREADABLE", "storage",
        RecoveryAction.REPORT_BLOCKER,
        "该会话有不可读的后台任务记录，计数仍为未知。请核对原任务记录与读取权限后再查看状态。",
    ),
    error_entry(
        "THREAD_NOT_FOUND", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "原会话记录不存在，模型执行状态不可用。请重新核对本人的会话列表与原 thread_id。",
    ),
    *(error_entry(
        code, "contract",
        RecoveryAction.CHANGE_STRATEGY,
        "原参数或能力声明不满足合同；核对结构化错误及准确schema，修正后沿原入口提交，不删约束、改身份或盲目重试。",
    )
      for code in (
        "ADAPTER_EMPTY_PROMPT",
        "BROKER_INVALID_REQUEST",
        "CONTROL_OPERATION_ID_REQUIRED",
    )),
    *(error_entry(
        code, "permission",
        RecoveryAction.REQUEST_PERMISSION,
        "原宿主拒绝当前调用范围；核对准确owner、能力及授权快照，沿原受控入口申请，不换工具、路径或身份绕过。",
    )
      for code in (
        "BROKER_EXECUTION_DENIED",
        "BROKER_SCOPE_DENIED",
    )),
    *(error_entry(
        code, "state",
        RecoveryAction.CHANGE_STRATEGY,
        "原状态、版本或目标与当前请求不一致；读取准确记录并保留已有执行事实，修正后由原入口继续，不补造状态或重放旧控制。",
    )
      for code in (
        "GATEWAY_REQUEST_IDENTITY_CONFLICT",
    )),
    *(error_entry(
        code, "resource",
        RecoveryAction.CHANGE_STRATEGY,
        "原资源或输入预算已达上限；核对当前用量与真实运行，按既有策略等待或缩小工作，不拆身份、修改策略或重放已开始业务。",
    )
      for code in (
        "GATEWAY_HTTP_BUSY",
    )),
    *(error_entry(
        code, "execution",
        RecoveryAction.MANUAL_REVIEW,
        "原执行、投递、写入或退出结果需要核实；沿准确调用读取原回执及实际状态，确认前不重放、补写成功或擅自释放资源。",
    )
      for code in (
        "BACKGROUND_STOP_UNCONFIRMED",
        "CONTROL_OPERATION_DELIVERY_UNKNOWN",
        "CONTROL_OPERATION_INTERRUPTED",
        "CONTROL_OPERATION_RECEIPT_CORRUPT",
        "CONTROL_OPERATION_RECONCILE_FAILED",
        "GATEWAY_PROCESSING_TIMEOUT",
        "GATEWAY_REQUEST_PROCESSING_STATE_WRITE_ERROR",
        "GATEWAY_TIMEOUT",
        "RUNNER_WORKER_EXIT_UNCONFIRMED",
    )),
    *(error_entry(
        code, "state",
        RecoveryAction.REPORT_BLOCKER,
        "原来源、宿主或可信读取不可用；保留待恢复工作并核对准确来源及原错误，不把未知当空数据、不补造身份或自动重放写入。",
    )
      for code in (
        "ADAPTER_MESSAGE_LOAD_ERROR",
        "BROKER_UNAVAILABLE",
        "GATEWAY_REQUEST_LOAD_ERROR",
        "GATEWAY_RESPONSE_LOAD_ERROR",
        "GATEWAY_UNAVAILABLE",
        "PARENT_WAIT_LOAD_ERROR",
    )),
    *(error_entry(
        reason.value, 'state',
        RecoveryAction.REPORT_BLOCKER,
        '恢复资格未获原权威事实确认；核对源版本、原尝试及交接引用，不解释文案、不重放未知操作，claim 时须重新校验。',
    )
      for reason in RecoveryBlockReason),
    error_entry(
        "PARENT_TOOL_ACTION_EVIDENCE_MISSING", "capability",
        RecoveryAction.REPORT_BLOCKER,
        "父级快照只有工具名称而缺少动作授权证据；由宿主恢复权威动作快照，不自行补造grant、借用owner全权或扩大工具发现权限。",
    ),
    error_entry(
        "GATEWAY_RESTART_DRAINING", "state",
        RecoveryAction.RETRY,
        "宿主已在工具开跑前因安全重启拒绝，本次没有执行；待原Gateway重新就绪后可重试该未开始调用，不重放其他已执行或未知操作。",
        retryable=True,
    ),
    error_entry(
        "GATEWAY_LIFECYCLE_UNAVAILABLE", "state",
        RecoveryAction.REPORT_BLOCKER,
        "Gateway 生命周期锁争用或原持锁身份失效，未取得启动或末写权限；核对原持有者和锁来源，不删除锁文件或自动启动第二实例。",
    ),
    error_entry(
        "GATEWAY_STANDALONE_SOURCE_UNPROVEN", "state",
        RecoveryAction.REPORT_BLOCKER,
        "单进程启动的原状态、角色或文件来源无法确认；保留原记录并核对结构化拒绝原因，不清空目录、补造身份或将未知当作首次启动。",
    ),
    error_entry(
        "GATEWAY_REQUEST_ROUTE_RETIRED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "网关拓扑切换或旧代次退役，本请求未在当前拓扑执行；请重新发送。",
        retryable=True,
    ),
    error_entry(
        "GATEWAY_REVERSE_MIGRATION_UNSUPPORTED", "state",
        RecoveryAction.REPORT_BLOCKER,
        "旧网关执行责任尚未确认结清，本次启动已拒绝。请管理员核对原进程退出状态和请求最终回执，保留原始证据，确认排空后再隔离旧状态。",
    ),
    error_entry(
        "GATEWAY_STANDALONE_MIGRATION_REJECTED", "state",
        RecoveryAction.REPORT_BLOCKER,
        "单进程迁移的原责任、正常停止或来源证明未通过；读取本次结构化reason、action及ref，沿原入口处理，不重放业务、不补封旧记录或绕过接手门。",
    ),
    error_entry(
        "GATEWAY_PREDECESSOR_TIMEOUT", "state",
        RecoveryAction.REPORT_BLOCKER,
        "等待前任退出超时，未初始化 Agent 或进入恢复；先核对前任真实生命周期，不凭超时或陈旧心跳判死。",
    ),
    error_entry(
        "COORDINATOR_PLATFORM_OR_MODE_UNSUPPORTED", "contract",
        RecoveryAction.REPORT_BLOCKER,
        "内部协调者模式的参数或平台条件不满足，未启动业务；核对真实启动参数，不改成其它模式或绕过原单例门。",
    ),
    error_entry(
        "COORDINATOR_BUSINESS_NOT_READY", "state",
        RecoveryAction.REPORT_BLOCKER,
        "原协调者控制面仍可服务，但业务实例尚未获原接手门准入；查看原等待原因，不新建替身 Agent 或绕过隔离。",
    ),
    error_entry(
        "GATEWAY_MULTIPROCESS_RESTART_UNSUPPORTED", "state",
        RecoveryAction.REPORT_BLOCKER,
        "内部多进程尚不支持可信滚动接班；已拒绝重启，不生成无锁接班命令，不自动改回单进程。",
    ),
    error_entry(
        "WORKER_PLATFORM_UNSUPPORTED", "contract",
        RecoveryAction.REPORT_BLOCKER,
        "此平台不支持内部 worker 入口；Windows 保持默认单进程，不绕过平台拒绝门。",
    ),
    error_entry(
        "WORKER_NOT_READY", "state",
        RecoveryAction.REPORT_BLOCKER,
        "当前代 C 身份或沙箱端口登记读回未通过；查看心跳的结构化原因，不盖章、不把不就绪或心跳超时当死亡证明。",
    ),
    error_entry(
        "CONTROL_EXECUTION_TARGET_REQUIRED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "未能固定原执行目标，控制未入队；读取原任务的结构化执行编号后由明确操作选择目标，不自动改投其它回合。",
    ),
    error_entry(
        "COORDINATOR_ALREADY_RUNNING", "state",
        RecoveryAction.REPORT_BLOCKER,
        "内部多进程协调者未取得单例锁，未进入恢复和派发；核对原 C 的生命周期，不删除锁文件或自动接手。",
    ),
    error_entry(
        "WORKER_COMMIT_REJECTED", "state",
        RecoveryAction.MANUAL_REVIEW,
        "原执行者提交或结清门无法确认；保留原请求、claim、预留与未知责任，核对实际回执，不自动重放或补造新代次。",
    ),
    error_entry(
        "WORKER_PEER_UNAVAILABLE", "permission",
        RecoveryAction.REPORT_BLOCKER,
        "实际连接的内核peer无法核验；保留原责任并检查平台能力与端点，不用调用方PID、环境或JSON补授权。",
    ),
    error_entry(
        "THREAD_BINDING_UNAVAILABLE", "state",
        RecoveryAction.REPORT_BLOCKER,
        "当前通道会话绑定不可用或无法核验，未自动改绑其它线程；核对会话存储与通道绑定记录后再操作。",
    ),
    error_entry(
        "THREAD_DELETE_LAYOUT_UNSAFE", "storage",
        RecoveryAction.REPAIR,
        "删除尚未开始，线程冷热文件的归属无法核验。请修复清单或文件链接后重试。",
    ),
    error_entry(
        "THREAD_DELETE_PENDING", "state",
        RecoveryAction.RESUME_CASE,
        "线程已有待完成的删除操作。请核对原删除记录并使用原幂等键续做。",
    ),
    error_entry(
        "THREAD_DELETE_SOURCE_CHANGED", "state",
        RecoveryAction.MANUAL_REVIEW,
        "线程元数据与原删除记录不一致，原操作结果待核验。请核对本地存储和原删除记录。",
    ),
    error_entry(
        "THREAD_DELETE_STATE_UNREADABLE", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "线程删除状态无法确认。请修复存储后使用原请求及幂等键恢复。",
    ),
    error_entry(
        "THREAD_PREDECESSOR_IDENTITY_MISMATCH", "state",
        RecoveryAction.MANUAL_REVIEW,
        "线程前后继身份无法核验。请核对原线程和继任线程的持久绑定，确认前暂停续接。",
    ),
    error_entry(
        "THREAD_SUCCESSOR_BINDING_UNCONFIRMED", "state",
        RecoveryAction.MANUAL_REVIEW,
        "新会话已创建，但当前通道绑定未确认指向该继任线程，客户端未切换视图；先用 /status 只读核对当前会话再继续，不要原样重复 /new。",
    ),
    error_entry(
        "THREAD_SUCCESSOR_OWNER_MISMATCH", "permission",
        RecoveryAction.REPORT_BLOCKER,
        "后继会话线程的 owner 与原线程不一致，已拒绝跨 owner 续接；保持在当前 owner 范围内创建或绑定新线程。",
    ),
    error_entry(
        "THREAD_UNAVAILABLE", "state",
        RecoveryAction.REPORT_BLOCKER,
        "目标会话线程不存在或当前不可读取，未自动回退其它线程；核对 thread_id 与会话存储状态。",
    ),
    error_entry(
        "CONTROL_EXECUTOR_DEAD", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "原控制目标执行者已结束，未向其它执行者改投；读取原任务的当前结构化状态，由用户明确选择仍需进行的操作，不自动重放旧控制。",
    ),
    error_entry(
        "WORKER_BOOTSTRAP_INVALID", "contract",
        RecoveryAction.REPORT_BLOCKER,
        "冻结启动的模式、根、分区或代次不一致；拒绝 Agent 和 owner 初始化，核对 C 的原启动合同，不改回普通模式。",
    ),
    error_entry(
        "WORKER_SHARED_RESOURCE_INVALID", "contract",
        RecoveryAction.REPORT_BLOCKER,
        "共享资源缺失、归属、权限或路径不符；保留结构化资源名，由 C 在初始化阶段处理，worker 不创建、不播种、不修权限。",
    ),
    error_entry(
        "WORKER_READY_REJECTED", "state",
        RecoveryAction.REPORT_BLOCKER,
        "心跳未匹配当前 registry 的代次、实例、出生身份或实际端口；不盖章、不据此判死，核对原登记与当前启动实例。",
    ),
    error_entry(
        "WORKER_REGISTRY_REJECTED", "state",
        RecoveryAction.REPORT_BLOCKER,
        "登记发布或读回未确认，写后异常可能已经提交；保留原 registry 并核对完整记录，不盲目覆盖、回滚或自动重放启动。",
    ),
    error_entry(
        "WORKER_MODE_REQUIRED", "contract",
        RecoveryAction.REPORT_BLOCKER,
        "缺少 C 传入的内部 worker 模式事实；未初始化 owner，不用请求或 CLI 参数补造启动授权。",
    ),
    error_entry(
        "WORKER_MODE_INVALID", "contract",
        RecoveryAction.REPORT_BLOCKER,
        "内部启动参数与 C 冻结的环境事实不一致或格式无效；核对原启动信封，不自行改分区、根路径或代次。",
    ),
    error_entry(
        "GATEWAY_WORKSPACE_INVALID", "path",
        RecoveryAction.FIX_PATH_WITHIN_ALLOWED_ROOTS,
        "客户端工作目录不存在、格式错误或越过 owner 边界；改用当前 owner 工作区后重试。",
    ),
    error_entry(
        "INPUT_MEDIA_INVALID", "validation",
        RecoveryAction.REQUEST_USER_INPUT,
        (
            "附件引用无效、原件已改变、不属于当前用户、超过数量/字节上限，或当前模型档案未声明该附件模态；"
            "本次请求没有发给模型。不要去掉附件改发纯文字，也不要原样重放；"
            "请用户重新添加图片/视频、调整附件限制，或改用声明了该模态的模型。"
        ),
    ),
    error_entry(
        "CONVERSATION_PERSISTENCE_UNAVAILABLE", "state",
        RecoveryAction.RETRY,
        (
            "当前消息无法写入权威会话记录；不要执行模型或副作用，待存储恢复后重试本轮。"
        ),
        retryable=True,
    ),
    error_entry(
        "BACKGROUND_HISTORY_UNAVAILABLE", "state",
        RecoveryAction.RETRY,
        (
            "后台权威历史暂时无法读取；保留原唤醒与读取诊断，不使用缺失历史调用模型。"
            "待存储恢复后沿原工作片入口重新读取，不补造或清空历史。"
        ),
        retryable=True,
    ),
    error_entry(
        "CONVERSATION_TASK_BINDING_CONFLICT", "state",
        RecoveryAction.MANUAL_REVIEW,
        (
            "会话任务与执行身份不一致；核对 exact thread/task/run 及旧执行是否结束。"
            "不清空历史、不猜测归属、不自动重放；确认绑定后由原控制入口显式恢复。"
        ),
    ),
    error_entry(
        "TASK_RESOURCE_STOP_UNCONFIRMED", "state",
        RecoveryAction.MANUAL_REVIEW,
        (
            "任务资源停止尚未确认；核对原 task/run 的冻结清单、清理回执与实际状态。"
            "中断或受理不代表资源已退出；不要重放任务、扩大停止范围或假称已停止。"
        ),
    ),
    error_entry(
        "INPUT_QUEUE_RECEIPT_FINALIZATION_FAILED", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "原请求已入队，输入回执未完成。请通过原请求 ID 查询输入状态，避免重复提交。",
    ),
    error_entry(
        "INPUT_SUBMISSION_NOT_STARTED", "storage",
        RecoveryAction.RETRY_AFTER_BACKOFF,
        "存储错误导致请求未受理。请在存储恢复后保留原请求 ID 和原消息重新提交。",
        retryable=True,
    ),
    error_entry(
        "INPUT_SUBMISSION_UNCONFIRMED", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "原请求受理状态待确认。请通过原请求 ID 查询输入状态，确认前避免重复提交。",
    ),
    error_entry(
        "INPUT_IDENTITY_CONFLICT", "state",
        RecoveryAction.MANUAL_REVIEW,
        "本次补充的身份与原输入记录冲突；核对原消息ID、owner和会话，不换编号重投或重新追加。",
    ),
    error_entry(
        "INPUT_IDENTITY_UNCONFIRMED", "state",
        RecoveryAction.MANUAL_REVIEW,
        "原输入身份或回执无法完整核实；沿同一消息ID查询原投递事实，不把缺失或坏记录当作未发送。",
    ),
    error_entry(
        "INPUT_DISPOSITION_UNCONFIRMED", "state",
        RecoveryAction.MANUAL_REVIEW,
        "原输入的排队或追加去向尚未确认；核对同一消息ID的输入状态，未确认前不重复排队、追加或执行。",
    ),
    error_entry(
        "GATEWAY_RESTART_NOT_HOSTED", "tool",
        RecoveryAction.REPORT_BLOCKER,
        "当前会话不在 Gateway 进程内运行，本次未安排安全重启；请管理员决定是否在连接该 Gateway 的会话（如已绑定的管理员私聊或连接 Gateway 的会话）中发送 /restart 或由助手调用 restart_gateway 安排排空重启（受监管部署也可由监督器自动拉起），不要用 shell 自停或 kill。",
    ),
    error_entry(
        "GATEWAY_RESTART_ADMIN_ONLY", "permission",
        RecoveryAction.REPORT_BLOCKER,
        "只有本机管理员（或已绑定为管理员的 IM 身份）可以安排 Gateway 重启；请联系管理员处理。",
    ),
    error_entry(
        "GATEWAY_RESTART_COOLDOWN", "state",
        RecoveryAction.REPORT_BLOCKER,
        "刚完成过一次安全重启，仍在冷却；先确认刚才的重启是否已解决问题，确需再重启时等 retry_after_seconds 后再调用，不要循环重启。",
    ),
    error_entry(
        "GATEWAY_RESTART_LOOP_GUARD", "state",
        RecoveryAction.REPORT_BLOCKER,
        "同一会话短时间内已多次安排重启，已被防循环拦下；停止重启，把排查结果和怀疑原因汇报给用户，由用户决定下一步。",
    ),
    error_entry(
        "RUN_RECOVERY_REQUIRED", "state",
        RecoveryAction.MANUAL_REVIEW,
        "执行链结果未确认，自动挂载被拒；只能由用户用 /recover 查看并显式确认处置，不自动重试或重做整个任务。",
    ),
    error_entry(
        "RUN_RECOVERY_REJECTED", "state",
        RecoveryAction.MANUAL_REVIEW,
        "/recover 没有改变执行状态（状态已变化或不是可人工恢复的未知执行轮）；重新查看或查看运行诊断。",
    ),
    error_entry(
        "CONVERSATION_CONTEXT_REQUIRED", "orchestration",
        RecoveryAction.REPORT_BLOCKER,
        (
            "当前执行没有可验证的 owner/thread 会话上下文；不得从提示词、路径或最近任务"
            "猜测归属，也不得停止其他会话的持久工作。"
        ),
    ),
    error_entry(
        "GOAL_CONTEXT_REQUIRED", "orchestration",
        RecoveryAction.REPORT_BLOCKER,
        (
            "当前执行没有可验证的 thread/task 结构化上下文；不得从自然语言猜目标归属，"
            "也不得创建或结束别的会话目标。"
        ),
    ),
    error_entry(
        "GOAL_NOT_FOUND", "orchestration",
        RecoveryAction.CHANGE_STRATEGY,
        (
            "当前 thread 没有持久目标；普通任务直接完成并自然回复，不要重试 update_goal。"
            "只有用户或系统显式要求持续目标时才调用 create_goal。"
        ),
    ),
    error_entry(
        "GOAL_STATE_CONFLICT", "orchestration",
        RecoveryAction.CHANGE_STRATEGY,
        (
            "当前执行绑定的 task 与持久目标不一致或目标已并发变化；不要在本轮强行更新，"
            "读取结构化 goal/task 状态后在正确执行上下文继续。"
        ),
    ),
    error_entry(
        "GOAL_INVALID_REQUEST", "tool",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        (
            "目标请求不合法；修正 objective/token_budget，已有未结束目标时改用 update_goal，"
            "普通任务则不要创建 goal。"
        ),
        retryable=True,
    ),
    error_entry(
        "CONVERSATION_TASK_ALREADY_RUNNING", "orchestration",
        RecoveryAction.CHANGE_STRATEGY,
        (
            "当前会话工作目录已有执行器；不要在同一目录启动第二个副作用执行链。"
            "会话仍可正常聊天或引导当前运行；/stop 只终止当前运行轮。"
        ),
        retryable=True,
    ),
    error_entry(
        "CONVERSATION_TASK_STATE_UNAVAILABLE", "state",
        RecoveryAction.RETRY,
        (
            "当前无法可靠读取任务执行占用状态；不得创建第二个执行器。等待状态存储恢复后重新读取。"
        ),
        retryable=True,
    ),
    error_entry(
        "CONVERSATION_TASK_BINDING_FAILED", "orchestration",
        RecoveryAction.RETRY,
        (
            "当前执行轮无法把持久任务身份写回权威请求记录；不要继续副作用，"
            "待请求存储恢复后重试当前步骤。"
        ),
        retryable=True,
    ),
    error_entry(
        "SUBAGENT_CAPACITY_EXCEEDED", "orchestration",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "减少本次 items 数量，或等待当前任务树中的子代理结束后再创建。",
        retryable=True,
    ),
    error_entry(
        "SUBAGENT_CAPACITY_UNAVAILABLE", "orchestration",
        RecoveryAction.RETRY,
        "子代理账本或任务 lineage 暂时无法读取；恢复权威状态后再重试，不得按 0 占用量继续创建。",
        retryable=True,
    ),
    error_entry(
        "OWNER_CAPACITY_UNAVAILABLE", "orchestration",
        RecoveryAction.RETRY,
        "owner 级子代理容量账本暂时不可读、owner 锁忙或库存尚未就绪，占用结论未知；稍后重试，不得按 0 占用继续创建或换 owner 绕过额度。",
        retryable=True,
    ),
    error_entry(
        "SUBAGENT_RUN_INDEX_UNAVAILABLE", "orchestration",
        RecoveryAction.RETRY,
        "子代理运行索引或候选权威记录暂时不可读；稍后重试或等待索引重建，不得把结果当作空集合或 0 占用继续。",
        retryable=True,
    ),
    error_entry(
        "SUBAGENT_PLANNED_DELEGATION_INVALID", "orchestration",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        (
            "本批尚未创建任何子代理；按结果中的 required_repairs 修正 exact covers、"
            "活动直属占用或越过父级 workspace 的 output_files 后，保持用户原始约束重新派工。"
        ),
        retryable=True,
    ),
    error_entry(
        "SUBAGENT_REPLACEMENT_INVALID", "orchestration",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        (
            "接管必须精确引用同一直属父级下尚未被接管的 run_id；按 issues 修正"
            " replacement_for_run_ids 后整批重试。"
        ),
        retryable=True,
    ),
    error_entry(
        "SUBAGENT_INPUT_PATH_NOT_VISIBLE", "orchestration",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        (
            "该路径不在子代理可见范围：子代理只能读 invisible_inputs[].visible_roots 列出的目录，不继承父级 Full Access 的读取范围；"
            "请把需要的文件复制到其中后改用新路径，或直接把内容写进任务；本批没有创建任何子代理，修正 invisible_inputs 后整批重试。"
        ),
        retryable=True,
    ),
    error_entry(
        "SUBAGENT_REPLACEMENT_RECORD_FAILED", "orchestration",
        RecoveryAction.RETRY,
        (
            "接管边未全部写入，新的 replacement 已在启动前取消；先恢复子代理状态存储，"
            "再按原结构化接管关系重试。"
        ),
        retryable=True,
    ),
    error_entry(
        "SUBAGENT_GUIDANCE_TARGET_TERMINAL", "orchestration",
        RecoveryAction.DISPATCH,
        (
            "目标子代理已经结束，不会再消费普通 guidance；如仍需补做，创建职责明确的"
            "后续或替代子代理，不要把同一消息反复排进终态邮箱。"
        ),
    ),
    error_entry(
        "SESSION_MESSAGING_DISABLED", "orchestration",
        RecoveryAction.STOP,
        (
            "会话间消息当前对这类身份关闭；这是结构化开关的结果，不要靠改写文本重试，"
            "需要时由管理员按配置打开。"
        ),
    ),
    error_entry(
        "SESSION_TASK_NOT_ALLOWED", "orchestration",
        RecoveryAction.STOP,
        (
            "第一期只允许管理员会话之间派任务；普通用户没有开关，不要再尝试派任务，"
            "请改用自己的会话来承载这项工作。"
        ),
    ),
    error_entry(
        "SESSION_TARGET_OUT_OF_SCOPE", "orchestration",
        RecoveryAction.STOP,
        (
            "目标会话不存在，或不属于当前用户；两种情况都不会透露对方是否存在。"
            "请先用结构化列表确认本用户下的会话编号，不要盲目重试。"
        ),
    ),
    error_entry(
        "SESSION_TASK_TARGET_SELF", "orchestration",
        RecoveryAction.STOP,
        (
            "不能把任务派给当前会话自己；需要自己继续的工作直接用普通回合，不要绕道会话间派活。"
        ),
    ),
    error_entry(
        "SESSION_TARGET_CHANNEL_UNSUPPORTED", "orchestration",
        RecoveryAction.STOP,
        (
            "第一期只允许把会话消息发给本地会话（TUI/CLI/本机）；IM 等其它渠道一律拒绝，"
            "以后新增的渠道同样拒绝，不要对同一目标反复重试。"
        ),
    ),
    error_entry(
        "SESSION_IDENTITY_UNAVAILABLE", "orchestration",
        RecoveryAction.STOP,
        (
            "拿不到完整的 owner 身份（provider/owner_kind/owner_id），按 fail-closed 直接拒绝；"
            "不要默认成 main 或 local 再重试，先修好调用上下文。"
        ),
    ),
    error_entry(
        "SESSION_TASK_CHAIN_LIMIT", "orchestration",
        RecoveryAction.STOP,
        (
            "派活链深度达到上限：由对端任务触发的任务会沿着 origin_task_id 链累计。"
            "不要继续往下派，改为在当前会话里自己完成或回报给上级。"
        ),
    ),
    error_entry(
        "SESSION_TASK_AUTHORITY_UNAVAILABLE", "orchestration", RecoveryAction.REPORT_BLOCKER,
        "无法取得原会话任务的权威记录，这次后台模型调用未启动。请按原 task_id 核对任务记录，恢复前不要重新派发。",
    ),
    error_entry(
        "SESSION_TASK_NOT_FOUND", "orchestration",
        RecoveryAction.STOP,
        (
            "找不到这个会话任务编号：可能不是本用户的任务，或编号写错了。"
            "请用 create_session_task 回执里的 task_id，不要凭名称猜。"
        ),
    ),
    error_entry(
        "SESSION_TASK_STOP_UNCONFIRMED", "orchestration",
        RecoveryAction.RETRY,
        (
            "任务记录已取消，但对目标执行回合的停止控制没有确认生效：可能目标回合刚结束、"
            "渠道身份不可确认，或当前不在 Gateway 队列里。不要声称目标已停止；"
            "请用 get_session_task 看任务状态，必要时在目标会话里人工确认。"
        ),
        retryable=True,
    ),
    error_entry(
        "WAKE_REPLAY_NOT_FOUND", "state",
        RecoveryAction.MANUAL_REVIEW,
        "没有这条已结案的唤醒；先用结案列表核对 wake_signal_id，不要猜 ID 重试。",
    ),
    error_entry(
        "WAKE_REPLAY_DOMAIN_TERMINAL", "state",
        RecoveryAction.MANUAL_REVIEW,
        "这条唤醒对应的会话任务或消息已经终态，重放没有意义；结案记录保持原样。",
    ),
    error_entry(
        "WAKE_REPLAY_PENDING_CONFLICT", "state",
        RecoveryAction.MANUAL_REVIEW,
        "同 ID 的唤醒已经在待处理队列里，不能再写回一份；等它处理完或先结掉它。",
    ),
    error_entry(
        "WAKE_REPLAY_SOURCE_UNREADABLE", "state",
        RecoveryAction.MANUAL_REVIEW,
        (
            "这条唤醒的来源读不出，无法重放：结案时信封读不出的，原字节在 quarantine/unreadable/<id>.json；"
            "结案记录本身读不出的，字节还在 quarantine/<id>.json。需要人工核对这两处留档，不要重试。"
        ),
    ),
    error_entry(
        "SESSION_MESSAGE_RELEASE_LIMIT_REACHED", "orchestration",
        RecoveryAction.MANUAL_REVIEW,
        (
            "这条会话消息（或派活正文）的目标回合已多次没消费就结束（被停止、报错或崩溃），系统不再重新投递；"
            "派活时任务会以这个原因码收成 failed。先查看目标会话为什么反复停下，处理后再由发送方重新发一条或重新派活；"
            "不要原样重发导致同样的循环。"
        ),
    ),
    error_entry(
        "SESSION_TASK_WAKE_QUARANTINED", "orchestration",
        RecoveryAction.MANUAL_REVIEW,
        (
            "目标会话执行这条派活的后台唤醒同一原因连续失败到上限，已被结案（failed_permanently），任务收成 failed。"
            "先按唤醒结案记录里的原因码排查目标会话（技能快照、模型配置、程序错误等），修好后可人工重放那条唤醒，或重新派活。"
        ),
    ),
    error_entry(
        "WAKE_REPLAY_ARCHIVED", "state",
        RecoveryAction.REPORT_BLOCKER,
        (
            "这条唤醒的结案记录已超过 14 天，移进了 quarantine/archive/（只移不删），不再重放；同键再发布仍返回这条结案信号。"
            "需要的话请重新发起这件事（例如重新派活），不要重试重放。"
        ),
    ),
    error_entry(
        "WAKE_OPS_ADMIN_ONLY", "permission",
        RecoveryAction.REPORT_BLOCKER,
        "只有本机管理员（或已绑定为管理员的 IM 身份）可以用 /wakes 查看或重放已结案的后台唤醒；请联系管理员处理。",
    ),
    error_entry(
        "WAKE_SIGNAL_ID_INVALID", "validation",
        RecoveryAction.MANUAL_REVIEW,
        "唤醒编号格式不合法，未重放也未撤销；先用结案列表核对准确的 wake_signal_id，不要猜 ID 重试。",
    ),
    error_entry(
        "WAKE_DISMISS_ARCHIVE_CONFLICT", "state",
        RecoveryAction.MANUAL_REVIEW,
        "归档目录里已有这条唤醒的同名文件，未覆盖、未写撤销回执，原结案记录保持原样；先人工核对两份留档再处理。",
    ),
    error_entry(
        "SESSION_TASK_RATE_LIMIT", "orchestration",
        RecoveryAction.WAIT,
        (
            "这一对会话每小时的消息条数达到上限（任务回报消息也计入）。"
            "先等窗口过去，不要立即重试同一对会话。"
        ),
        retryable=True,
    ),
    error_entry(
        "SESSION_NO_CURRENT_THREAD", "orchestration",
        RecoveryAction.STOP,
        (
            "当前上下文没有会话（例如独立命令），不能发送会话消息；请在正常会话回合里调用。"
        ),
    ),
    error_entry(
        "SUBAGENT_GUIDANCE_TARGET_NOT_RUNNING", "orchestration",
        RecoveryAction.WAIT,
        (
            "目标当前没有可消费消息的执行轮；先等待权威状态进入运行/待运行/可纠偏阻塞态，"
            "或通过既有恢复链路恢复后再发送。"
        ),
        retryable=True,
    ),
    error_entry(
        "PARENT_TOOL_SNAPSHOT_UNAVAILABLE", "capability",
        RecoveryAction.REPORT_BLOCKER,
        "父级工具权限快照暂不可读取；先恢复该运行的权威快照，不能借用其他用户或进程的工具权限。",
    ),
    error_entry(
        "PARENT_CREATION_SNAPSHOT_MISSING", "capability",
        RecoveryAction.REPORT_BLOCKER,
        "旧任务缺少创建时的父级工具快照；仅使用宿主提供的显式兼容事实，不自行补造身份或扩大权限。",
    ),
    error_entry(
        "BACKGROUND_PROCESS_MODE_REQUIRED", "tool",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        (
            "shell 的独立 & 不受后台会话管理；删除 &（通常也不需要 nohup），"
            "把同一前台命令以 run_in_background=true 重新调用。"
        ),
        retryable=True,
    ),
    error_entry(
        "BACKGROUND_LISTEN_SCOPE_VIOLATION", "tool",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        (
            "后台服务声明只监听本机（background_listen_scope=loopback，默认）却绑定了局域网地址，已被宿主回收。"
            "让服务只监听 127.0.0.1 后重新启动；只有用户明确要求局域网访问时才用 background_listen_scope=lan，"
            "首次会请用户确认，用户可选择长期允许。"
        ),
        retryable=True,
    ),
    error_entry(
        "TURN_INPUT_PENDING", "runtime",
        RecoveryAction.REPAIR_TOOL_CALL,
        "新输入等待消费；本调用未启动。先结合新输入判断是否仍需调用，再重新生成参数，不要原样盲目重试。",
        retryable=True,
    ),
    error_entry(
        "RUNNER_TIMEOUT", "orchestration",
        RecoveryAction.REPAIR,
        "子代理 runner 超时来自结构化生命周期；检查 checkpoint、产物和心跳，再决定继续、拆分或接管。",
        retryable=True,
    ),
    error_entry(
        "RUNNER_TIMEOUT_PERSISTENCE_FAILED", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "子代理超时记录写入失败，原执行是否退出尚未确认。请按 attempt_id 核对持久状态与执行者退出证据，确认前不要重放。",
    ),
    error_entry(
        "SUBAGENT_RESULT_STORAGE_FULL", "storage",
        RecoveryAction.NONE,
        "子代理已经做完，磁盘满了，结果暂时写不下。不要重新派发；释放本机磁盘空间后，系统会自动补写结果并通知。",
    ),
    error_entry(
        "RUNNER_ATTEMPT_STALE", "orchestration",
        RecoveryAction.STOP,
        "当前 runner attempt 已被监督器废弃或被新 attempt 接替；旧 attempt 必须停止，等待同一逻辑任务的新 attempt 继续。",
    ),
    error_entry(
        "TURN_RESUME_LIMIT_EXCEEDED", "orchestration",
        RecoveryAction.REQUEST_USER_INPUT,
        (
            "同一个 Gateway 用户回合因非计划重启（崩溃、直接停止再启动）已经自动续跑到上限，又被打断，"
            "宿主不再自动续跑，这条请求收成 failed；不是模型或工具失败，此前已执行的工作不会撤销。"
            "等用户决定：用户发“继续”是新回合，不受这个上限影响。"
        ),
    ),
    error_entry(
        "RUNNER_ERROR", "orchestration",
        RecoveryAction.REPAIR,
        "runner 执行错误来自结构化生命周期；检查 runner_last_error 仅作诊断，按状态记录修复。",
        retryable=True,
    ),
    error_entry(
        "RUNNER_WORKER_ERROR", "orchestration",
        RecoveryAction.REPAIR,
        "worker 启动或执行错误来自结构化生命周期；先修通道/进程/配置，再继续派工。",
        retryable=True,
    ),
    error_entry(
        "SUBAGENT_RUNNER_ORPHAN_SETTLED", "orchestration",
        RecoveryAction.CHANGE_STRATEGY,
        (
            "Gateway 核实该子代理已没有存活的执行者（运行账已收口或没有活动执行轮），按失败收口并释放名额；"
            "已有产出与工件原样保留，不会自动重跑。需要时由直属父级先读取已有产出，再决定是否重新派工。"
        ),
    ),
    error_entry(
        "BACKGROUND_DISPATCH_STARTUP", "orchestration",
        RecoveryAction.REPAIR_CHANNEL,
        "后台派工启动失败来自结构化启动健康检查；修复启动链路后再重新派工。",
        retryable=True,
    ),
    error_entry(
        "RUNNER_CHANNEL_FAILED", "orchestration",
        RecoveryAction.REPAIR_CHANNEL,
        "runner channel 失败来自结构化启动/心跳记录；修复通道后再重新派工。",
    ),
    error_entry(
        "STATUS_BLOCKED", "state",
        RecoveryAction.REPAIR,
        "子代理 BLOCKED 状态映射出的失败类型；查看结构化 blocker 后修复或接管。",
        retryable=True,
    ),
    error_entry(
        "STATUS_FAILED", "state",
        RecoveryAction.REPAIR,
        "子代理 FAILED 状态映射出的失败类型；查看结构化失败记录后修复或接管。",
        retryable=True,
    ),
    error_entry(
        "BACKGROUND_COMMAND_LIMIT", "tool",
        RecoveryAction.CHANGE_STRATEGY,
        "这个用户同时运行的后台命令已到上限，本次没有启动；先停掉不再需要的，或把多件事合并到一条后台命令里。",
    ),
    error_entry(
        "BACKGROUND_SESSION_ATTACH_UNCONFIRMED", "tool",
        RecoveryAction.MANUAL_REVIEW,
        "后台命令已交接给持久会话，但登记或查询这一会话失败；用返回的 session_id 查看进程状态，不要重新启动同一命令。",
    ),
    error_entry(
        "BACKGROUND_SESSION_STATUS_UNCONFIRMED", "tool",
        RecoveryAction.MANUAL_REVIEW,
        "后台命令已启动，但当前状态或退出码无法确认；用返回的 session_id 查看进程状态和日志，不要重新启动同一命令。",
    ),
    error_entry(
        "BACKGROUND_LAUNCH_CLEANUP_UNCONFIRMED", "tool",
        RecoveryAction.MANUAL_REVIEW,
        "后台命令启动中途失败，已启动的进程是否清理干净无法确认；先核对相关进程和产物，再决定是否重新启动。",
    ),
    error_entry(
        "GOAL_CONTINUATION_WITHHELD", "state",
        RecoveryAction.MANUAL_REVIEW,
        "持续目标仍为 active，但上一片的结构化结束原因（turn_end_reason/runtime_reason/runtime_status）扣下了自动续跑，"
                      "未排下一片；保留暂停原因、下一步与原目标。继续条件：用户执行 /goal resume 或在同一会话直接回复后才继续，"
                      "也可用 /goal pause 显式暂停；勿自动重放上一片或改写目标。",
    ),
    error_entry(
        "BACKGROUND_RECEIPT_CONTRACT_INVALID", "validation",
        RecoveryAction.CHANGE_STRATEGY,
        "显式后台回执结构未完成，未投递；保留原内部结果，按该任务已冻结合同修复公开收口，不重跑业务工具。"),
    error_entry(
        "BACKGROUND_RECEIPT_PUBLIC_OBLIGATION", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "本轮仍有待答复插话或待投附件，不能声明内部静默成功；按原公开义务收口，不取消附件或用户回复。"),
    error_entry(
        "BACKGROUND_RECEIPT_PUBLIC_UNAVAILABLE", "state",
        RecoveryAction.REPORT_BLOCKER,
        "公开回执的一次有界表达修复仍未完成；内部结果已保留，检查原公开表达，不假称已送达或重做业务副作用。"),
    error_entry(
        "BACKGROUND_RECEIPT_CONTRACT_DISABLED", "configuration",
        RecoveryAction.REPORT_BLOCKER,
        "显式后台公开回执合同已被配置关闭，本次未进入业务执行；核对管理员开关或修改该任务的正式通知策略，不隐式发送原始收尾文本。"),
    error_entry(
        "SUBAGENT_INPUT_MEDIA_DISABLED", "orchestration",
        RecoveryAction.CHANGE_STRATEGY,
        (
            "派子代理带附件的开关（subagent_input_media_enabled）当前关闭，本批没有创建任何子代理；"
            "去掉 input_media_refs 重发，或把需要的内容写进任务正文，是否开启由管理员在配置里决定。"
        ),
    ),
    error_entry(
        "SUBAGENT_INPUT_MEDIA_INVALID", "orchestration",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        (
            "input_media_refs 只认本会话 [INPUT_MEDIA_MANIFEST] 里的 media_ref；按 invalid_media_refs 修正"
            "（去掉未知、重复、格式错的项或减少附件数量/大小）后整批重试，本批没有创建任何子代理。"
        ),
        retryable=True,
    ),
    *(error_entry(code, 'configuration', RecoveryAction.REPORT_BLOCKER, '群授权、当前平台事实或部署配置不可核验；保留原任务与边界，请部署者检查，不自动放宽或关闭保护。')
      for code in (
        'EVENT_SOURCE_DISABLED',
        'EVENT_SOURCE_UNAVAILABLE',
    )),
    *(error_entry(code, 'permission', RecoveryAction.CHANGE_STRATEGY, '仅订阅当前群准确原消息证明的其他机器人；核对原引用、接收应用与来源类型。缺平台权限请部署者检查，不改用昵称、正文或其它 owner 绕过。')
      for code in (
        'EVENT_SOURCE_GROUP_REQUIRED',
        'EVENT_SOURCE_SCOPE_UNVERIFIED',
        'EVENT_SOURCE_SENDER_UNVERIFIED',
    )),
    error_entry(
        "HANDOFF_WRITESET_OVERLAP", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "同一协作 case 下活跃交接项的独占写入集合存在重叠；请拆分互不重叠的文件集合或等待前序交接项收口。",
    ),
    error_entry(
        "SUBAGENT_CUMULATIVE_LIMIT_EXCEEDED", "resource",
        RecoveryAction.CHANGE_STRATEGY,
        "当前父节点累计创建的子代理总数已达上限；请在当前代理内直接完成剩余工作或向父级汇报结果。",
    ),
    error_entry(
        "SUBAGENT_DESCENDANTS_FORBIDDEN", "permission",
        RecoveryAction.CHANGE_STRATEGY,
        "当前代理的派发约束禁止继续创建后代子代理；请自行完成本轮任务并直接返回结构化结果。",
    ),
    error_entry(
        'AGENT_NOT_AVAILABLE', 'state', RecoveryAction.CHANGE_STRATEGY,
        '该后台助手状态不接受本次操作。调 business_execution(action="background_agents.get", params={"agent_id":...}, request_id=...) 核对 identity_state/work_state，按授权恢复或改用可用助手。',
    ),
    error_entry(
        "OBSERVATION_NOT_FOUND", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "当前范围没有可用的目标观察记录；核对当前空间和原目标引用，从当前授权目录选择已有记录，不创建假观察记录或换身份。"),
    error_entry(
        'AGENT_ALREADY_TERMINAL', 'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    *error_entries_with_hint(
        (
            'AGENT_APPROVAL_MISMATCH',
            'AGENT_APPROVAL_STALE',
        ),
        'state',
        RecoveryAction.REQUEST_APPROVAL,
        '需要有效的宿主审批或预览确认；请先刷新预览/审批确认后再继续，禁止跳过确认流程。',
    ),
    error_entry(
        'AGENT_APPROVAL_UNAVAILABLE', 'orchestration',
        RecoveryAction.REQUEST_APPROVAL,
        '需要有效的宿主审批或预览确认；请先刷新预览/审批确认后再继续，禁止跳过确认流程。',
    ),
    error_entry(
        'AGENT_ATTEMPT_UNAVAILABLE', 'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'AGENT_CONTROL_DENIED', 'permission',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    error_entry(
        'AGENT_CONTROL_FAILED', 'orchestration',
        RecoveryAction.CHANGE_STRATEGY,
        '执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
    ),
    error_entry(
        'AGENT_GUIDANCE_ID_CONFLICT', 'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'AGENT_GUIDANCE_INVALID', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'AGENT_GUIDANCE_REJECTED', 'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'AGENT_GUIDANCE_STORE_UNAVAILABLE', 'persistence',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'AGENT_GUIDANCE_TOO_LARGE', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'AGENT_MANAGER_UNAVAILABLE', 'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'AGENT_NOT_FOUND', 'orchestration',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'AGENT_NOT_RUNNING', 'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'AGENT_OUTSIDE_CONVERSATION', 'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    *error_entries_with_hint(
        (
            'AGENT_OWNER_UNAVAILABLE',
            'AGENT_RESUME_UNAVAILABLE',
        ),
        'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'AGENT_ROOT_NOT_FOUND', 'orchestration',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'AGENT_ROOT_UNAVAILABLE', 'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    *error_entries_with_hint(
        (
            'AGENT_SCOPE_INVALID',
            'AGENT_STOP_ID_REQUIRED',
        ),
        'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'AGENT_STOP_UNAVAILABLE', 'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'AGENT_STOP_UNCONFIRMED', 'orchestration',
        RecoveryAction.MANUAL_REVIEW,
        '操作或状态结果尚未确认；请先只读查询权威状态或回执核实实际结果，严禁直接原样重试。',
    ),
    error_entry(
        'AGENT_STORE_UNAVAILABLE', 'persistence',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'AGENT_TASK_NOT_FOUND', 'orchestration',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'AGENT_TASK_UNAVAILABLE', 'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'AGENT_THREAD_NOT_FOUND', 'orchestration',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'AGENT_THREAD_UNAVAILABLE', 'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'BACKGROUND_AGENT_OUT_OF_SCOPE', 'permission',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    error_entry(
        'BACKGROUND_APPROVAL_ATTEMPT_STALE', 'state',
        RecoveryAction.REQUEST_APPROVAL,
        '需要有效的宿主审批或预览确认；请先刷新预览/审批确认后再继续，禁止跳过确认流程。',
    ),
    *error_entries_with_hint(
        (
            'BACKGROUND_APPROVAL_INTEREST_INVALID',
            'BACKGROUND_APPROVAL_OPERATION_INVALID',
        ),
        'validation',
        RecoveryAction.REQUEST_APPROVAL,
        '需要有效的宿主审批或预览确认；请先刷新预览/审批确认后再继续，禁止跳过确认流程。',
    ),
    error_entry(
        'BACKGROUND_APPROVAL_PRIVATE_TUI_REQUIRED', 'permission',
        RecoveryAction.REQUEST_APPROVAL,
        '需要有效的宿主审批或预览确认；请先刷新预览/审批确认后再继续，禁止跳过确认流程。',
    ),
    error_entry(
        "BACKGROUND_APPROVAL_ROOT_UNAVAILABLE", "state",
        RecoveryAction.WAIT_FOR_LOCAL_PROGRESS,
        "审批决定未写入。请等候原后台会话重新读取并核验根任务。",
    ),
    error_entry(
        "BACKGROUND_APPROVAL_TARGET_OWNER_CHANGED", "permission",
        RecoveryAction.STOP,
        "目标线程的 owner 已变化。请从当前身份有权访问的原后台会话重新核对目标。",
    ),
    error_entry(
        'BACKGROUND_APPROVAL_ROOT_STALE', 'state',
        RecoveryAction.REQUEST_APPROVAL,
        '需要有效的宿主审批或预览确认；请先刷新预览/审批确认后再继续，禁止跳过确认流程。',
    ),
    error_entry(
        'BACKGROUND_APPROVAL_SOURCE_NOT_FOUND', 'source',
        RecoveryAction.REQUEST_APPROVAL,
        '需要有效的宿主审批或预览确认；请先刷新预览/审批确认后再继续，禁止跳过确认流程。',
    ),
    error_entry(
        'BACKGROUND_APPROVAL_TARGET_NOT_FOUND', 'orchestration',
        RecoveryAction.REQUEST_APPROVAL,
        '需要有效的宿主审批或预览确认；请先刷新预览/审批确认后再继续，禁止跳过确认流程。',
    ),
    error_entry(
        'BACKGROUND_APPROVAL_VIEW_CONFLICT', 'state',
        RecoveryAction.REQUEST_APPROVAL,
        '需要有效的宿主审批或预览确认；请先刷新预览/审批确认后再继续，禁止跳过确认流程。',
    ),
    error_entry(
        'BACKGROUND_APPROVAL_VIEW_INACTIVE', 'orchestration',
        RecoveryAction.REQUEST_APPROVAL,
        '需要有效的宿主审批或预览确认；请先刷新预览/审批确认后再继续，禁止跳过确认流程。',
    ),
    error_entry(
        'BACKGROUND_APPROVAL_VIEW_INVALID', 'validation',
        RecoveryAction.REQUEST_APPROVAL,
        '需要有效的宿主审批或预览确认；请先刷新预览/审批确认后再继续，禁止跳过确认流程。',
    ),
    error_entry(
        'BACKGROUND_APPROVAL_VIEW_IO_ERROR', 'orchestration',
        RecoveryAction.REQUEST_APPROVAL,
        '需要有效的宿主审批或预览确认；请先刷新预览/审批确认后再继续，禁止跳过确认流程。',
    ),
    error_entry(
        'BACKGROUND_APPROVAL_VIEW_LIMIT', 'resource',
        RecoveryAction.REQUEST_APPROVAL,
        '需要有效的宿主审批或预览确认；请先刷新预览/审批确认后再继续，禁止跳过确认流程。',
    ),
    error_entry(
        'BACKGROUND_IDENTITY_MISMATCH', 'authorization',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    error_entry(
        'BACKGROUND_IDENTITY_UNREADABLE', 'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'CHECKPOINT_NOT_FOUND', 'evidence',
        RecoveryAction.RECOVER_FROM_CHECKPOINT,
        '检测到状态不完整或数据校验异常；请从检查点恢复或只读重建权威状态后核对，禁止盲目覆盖。',
    ),
    error_entry(
        'CONTROL_ARGUMENT_INVALID', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'CONTROL_COMMAND_NOT_ALLOWED', 'permission',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    error_entry(
        'CONTROL_TARGET_UNAVAILABLE', 'runtime',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'COORDINATOR_CONTEXT_REQUIRED', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    *error_entries_with_hint(
        (
            'EVENT_SOURCE_AUTHORITY_MISSING',
            'EVENT_SOURCE_HOST_UNAVAILABLE',
        ),
        'source',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'EVENT_SOURCE_INDEX_RECOVERING', 'persistence',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'EVENT_SOURCE_INDEX_UNAVAILABLE', 'persistence',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'EVENT_SOURCE_INTEREST_ONLY', 'source',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'EVENT_SOURCE_MULTIPLE_ACTORS_UNSUPPORTED', 'source',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'EVENT_SOURCE_NOT_SUBSCRIBED', 'source',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'EVENT_SOURCE_OBSERVATION_INVALID', 'source',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    *error_entries_with_hint(
        (
            'EVENT_SOURCE_OWNER_CONTINUE',
            'EVENT_SOURCE_PROBE_CONTINUE',
        ),
        'source',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'EVENT_SOURCE_STATE_INVALID', 'source',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'GATEWAY_NOT_READY', 'runtime',
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        '相关资源或任务正在执行；请等待现有操作释放后再检查状态并决定是否继续。',
        retryable=True,
    ),
    *error_entries_with_hint(
        (
            'GATEWAY_PROCESS_EXITED',
            'GATEWAY_REQUEST_ABORTED',
        ),
        'runtime',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'GATEWAY_START_FAILED', 'runtime',
        RecoveryAction.CHANGE_STRATEGY,
        '执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
    ),
    error_entry(
        'GATEWAY_START_TIMEOUT', 'network',
        RecoveryAction.CHANGE_STRATEGY,
        '执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
    ),
    error_entry(
        'GATEWAY_STREAM_BUSY', 'transient',
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        '相关资源或任务正在执行；请等待现有操作释放后再检查状态并决定是否继续。',
        retryable=True,
    ),
    error_entry(
        'GATEWAY_TERMINAL_STATE_LOST', 'runtime',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'GATEWAY_WORKER_UNHANDLED_ERROR', 'runtime',
        RecoveryAction.CHANGE_STRATEGY,
        '执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
    ),
    error_entry(
        'GOAL_BUDGET_EXHAUSTED', 'resource',
        RecoveryAction.REPORT_BLOCKER,
        '触及配额或容量上限；请清理过期产物、缩小批次规模或向调用方上报资源限制。',
    ),
    error_entry(
        'GOAL_CONTINUATION_NO_PROGRESS', 'runtime',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    *error_entries_with_hint(
        (
            'GOAL_ID_REQUIRED',
            'GOAL_INVALID_OBJECTIVE',
            'GOAL_OPERATION_INVALID',
        ),
        'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'GOAL_REVISION_CONFLICT', 'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'GOAL_REVISION_REQUIRED', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'GOAL_THREAD_NOT_FOUND', 'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'INPUT_ATTACHMENT_INVALID', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'OBSERVATION_SOURCE_INVALID', 'source',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'QUERY_REJECTED', 'runtime',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'REQUEST_NOT_RUNNING', 'runtime',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'ROUTE_REVISION_CONFLICT', 'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'RUN_EXECUTION_ATTEMPT_NOT_UNIQUE_OR_UNAVAILABLE', 'runtime',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'RUN_OUTCOME_UNKNOWN', 'runtime', RecoveryAction.MANUAL_REVIEW,
        '运行结果未确认，勿重试写操作。定时轮先调 schedule(action="history", job_id=...)，等本人在会话中决定后调 schedule(action="settle", job_id=..., decision=...)；其他运行只读核对原任务回执。',
    ),
    error_entry(
        'RUN_SNAPSHOT_MUST_BE_OBJECT', 'runtime',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'SESSION_EXPIRED', 'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    *error_entries_with_hint(
        (
            'SESSION_MESSAGE_LIFECYCLE_OWNER_MISMATCH',
            'SESSION_MESSAGE_SCOPE_MISMATCH',
            'SESSION_REVOKED',
            'SESSION_SPACE_SOURCE_REQUIRED',
            'SESSION_TASK_ACCESS_DENIED',
        ),
        'authorization',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    *error_entries_with_hint(
        (
            'SESSION_TASK_CANCELLED',
            'SESSION_TASK_CANCEL_CONFLICT',
            'SESSION_TASK_CLAIM_CONFLICT',
        ),
        'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'SESSION_TASK_CLAIM_PROOF_CONFLICT', 'evidence',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'SESSION_TASK_CURSOR_STALLED', 'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'SESSION_TASK_DISPATCH_BUSINESS_MISMATCH', 'authorization',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    error_entry(
        'SESSION_TASK_DISPATCH_IDENTITY_CONFLICT', 'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    *error_entries_with_hint(
        (
            'SESSION_TASK_DISPATCH_IDENTITY_MISMATCH',
            'SESSION_TASK_DISPATCH_OWNER_MISMATCH',
        ),
        'authorization',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    error_entry(
        'SESSION_TASK_EXECUTION_CONFLICT', 'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'SESSION_TASK_FAILED', 'orchestration',
        RecoveryAction.CHANGE_STRATEGY,
        '执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
    ),
    error_entry(
        'SESSION_TASK_HISTORY_LINK_UNREADABLE', 'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'SESSION_TASK_HISTORY_SCOPE_MISMATCH', 'authorization',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    error_entry(
        'SESSION_TASK_INVALID', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'SESSION_TASK_LIFECYCLE_BODY_NOT_CONSUMED', 'orchestration',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'SESSION_TASK_LIFECYCLE_CAPABILITY_INVALID', 'capability',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    *error_entries_with_hint(
        (
            'SESSION_TASK_LIFECYCLE_CHILD_IDENTITY_INVALID',
            'SESSION_TASK_LIFECYCLE_CHILD_INVALID',
        ),
        'validation',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'SESSION_TASK_LIFECYCLE_CHILD_MISMATCH', 'authorization',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    *error_entries_with_hint(
        (
            'SESSION_TASK_LIFECYCLE_CHILD_MISSING',
            'SESSION_TASK_LIFECYCLE_CHILD_UNREADABLE',
        ),
        'orchestration',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'SESSION_TASK_LIFECYCLE_ORIGIN_CONFLICT', 'source',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'SESSION_TASK_LIFECYCLE_REQUEST_CONFLICT', 'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'SESSION_TASK_LIFECYCLE_SCOPE_INVALID', 'validation',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    *error_entries_with_hint(
        (
            'SESSION_TASK_LIFECYCLE_SOURCE_INVALID',
            'SESSION_TASK_LIFECYCLE_SOURCE_MISSING',
        ),
        'source',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'SESSION_TASK_MODEL_WORKER_EXIT_UNCONFIRMED', 'model',
        RecoveryAction.MANUAL_REVIEW,
        '操作或状态结果尚未确认；请先只读查询权威状态或回执核实实际结果，严禁直接原样重试。',
    ),
    error_entry(
        'SESSION_TASK_READ_FAILED', 'orchestration',
        RecoveryAction.CHANGE_STRATEGY,
        '执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
    ),
    error_entry(
        'SESSION_TASK_RESOURCE_CONFLICT', 'source',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'SESSION_TASK_RESOURCE_PROOF_CONFLICT', 'evidence',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'SESSION_TASK_SCAN_FAILED', 'orchestration',
        RecoveryAction.CHANGE_STRATEGY,
        '执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
    ),
    error_entry(
        'SESSION_TASK_SCAN_INCOMPLETE', 'orchestration',
        RecoveryAction.RECOVER_FROM_CHECKPOINT,
        '检测到状态不完整或数据校验异常；请从检查点恢复或只读重建权威状态后核对，禁止盲目覆盖。',
    ),
    error_entry(
        'SESSION_TASK_SCAN_INVALID', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'SESSION_TASK_SCOPE_MISMATCH', 'authorization',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    error_entry(
        'SESSION_TASK_WINDOW_TRUNCATED', 'orchestration',
        RecoveryAction.RECOVER_FROM_CHECKPOINT,
        '检测到状态不完整或数据校验异常；请从检查点恢复或只读重建权威状态后核对，禁止盲目覆盖。',
    ),
    error_entry(
        'SUBAGENT_NOT_FOUND', 'orchestration',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    *error_entries_with_hint(
        (
            'SUBAGENT_NOT_RUNNING',
            'SUBAGENT_REVISION_CONFLICT',
        ),
        'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    *error_entries_with_hint(
        (
            'SUBAGENT_TRANSCRIPT_NOT_RECORDED',
            'SUBAGENT_TRANSCRIPT_UNREADABLE',
        ),
        'execution',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'TASK_INPUT_CANCELLED', 'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'TASK_INPUT_CAPACITY_EXCEEDED', 'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'TASK_LEARNING_BRIDGE_INVALID_RESULT', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'TASK_LINK_UNREADABLE', 'orchestration',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'TASK_RECEIPT_UNCONFIRMED', 'evidence',
        RecoveryAction.MANUAL_REVIEW,
        '操作或状态结果尚未确认；请先只读查询权威状态或回执核实实际结果，严禁直接原样重试。',
    ),
    error_entry(
        'TASK_SUCCESSOR_BINDING_INVALID', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'TASK_SUCCESSOR_CONFLICT', 'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'THREAD_ARCHIVED', 'persistence',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'THREAD_BUSY', 'transient',
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        '相关资源或任务正在执行；请等待现有操作释放后再检查状态并决定是否继续。',
        retryable=True,
    ),
    error_entry(
        'THREAD_SCAN_FAILED', 'runtime',
        RecoveryAction.CHANGE_STRATEGY,
        '执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
    ),
    error_entry(
        'THREAD_SCAN_INCOMPLETE', 'runtime',
        RecoveryAction.RECOVER_FROM_CHECKPOINT,
        '检测到状态不完整或数据校验异常；请从检查点恢复或只读重建权威状态后核对，禁止盲目覆盖。',
    ),
    error_entry(
        'THREAD_STORE_UNREADABLE', 'persistence',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'THREAD_SUCCESSOR_CHANNEL_AMBIGUOUS', 'runtime',
        RecoveryAction.MANUAL_REVIEW,
        '操作或状态结果尚未确认；请先只读查询权威状态或回执核实实际结果，严禁直接原样重试。',
    ),
    error_entry(
        'THREAD_SUCCESSOR_CHANNEL_MISMATCH', 'validation',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'THREAD_SUCCESSOR_CLAIM_UNAVAILABLE', 'runtime',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'THREAD_SUCCESSOR_CYCLE', 'runtime',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'THREAD_SUCCESSOR_HOP_LIMIT', 'resource',
        RecoveryAction.REPORT_BLOCKER,
        '触及配额或容量上限；请清理过期产物、缩小批次规模或向调用方上报资源限制。',
    ),
    *error_entries_with_hint(
        (
            'THREAD_SUCCESSOR_MISSING',
            'THREAD_SUCCESSOR_OWNER_REQUIRED',
        ),
        'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'THREAD_WINDOW_TRUNCATED', 'runtime',
        RecoveryAction.RECOVER_FROM_CHECKPOINT,
        '检测到状态不完整或数据校验异常；请从检查点恢复或只读重建权威状态后核对，禁止盲目覆盖。',
    ),
    error_entry(
        'TURN_EXTRACTION_EMPTY_CANDIDATES', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'TURN_HISTORY_IDENTITY_MISMATCH', 'authorization',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    error_entry(
        'TURN_HISTORY_UNREADABLE', 'runtime',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'TURN_OWNER_SCOPE_MISMATCH', 'validation',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    *error_entries_with_hint(
        (
            'TURN_SEARCH_INVALID_FILTER',
            'TURN_TOOL_ARGUMENTS_INVALID',
        ),
        'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'PARENT_TERMINAL_UNPROVEN', 'state',
        RecoveryAction.MANUAL_REVIEW,
        '根任务或直属父级终态尚未通过权威状态源证实，能力请求保持 OPEN 未提前结算；请先核实或等待父级终态确认。',
    ),
    error_entry(
        "GATEWAY_HISTORY_ROOT_MISSING", "storage",
        RecoveryAction.REPAIR,
        "会话存储缺少规范 storage.root，历史修复未开始；修正宿主 ConversationStore 装配后重新加载原线程，勿新建旁路历史。",
    ),
    error_entry(
        "GATEWAY_REPAIR_QUARANTINE_FAILED", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "坏历史修复包的隔离失败，原包仍须保留且不能当作已消费；核对修复目录权限和错误回执，先完成隔离再继续该包。",
    ),
    error_entry(
        "GATEWAY_RESTART_POLICY_INVALID", "validation",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "重启排空策略无效，未开始交接；设置 gateway_restart_mode 为 fast 或 graceful，fast_timeout_seconds 为正有限数后重新请求。",
    ),
    error_entry(
        "GATEWAY_RESTART_WRITES_UNSETTLED", "state",
        RecoveryAction.MANUAL_REVIEW,
        "重启等待结束时工具写入仍未退，已撤销本次交接并复位准入；核对原未结操作与进程身份，禁止把超时当作零副作用或盲目再重启。",
    ),
    error_entry(
        "INPUT_RECEIPT_CLIENT_DIGEST_MISMATCH", "data_corruption",
        RecoveryAction.REPORT_BLOCKER,
        "回执字段 prepared_request.metadata.client_input_digest 校验失败；已消费的不需要重放，terminal_unknown 先用 audit_records message_lifecycle 核对，禁止原样重放。",
    ),
    error_entry(
        "INPUT_RECEIPT_CLIENT_DIGEST_MISSING", "data_corruption",
        RecoveryAction.REPORT_BLOCKER,
        "回执字段 client_input_digest 校验失败；已消费的不需要重放，terminal_unknown 先用 audit_records message_lifecycle 核对，禁止原样重放。",
    ),
    error_entry(
        "STEER_REPLAY_PROVENANCE_INVALID", "data_corruption",
        RecoveryAction.REPORT_BLOCKER,
        "本次重放未执行业务。请核对原 owner、原插话及入口回执的消息生命周期再决定是否重发。",
    ),
    error_entry(
        "INPUT_RECEIPT_EMPTY", "data_corruption",
        RecoveryAction.REPORT_BLOCKER,
        "回执文件(<file>)为空或损坏；已消费的不需要重放，terminal_unknown 先用 audit_records message_lifecycle 核对，禁止原样重放。",
    ),
    error_entry(
        "INPUT_RECEIPT_LEGACY_SCHEMA", "data_corruption",
        RecoveryAction.REPORT_BLOCKER,
        "回执字段 schema_version 校验失败（旧版格式需按原输入迁移）；已消费的不需要重放，terminal_unknown 先用 audit_records message_lifecycle 核对，禁止原样重放。",
    ),
    error_entry(
        "INPUT_RECEIPT_OWNER_BINDING_INVALID", "data_corruption",
        RecoveryAction.REPORT_BLOCKER,
        "回执字段 prepared_request.host_request_owner.v1 校验失败（格式无效）；已消费的不需要重放，terminal_unknown 先用 audit_records message_lifecycle 核对，禁止原样重放。",
    ),
    error_entry(
        "INPUT_RECEIPT_OWNER_BINDING_MISMATCH", "data_corruption",
        RecoveryAction.REPORT_BLOCKER,
        "回执字段 prepared_request.host_request_owner.v1 校验失败（归属不一致）；已消费的不需要重放，terminal_unknown 先用 audit_records message_lifecycle 核对，禁止原样重放。",
    ),
    error_entry(
        "INPUT_RECEIPT_OWNER_STORE_UNSAFE", "state",
        RecoveryAction.MANUAL_REVIEW,
        "原 owner 会话库路径未通过身份核验；检查规范根、目录与链接，修复后沿原消息回执继续对账。",
    ),
    error_entry(
        "INPUT_RECEIPT_PAYLOAD_DIGEST_MISMATCH", "data_corruption",
        RecoveryAction.REPORT_BLOCKER,
        "回执字段 prepared_payload_digest 校验失败；已消费的不需要重放，terminal_unknown 先用 audit_records message_lifecycle 核对，禁止原样重放。",
    ),
    error_entry(
        "INPUT_RECEIPT_PREPARED_ID_MISMATCH", "data_corruption",
        RecoveryAction.REPORT_BLOCKER,
        "回执字段 prepared_request.id 校验失败；已消费的不需要重放，terminal_unknown 先用 audit_records message_lifecycle 核对，禁止原样重放。",
    ),
    error_entry(
        "INPUT_RECEIPT_REQUEST_ID_MISSING", "data_corruption",
        RecoveryAction.REPORT_BLOCKER,
        "回执字段 request_id 校验失败；已消费的不需要重放，terminal_unknown 先用 audit_records message_lifecycle 核对，禁止原样重放。",
    ),
    error_entry(
        "INPUT_RECEIPT_SCHEMA_UNSUPPORTED", "data_corruption",
        RecoveryAction.REPORT_BLOCKER,
        "回执字段 schema_version 校验失败（不受支持的格式版本）；已消费的不需要重放，terminal_unknown 先用 audit_records message_lifecycle 核对，禁止原样重放。",
    ),
    error_entry(
        "INPUT_RECEIPT_STATE_INVALID", "data_corruption",
        RecoveryAction.REPORT_BLOCKER,
        "回执字段 state 校验失败；已消费的不需要重放，terminal_unknown 先用 audit_records message_lifecycle 核对，禁止原样重放。",
    ),
    error_entry(
        "INPUT_RECEIPT_TIMESTAMP_INVALID", "data_corruption",
        RecoveryAction.REPORT_BLOCKER,
        "回执字段 updated_at 校验失败；已消费的不需要重放，terminal_unknown 先用 audit_records message_lifecycle 核对，禁止原样重放。",
    ),
    error_entry(
        "INPUT_RECEIPT_TRANSPORT_REQUIRES_V3", "data_corruption",
        RecoveryAction.REPORT_BLOCKER,
        "回执字段 transport 校验失败（仅 v3 回执允许携带）；已消费的不需要重放，terminal_unknown 先用 audit_records message_lifecycle 核对，禁止原样重放。",
    ),
    error_entry(
        "INPUT_RECEIPT_UNCLASSIFIED", "data_corruption",
        RecoveryAction.REPORT_BLOCKER,
        "回执字段未归类或存在未知损坏；已消费的不需要重放，terminal_unknown 先用 audit_records message_lifecycle 核对，禁止原样重放。",
    ),
    error_entry(
        "INPUT_RECEIPT_UNREADABLE", "data_corruption",
        RecoveryAction.REPORT_BLOCKER,
        "回执字段(<json>)解析或读取失败；已消费的不需要重放，terminal_unknown 先用 audit_records message_lifecycle 核对，禁止原样重放。",
    ),
    error_entry(
        "PARENT_MISMATCH", "authorization",
        RecoveryAction.REPORT_BLOCKER,
        "能力请求的父级身份与规范执行链不符，未结算；核对准确 parent_run_id/root_task_id 与原请求绑定，不猜其它父级。",
    ),
    error_entry(
        "PARENT_TERMINAL_PROVEN", "state",
        RecoveryAction.NONE,
        "原规范父级终态已通过结构化来源核实；这只是核验结果，是否已结算仍读取 applied/effect_outcome，不重放原业务。",
    ),
    error_entry(
        "RUN_GENERATION_CHANGED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "规范运行代次已变化，旧投影未获清理；重新读取同 run_id 的准确代次并预览，勿将旧证明用于新 attempt。",
    ),
    error_entry(
        "SESSION_TASK_LEARNING_METADATA_INVALID", "validation",
        RecoveryAction.MANUAL_REVIEW,
        "会话任务的学习元数据格式无效，本条来源未获学习或清理许可；核对该 TaskLink 的结构化字段与错误回执，勿把坏数据当作无候选。",
    ),
    error_entry(
        "TASK_IDENTITY_MISMATCH", "authorization",
        RecoveryAction.REPORT_BLOCKER,
        "规范状态的 task_id/归属与待核投影不符，未清理目标；核对准确任务和运行绑定，勿借路径名称补身份。",
    ),
    error_entry(
        "THREAD_INDEX_CONFIG_SCOPE_MISMATCH", "authorization",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "线程索引配置的 owner 范围与维护请求不符，未维护该索引；使用同 owner 的正式配置与 HomePaths，不复用其它 owner 配置。",
    ),
    error_entry(
        "THREAD_INDEX_MAINTENANCE_DEFERRED", "storage",
        RecoveryAction.REPORT_BLOCKER,
        "线程索引本拍维护延期，未声明索引完整；核对回执 error_type，按原游标与预算后续维护，不把延期当作无会话。",
    ),
    error_entry(
        "THREAD_INDEX_PARTIAL", "resource",
        RecoveryAction.CONTINUE,
        "线程列表只覆盖当前有限页，未读线程仍未知；按 next_cursor 继续读取并合并结构化覆盖，勿提前报告完整列表。",
    ),
    error_entry(
        "THREAD_INDEX_RECORD_TOO_LARGE", "resource",
        RecoveryAction.CHANGE_STRATEGY,
        "该线程规范元数据超过索引单条读取预算，未将它当作不存在；核对准确 thread_id 的记录大小，修复来源或显式预算后重建。",
    ),
    error_entry(
        "WAKE_PAGE_UNAVAILABLE", "storage",
        RecoveryAction.REPORT_BLOCKER,
        "唤醒页读取失败，本页未取得完整唤醒状态；核对 cause 及原唤醒目录，沿正式恢复流程处理，不补发或删除未知信号。",
    ),
    error_entry(
        "WAKE_RECORD_UNREADABLE", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "准确唤醒记录无法读取，未认定其已消费；核对 wake_signal_id 对应原记录与 cause，保留信号并修复读取，勿重复发起业务。",
    ),
    error_entry(
        "CONTROL_SERVICE_UNAVAILABLE", "state",
        RecoveryAction.REPORT_BLOCKER,
        "宿主停止控制服务未初始化，本次停止未执行；核对Gateway服务装配后再提交，不改用其它入口或强制结束进程绕过。",
    ),
    error_entry(
        "CONVERSATION_LANE_DEFERRED", "resource",
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        "本请求未取得会话车道，尚无模型或工具动作；等待宿主重新调度同一请求，按原请求号查询。",
    ),
    error_entry(
        "GATEWAY_HISTORY_LEDGER_VERSION_BUSY", "resource",
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        "原历史账本版本暂不可稳定读取；等待同一会话的写者完成，再用原请求号查询现有结果。",
    ),
    error_entry(
        "GATEWAY_HISTORY_RECOVERY_PROOF_UNAVAILABLE", "state",
        RecoveryAction.MANUAL_REVIEW,
        "旧回合缺少原执行代次或退出证明，本次未调用模型；核对原请求的执行编号、会话领用代次和退出回执后再恢复。",
    ),
    error_entry(
        "GATEWAY_HISTORY_WAIT_GATEWAY_MISMATCH", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "查询宿主与原待核请求不属同一网关根；在原网关查询同一请求的历史修复状态。",
    ),
    error_entry(
        "GATEWAY_HISTORY_WAIT_NAMESPACE_CHANGED", "state",
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        "读取时原历史目录的身份变化，现有快照未获核验；检查原请求的目录代次后重新读取状态。",
    ),
    error_entry(
        "GATEWAY_HISTORY_WAIT_NAMESPACE_UNSAFE", "path",
        RecoveryAction.FIX_PATH_WITHIN_ALLOWED_ROOTS,
        "原历史目录不满足安全路径核验，未取用其记录；由宿主检查目录类型及链接，同一规范位置恢复后重新读。",
    ),
    error_entry(
        "GATEWAY_HISTORY_WAIT_OWNER_UNAVAILABLE", "permission",
        RecoveryAction.MANUAL_REVIEW,
        "原请求的 owner 或可验证宿主不可用；核对请求冻结身份及网关装配，再查询原回执。",
    ),
    error_entry(
        "GATEWAY_LOCK_BUSY", "resource",
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        "原请求的锁等待预算已尽；用原请求或操作编号查询已产生的效果，没有执行证明时保留不确定状态。",
    ),
    error_entry(
        "GATEWAY_PROJECTION_READ_DEFERRED", "resource",
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        "前置投影因暂态资源约束未能读取，尚未执行正文；等待调度器推进同一请求，用原请求号查询。",
    ),
    error_entry(
        "GATEWAY_QUEUED_STOP_CLEANUP_PENDING", "execution",
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        "原排队停止已进入结算，旧领取或占位仍待核实清理；查询原停止回执，等待原收尾责任完成。",
    ),
    error_entry(
        "GATEWAY_OLD_TERMINAL_PROJECTION_UNPROVEN", "state",
        RecoveryAction.REPORT_BLOCKER,
        "旧终态缺少一致的完成凭据，不等于原件损坏。保留原件，等同键更新或按小时复核完成标记，不重发原请求。",
    ),
    error_entry(
        "GATEWAY_TERMINAL_AUTHORITY_CORRUPT", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "原终态事实源损坏，无法签发最终状态；保留原文件并按原请求号恢复权威终态，避免重跑业务。",
    ),
    error_entry(
        "GATEWAY_TERMINAL_CLOSEOUT_INTENT_CONFLICT", "state",
        RecoveryAction.MANUAL_REVIEW,
        "来报与冻结的终答冲突，本次未发布新结算意图；核对同一请求的原终答和代次，不覆盖原事实。",
    ),
    error_entry(
        "GATEWAY_TERMINAL_CLOSEOUT_INTENT_UNAVAILABLE", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "原执行已返回，终态结算责任未确认发表；用原请求号核对原响应与结算意图，保留待收尾状态。",
    ),
    error_entry(
        "GATEWAY_TERMINAL_RECORD_UNAVAILABLE", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "读取原终态归档失败，本次查询无写入；核对 result_load_error 和归档，按原请求号重新读取。",
    ),
    error_entry(
        "BACKGROUND_AGENT_MAINTENANCE_OWNER_STORE_MISMATCH", "permission",
        RecoveryAction.FIX_PATH_WITHIN_ALLOWED_ROOTS,
        "规范会话库越出维护 owner 的根目录，未执行该维护。检查此 owner 的会话路径和宿主配置。",
    ),
    error_entry(
        "BACKGROUND_AGENT_QUOTA_GENERATION_CHANGED", "state",
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        "后台代理额度库在读页期间换代，该页未获核验。等待原 owner 的索引发布后从同一范围重查，额度保持未知。",
    ),
    error_entry(
        "BACKGROUND_AGENT_QUOTA_UNREADABLE", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "后台代理额度库未通过普通文件与单链接核验。检查原 owner 的库路径和权限，维护暂停到可核验时。",
    ),
    error_entry(
        "BACKGROUND_CONTROLLER_ALIAS_UNRESOLVED", "state",
        RecoveryAction.MANUAL_REVIEW,
        "无法把后台控制者别名解析成原 owner 的规范身份。核对当前控制者的已登记绑定，再访问该代理。",
    ),
    error_entry(
        "CONVERSATION_MAILBOX_FULL", "resource",
        RecoveryAction.CHANGE_STRATEGY,
        "消息未进入会话邮箱。按回执中队列或字节限制等待同一邮箱释放，超大消息需先缩小。",
    ),
    error_entry(
        "CONVERSATION_STATUS_COVERAGE_UNKNOWN", "state",
        RecoveryAction.MANUAL_REVIEW,
        "当前会话状态证据不完整。查看 coverage_gaps 的来源诊断，恢复原来源后重新查询同一会话。",
    ),
    error_entry(
        "CONVERSATION_THREAD_UNREADABLE", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "技术续跑无法读取规范线程。保留原续跑归属，核对该会话的线程和读取错误后继续。",
    ),
    error_entry(
        "GATEWAY_ARCHIVE_INDEX_PENDING", "resource",
        RecoveryAction.RETRY_AFTER_BACKOFF,
        "终态档案索引覆盖仍在初始化。等待原索引发布后按同一 request_id 查询结果。",
        retryable=True,
    ),
    error_entry(
        "GATEWAY_HISTORY_REPAIR_FAILED", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "会话历史修复失败，本次执行预检未通过。查看原线程历史修订和底层错误后继续原请求。",
    ),
    error_entry(
        "GATEWAY_HISTORY_REPAIR_STALLED", "state",
        RecoveryAction.MANUAL_REVIEW,
        "历史修复切片既未推进也没有可确认的短暂等待原因。核对原线程的规范历史、修订和修复游标。",
    ),
    error_entry(
        "GATEWAY_HISTORY_REQUIRED_REVISION_MISSING", "state",
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        "预检无法确认本次执行所需的历史修订。保留原请求，等待宿主重新核对该会话的历史版本。",
    ),
    error_entry(
        "GATEWAY_HISTORY_WAIT_BINDING_INVALID", "contract",
        RecoveryAction.MANUAL_REVIEW,
        "历史等待记录的绑定字段无法核验。按原 request_id 检查持久回执和必要修订。",
    ),
    error_entry(
        "GATEWAY_HISTORY_WAIT_THREAD_INVALID", "validation",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "历史等待记录缺少有效线程标识。核实原请求的规范线程绑定后重新查询等待状态。",
    ),
    error_entry(
        "GATEWAY_CONTROL_IO_BUSY", "resource",
        RecoveryAction.RETRY_AFTER_BACKOFF,
        "本地读写资源暂时不足，控制操作尚未生效。保留原消息身份，等待资源释放后重试。",
        retryable=True,
    ),
    error_entry(
        "GATEWAY_CONTROL_ACTIVITY_UNAVAILABLE", "state",
        RecoveryAction.RETRY_AFTER_BACKOFF,
        "无法核验原会话的活动请求，控制命令尚未执行。请稍后按原会话与操作重试。",
        retryable=True,
    ),
    error_entry(
        "GATEWAY_HTTP_ROUTE_FAILED", "runtime",
        RecoveryAction.MANUAL_REVIEW,
        "请按 effect_outcome 确认原操作状态，有 status_path 时先查询。确认未执行后，检查 Gateway 日志并修复再重试。",
    ),
    error_entry(
        "GATEWAY_REQUEST_BODY_TOO_LARGE", "resource",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "请求体超过 Gateway 字节上限。请缩减请求体，或改用附件或产物传递大内容。",
    ),
    error_entry(
        "INVALID_CONTENT_LENGTH", "protocol",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "请只发送一个 Content-Length，使用 ASCII 非负十进制整数填写请求体的准确字节数。",
    ),
    error_entry(
        "OWNER_POOL_CAPACITY_EXCEEDED", "resource",
        RecoveryAction.RETRY_AFTER_BACKOFF,
        "Gateway 用户执行池已满，当前会话尚未切换。请等待容量释放后重试。",
        retryable=True,
    ),
    error_entry(
        "GATEWAY_HTTP_PARK_LIMIT", "resource",
        RecoveryAction.RETRY_AFTER_BACKOFF,
        "读取等候容量已满，本次没有登记等候。保留原游标，等待名额后重读，或提交 wait=0 查询当前页。",
        retryable=True,
    ),
    error_entry(
        "GATEWAY_HTTP_PARK_UNAVAILABLE", "resource",
        RecoveryAction.CHANGE_STRATEGY,
        "读取等候任务无法启动或发表。保留原游标使用 wait=0 重读，持续失败时核对返回的调度异常。",
    ),
    error_entry(
        "GATEWAY_HTTP_READ_DEADLINE_EXPIRED", "resource",
        RecoveryAction.RETRY_AFTER_BACKOFF,
        "只读查询超过时限且未提交业务变更。按原身份和范围重新查询，可缩小一页读取量。",
        retryable=True,
    ),
    error_entry(
        "GATEWAY_HTTP_RESUME_UNAVAILABLE", "resource",
        RecoveryAction.RETRY_AFTER_BACKOFF,
        "在原限时内未取得可继续送出的通知页。保留同一已认证会话与上次有效游标后重读。",
        retryable=True,
    ),
    error_entry(
        "GATEWAY_INBOX_ADMISSION_BUSY", "resource",
        RecoveryAction.RETRY_AFTER_BACKOFF,
        "入队账本正忙，请求未受理。等待 Retry-After 后使用同一请求 ID 重试。",
        retryable=True,
    ),
    error_entry(
        "GATEWAY_INBOX_ADMISSION_UNAVAILABLE", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "入队账本未通过核验，请求未受理。按日志核对 SQLite 与原账本身份，恢复后以同一请求 ID 提交。",
    ),
    error_entry(
        "GATEWAY_INBOX_PAYLOAD_TOO_LARGE", "resource",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "请求超过入队字节上限，未受理。按 bound 和 limit 缩小请求后用新请求 ID 提交。",
    ),
    error_entry(
        "GATEWAY_INBOX_RECHECK_DEFERRED", "notice",
        RecoveryAction.WAIT_FOR_LOCAL_PROGRESS,
        "网关内部复核尚未确认入队票据已归还，票据已保留。等待网关自动复核；按原请求 ID 查看回执，不要重复提交。",
    ),
    error_entry(
        "GATEWAY_INBOX_SATURATED", "resource",
        RecoveryAction.RETRY_AFTER_BACKOFF,
        "原 owner 或网关的队列容量已满，请求未受理。等待 Retry-After 后用同一请求 ID 重试。",
        retryable=True,
    ),
    error_entry(
        "GATEWAY_LIST_BUSY", "resource",
        RecoveryAction.RETRY_AFTER_BACKOFF,
        "此方法或 owner 的查询席位已满，本次查询未开始。等待 Retry-After 后仅重发同一只读查询。",
        retryable=True,
    ),
    error_entry(
        "GATEWAY_PROGRESS_SOURCE_UNAVAILABLE", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "源进度归档无法读取，游标未推进。核对原请求进度存储后从同一 since 游标读取。",
    ),
    error_entry(
        "INPUT_RECEIPT_IO_UNAVAILABLE", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "输入回执发生 I/O 错误，效果可能尚未确认。按原 request_id 检查回执字段和落盘状态。",
    ),
    error_entry(
        "INPUT_RECONCILE_CURSOR_COMMIT_FAILED", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "输入对账的游标提交失败。核实原游标和已记录的逐条结算后由对账车道继续。",
    ),
    error_entry(
        "INPUT_RECONCILE_PAGE_UNAVAILABLE", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "输入对账无法取得权威页。核对 stage、原回执及当前游标后让原对账车道按已确认位置继续。",
    ),
    error_entry(
        "INPUT_RECONCILE_PROJECTION_UNAVAILABLE", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "输入对账的派生索引不可用。依据 reason 核实投影代次及原回执，保留已确认结算和待恢复条目。",
    ),
    error_entry(
        "INPUT_STATUS_UNAVAILABLE", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "本次无法核验输入回执。按返回的 reason 修复原回执读取，再用原 request_id 读取输入状态。",
    ),
    error_entry(
        "SESSION_LIST_PROJECTION_UNAVAILABLE", "storage",
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        "会话列表的派生索引无法读取，本次读取未开始。等待原索引维护后重新查询同一会话范围。",
    ),
    error_entry(
        "SESSION_LIST_PUBLICATION_POSITION_INVALID", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "会话列表已发布页头的 task_change_position 字段无法解析为整数，未改写原行；请修复留存的发布页头后再读取。",
    ),
    error_entry(
        "INPUT_TURN_REF_TERMINAL_SOURCE_CONFLICT", "data_corruption",
        RecoveryAction.REPORT_BLOCKER,
        "输入回合引用对应的终态原件与留存库字节不一致，本次已保护并保留原件；请核对同一请求的终态文件与留存记录后再清理。",
    ),
    error_entry(
        "SESSION_LIST_SOURCE_CHANGED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "会话列表中的源记录或定位信息已经变化，该页只覆盖已核实条目。按原范围读取新的页面。",
    ),
    error_entry(
        "SESSION_LIST_SOURCE_TOO_LARGE", "resource",
        RecoveryAction.CHANGE_STRATEGY,
        "单条会话源记录超过页面可读取字节预算。通过原线程详情核对该记录或修复超限源。",
    ),
    error_entry(
        "THREAD_CURSOR_STALLED", "state",
        RecoveryAction.MANUAL_REVIEW,
        "线程分页的续点未推进。检查当前来源页与游标并刷新原范围，保持缺口可见。",
    ),
    error_entry(
        "GATEWAY_HISTORY_THREAD_APPEND_BUSY", "resource",
        RecoveryAction.RETRY_AFTER_BACKOFF,
        "同一会话正有追加写入持有线程追加锁，本次历史修复未开始（not_started）、转写未改动；等该追加完成后按原线程重试修复，不要强取该锁。",
        retryable=True,
    ),
    error_entry(
        "RECOVERY_PENDING", "state",
        RecoveryAction.MANUAL_REVIEW,
        "目标 runtime.db 存在未完成的恢复或抢救标记，本次未执行降级；请先在原版本完成恢复确认后再重新执行离线回退准备。",
    ),

    # 生产入口已发射并有独立恢复动作的错误。
    error_entry(
        "ACTIVE_SERVICE_SELF_STOP_BLOCKED", "permission",
        RecoveryAction.CHANGE_STRATEGY,
        "当前代理不能停止承载本次运行的服务；请在原宿主使用已授权的服务管理入口。",
    ),
    error_entry(
        "AGENT_VIEW_UNAVAILABLE", "state",
        RecoveryAction.REPORT_BLOCKER,
        "代理状态视图当前不可读取；在同一会话用原运行标识核查 Gateway 状态。",
    ),
    error_entry(
        "CHILDREN_UNAVAILABLE", "state",
        RecoveryAction.REPORT_BLOCKER,
        "当前代理树的子运行列表不可读取；刷新原 run_id 的观察数据并保留未知范围。",
    ),
    error_entry(
        "CURRENT_EXECUTION_DENIED", "permission",
        RecoveryAction.REQUEST_PERMISSION,
        "当前用户不能查看该执行体；核对原 owner、运行标识与读取授权。",
    ),
    error_entry(
        "CURRENT_EXECUTION_SCOPE_MISMATCH", "permission",
        RecoveryAction.REPORT_BLOCKER,
        "执行体的作用域与当前会话不符；返回原会话核对准确 run_id。",
    ),
    error_entry(
        "CURRENT_EXECUTION_UNKNOWN", "state",
        RecoveryAction.REPORT_BLOCKER,
        "当前执行体无法定位；核对原运行及宿主状态后刷新观察。",
    ),
    error_entry(
        "CURSOR_SCOPE_MISMATCH", "permission",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "当前分页范围与游标绑定的来源不一致；以同一身份和范围从首屏请求新游标。",
    ),
    error_entry(
        "GATEWAY_BACKGROUND_HANDOFF_RECOVERY_UNAVAILABLE", "state",
        RecoveryAction.REPORT_BLOCKER,
        "后台重启交接的恢复状态不可核验；检查原角色、待处理工作和交接回执后恢复。",
    ),
    error_entry(
        "GATEWAY_DRAIN_INCOMPLETE", "state",
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        "Gateway 排空尚未完成；查询原 Gateway 的活跃责任和停机回执，保留当前执行。",
    ),
    error_entry(
        "GATEWAY_HISTORY_UNAVAILABLE", "state",
        RecoveryAction.REPORT_BLOCKER,
        "Gateway 历史不可读取；核对原会话记录和 Gateway 健康状态后重新查询。",
    ),
    error_entry(
        "GATEWAY_INVALID_JSON", "protocol",
        RecoveryAction.REPORT_BLOCKER,
        "Gateway 收到或返回的 JSON 不符合原通信合同；核对原 HTTP 回执、客户端版本和内容格式。",
    ),
    error_entry(
        "GATEWAY_RESTART_BACKGROUND_RECOVERY_UNCONFIRMED", "state",
        RecoveryAction.MANUAL_REVIEW,
        "重启交接没有后台恢复证明；检查原代进程与后台状态，确认前保留原交接记录。",
    ),
    error_entry(
        "GATEWAY_RESTART_MARKER_UNAVAILABLE", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "Gateway 重启记录不可读取；核查原代进程身份和原重启请求的处理结果。",
    ),
    error_entry(
        "GATEWAY_RESTART_REQUEST_EXPIRED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "原 Gateway 重启请求已过期；核对当前 Gateway 代次和运行状态后重新发起控制。",
    ),
    error_entry(
        "ORPHAN_PTY_EXIT_UNCONFIRMED", "execution",
        RecoveryAction.MANUAL_REVIEW,
        "孤立终端尚无可信退出证明；核对原 PTY 标识、进程组和退出记录后处理配额。",
    ),
    error_entry(
        "OWNER_HOME_LOCATION_CONFLICT", "state",
        RecoveryAction.MANUAL_REVIEW,
        "同一 owner 的候选数据位置冲突；核查规范根路径与现有绑定，确认前保留各处原件。",
    ),
    error_entry(
        "OWNER_WAKE_RECORD_UNREADABLE", "storage",
        RecoveryAction.REPORT_BLOCKER,
        "原 owner 唤醒记录无法读取；检查原队列路径和唤醒标识后恢复查询。",
    ),
    error_entry(
        "PROJECTION_ARCHIVE_UNCONFIRMED", "state",
        RecoveryAction.MANUAL_REVIEW,
        "代理归档投影的出版状态尚不可核实；核对原运行、归档索引与实际记录。",
    ),
    error_entry(
        "PROJECTION_DISCOVERY_UNAVAILABLE", "state",
        RecoveryAction.REPORT_BLOCKER,
        "代理投影无法定位原登记范围；核实原运行和归档索引来源。",
    ),
    error_entry(
        "REQUEST_ID_INVALID", "validation",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "请求标识格式不合法；使用原 Gateway 回执提供的准确 request_id 查询。",
    ),
    error_entry(
        "REQUEST_NOT_FOUND", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "当前范围没有该请求的记录；核对原 Gateway、身份和准确请求编号。",
    ),
    error_entry(
        "RUNNER_EXIT_UNCONFIRMED", "execution",
        RecoveryAction.MANUAL_REVIEW,
        "原执行者进程的退出尚无法核验；检查原进程身份和运行回执，确认前保留占用。",
    ),
    error_entry(
        "RUNNER_TOOL_EXIT_UNCONFIRMED", "execution",
        RecoveryAction.MANUAL_REVIEW,
        "工具执行体退出尚未核实；检查原运行及工具操作状态，确认前勿重发或清理占用。",
    ),
    error_entry(
        "RUNTIME_ARCHIVE_RESULT_BODY_UNAVAILABLE", "storage",
        RecoveryAction.REPORT_BLOCKER,
        "归档工具回执正文不可读取；核对原运行和操作引用以及归档介质。",
    ),
    error_entry(
        "RUNTIME_ARCHIVE_STATE_INVALID", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "运行归档状态无法核验；保留原归档和操作回执并检查迁移记录。",
    ),
    error_entry(
        "RUN_OBSERVATION_UNAVAILABLE", "state",
        RecoveryAction.REPORT_BLOCKER,
        "运行观测当前不可用；核对原 run_id、空间归属及 Gateway 状态。",
    ),
    error_entry(
        "STALE_ATTEMPT_STATE_REFRESH_FAILED", "state",
        RecoveryAction.MANUAL_REVIEW,
        "原尝试的运行状态刷新失败；重新核对准确 run_id、attempt_id 和原执行者状态。",
    ),
    error_entry(
        "SUBAGENT_READONLY_STALL", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "子代理的重复只读调用未取得进展；查看原运行和证据，改用能够验证当前任务的动作。",
    ),
    error_entry(
        "TASK_ATTEMPT_ACTIVE", "state",
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        "原任务尝试仍活跃；查看该尝试的状态或从原控制入口等待终态。",
    ),
    error_entry(
        "TASK_CLEANUP_UNCONFIRMED", "execution",
        RecoveryAction.MANUAL_REVIEW,
        "任务原执行体的清理尚无法核验；先查原尝试、进程退出和清理回执。",
    ),
    error_entry(
        "TASK_CONTROL_CHANGED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "任务控制记录已变化；刷新该任务与尝试状态后重新选择允许的动作。",
    ),
    error_entry(
        "TASK_CONTROL_IDENTITY_CONFLICT", "state",
        RecoveryAction.MANUAL_REVIEW,
        "任务控制绑定与执行身份冲突；核对原 run、task 和 attempt 后按原会话继续。",
    ),
    error_entry(
        "TASK_CONTROL_MISSING", "state",
        RecoveryAction.REPORT_BLOCKER,
        "找不到目标任务的控制记录；确认当前 owner、线程与任务标识后重新读取。",
    ),
    error_entry(
        "TASK_LINEAGE_CHANGED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "任务谱系在控制准备期间变化；重新读取原任务及运行绑定，再选择允许的控制动作。",
    ),
    error_entry(
        "TASK_NOT_PAUSED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "任务当前状态不满足恢复动作；查询最新任务状态并采用该状态允许的操作。",
    ),
    error_entry(
        "TASK_TELEMETRY_LIFECYCLE_UNCONFIRMED", "state",
        RecoveryAction.REPORT_BLOCKER,
        "任务遥测缺少可信生命周期证明；核对原任务记录和运行状态，保留覆盖未知。",
    ),
    error_entry(
        "TASK_TELEMETRY_RECORD_UNREADABLE", "storage",
        RecoveryAction.REPORT_BLOCKER,
        "任务遥测的原记录不可读；使用原任务、运行和工具调用标识核查归档来源。",
    ),
    error_entry(
        "TELEMETRY_PROJECTION_UNAVAILABLE", "state",
        RecoveryAction.REPORT_BLOCKER,
        "当前遥测投影无法读取；由原任务标识读取运行事实源并核对投影健康。",
    ),
    error_entry(
        "TREE_ROOT_NOT_OBSERVED", "state",
        RecoveryAction.REPORT_BLOCKER,
        "观察端尚未取得根运行记录；核对原 root_run_id 和准确会话后刷新。",
    ),
    error_entry(
        "TREE_UNAVAILABLE", "state",
        RecoveryAction.REPORT_BLOCKER,
        "代理树投影当前不可读取；核对原树根运行及 Gateway 读取状态。",
    ),
)
