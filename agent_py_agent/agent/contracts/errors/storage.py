"""文件、产物、数据源、持久化和版本迁移。"""

from ..recovery_actions import RecoveryAction
from .models import ErrorContract, error_entries_with_hint, error_entry

CONTRACTS: tuple[ErrorContract, ...] = (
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
        "文件工具不得直接写入受管资产目录；通过原scripts/workflows等受控入口修改，不用shell、链接或其他路径绕过。",
    ),
    error_entry(
        "ASSET_DEPENDENT_REPLAY_FAILED", "contract",
        RecoveryAction.CHANGE_STRATEGY,
        "依赖回放门未通过，晋升被拒绝；查看准确回放结果并修复原资产，不绕过验证门或自动发布未验证版本。",
    ),
    *(error_entry(
        code, "contract",
        RecoveryAction.CHANGE_STRATEGY,
        "原参数或能力声明不满足合同；核对结构化错误及准确schema，修正后沿原入口提交，不删约束、改身份或盲目重试。",
    )
      for code in (
        "DATASOURCE_DRIVER_UNSUPPORTED",
    )),
    *(error_entry(
        code, "state",
        RecoveryAction.CHANGE_STRATEGY,
        "原状态、版本或目标与当前请求不一致；读取准确记录并保留已有执行事实，修正后由原入口继续，不补造状态或重放旧控制。",
    )
      for code in (
        "ASSET_REVISION_CONFLICT",
    )),
    *(error_entry(
        code, "execution",
        RecoveryAction.MANUAL_REVIEW,
        "原执行、投递、写入或退出结果需要核实；沿准确调用读取原回执及实际状态，确认前不重放、补写成功或擅自释放资源。",
    )
      for code in (
        "DATASOURCE_MIGRATION_COMMIT_UNCERTAIN",
    )),
    error_entry(
        'ASSET_DELIVERY_FAILED', 'execution', RecoveryAction.MANUAL_REVIEW,
        '投递工具执行异常。只读查询可稍后再查一次；写动作先核对接收方的 asset_delivery(action="inbox")、目标启用状态或屏蔽名单。未确认前勿重发或重复变更。',
    ),
    *(error_entry(
        code, "state",
        RecoveryAction.REPORT_BLOCKER,
        "原来源、宿主或可信读取不可用；保留待恢复工作并核对准确来源及原错误，不把未知当空数据、不补造身份或自动重放写入。",
    )
      for code in (
        "DATASOURCE_SCHEMA_FAILED",
    )),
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
        "DATASOURCE_CONNECT_FAILED", "tool",
        RecoveryAction.CHANGE_STRATEGY,
        "数据源检查连接失败；查看原检查的异常类型及连接配置，修复后显式复查，不把失败当空数据、不换他人凭据或重放业务写入。",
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
        'ASSET_DELIVERY_SECRET_SCAN_FAILED', 'acceptance',
        RecoveryAction.CHANGE_STRATEGY,
        '执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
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
        '未找到目标资产或记录。按类型用 scripts(action="list")、workflows(action="list")、schedule(action="list") 或 skill_search 查本人可见的准确 ID，勿猜 ID。',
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
        'DATASOURCE_BINDING_CHANGED', 'source',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'DATASOURCE_CONTRACT_ID_CONFLICT', 'contract',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'DATASOURCE_CORRUPT_RECORD', 'storage',
        RecoveryAction.RECOVER_FROM_CHECKPOINT,
        '检测到状态不完整或数据校验异常；请从检查点恢复或只读重建权威状态后核对，禁止盲目覆盖。',
    ),
    *error_entries_with_hint(
        (
            'DATASOURCE_DRIVER_IMPORT_FAILED',
            'DATASOURCE_DRIVER_VALIDATION_ONLY',
        ),
        'source',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'DATASOURCE_EMPTY', 'source',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'DATASOURCE_GATE_BUSY', 'transient',
        RecoveryAction.WAIT_FOR_EXISTING_OPERATION,
        '相关资源或任务正在执行；请等待现有操作释放后再检查状态并决定是否继续。',
        retryable=True,
    ),
    error_entry(
        'DATASOURCE_HOST_REQUIRED', 'source',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'DATASOURCE_INVALID_CONTRACT', 'contract',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'DATASOURCE_INVALID_HTTP_ENDPOINT', 'source',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'DATASOURCE_INVALID_JSON', 'contract',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    *error_entries_with_hint(
        (
            'DATASOURCE_INVALID_MIGRATION_MODE',
            'DATASOURCE_INVALID_MIGRATION_TRANSITION',
            'DATASOURCE_INVALID_REVISION',
            'DATASOURCE_INVALID_RUNTIME_MANIFEST',
            'DATASOURCE_INVALID_SECRET',
            'DATASOURCE_INVALID_SPEC',
            'DATASOURCE_LOCAL_DATA_MIGRATION_REQUIRED',
        ),
        'source',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'DATASOURCE_MIGRATION_CONTENT_CHANGED', 'source',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'DATASOURCE_MIGRATION_FAILED', 'source',
        RecoveryAction.CHANGE_STRATEGY,
        '执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
    ),
    error_entry(
        'DATASOURCE_MIGRATION_NOT_SWITCHABLE', 'source',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'DATASOURCE_MIGRATION_SCOPE_MISMATCH', 'source',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    error_entry(
        'DATASOURCE_MIGRATION_SOURCE_SCOPE_CHANGED', 'source',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    *error_entries_with_hint(
        (
            'DATASOURCE_MIGRATION_SOURCE_UNSUPPORTED',
            'DATASOURCE_MIGRATION_TARGET_UNSUPPORTED',
        ),
        'source',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'DATASOURCE_MIGRATION_VALIDATION_FAILED', 'source',
        RecoveryAction.CHANGE_STRATEGY,
        '执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
    ),
    error_entry(
        'DATASOURCE_MISSING', 'source',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    error_entry(
        'DATASOURCE_NOT_FOUND', 'source',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'DATASOURCE_PATH_OUTSIDE_SCOPE', 'path',
        RecoveryAction.FIX_PATH_WITHIN_ALLOWED_ROOTS,
        '路径范围校验未通过；操作未执行或已安全中止，请修正为允许写根内的规范路径后重新调用。',
    ),
    error_entry(
        'DATASOURCE_PRIVATE_HTTP_HOST', 'source',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'DATASOURCE_PYTHON_RUNTIME_REQUIRED', 'source',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'DATASOURCE_RECORD_IDENTITY_MISMATCH', 'authorization',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    *error_entries_with_hint(
        (
            'DATASOURCE_REVISION_CONFLICT',
            'DATASOURCE_RUNTIME_ID_MISMATCH',
        ),
        'source',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'DATASOURCE_SCOPE_MISMATCH', 'source',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    error_entry(
        'DATASOURCE_SECRET_CONFLICT', 'source',
        RecoveryAction.CHANGE_STRATEGY,
        '目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    error_entry(
        'DATASOURCE_SQLITE_PATH_REPLACED', 'path',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    *error_entries_with_hint(
        (
            'DATASOURCE_SQL_DRIVER_UNSUPPORTED',
            'DATASOURCE_SQL_INVALID_PARAMS',
            'DATASOURCE_SQL_REQUIRED',
        ),
        'source',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'DATASOURCE_SQL_SCOPE_VIOLATION', 'source',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'DATASOURCE_TABLE_NOT_ALLOWED', 'permission',
        RecoveryAction.REQUEST_PERMISSION,
        '权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    error_entry(
        'DATASOURCE_UNSAFE_DATABASE_PATH', 'path',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    *error_entries_with_hint(
        (
            'DATASOURCE_UNSAFE_OWNER',
            'DATASOURCE_UNSAFE_WORKSPACE',
        ),
        'source',
        RecoveryAction.REPORT_BLOCKER,
        '运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    error_entry(
        'DATASOURCE_VAULT_CORRUPTED', 'storage',
        RecoveryAction.RECOVER_FROM_CHECKPOINT,
        '检测到状态不完整或数据校验异常；请从检查点恢复或只读重建权威状态后核对，禁止盲目覆盖。',
    ),
    error_entry(
        'DATASOURCE_WORKSPACE_REQUIRED', 'source',
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        '请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    error_entry(
        'DATASOURCE_WRITER_GATE_UNAVAILABLE', 'source',
        RecoveryAction.REPORT_BLOCKER,
        '依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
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
        "DATASOURCE_SQL_RESULT_LIMIT", "resource",
        RecoveryAction.REPAIR_TOOL_ARGUMENTS,
        "查询超出行数、字节或时限预算。按 reason 缩小 SQL 范围，只读行数或字节超限可按 continuation 使用 query_sql_pages。",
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
)
