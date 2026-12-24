"""文件、产物、持久化和版本迁移。"""

from ..recovery_actions import RecoveryAction
from .models import ErrorContract, error_entries_with_hint, error_entry

CONTRACTS: tuple[ErrorContract, ...] = (
    error_entry(
        "COMPACT_TOOL_INDEX_INCOMPLETE", "storage", RecoveryAction.WAIT_FOR_LOCAL_PROGRESS,
        "原始材料已保留。等原来源恢复可读后，手动重试原请求。",
    ),
    *(error_entry(
        code, "contract",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "托管留存文件家族目录、作用域或后缀定义不符合约定；核对准确家族定义与允许范围，不绕过路径校验。",
    )
      for code in (
        "KEPT_FAMILY_INVALID_DIR",
        "KEPT_FAMILY_INVALID_SCOPE",
        "KEPT_FAMILY_INVALID_SUFFIX",
    )),
    *(error_entry(
        code, "state",
        RecoveryAction.CHANGE_STRATEGY,
        "托管留存文件迁移跨根或所属分组不匹配；核对原根目录与分组记录，不跨根覆盖或强行移动。",
    )
      for code in (
        "KEPT_FILES_MOVE_CROSS_ROOT",
        "KEPT_FILES_MOVE_GROUP_MISMATCH",
    )),
    error_entry(
        "COLD_LOCATOR_INVALID", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "冷段索引的定位字段无法核验。保留原索引与源数据，先核对原段编号和字节范围。",
    ),
    error_entry(
        "COLD_REGISTERED_STORAGE_MISSING", "storage",
        RecoveryAction.REPORT_BLOCKER,
        "冷段索引对应的原储存文件缺失，读取结果不完整。核对原卷和登记路径，恢复原段后再查。",
    ),
    error_entry(
        "COLD_SEGMENT_COPY_MISMATCH", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "冷段副本的字节或摘要与登记不一致。保留原始来源和副本，核对原段后再恢复读取。",
    ),
    error_entry(
        "COLD_SEGMENT_LENGTH_CHANGED", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "冷段长度和已登记的长度不一致。保留原始来源，核对段文件和索引所属代次。",
    ),
    error_entry(
        "ARTIFACT_CHANGED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "原产物与固定版本或摘要已不一致；保留确切version/hash核对原登记，必要时由有权人重新正式上传。不要盲重试、切换到新版本或把新字节冒充旧版本。",
    ),
    error_entry(
        "VERSION_SCOPE_MISMATCH", "permission",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "请求的asset/version超出本轮冻结范围；使用本次已经授权并固定的准确asset_id与version_ref。不能修改冻结版本、扩大pins或用新版本替代旧版本。",
    ),
    error_entry(
        "ASSET_SCOPE_MISMATCH", "permission",
        RecoveryAction.CHANGE_STRATEGY,
        "该业务资产不属于当前绑定的space/project范围；只读取当前已授权范围内的资产，必要时由本人在已授权且范围合适的会话查询。不能改owner、声明ticket或扩大scope绕过。",
    ),
    error_entry(
        "ASSET_VERSION_NOT_FOUND", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "请求的已发布版本不存在；读取原资产版本索引并核对准确版本，不自动换成最新版本或补造历史。",
    ),
    error_entry(
        "ASSET_VERSION_CONFLICT", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "expected_latest与当前索引不一致；重新读取原索引并核对用户意图，不覆盖并发更新或盲目重放发布。",
    ),
    error_entry(
        "ASSET_HISTORY_BLOB_MISSING", "state",
        RecoveryAction.REPORT_BLOCKER,
        "版本记录引用的原始blob缺失；保留版本与引用并核对原存储，不补造内容、改指纹或把缺失当作空版本。",
    ),
    error_entry(
        "ASSET_HISTORY_QUOTA_EXCEEDED", "resource",
        RecoveryAction.CHANGE_STRATEGY,
        "当前owner的版本存储额度已满；核对用量及原保留策略，在授权范围处理，不换owner、删历史或绕过配额。",
    ),
    error_entry(
        "ASSET_REVISION_REQUIRED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "有依赖的资产更新必须显式提供expected_revision；读取准确版本和依赖后按原意图修改，不取消保护或直接覆盖。",
    ),
    error_entry(
        "ASSET_DRAFT_NOT_FOUND", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "原资产没有可发布草稿；核对准确资产及草稿状态，取得有效草稿后再显式发布，不补造草稿或绕过验证。",
    ),
    error_entry(
        "ASSET_STORE_DIRECT_WRITE_DENIED", "permission",
        RecoveryAction.CHANGE_STRATEGY,
        "文件工具不得直接写入受管资产目录；通过原 scripts 等受控入口修改，不用shell、链接或其他路径绕过。",
    ),
    error_entry(
        "ASSET_DEPENDENT_REPLAY_FAILED", "contract",
        RecoveryAction.CHANGE_STRATEGY,
        "依赖回放门未通过，晋升被拒绝；查看准确回放结果并修复原资产，不绕过验证门或自动发布未验证版本。",
    ),
    *(error_entry(
        code, "state",
        RecoveryAction.CHANGE_STRATEGY,
        "原状态、版本或目标与当前请求不一致；读取准确记录并保留已有执行事实，修正后由原入口继续，不补造状态或重放旧控制。",
    )
      for code in (
        "ASSET_REVISION_CONFLICT",
    )),
    error_entry(
        'ASSET_DELIVERY_FAILED', 'execution', RecoveryAction.MANUAL_REVIEW,
        '投递工具执行异常。只读查询可稍后再查一次；写动作先核对接收方的 asset_delivery(action="inbox")、目标启用状态或屏蔽名单。未确认前勿重发或重复变更。',
    ),
    error_entry(
        "FILE_SNAPSHOT_STALE", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "文件或目录已变化，旧快照及分页游标失效；重新读取目标取得新快照，不重放旧游标或据旧结果执行写入。",
        retryable=True,
    ),
    error_entry(
        "ASSET_DEPENDENCY_MISSING", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "核对原资产及缺失依赖的准确引用，在原授权范围修复依赖后再执行；不补造资产、不绕过依赖门或盲目重放。",
    ),
    error_entry(
        "WORKSPACE_CONTROL_INVALID", "contract",
        RecoveryAction.CHANGE_STRATEGY,
        "当前会话不满足目录切换或分叉命令的输入/状态要求；读取原会话及目录状态，修正准确参数，不凭正文猜目标或自动重复无效控制。",
    ),
    error_entry(
        "WORKSPACE_DIR_INVALID", "contract",
        RecoveryAction.CHANGE_STRATEGY,
        "原工作目录不存在、类型不符或不满足路径要求；核对准确目录及原权限，不自动创建替身目录、换owner或扩大路径范围。",
    ),
    error_entry(
        "WORKSPACE_REVISION_CONFLICT", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "工作目录版本已变化，旧控制未被接受；重新读取当前版本并核对用户意图后提交，不按旧版本盲重试或覆盖并发更新。",
    ),
    error_entry(
        "ARTIFACT_MISSING", "artifact",
        RecoveryAction.READ_ARTIFACT_REF,
        "产物引用缺失；先按 refs 查找，找不到再重建产物。",
        retryable=True,
    ),
    error_entry(
        "ARTIFACT_EXPIRED", "artifact",
        RecoveryAction.CHANGE_STRATEGY,
        "该工具输出正文已在执行结束且超过保留天数后按留存策略退休；别重试该 ref，按需重跑工具或读取原始来源。",
    ),
    error_entry(
        "ARTIFACT_REF_AS_WRITE_PATH", "artifact",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "写路径里用了逻辑引用编号（形如 gwreq-…:call_…），它不是文件/目录；读取用 read_artifact，写产物改到任务工作区路径后重试。",
    ),
    error_entry(
        "ARTIFACT_NOT_REGISTERED", "artifact",
        RecoveryAction.CHANGE_STRATEGY,
        "artifact ref 未在 tool_outputs index 注册；核对 ref 是否拼错/过期，或改用 read_file 读原文件。",
        retryable=True,
    ),
    error_entry(
        "ARTIFACT_PATH_OUTSIDE_TOOL_OUTPUTS", "path",
        RecoveryAction.CHANGE_STRATEGY,
        "已注册路径在 tool_outputs 之外，不能经 read_artifact 读；改用 read_file 读该文件。",
    ),
    error_entry(
        "ARTIFACT_NOT_EXTERNALIZED", "artifact",
        RecoveryAction.CHANGE_STRATEGY,
        "该工具输出未外置成可读 blob（compaction 期间 deferred 或低于阈值，index 记录 path 为空）；别重试该 ref，直接按 message 里的 source 用 read_file 读原始来源。",
    ),
    error_entry(
        "ARTIFACT_UNREADABLE", "artifact",
        RecoveryAction.CHANGE_STRATEGY,
        "读不出这个 artifact：多数是 artifact_ref 抄错了，原样复制工具结果里的 output_scoped_call_id（形如 <任务号>:<调用号>），"
        "不能填文件路径；编号无误时稍后重试一次。不要用 read_file 或命令去翻宿主的存储目录。",
        retryable=True,
    ),
    error_entry(
        "ARTIFACT_HASH_MISMATCH", "artifact",
        RecoveryAction.CHANGE_STRATEGY,
        "artifact 内容 hash 与元数据不符（可能损坏或被改写）；改用其他 ref。",
    ),
    error_entry(
        "ARTIFACT_TOO_LARGE", "artifact",
        RecoveryAction.CHANGE_STRATEGY,
        "目标内容超出大小上限；缩小抓取/写入范围、分块处理，或只保留必要部分。",
        retryable=True,
    ),
    error_entry(
        "ARTIFACT_VALIDATION_FAILED", "artifact",
        RecoveryAction.REPAIR_ARTIFACT_AGAINST_FINDINGS,
        "产物未通过校验；按校验 findings 修正内容或格式后重写产物。",
        retryable=True,
    ),
    error_entry(
        "ARTIFACT_BACKUP_FAILED", "artifact",
        RecoveryAction.RETRY,
        "写入前备份原文件失败；可重试，持续失败时检查磁盘空间或目标路径权限。",
        retryable=True,
    ),
    error_entry(
        "ARTIFACT_POSTCHECK_FAILED", "artifact",
        RecoveryAction.MANUAL_REVIEW,
        "命令已经执行，但产物复核或恢复副本校验失败；不要自动重试写操作，先人工核对产物和备份账本。",
    ),
    error_entry(
        'PACK_MCP_DISABLED', 'configuration', RecoveryAction.REQUEST_USER_INPUT,
        '能力包 MCP 总开关已关闭，本次未启用。调 user_config(action="view", key="capability_pack_mcp_enabled") 核对；经管理员明确批准后从授权设置入口打开，再启用能力包。',
    ),
    error_entry(
        "PACK_MCP_OWNER_UNSUPPORTED", "configuration",
        RecoveryAction.REPORT_BLOCKER,
        "当前账号不支持启用能力包 MCP 进程；仅本机管理员 local_main 可启用，其他账号仍可读取公开包文档。本次没有执行，不切换账号绕过。",
    ),
    error_entry(
        "PACKAGE_BUILD_MCP_INVALID", "tool",
        RecoveryAction.CHANGE_STRATEGY,
        "能力包 MCP 声明不合法；核对字段、运行目录、入口、permissions.network 及工具目录模式，修正原声明后重新构建，不放宽文件或输入校验。",
        retryable=True,
    ),
    error_entry(
        "PACKAGE_BUILD_MCP_SERVER_LIMIT", "tool",
        RecoveryAction.CHANGE_STRATEGY,
        "一个能力包只能声明一个 MCP 服务；保留为独立能力包，或请用户选择保留的服务，不把多个服务自动合并成一个运行入口。",
    ),
    error_entry(
        "PACKAGE_BUILD_DECLARATION_INVALID", "tool",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "包声明字段不对（缺字段、带了生成字段、files 写法不对或 origin/license 没写）；按回执说明改声明后重新打包，什么都没写。",
        retryable=True,
    ),
    error_entry(
        "PACKAGE_BUILD_FILE_INVALID", "tool",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "要打包的文件不存在、是链接、路径不合规或超出大小预算；换成目录里的普通文件后重新打包，什么都没写。",
        retryable=True,
    ),
    error_entry(
        "PACKAGE_BUILD_SOURCE_DENIED", "permission",
        RecoveryAction.FIX_PATH_WITHIN_ALLOWED_ROOTS,
        "source_dir 要写绝对路径，且只能打包你自己读得到的文件（第一期是你的 owner 目录，任务工作区就在里面）；把内容写到任务工作区后用那个绝对路径重新打包。",
    ),
    error_entry(
        "PACKAGE_BUILD_KIND_UNSUPPORTED", "tool",
        RecoveryAction.CHANGE_STRATEGY,
        "第一期自己做的插件只支持文件型 v6 包；去掉 events、tool_gates、permissions，或改做能力包。",
    ),
    error_entry(
        "PACKAGE_BUILD_SECRET_FOUND", "tool",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "回执列出的文件里像是有密钥或口令，整包没打；把真实值换成占位符（如 <YOUR_KEY>）后重新打包，不要把密钥写进包。",
        retryable=True,
    ),
    error_entry(
        "PACKAGE_BUILD_OUTPUT_INVALID", "tool",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "打出的包没通过宿主读包校验（如入口文档不在 files 里、能力说明或关键词不合规、插件缺入口）；按回执原因改后重新打包。",
        retryable=True,
    ),
    error_entry(
        "PACKAGE_BUILD_STORE_FAILED", "state",
        RecoveryAction.RETRY,
        "包打好了但没能存进宿主 learnpack 存储（磁盘或权限问题）；稍后用同样参数重新打包，同一内容只会存一份。",
        retryable=True,
    ),
    error_entry(
        "PACKAGE_INSTALL_NOT_SELF_BUILT", "permission",
        RecoveryAction.CHANGE_STRATEGY,
        "只能装你自己用 package_build 打的包；先用 package_build 打包，再用回执里的 sha256 安装。别处来的包要管理员用 /plugins install。",
    ),
    error_entry(
        "PACKAGE_INSTALL_FAILED", "tool",
        RecoveryAction.MANUAL_REVIEW,
        "宿主的插件管理命令有一步没成功，之后的步骤都没执行；把回执里的 message 和 request_ids 如实告诉用户，不要自己重复安装。",
    ),
    error_entry(
        "PACKAGE_INSTALL_ORDER_NOT_FOUND", "state",
        RecoveryAction.REQUEST_USER_INPUT,
        "没有这张安装单，或它指向的包已被改动；请核对单号，必要时让 my-agent 重新打包并出单。",
    ),
    error_entry(
        "PACKAGE_INSTALL_ID_TAKEN", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "这个包名被别处来的同名包或插件占着（装着的不是你做的，或它卸载后还留着数据），宿主不会让你的包替换或接着用它；换一个包名重新打包。",
    ),
    error_entry(
        "PACKAGE_INSTALL_ORDER_STALE", "state",
        RecoveryAction.REQUEST_USER_INPUT,
        "这张单开出之后，同一个包又出过新单或装过别的版本，旧单不再执行；请用最新的那一行，或者让 my-agent 重新出一张单。",
    ),
    error_entry(
        "PACKAGE_INSTALL_UNCONFIRMED", "state",
        RecoveryAction.MANUAL_REVIEW,
        "宿主的插件管理命令结果没法确认（可能已部分执行）；把回执里的请求编号告诉用户核对，不要自己重复安装。",
    ),
    error_entry(
        "PACKAGE_REVERT_UNAVAILABLE", "state",
        RecoveryAction.NONE,
        "没有可退回的版本：只有她做的、在这个包名下装上过、还留在 learnpack 存储里的版本才能退回；现在装的可能已是第一版或不是她做的，带版本时请照预览那一行原样发。",
    ),
    error_entry(
        "PACK_NOT_FOUND", "state",
        RecoveryAction.REQUEST_USER_INPUT,
        "没有装这个能力包；不带包名发 /plugins# 看全部已装能力包，再照列表里的名字操作。",
    ),
    error_entry(
        "PACKAGE_INSTALL_ORDER_USED", "state",
        RecoveryAction.NONE,
        "这张安装单已经执行过，同一张单只执行一次；回执里有当时的结果，要重装请让 my-agent 重新出单。",
    ),
    error_entry(
        "PACKAGE_BUILD_VERSION_REUSED", "tool",
        RecoveryAction.CHANGE_STRATEGY,
        "包已打好，但同名同版本号以前装上过内容不同的一版；改版或合并就把 declaration.version 升一级重新打包，再用新回执安装。",
        retryable=True,
    ),
    error_entry(
        "PACKAGE_BUILD_VERSION_OLDER", "tool",
        RecoveryAction.CHANGE_STRATEGY,
        "包已打好，但版本号比现在装着的旧，装上去会倒退；改版或合并就用比现在装着的大的版本号重新打包。",
        retryable=True,
    ),
    error_entry(
        "PACKAGE_BUILD_ID_TAKEN", "tool",
        RecoveryAction.CHANGE_STRATEGY,
        "包已打好，但这个包名被别处的包占着，装不上；同领域的内容只能换个包名单独成包，不要去并进别处的包。",
    ),
    error_entry(
        "PACKAGE_BUILD_FILES_DROPPED", "tool",
        RecoveryAction.CHANGE_STRATEGY,
        "包已打好，但比上一版少了文件；合并或改版要把旧方向的文件原样带上再打包，确实要删的不用管，带不过来的如实告诉用户。",
        retryable=True,
    ),
    error_entry(
        "PACKAGE_BUILD_SAME_DOMAIN", "tool",
        RecoveryAction.CHANGE_STRATEGY,
        "包已打好，但她已经装着自己做的同领域能力包（关键词重合）；先问用户并进已有的包还是单独成包，用户说单独成包再装。",
    ),
    error_entry(
        "PACKAGE_BUILD_KEYWORDS_SCRIPT", "tool",
        RecoveryAction.CHANGE_STRATEGY,
        "包已打好，但说明是中文这类非拉丁文字、关键词全是英文这类拉丁字母，用户用说明那种语言提问时推荐不到；加几个那种语言的领域短词再打包。",
        retryable=True,
    ),
    error_entry(
        "REVISION_CONFLICT", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "目标策略修订号已变化，本次 CAS 更新未写入；先读取最新 revision 与策略状态后再决定是否重新提交。",
    ),
    error_entry(
        "STORE_UNAVAILABLE", "state",
        RecoveryAction.RETRY_AFTER_BACKOFF,
        "底层本地用户或治理存储暂不可用；先核对原操作是否已生效，未生效时可稍后重试。",
        retryable=True,
    ),
    error_entry(
        "STORE_SCHEMA_NEWER", "state",
        RecoveryAction.REPORT_BLOCKER,
        "权威存储代次高于当前读写者支持范围；停止写入并由原部署者升级兼容版本，不降级、覆写新字段或把未知当空库。",
    ),
    error_entry(
        'ARTIFACT_CONTENT_DRIFTED', 'artifact',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'ARTIFACT_CONTENT_MISSING', 'artifact',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    *error_entries_with_hint(
        (
            'ARTIFACT_CONTENT_OUTSIDE_OWNER',
            'ARTIFACT_CONTENT_OUTSIDE_RUN',
        ),
        'artifact',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'ARTIFACT_CONTENT_READ_BUDGET', 'resource',
        RecoveryAction.REPORT_BLOCKER,
        '触及配额或容量上限；请清理过期产物、缩小批次规模或向调用方上报资源限制。',
    ),
    error_entry(
        'ARTIFACT_INPUT_NOT_SUPPORTED', 'artifact',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'ARTIFACT_LOCATOR_UNAVAILABLE', 'artifact',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'ARTIFACT_MAIN_ORIGIN_MISMATCH', 'artifact',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'ARTIFACT_MAIN_ORIGIN_UNAVAILABLE', 'artifact',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'ARTIFACT_OUTPUT_AUTHORITY_INVALID', 'artifact',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'ARTIFACT_OUTPUT_AUTHORITY_UNAVAILABLE', 'artifact',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'ARTIFACT_OWNER_MISMATCH', 'artifact',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    error_entry(
        'ARTIFACT_PARENT_TASK_MISMATCH', 'artifact',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'ARTIFACT_REGISTRY_DISCOVERY_INCOMPLETE', 'artifact',
        RecoveryAction.RECOVER_FROM_CHECKPOINT,
        '检测到状态不完整或数据校验异常；请从检查点恢复或只读重建权威状态后核对，禁止盲目覆盖。',
    ),
    error_entry(
        'ARTIFACT_REGISTRY_PIN_DRIFTED', 'artifact',
        RecoveryAction.REQUEST_USER_INPUT,
        '需要当前用户本人输入或交互确认；请向用户说明所需信息并等待本人操作。',
    ),
    error_entry(
        'ARTIFACT_REGISTRY_READ_BUDGET', 'resource',
        RecoveryAction.REPORT_BLOCKER,
        '触及配额或容量上限；请清理过期产物、缩小批次规模或向调用方上报资源限制。',
    ),
    error_entry(
        'ARTIFACT_REGISTRY_RECORD_UNAVAILABLE', 'artifact',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'ARTIFACT_REGISTRY_SCAN_IN_PROGRESS', 'artifact',
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        '相关资源或任务正在执行；请等待现有操作释放后再检查状态并决定是否继续。',
        retryable=True,
    ),
    error_entry(
        'ARTIFACT_REGISTRY_SOURCE_CHANGED', 'artifact',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'ARTIFACT_REGISTRY_UNAVAILABLE', 'artifact',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    *error_entries_with_hint(
        (
            'ARTIFACT_REGISTRY_UNREADABLE',
            'ARTIFACT_ROOT_OUTSIDE_OWNER',
        ),
        'artifact',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    *error_entries_with_hint(
        (
            'ARTIFACT_RUNTIME_UNAVAILABLE',
            'ARTIFACT_RUN_BINDING_UNAVAILABLE',
        ),
        'artifact',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'ARTIFACT_RUN_REGISTRY_DRIFTED', 'artifact',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'ARTIFACT_RUN_ROOT_UNAVAILABLE', 'artifact',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    *error_entries_with_hint(
        (
            'ARTIFACT_SESSION_TASK_ORIGIN_MISMATCH',
            'ARTIFACT_TASK_ID_CONFLICT',
        ),
        'artifact',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'ARTIFACT_TASK_INDEX_INCOMPLETE', 'persistence',
        RecoveryAction.RECOVER_FROM_CHECKPOINT,
        '检测到状态不完整或数据校验异常；请从检查点恢复或只读重建权威状态后核对，禁止盲目覆盖。',
    ),
    error_entry(
        'ARTIFACT_TASK_INDEX_UNAVAILABLE', 'persistence',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'ARTIFACT_TASK_LINK_UNAVAILABLE', 'artifact',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'ARTIFACT_TASK_OWNER_MISMATCH', 'artifact',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    *error_entries_with_hint(
        (
            'ARTIFACT_TASK_PIN_CONFLICT',
            'ARTIFACT_TASK_PIN_MISMATCH',
        ),
        'artifact',
        RecoveryAction.REQUEST_USER_INPUT,
        '需要当前用户本人输入或交互确认；请向用户说明所需信息并等待本人操作。',
    ),
    *error_entries_with_hint(
        (
            'ARTIFACT_TASK_ROOT_OUTSIDE_OWNER',
            'ARTIFACT_TASK_SOURCE_UNREADABLE',
        ),
        'artifact',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'ARTIFACT_VERSION_NOT_FOUND', 'artifact',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'ARTIFACT_WORKSPACE_CONTRACT_MISMATCH', 'contract',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'ARTIFACT_WORKSPACE_CONTRACT_READ_BUDGET', 'resource',
        RecoveryAction.REPORT_BLOCKER,
        '触及配额或容量上限；请清理过期产物、缩小批次规模或向调用方上报资源限制。',
    ),
    error_entry(
        'ASSET_BUNDLE_CORRUPTED', 'storage',
        RecoveryAction.RECOVER_FROM_CHECKPOINT,
        '检测到状态不完整或数据校验异常；请从检查点恢复或只读重建权威状态后核对，禁止盲目覆盖。',
    ),
    error_entry(
        'ASSET_CHANGED', 'runtime',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    *error_entries_with_hint(
        (
            'ASSET_CLOSURE_INVALID',
            'ASSET_CREDENTIAL_REBIND_REQUIRED',
        ),
        'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'ASSET_DELIVERY_BUNDLE_CHANGED', 'acceptance', RecoveryAction.CHANGE_STRATEGY,
        '源资产自预览后已变化，尚未投递。用相同参数调 asset_delivery(action="preview", asset_kind=..., asset_id=...)；受审内容须重新审核，再以新 bundle_sha256 填 expected_bundle_sha256 发送。',
    ),
    error_entry(
        'ASSET_DELIVERY_BUNDLE_PRECONDITION_INVALID', 'acceptance',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'ASSET_DELIVERY_CONFLICT_AMBIGUOUS', 'acceptance', RecoveryAction.REQUEST_USER_INPUT,
        '本地有多个仅大小写不同的同名资产，无法选定覆盖或跳过的目标。调 asset_delivery(action="inbox") 核对来件，请本人决定用 keep_both_rename 并存或拒收。',
    ),
    error_entry(
        'ASSET_DELIVERY_DEPENDENCY_MISSING', 'acceptance', RecoveryAction.CHANGE_STRATEGY,
        '资产引用的依赖缺失。按 missing_refs 核对并补齐；仅分享主资产须先获本人同意，再用 asset_delivery(action="preview", asset_kind=..., asset_id=..., include_dependencies=false) 核对内容。',
    ),
    error_entry(
        'ASSET_DELIVERY_PAYLOAD_INVALID', 'acceptance',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'ASSET_DELIVERY_QUOTA_EXCEEDED', 'resource', RecoveryAction.CHANGE_STRATEGY,
        '待处理来件数或包大小已达上限。若收件箱满，由收件人在自己会话用 asset_delivery(action="inbox") 选择接收或拒收；若包过大，请本人决定缩减内容后再预览。',
    ),
    error_entry(
        'ASSET_DELIVERY_SECRET_DETECTED', 'acceptance', RecoveryAction.CHANGE_STRATEGY,
        '资产含疑似明文秘密，打包受阻。按脱敏定位移除秘密；本人同意替换时，用原资产参数加 allow_secret_placeholder_replace=true 重新 preview。仍拒绝时修正源资产，勿带明文发送。',
    ),
    error_entry(
        'ASSET_DENIED', 'permission',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    error_entry(
        'ASSET_DISABLED_BY_OWNER', 'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'ASSET_EXECUTION_NOT_SUPPORTED', 'runtime',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'ASSET_NOT_FOUND', 'state', RecoveryAction.CHANGE_STRATEGY,
        '未找到目标资产或记录。按类型用 scripts(action="find", query=...)、schedule(action="list") 或 skill_search 查本人可见的准确 ID，勿猜 ID。',
    ),
    error_entry(
        'ASSET_RECORD_INVALID', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'ASSET_RECORD_NOT_FOUND', 'state', RecoveryAction.CHANGE_STRATEGY,
        '本人空间没有这份提案或录制记录。核对原回执的 proposal_id 或 recording_id；来自工具任务时用 business_activity(action="tool_calls.list", params={"filter":{"task_id":...}}, request_id=...) 查原回执。勿用已发布资产 ID 代替。',
    ),
    error_entry(
        'ASSET_RECORD_TOO_LARGE', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'ASSET_RESOURCE_INVALID', 'source',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'ASSET_SCOPE_INVALID', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'ASSET_SKILL_REFERENCE_STALE', 'state',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'ASSET_SOURCE_INVALID', 'source',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'ASSET_TRANSACTION_PENDING', 'runtime',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'DATASOURCE_SQLITE_PATH_REPLACED', 'path',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'DIRECTORY_CHANGED_DURING_READ', 'runtime',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'DIRECTORY_RECORD_LIMIT_EXCEEDED', 'resource',
        RecoveryAction.REPORT_BLOCKER,
        '触及配额或容量上限；请清理过期产物、缩小批次规模或向调用方上报资源限制。',
    ),
    error_entry(
        'FTS_MAINTENANCE_SOURCE_UNREADABLE', 'source',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'PACKAGE_ID_MISMATCH', 'validation',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'PACKAGE_INVALID', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'PACKAGE_SHA256_MISMATCH', 'validation',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'PACKAGE_SOURCE_DENIED', 'permission',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    error_entry(
        'PACKAGE_VERSION_MISMATCH', 'validation',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'PACKAGE_VERSION_UNAVAILABLE', 'runtime',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'USAGE_SOURCE_INDEX_UNREADABLE', 'persistence',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'USAGE_SOURCE_MAINTENANCE_UNAVAILABLE', 'source',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'USAGE_SOURCE_UNREADABLE', 'source',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'USAGE_SOURCE_INCOMPLETE', 'source',
        RecoveryAction.WAIT_FOR_LOCAL_PROGRESS,
        '用量来源索引本片尚未覆盖完整；保留当前进度与错误诊断，待后续维护切片补齐后再按完整覆盖查询。',
    ),
    error_entry(
        'WORKSPACE_DIR_FORBIDDEN_FOR_NON_ADMIN', 'authorization',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    error_entry(
        'WORKSPACE_DIR_REQUIRED', 'validation',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        "WORKSPACE_GIT_METADATA_CHANGED", "state",
        RecoveryAction.RETRY_AFTER_BACKOFF,
        "Git 元数据在核验期间发生变化。请等待读取目标稳定后重新查询。",
        retryable=True,
    ),
    error_entry(
        "WORKSPACE_GIT_METADATA_LIMIT", "resource",
        RecoveryAction.REPORT_BLOCKER,
        "Git 元数据超过核验项数或深度限制。请维护仓库后重新查询。",
    ),
    error_entry(
        'WORKSPACE_GIT_EXTERNAL_METADATA_DENIED', 'permission',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    error_entry(
        'WORKSPACE_GIT_FAILED', 'runtime',
        RecoveryAction.CHANGE_STRATEGY,
        '执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
    ),
    error_entry(
        'WORKSPACE_GIT_TIMEOUT', 'network',
        RecoveryAction.CHANGE_STRATEGY,
        '执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
    ),
    *error_entries_with_hint(
        (
            'WORKSPACE_PATH_INVALID',
            'WORKSPACE_PATH_OUTSIDE_ROOT',
        ),
        'path',
        RecoveryAction.FIX_PATH_WITHIN_ALLOWED_ROOTS,
        '路径范围校验未通过；操作未执行或已安全中止，请修正为允许写根内的规范路径后重新调用。',
    ),
    error_entry(
        "ASSET_CATALOG_INITIALIZING", "resource",
        RecoveryAction.RETRY_AFTER_BACKOFF,
        "已提交资产的目录仍在建立，本次读取没有写入。等待目录发布后重新读取同一资产范围。",
        retryable=True,
    ),
    error_entry(
        "ASSET_CATALOG_STALE", "state",
        RecoveryAction.RETRY_AFTER_BACKOFF,
        "旧资产目录未通过当前来源代次核验，读取没有写入。等待新目录发布，或通过资产工具按原引用核实。",
        retryable=True,
    ),
    error_entry(
        "REVISION_CHANGED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "账号状态、角色或归属已变化，旧门户会话失效；请让用户重新登录以取得最新主体。",
    ),
    *(error_entry(code, "storage", RecoveryAction.RETRY, "存储迁移本片读写失败（I/O 或快照未完成）；该域检查点不动，原始来源与已封存段保持原样，下一次维护节拍从原续点自动重试，不手工改写清单或段文件。", retryable=True)
      for code in (
        "STORAGE_MIGRATION_MANIFEST_UNREADABLE",
        "STORAGE_MIGRATION_SEAL_TIME_UNAVAILABLE",
        "STORAGE_MIGRATION_STORE_SNAPSHOT_FAILED",
        "STORAGE_MIGRATION_SLICE_FAILED",
    )),
    *(error_entry(code, "storage", RecoveryAction.MANUAL_REVIEW, "已封存迁移段的记录、内容或文件与其回执不一致或缺失；该段不作为已核验存档，相关退役暂停，原始来源保留。由宿主核对 data/storage-migration/manifest.json 与段文件后处理，不重复封存或删除来源。")
      for code in (
        "STORAGE_MIGRATION_SEGMENT_INVALID",
        "STORAGE_MIGRATION_SEGMENT_MISMATCH",
        "STORAGE_MIGRATION_SEGMENT_CONFLICT",
        "STORAGE_MIGRATION_SEGMENT_MISSING",
    )),
    *(error_entry(code, "state", RecoveryAction.REPORT_BLOCKER, "该存储域在当前版本没有可用迁移入口，或迁移步骤结果不符合合同；该域保持原样不推进，其余域照常迁移。请上报宿主维护者，不手工推进检查点。")
      for code in (
        "STORAGE_MIGRATION_DOMAIN_UNAVAILABLE",
        "STORAGE_MIGRATION_STEP_INVALID",
    )),
    # 这些是维护程序的诊断码。延期、续扫或重查由原维护进度决定，错误合同不授权调用方重放。
    *error_entries_with_hint(
        ("CORE_STATE_DUPLICATE_FIELD", "CORE_STATE_INVALID_ROW", "CORE_STATE_OBJECT_REQUIRED",
         "CORE_STATE_PARENT_MISSING"),
        "storage", RecoveryAction.REPORT_BLOCKER,
        "核心状态的字段、记录或层级不符合原结构。保留原件，核对重复字段、对象类型和父记录后再迁移。",
    ),
    *error_entries_with_hint(
        ("CORE_STATE_WRONG_SOURCE", "CORE_STATE_ROUNDTRIP_MISMATCH"),
        "storage", RecoveryAction.REPORT_BLOCKER,
        "核心状态的来源或回读结果与原记录不符。保留原件，核对来源绑定和逐项回读结果，不发布未验证的副本。",
    ),
    error_entry(
        "CORE_STATE_EXPORT_BYTE_LIMIT", "resource",
        RecoveryAction.REPORT_BLOCKER,
        "核心状态超出本次导出允许的字节数。保留完整记录并核对导出大小和上限，不能截断后交接。",
    ),
    *error_entries_with_hint(
        ("LOCAL_STORE_DOMAIN_REQUIRED", "LOCAL_STORE_OWNER_REQUIRED", "LOCAL_STORE_WORKSPACE_REQUIRED",
         "LOCAL_STORE_UNMANAGED"),
        "permission", RecoveryAction.REPORT_BLOCKER,
        "本地库的用户、工作区或存储域归属未确认。核对原绑定，不按目录名猜测归属或跨域迁移。",
    ),
    *error_entries_with_hint(
        ("LOCAL_STORE_FENCE_NOT_READY", "LOCAL_STORE_MAIN_GENERATION_REQUIRED",
         "LOCAL_STORE_OWNER_GENERATION_REQUIRED", "LOCAL_STORE_OWNER_WITNESS_REQUIRED"),
        "state", RecoveryAction.REPORT_BLOCKER,
        "运行版本、主用户代次或当前用户的状态凭据尚未核实。保留原布局，等待维护程序核实后再切换。",
    ),
    *error_entries_with_hint(
        ("LOCAL_STORE_ACTIVATION_REQUIRED", "LOCAL_STORE_NOT_ACTIVATED", "LOCAL_STORE_REGISTRATION_PENDING"),
        "state", RecoveryAction.REPORT_BLOCKER,
        "本地库登记或激活尚未确认。保留原正文，核对该工作区的登记和激活结果，不提前移除文件。",
    ),
    *error_entries_with_hint(
        ("LOCAL_STORE_ACTIVATION_HELD", "LOCAL_STORE_ACTIVATION_RETRY", "LOCAL_STORE_INVENTORY_INCOMPLETE"),
        "state", RecoveryAction.REPORT_BLOCKER,
        "本轮未能核完工作区。保留原件，由维护程序按进度复查，不能强行清理或重置其他工作区。",
    ),
    error_entry(
        "LOCAL_STORE_ACTIVATION_UNAVAILABLE", "state",
        RecoveryAction.REPORT_BLOCKER,
        "旧版进度未确认工作区激活结果。保留原记录，等待当前维护程序重新盘点，不把旧记录当作激活凭据。",
    ),
    *error_entries_with_hint(
        ("LOCAL_STORE_BYTES_EXHAUSTED", "LOCAL_STORE_YIELDED"),
        "resource", RecoveryAction.REPORT_BLOCKER,
        "本次正文维护用完额度或已让出执行机会。保留已提交的续点，等待下一片维护，不从头重放。",
    ),
    *error_entries_with_hint(
        ("LOCAL_STORE_CHANGED", "LOCAL_STORE_GENERATION_CHANGED", "LOCAL_STORE_WORKSPACE_CHANGED"),
        "state", RecoveryAction.REPORT_BLOCKER,
        "本地库、工作区或版本在检查期间有变化。保留原件，重新核对绑定和当前版本，不沿用旧检查结果。",
    ),
    *error_entries_with_hint(
        ("LOCAL_STORE_FTS_DOWNGRADE_PENDING", "LOCAL_STORE_PROJECTION_PENDING"),
        "state", RecoveryAction.REPORT_BLOCKER,
        "全文索引调整或投影构建尚未完成。保留原正文，等待该库完成索引和投影核验。",
    ),
    *error_entries_with_hint(
        ("LOCAL_STORE_MUTATION_GATE_UNAVAILABLE", "LOCAL_STORE_RETIRE_UNAVAILABLE"),
        "state", RecoveryAction.REPORT_BLOCKER,
        "本地库写入状态或短正文清理条件尚未核实。保留正文，核对该库的写入和清理凭据，不强制移除。",
    ),
    error_entry(
        "LOCAL_STORE_PROJECTION_UNAVAILABLE", "storage",
        RecoveryAction.REPORT_BLOCKER,
        "本地库投影不可用，先前操作的影响尚未确认。核对库和投影的可读性，按已提交的续点核实进度。",
    ),
    *error_entries_with_hint(
        ("OWNER_STATE_INVALID_DOMAIN", "OWNER_STATE_INVALID_PATCH", "OWNER_STATE_INVALID_ROW",
         "OWNER_STATE_INVALID_SLICE", "OWNER_STATE_INVALID_SOURCE", "OWNER_STATE_ENTRY_REQUIRED",
         "OWNER_STATE_SINGLE_SOURCE_REQUIRED"),
        "contract", RecoveryAction.REPORT_BLOCKER,
        "用户状态的迁移入口、分片参数或数据格式不符合域约定。核对域定义、来源和输入，不能跳过校验。",
    ),
    *error_entries_with_hint(
        ("OWNER_STATE_INVALID_ROOT", "OWNER_STATE_NOT_PRIVATE", "OWNER_STATE_PERMISSION_DENIED",
         "OWNER_STATE_FENCED"),
        "permission", RecoveryAction.REPORT_BLOCKER,
        "用户目录、私有权限或写入资格未确认。保留原件，按原用户核对目录和写入授权，不放宽权限。",
    ),
    *error_entries_with_hint(
        ("OWNER_STATE_BIRTH_INCONSISTENT", "OWNER_STATE_IDENTITY_CHANGED",
         "OWNER_STATE_LAYOUT_OR_EPOCH_MISMATCH"),
        "state", RecoveryAction.REPORT_BLOCKER,
        "状态库的创建凭据、身份或代次不一致。保留原库及凭据，核对原用户与当前版本，不沿用旧绑定。",
    ),
    *error_entries_with_hint(
        ("OWNER_STATE_WITNESS_CONFLICT", "OWNER_STATE_WITNESS_DB_CHANGED", "OWNER_STATE_WITNESS_DB_MISSING",
         "OWNER_STATE_WITNESS_MISSING", "OWNER_STATE_NOT_CONFIRMED"),
        "state", RecoveryAction.REPORT_BLOCKER,
        "状态库与登记凭据尚未相互印证。核对原库和登记记录，不新建空库或凭单方记录确认迁移。",
    ),
    *error_entries_with_hint(
        ("OWNER_STATE_SNAPSHOT_UNAVAILABLE", "OWNER_STATE_SOURCE_DB_MISSING", "OWNER_STATE_WAL_UNAVAILABLE"),
        "storage", RecoveryAction.REPORT_BLOCKER,
        "缺少可核实的源库、快照或预写日志。保留原数据库及相关日志，核对是否能取得一致快照，不能按空库处理。",
    ),
    *error_entries_with_hint(
        ("OWNER_STATE_SOURCE_INVALID", "OWNER_STATE_SOURCE_UNVERIFIED", "OWNER_STATE_SOURCE_OVERLAP",
         "OWNER_STATE_SOURCE_LIMIT"),
        "storage", RecoveryAction.REPORT_BLOCKER,
        "来源格式、范围或完整性无法确认。核对原始来源、重叠范围和限制，不能只迁移部分记录后声明完成。",
    ),
    *error_entries_with_hint(
        ("OWNER_STATE_DIGEST_MISMATCH", "OWNER_STATE_DELETE_UNCONFIRMED", "OWNER_STATE_ROW_CONFLICT",
         "OWNER_STATE_ROW_LIMIT_OR_DUPLICATE", "OWNER_STATE_ROW_MISMATCH"),
        "storage", RecoveryAction.REPORT_BLOCKER,
        "状态记录或删除依据未通过一致性检查。保留原件，核对记录键、数量、摘要与删除凭据，不覆盖现有记录。",
    ),
    *error_entries_with_hint(
        ("OWNER_STATE_READ_BUSY", "OWNER_STATE_DELTA_PENDING", "OWNER_STATE_DISCOVERY_INCOMPLETE"),
        "state", RecoveryAction.REPORT_BLOCKER,
        "用户状态仍在读取、核对增量或分批发现。保留当前进度，等待维护程序完成核验，不把本片当作全部结果。",
    ),
    *error_entries_with_hint(
        ("OWNER_STATE_REV_CONFLICT", "OWNER_STATE_SOURCE_CHANGED"),
        "state", RecoveryAction.REPORT_BLOCKER,
        "读取后来源或修订号已经变化。保留当前版本，核对最新快照与原变更，不直接重放旧写入。",
    ),
    *error_entries_with_hint(
        ("OWNER_STATE_EXPORT_PENDING", "OWNER_STATE_REUPGRADE_REQUIRED"),
        "state", RecoveryAction.REPORT_BLOCKER,
        "存储导回或再次升级尚未完成。核对原批次的交接状态，版本确认前不继续写入。",
    ),
    *error_entries_with_hint(
        ("OWNER_STATE_EXPORT_BINDING_CHANGED", "OWNER_STATE_EXPORT_INVENTORY_UNCONFIRMED",
         "OWNER_STATE_EXPORT_TARGET_REAPPEARED"),
        "state", RecoveryAction.REPORT_BLOCKER,
        "导回时目标、来源绑定或清单未能确认。保留原批次和目标文件，核对清单与实际文件，不覆盖重新出现的目标。",
    ),
    *error_entries_with_hint(
        ("OWNER_STATE_EXPORT_DELETE_UNCONFIRMED", "OWNER_STATE_EXPORT_SOURCE_INCOMPLETE"),
        "storage", RecoveryAction.REPORT_BLOCKER,
        "导回来源不完整或缺少删除依据。保留已有记录，按原批次核对完整清单，不将缺项解释为删除。",
    ),
    error_entry(
        "OWNER_STATE_EXPORT_SQLITE_NOT_DRAINED", "storage",
        RecoveryAction.REPORT_BLOCKER,
        "导回目标的 SQLite 日志尚未清理完毕。保留原库和日志，核对写入与检查点状态，不直接替换库文件。",
    ),
    *error_entries_with_hint(
        ("RETIRE_ASIDE_FOREIGN", "RETIRE_ASIDE_INVALID", "RETIRE_ASIDE_UNVERIFIED", "RETIRE_ASIDE_UNVERSIONED"),
        "storage", RecoveryAction.REPORT_BLOCKER,
        "暂存文件的归属、格式或版本无法核实。保留原件和暂存件，核对移转凭据，不覆盖或清除暂存件。",
    ),
    *error_entries_with_hint(
        ("RETIRE_BUDGET_EXHAUSTED", "RETIRE_LOCK_BUSY", "RETIRE_RECHECK_REQUIRED"),
        "state", RecoveryAction.REPORT_BLOCKER,
        "清理因分片额度、锁忙或中断尚未完成。保留原件和已提交的续点，等维护程序重新核验，不能跳过检查。",
    ),
    *error_entries_with_hint(
        ("RETIRE_CHECK_UNVERIFIED", "RETIRE_MANIFEST_MISSING", "RETIRE_NOT_CONFIRMED", "RETIRE_NOT_IMPORTED",
         "RETIRE_PROOF_CHANGED", "RETIRE_PROOF_MISSING"),
        "state", RecoveryAction.REPORT_BLOCKER,
        "原文件的导入记录、清单或清理凭据未核实。保留原文件，核对当前版本和导入回执，不手工推进清理。",
    ),
    *error_entries_with_hint(
        ("RETIRE_MERGED_IMAGE_CHANGED", "RETIRE_MERGED_IMAGE_UNVERIFIED", "RETIRE_SOURCE_KEPT"),
        "state", RecoveryAction.REPORT_BLOCKER,
        "合并后的状态与原写入记录无法相互印证。保留原件，核对当前快照和连续写入凭据，不按旧结果清理。",
    ),
    *error_entries_with_hint(
        ("RETIRE_EXCLUSIVE_RENAME_UNAVAILABLE", "RETIRE_NAME_CONFLICT", "RETIRE_PHASE_CONFLICT"),
        "storage", RecoveryAction.REPORT_BLOCKER,
        "无法确认独占改名条件或清理阶段。核对原名、暂存名和已提交的阶段，不覆盖同名文件。",
    ),
    *error_entries_with_hint(
        ("RETIRE_PARENT_CHANGED", "RETIRE_SIDECAR_CHANGED", "RETIRE_SOURCE_CHANGED", "RETIRE_SOURCE_MISSING",
         "RETIRE_SOURCE_REAPPEARED"),
        "state", RecoveryAction.REPORT_BLOCKER,
        "来源、父目录或配套标记在核验中发生变化。保留现场，按当前文件身份重新核对，不沿用旧清理凭据。",
    ),
    *error_entries_with_hint(
        ("RETIRE_SHARED_SOURCE", "RETIRE_UNSAFE_LEAF"),
        "permission", RecoveryAction.REPORT_BLOCKER,
        "无法确认这是可独立清理的私有来源。保留文件，核对共享关系、归属和文件类型，不能直接移除。",
    ),
    error_entry(
        "IO_ERROR", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "底层文件或目录 I/O 操作失败；请先核对回执中的 effect_outcome、磁盘空间与目录权限，保留代际保护并在排查后从原检查点续跑。",
    ),
    error_entry(
        "SQLITE_ERROR", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "SQLite 数据库操作失败；请先核对回执中的 effect_outcome 与错误摘要，检查数据库完整性与磁盘状态后再决定后续恢复或续跑，禁止盲目重放。",
    ),

    # 生产入口已发射并有独立恢复动作的错误。
    error_entry(
        "ARTIFACT_EMPTY_AFTER_SHELL", "contract",
        RecoveryAction.REPAIR_AGAINST_ACCEPTANCE_FINDINGS,
        "原命令执行后预期产物为空；检查实际写入和工具回执，修复后重新验收。",
    ),
    error_entry(
        "ARTIFACT_INTEGRITY_UNRESOLVED", "contract",
        RecoveryAction.MANUAL_REVIEW,
        "产物完整性未核实；追到原产物引用与形成回执后重新验证。",
    ),
    error_entry(
        "ARTIFACT_MISSING_AFTER_SHELL", "contract",
        RecoveryAction.REPAIR_AGAINST_ACCEPTANCE_FINDINGS,
        "原命令完成后没有找到预期产物；检查原产物目标和写入回执并补齐。",
    ),
    error_entry(
        "ARTIFACT_OUTSIDE_ROOT", "permission",
        RecoveryAction.FIX_PATH_WITHIN_ALLOWED_ROOTS,
        "实际产物不在原任务获准根目录；核对正式目标并在原范围内提交可验证产物。",
    ),
    error_entry(
        "ARTIFACT_REGISTRY_ENCODING_INVALID", "storage",
        RecoveryAction.REPORT_BLOCKER,
        "产物登记源无法按 UTF-8 读取；定位诊断中的原记录和代次，保留源账后修复编码。",
    ),
    error_entry(
        "ARTIFACT_REGISTRY_READ_BUDGET_EXCEEDED", "resource",
        RecoveryAction.CHANGE_STRATEGY,
        "产物登记查询超出读取预算；缩小原查询范围或沿受控的分段读取入口续查。",
    ),
    error_entry(
        "ARTIFACT_REGISTRY_ROW_INVALID", "storage",
        RecoveryAction.REPORT_BLOCKER,
        "产物登记包含损坏的物理记录；按诊断行号核对原账及关联产物，完整覆盖恢复前保留部分状态。",
    ),
    error_entry(
        "ARTIFACT_SOURCE_CHANGED_DURING_OPEN", "state",
        RecoveryAction.MANUAL_REVIEW,
        "打开产物来源期间文件身份或路径发生变化；重新核对规范来源与版本，确认后再登记。",
    ),
    error_entry(
        "ARTIFACT_SOURCE_PATH_INVALID", "validation",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "产物来源路径无效；按工具 schema 提交当前允许范围内的准确文件路径。",
    ),
    error_entry(
        "ARTIFACT_SOURCE_PATH_UNREADABLE", "storage",
        RecoveryAction.REPORT_BLOCKER,
        "已声明的产物来源不可读取；核对原路径、文件权限和文件状态。",
    ),
    error_entry(
        "ARTIFACT_SOURCE_SCOPE_BLOCKED", "permission",
        RecoveryAction.REQUEST_PERMISSION,
        "产物来源超出当前工具授权范围；以原 owner 和目标向宿主申请准确读取范围。",
    ),
    error_entry(
        "ARTIFACT_SOURCE_SYMLINK_BLOCKED", "permission",
        RecoveryAction.REPORT_BLOCKER,
        "产物来源经过不允许的符号链接；使用原授权范围内的原文件，请管理员核查路径布局。",
    ),
    error_entry(
        "PATH_WORKSPACE_UNDER_DANGEROUS_ROOT", "permission",
        RecoveryAction.FIX_PATH_WITHIN_ALLOWED_ROOTS,
        "工作区位于受保护的根路径下；选用已授权的安全工作区根。",
    ),
    error_entry(
        "STATIC_SITE_SCAN_INCOMPLETE", "resource",
        RecoveryAction.REPORT_BLOCKER,
        "静态站点扫描没有完整覆盖；核对原扫描限制和未读范围后重新验证。",
    ),
    error_entry(
        "FR_BOUND_CURSOR_REQUIRED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "内部分页游标未绑定当前命名空间、代次或合法非负修订号，读取已拒绝；请丢弃失效游标并从第一页重读。",
    ),
    error_entry(
        "FR_CANONICAL_KEY_REQUIRED", "contract",
        RecoveryAction.REPORT_BLOCKER,
        "内部规范来源键缺少有效字符串分量、类型不符或含空字节，内部数据不一致，已拒绝且未改动原件；请报告这条错误。",
    ),
    error_entry(
        "FR_CANONICAL_SOURCE_FIELD_MISSING", "contract",
        RecoveryAction.REPORT_BLOCKER,
        "构造规范来源身份时缺少内部存储域契约要求的键字段，内部数据不一致，已拒绝且未改动原件；请报告这条错误。",
    ),
    error_entry(
        "FR_DUPLICATE_DOMAIN", "contract",
        RecoveryAction.REPORT_BLOCKER,
        "存储域注册表中存在重复域名，装载已被拒绝；请核查存储域目录声明并移除重复域名。",
    ),
    error_entry(
        "FR_INCOMPLETE_DOMAIN_CONTRACT", "contract",
        RecoveryAction.REPORT_BLOCKER,
        "存储域契约缺少键字段、来源模式或导回阶段声明，或包含重复键字段，装载已被拒绝；请补齐该存储域的完整契约定义。",
    ),
    error_entry(
        "FR_INVALID_KEY_FORM", "contract",
        RecoveryAction.REPORT_BLOCKER,
        "存储域声明的键形式名称重复、字段为空或可空字段超出键集合，契约校验被拒绝；请修正该存储域的键形式定义。",
    ),
    error_entry(
        "FR_OWNER_FD_UNAVAILABLE", "storage",
        RecoveryAction.REPORT_BLOCKER,
        "无法打开受保护的物理用户目录文件描述符，操作在写入前已拒绝；请核查宿主文件系统目录描述符支持与用户目录状态。",
    ),
    error_entry(
        "FR_PHYSICAL_OWNER_ANCHOR_REQUIRED", "permission",
        RecoveryAction.REPORT_BLOCKER,
        "用户级存储域要求工作区路径精确锚定在物理用户根目录，传入子路径已被拒绝；请改用对应的物理用户根路径并核对作用域。",
    ),
    error_entry(
        "FR_PHYSICAL_OWNER_CHANGED", "state",
        RecoveryAction.REPORT_BLOCKER,
        "核验期间物理用户根目录身份发生变化，本次操作已中止且未覆盖数据；请保留现场并重新确认当前物理用户目录绑定。",
    ),
    error_entry(
        "FR_POSITIVE_BOUNDED_PAGE_REQUIRED", "contract",
        RecoveryAction.CHANGE_STRATEGY,
        "内部分页大小不在允许的正整数范围内，读取未执行；请按允许单页上限调整并从第一页重读。",
    ),
    error_entry(
        "FR_REGISTERED_WORKSPACE_REQUIRED", "permission",
        RecoveryAction.REPORT_BLOCKER,
        "目标工作区不是已登记的规范运行工作区或存储库路径，访问已被拒绝；请核对工作区路径及本地库登记状态后再操作。",
    ),
    error_entry(
        "FR_RELEASE_READER_COVERAGE_REQUIRED", "contract",
        RecoveryAction.REPORT_BLOCKER,
        "存储域旧版回读目录缺少有效且无重复的读口模块声明，契约已被拒绝；请补齐各兼容版本的回读模块清单。",
    ),
    error_entry(
        "FR_UNKNOWN_KEY_FORM", "contract",
        RecoveryAction.REPORT_BLOCKER,
        "请求的键形式未在内部存储域契约中声明，内部数据不一致，已拒绝且未改动原件；请报告这条错误。",
    ),
    error_entry(
        "FR_UNRESOLVABLE_EXPORT_ORDER", "contract",
        RecoveryAction.REPORT_BLOCKER,
        "存储域导回依赖存在循环或引用了未登记的前置域，无法确定导回顺序；请修正存储域间的导回前置依赖声明。",
    ),
    error_entry(
        "FR_WORKSPACE_CHANGED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "读取窗口内工作区登记信息已换代，本次结果不作为有效依据；请重新获取当前工作区快照后从头读取。",
    ),
    error_entry(
        "K7_MIRROR_MISMATCH", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "权威控制文件与状态库镜像记录不一致，导回核验已拒绝放行；请保留原控制文件与状态库，人工核对差异原因后再处理。",
    ),
    error_entry(
        "OWNER_DAY_VOLUME_PROOF_MISMATCH", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "按日归档卷尾部证明与见证记录或准备票不匹配，未采用磁盘尾部；请保留原卷并核对同一物理用户的见证记录与准备票后再恢复。",
    ),
    error_entry(
        "OWNER_DAY_VOLUME_SEQUENCE_EXHAUSTED", "resource",
        RecoveryAction.REPORT_BLOCKER,
        "当天按日归档卷的段序号已达上限，本次追加已被拒绝；请保留现有归档卷并切换到新的归档代次。",
    ),
    error_entry(
        "OWNER_STATE_FR_BYTE_LIMIT", "resource",
        RecoveryAction.CHANGE_STRATEGY,
        "单次写入或单页读取的键值与签名字节总量超出状态库上限，本次未整批执行；请拆小批次或缩减单条记录体积后重试。",
    ),
    error_entry(
        "OWNER_STATE_FR_CURSOR_MISMATCH", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "内部状态行分页游标不属于当前命名空间或超出当前可见序号上界，读取已拒绝；请丢弃旧游标并从第一页重读。",
    ),
    error_entry(
        "OWNER_STATE_FR_INVALID_KEY_OR_LIMIT", "contract",
        RecoveryAction.REPORT_BLOCKER,
        "内部状态行键名非法或批次条数不在允许范围内，内部数据不一致，已拒绝且未改动原件；请报告这条错误。",
    ),
    error_entry(
        "OWNER_STATE_FR_INVALID_REVISION", "contract",
        RecoveryAction.REPORT_BLOCKER,
        "内部状态行期望修订号不是合法非负整数或超出上限，内部数据不一致，已拒绝且未改动原件；请报告这条错误。",
    ),
    error_entry(
        "OWNER_STATE_FR_INVALID_SOURCE_OR_VALUE", "contract",
        RecoveryAction.REPORT_BLOCKER,
        "内部状态行的字节值、来源签名不合法或同批存在重复键，内部数据不一致，已拒绝且未改动原件；请报告这条错误。",
    ),
    error_entry(
        "OWNER_STATE_FR_INVALID_STORED_SIZE", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "状态库中已存记录的字节长度异常或超出单页上限，分页读取已中止；请保留原状态库并核查该命名空间的数据完整性。",
    ),
    error_entry(
        "OWNER_STATE_FR_NAMESPACE_LIMIT", "contract",
        RecoveryAction.REPORT_BLOCKER,
        "工作区、化身标识与域名合计超出内部命名空间字节上限，内部数据不一致，已拒绝且未改动原件；请报告这条错误。",
    ),
    error_entry(
        "OWNER_STATE_FR_PAGE_LIMIT", "contract",
        RecoveryAction.CHANGE_STRATEGY,
        "内部状态行分页大小不在允许的单页行数范围内，读取未执行；请按允许单页上限调整并从第一页重读。",
    ),
    error_entry(
        "OWNER_STATE_FR_PREPARE_CONFLICT", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "同一键下已存在内容或票据不同的待提交准备票，本次准备或撤回已被拒绝；请先读取待提交记录核对现状后再决定提交或撤回。",
    ),
    error_entry(
        "OWNER_STATE_FR_PREPARE_MISSING", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "未找到匹配的待提交准备票或当前头状态已不满足发表条件，本次未发表；请重新读取当前头记录与待提交票据后再处理。",
    ),
    error_entry(
        "OWNER_STATE_FR_PREPARE_NAMESPACE_MISMATCH", "contract",
        RecoveryAction.REPORT_BLOCKER,
        "内部准备票对象无效或不属于当前命名空间仓库，内部数据不一致，已拒绝且未改动原件；请报告这条错误。",
    ),
    error_entry(
        "OWNER_STATE_FR_REV_CONFLICT", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "期望修订号与当前已提交头记录不一致，本次条件更新未改动数据；请重新读取最新头记录与修订号后合并再试。",
    ),
    error_entry(
        "OWNER_STATE_FR_REVISION_EXHAUSTED", "resource",
        RecoveryAction.REPORT_BLOCKER,
        "该状态键的修订号已达整数上限，已拒绝原地递增写入；请保留现有记录并执行换代迁移。",
    ),
    error_entry(
        "OWNER_STATE_FR_SCHEMA_MISMATCH", "storage",
        RecoveryAction.MANUAL_REVIEW,
        "状态库内登记的文件缩减表结构指纹与当前版本不一致，未覆盖改动；请保留原状态库并核实结构版本后再按兼容流程升级。",
    ),
    error_entry(
        "OWNER_STATE_FR_SCHEMA_REQUIRED", "state",
        RecoveryAction.REPORT_BLOCKER,
        "当前用户状态库尚未安装所需的文件缩减行表结构，读写已被拒绝；请先通过受控迁移事务完成表结构安装。",
    ),
    error_entry(
        "OWNER_STATE_FR_SEQUENCE_EXHAUSTED", "resource",
        RecoveryAction.REPORT_BLOCKER,
        "当前命名空间的行出生序号或已发布段序号已达上限，本次未写入；请保留原库并切换到新的归档代次。",
    ),
    error_entry(
        "OWNER_STATE_FR_SOURCE_CHANGED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "镜像写入前后核验发现底层来源文件已变化，事务已回滚；请按最新来源文件重新读取采样后再提交。",
    ),
    error_entry(
        "OWNER_STATE_FR_TOMBSTONED", "state",
        RecoveryAction.CHANGE_STRATEGY,
        "该规范键已记录删除墓碑，系统已拒绝恢复旧准备票或回填旧来源；请尊重已删除状态，不要用旧文件覆盖墓碑。",
    ),
    error_entry(
        "OWNER_STATE_FR_TRANSACTION_REQUIRED", "contract",
        RecoveryAction.REPORT_BLOCKER,
        "安装或更新状态库表结构必须在显式数据库写事务内执行，当前非事务调用已被拒绝；请通过宿主受控写事务入口调用。",
    ),
    error_entry(
        "READBACK_SOURCE_MISSING", "storage",
        RecoveryAction.REPORT_BLOCKER,
        "缺少旧版发布源码归档（如本地仓库历史不可用），无法完成导回前的旧读口回读校验，已拒绝放行交接；请在具备完整源码归档的环境执行。",
    ),
    error_entry(
        "ROOT_HEAD_TOMBSTONED", "state",
        RecoveryAction.REPORT_BLOCKER,
        "子代理创建根影子记录已标记删除墓碑，影子写入已被拒绝；请保留现有墓碑交由写端切换流程处理，不要从旁路重建。",
    ),
    error_entry(
        "ROOT_PHYSICAL_OWNER_CHANGED", "state",
        RecoveryAction.REPORT_BLOCKER,
        "子代理创建根所在工作区的物理用户与状态库命名空间不一致，影子同步已被拒绝；请核对物理用户目录归属，不得跨用户写入。",
    ),
    error_entry(
        "ROOT_SOURCE_MOVING", "state",
        RecoveryAction.REPORT_BLOCKER,
        "创建根控制文件在连续核验期间持续并发变动，本次影子同步未确认落定并以原文件为准；请待并发创建稳定后由后续操作重新核对。",
    ),
    error_entry(
        "ROOT_SOURCE_UNVERIFIED", "storage",
        RecoveryAction.REPORT_BLOCKER,
        "创建根来源标记或锁文件不是单链接普通文件，影子核验已拒绝读取；请核查工作区子代理目录下的锁与标记文件类型及硬链接数。",
    ),
    error_entry(
        "ROOT_WORKSPACE_UNVERIFIED", "path",
        RecoveryAction.REPORT_BLOCKER,
        "子代理创建根工作区路径包含符号链接、父目录不匹配或目录缺失，已拒绝同步状态库；请核对规范运行工作区目录结构。",
    ),
    error_entry(
        "RUN_SOURCE_INCOMPLETE", "storage",
        RecoveryAction.REPORT_BLOCKER,
        "导回运行工作区时发现已恢复运行的散件缺少必需文件（如身份、状态、时间线或工具输出），导回已中止；请保留原包与现有散件并补齐核查缺失项。",
    ),
    error_entry(
        "RUN_SOURCE_UNREADABLE", "storage",
        RecoveryAction.REPORT_BLOCKER,
        "导回运行工作区散件无法安全读取、文件权限不是私有或结构损坏，导回已被拒绝；请核查散件权限、链接状态与文件内容完整性。",
    ),
    error_entry(
        "SOURCE_UNKNOWN", "source",
        RecoveryAction.MANUAL_REVIEW,
        "导回分页或归档段修订元数据出现未识别状态，无法证明来源完整，导回已停止；请保留原状态库与卷段并人工核查水位与段清单。",
    ),
    error_entry(
        "TARGET_UNSUPPORTED", "contract",
        RecoveryAction.REPORT_BLOCKER,
        "导回目标路径不在该存储域声明的单层叶路径内，或触碰了数据库与锁侧车等受禁后缀，导回已被拒绝；请核对存储域导出目标契约。",
    ),
    error_entry(
        "WAKE_LOCATOR_SOURCE_UNREADABLE", "storage",
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        "唤醒原件读不了（错误里带记录号、路径和原始 errno），该原件的定位暂缓，同户其他唤醒照常；原件恢复可读后后台维护自动补上，长期读不了会请用户决定一次。",
    ),
    error_entry(
        "WATERMARK_CHANGED", "state",
        RecoveryAction.REPORT_BLOCKER,
        "导回期间用户目录身份、代次、分页摘要或已核验水位发生变化，当前导回批次已中止且未放行切换；请待写端静止后重新生成完整导回计划。",
    ),
)
