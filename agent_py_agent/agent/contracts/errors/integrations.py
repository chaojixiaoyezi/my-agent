"""消息渠道、审计组、网络服务、插件和 MCP。"""

from ..recovery import RecoveryAction
from .models import ErrorContract

CONTRACTS: tuple[ErrorContract, ...] = (
    *(ErrorContract(
        code=code, category="contract", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="原参数或能力声明不满足合同；核对结构化错误及准确schema，修正后沿原入口提交，不删约束、改身份或盲目重试。",
    )
      for code in (
        "IM_INTERACTION_INVALID",
    )),
    *(ErrorContract(
        code=code, category="state", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="原状态、版本或目标与当前请求不一致；读取准确记录并保留已有执行事实，修正后由原入口继续，不补造状态或重放旧控制。",
    )
      for code in (
        "AUDIT_CURSOR_MISSING",
        "IM_INTERACTION_ALREADY_HANDLED",
        "IM_INTERACTION_IN_PROGRESS",
        "PLUGIN_NOT_ENABLED",
    )),
    *(ErrorContract(
        code=code, category="execution", retryable=False,
        recommended_action=RecoveryAction.MANUAL_REVIEW.value,
        recovery_hint="原执行、投递、写入或退出结果需要核实；沿准确调用读取原回执及实际状态，确认前不重放、补写成功或擅自释放资源。",
    )
      for code in (
        "CHANNEL_PROGRESS_UNKNOWN",
        "IM_INTERACTION_DISPATCH_UNCONFIRMED",
    )),
    *(ErrorContract(
        code=code, category="state", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="原来源、宿主或可信读取不可用；保留待恢复工作并核对准确来源及原错误，不把未知当空数据、不补造身份或自动重放写入。",
    )
      for code in (
        "AUDIT_CURSOR_LOCK_UNAVAILABLE",
        "AUDIT_GROUP_UNAVAILABLE",
        "AUDIT_READ_FAILED",
        "IM_INTERACTION_HOST_UNAVAILABLE",
    )),
    ErrorContract(
        code="VAPID_SUBJECT_REQUIRED", category="configuration", retryable=False,
        recommended_action=RecoveryAction.REQUEST_USER_INPUT.value,
        recovery_hint="WebPush VAPID 未配置联系人 subject，当前通知已跳过；请管理员在原 VAPID 配置入口补齐 mailto: 邮箱或 https:// 联系地址，再确认是否重新发送，不原样自动重试。",
    ),
    ErrorContract(
        code="AUDIT_CONSUMER_CONTEXT_UNAVAILABLE", category="state", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="缺少当前Audit来源消费者的可信上下文；由原宿主核对已发布来源绑定及工作者身份，不猜watch_id、换来源或自行补授权。",
    ),
    ErrorContract(
        code="NETWORK_DISABLED", category="permission", retryable=False,
        recommended_action=RecoveryAction.REQUEST_PERMISSION.value,
        recovery_hint="当前用户或父级未开放工具网络权限；保持禁网，沿原授权入口申请准确网络能力，不换工具、凭据或身份绕过。",
    ),
    ErrorContract(
        code="PLUGIN_GATE_DENIED", category="permission", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="插件收紧门拒绝了本次调用，工具没有执行；按原因码换用安全方案，不原样重试或停用插件绕过。",
    ),
    ErrorContract(
        code="PLUGIN_GATE_APPROVAL_UNAVAILABLE", category="permission", retryable=False,
        recommended_action=RecoveryAction.REQUEST_USER_INPUT.value,
        recovery_hint="插件要求本人确认，但当前通道无法审批，工具没有执行；请在支持审批的通道由本人重新确认。",
    ),
    ErrorContract(
        code="FEISHU_PANEL_LOCK_UNAVAILABLE", category="state", retryable=True,
        recommended_action=RecoveryAction.RETRY_AFTER_BACKOFF.value,
        recovery_hint="私聊会话锁暂不可用，面板操作未执行。请待状态恢复后在原卡片重试。",
    ),
    ErrorContract(
        code="FEISHU_CLI_UNAVAILABLE", category="configuration", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="随包受控飞书CLI未安装，请更新完整安装包。",
    ),
    ErrorContract(
        code="FEISHU_USER_AUTH_REQUIRED", category="permission", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="本人飞书授权不可用或过期；在原私人助手会话使用feishu_auth，不发送token或应用密钥。",
    ),
    ErrorContract(
        code="PLUGIN_COMMAND_UNAVAILABLE", category="contract", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="当前动作尚未开放；静态帮助不代表安装或执行成功，不通过模型或 Shell 绕过。",
    ),
    ErrorContract(
        code="PLUGIN_CATALOG_STALE", category="state", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="重新查看当前作用域的插件目录并确认输入；不要替换旧 revision 后自动重放业务。",
    ),
    ErrorContract(
        code="PLUGIN_CATALOG_UNAVAILABLE", category="state", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="插件目录暂不可读；保留原任务，显式刷新后再决定操作，不降级到聊天或本地执行。",
    ),
    ErrorContract(
        code="PLUGIN_PERMISSION_DENIED", category="permission", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="当前身份没有插件管理权限，请由已授权管理员操作。",
    ),
    ErrorContract(
        code="PLUGIN_DISABLED", category="configuration", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="插件管理已关闭；原请求结果仍可查询，不自动启用。",
    ),
    ErrorContract(
        code="PLUGIN_COMMAND_OUTCOME_UNKNOWN", category="state", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="按原请求编号查询，不根据断连或超时重复安装。",
    ),
    ErrorContract(
        code="PLUGIN_ACTIVATION_UNAVAILABLE", category="tool", retryable=False,
        recommended_action=RecoveryAction.REQUEST_CAPABILITY.value,
        recovery_hint="原插件已停用或激活失效；不要重试同一调用，换可执行工具或申请能力，是否重新启用由用户决定。",
    ),
    ErrorContract(
        code="PLUGIN_GATEWAY_PORT_ISOLATION_UNAVAILABLE", category="configuration", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="Linux 插件沙箱尚不能按端口阻断 Gateway；关闭插件网络权限，或等 G5 端口隔离就绪后再启用。",
    ),
    ErrorContract(
        code="PLUGIN_CONFIRMATION_REQUIRED", category="state", retryable=True,
        recommended_action=RecoveryAction.REQUEST_USER_INPUT.value,
        recovery_hint=(
            "启用前需要你确认插件会运行的程序；这是等待用户确认的预览回执，不是参数错误。"
            "核对回执后输入 /plugins enable <插件ID> --confirm <确认码>，不要重复提交其它参数。"
        ),
    ),
    ErrorContract(
        code="MCP_CONNECTION_CLOSED", category="tool", retryable=False,
        recommended_action=RecoveryAction.REQUEST_CAPABILITY.value,
        recovery_hint="原 MCP 连接已关闭，本运行内不会自动重连；换其它工具或申请能力。",
    ),
    ErrorContract(
        code="NETWORK_FILE_URL_BLOCKED",
        category="network",
        retryable=False,
        recommended_action=RecoveryAction.USE_HTTP_URL.value,
        recovery_hint="网络工具拒绝 file:// URL；改用可审计的 http/https 公网地址或本地文件工具。",
    ),
    ErrorContract(
        code="NETWORK_HOST_REQUIRED",
        category="network",
        retryable=True,
        recommended_action=RecoveryAction.REPAIR_URL_HOST.value,
        recovery_hint="URL 缺少可解析主机；补齐结构化 url 字段后再调用网络工具。",
    ),
    ErrorContract(
        code="NETWORK_ALWAYS_BLOCKED_HOST",
        category="network",
        retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="目标是云 metadata 或凭证端点主机；无论私网授权如何都不能访问。",
    ),
    ErrorContract(
        code="NETWORK_ALWAYS_BLOCKED_IP",
        category="network",
        retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="目标解析到 metadata/link-local 凭证端点；无论私网授权如何都不能访问。",
    ),
    ErrorContract(
        code="NETWORK_PRIVATE_HOST_BLOCKED",
        category="network",
        retryable=False,
        recommended_action=RecoveryAction.REQUEST_CAPABILITY.value,
        recovery_hint=(
            "目标是内网/私网地址,默认出站防护拦截(授权缺口,不是网络故障)。若这正是用户任务指定的目标:"
            "主代理→如实向用户说明内网访问缺口(当前底座不提供白名单授权),或换公网来源；子代理→用 capability_request"
            "(capability_type=network, network_scope=[该主机])申请,等父代理授权期间继续其他工作,"
            "不要因此放弃任务。与任务无关的内网地址才换公网来源。"
        ),
    ),
    ErrorContract(
        code="NETWORK_PRIVATE_IP_BLOCKED",
        category="network",
        retryable=False,
        recommended_action=RecoveryAction.REQUEST_CAPABILITY.value,
        recovery_hint=(
            "域名解析到私网/特殊地址;不要继续请求。若它是用户任务指定的内网目标,"
            "走 capability_request(capability_type=network) 授权通路;否则换公网来源。"
        ),
    ),
    ErrorContract(
        code="NETWORK_GATEWAY_LOCAL_PORT_BLOCKED",
        category="network",
        retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="宿主侧抓取工具禁止访问本机 Gateway 端口；私网放行不适用于该端口，请改用 Gateway 之外的来源。",
    ),
    ErrorContract(
        code="NETWORK_GATEWAY_PORT_UNAVAILABLE",
        category="network",
        retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="无法取得本机 Gateway 实际或配置端口，已拒绝本机网络目标；不能通过改写主机名或地址映射重试。",
    ),
    ErrorContract(
        code="NETWORK_GATEWAY_LOCAL_ADDRESS_UNAVAILABLE",
        category="network",
        retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="无法确认目标地址是否属于本机，已拒绝 Gateway 同端口请求；请改用 Gateway 之外的来源。",
    ),
    ErrorContract(
        code="NETWORK_DNS_REBINDING_BLOCKED",
        category="network",
        retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="DNS 复查发现重绑定到私网；停止请求并记录诊断，不能自动重试。",
    ),
    ErrorContract(
        code="NETWORK_HOST_RESOLUTION_FAILED",
        category="network",
        retryable=True,
        recommended_action=RecoveryAction.RETRY.value,
        recovery_hint="主机解析失败；可稍后重试，或换成可解析的公开来源。",
    ),
    ErrorContract(
        code="NETWORK_REQUEST_FAILED",
        category="network",
        retryable=True,
        recommended_action=RecoveryAction.RETRY_AFTER_BACKOFF.value,
        recovery_hint="网络请求失败（连接被拒/不可达/链路错误，非超时）；退避后重试，或换可达的公网来源。",
    ),
    ErrorContract(
        code="NETWORK_RESOLVED_IP_INVALID",
        category="network",
        retryable=False,
        recommended_action=RecoveryAction.CHOOSE_VALID_PUBLIC_URL.value,
        recovery_hint="DNS 返回值不是有效 IP；换可信公开 URL，不要继续请求。",
    ),
    ErrorContract(
        code="CHANNEL",
        category="orchestration",
        retryable=True,
        recommended_action=RecoveryAction.REPAIR_CHANNEL.value,
        recovery_hint="子代理通道异常来自结构化 channel probe；先修通道或重新创建 runner。",
    ),
    ErrorContract(
        code="CHANNEL_BROKEN",
        category="orchestration",
        retryable=False,
        recommended_action=RecoveryAction.REPAIR_CHANNEL.value,
        recovery_hint="子代理通道已断；不要继续伪装为 planning，先修通道、取消或接管。",
    ),
    ErrorContract(
        code="CHANNEL_ERROR",
        category="orchestration",
        retryable=False,
        recommended_action=RecoveryAction.REPAIR_CHANNEL.value,
        recovery_hint="子代理通道错误来自结构化状态；先修通道、取消或接管，不要从错误文案推断完成。",
    ),
    ErrorContract(
        code="CHANNEL_TARGET_INVALID",
        category="orchestration",
        retryable=False,
        recommended_action=RecoveryAction.REPAIR_CHANNEL.value,
        recovery_hint="外部通道目标与声明的 ID 类型不匹配；修正结构化路由绑定，不要盲目重发。",
    ),
    ErrorContract(
        code="CHANNEL_DELIVERY_MODE_INVALID",
        category="orchestration",
        retryable=False,
        recommended_action=RecoveryAction.REPAIR_CHANNEL.value,
        recovery_hint="投递模式不是 reply/proactive 的结构化枚举；修复调用链，不要从正文推断发送模式。",
    ),
    ErrorContract(
        code="CHANNEL_TARGET_OUT_OF_SCOPE",
        category="orchestration",
        retryable=False,
        recommended_action=RecoveryAction.REPAIR_CHANNEL.value,
        recovery_hint="目标不在当前用户已授权的通道范围内；使用本人会话绑定，不能回落管理员或换收件人。",
    ),
    ErrorContract(
        code="CHANNEL_ATTACHMENT_CONTENT_UNSUPPORTED",
        category="orchestration",
        retryable=False,
        recommended_action=RecoveryAction.REPAIR_CHANNEL.value,
        recovery_hint="该通道未声明已校验附件字节上传能力；完善正式适配器后再投递，不要重开路径或静默丢附件。",
    ),
    ErrorContract(
        code="CHANNEL_PROACTIVE_UNSUPPORTED",
        category="orchestration",
        retryable=False,
        recommended_action=RecoveryAction.REPAIR_CHANNEL.value,
        recovery_hint="该通道没有声明主动推送能力；注册正式能力后再发，不要退化成其他通道。",
    ),
    ErrorContract(
        code="CHANNEL_ADAPTER_UNAVAILABLE",
        category="orchestration",
        retryable=False,
        recommended_action=RecoveryAction.REPAIR_CHANNEL.value,
        recovery_hint="外部通道适配器或凭据不可用；修复管理员配置并重建适配器后再发送。",
    ),
    ErrorContract(
        code="CHANNEL_ADAPTER_NOT_RUNNING",
        category="orchestration",
        retryable=True,
        recommended_action=RecoveryAction.REPAIR_CHANNEL.value,
        recovery_hint="通道适配器未运行；先按通道生命周期恢复并确认结构化健康状态，再重试投递。",
    ),
    ErrorContract(
        code="CHANNEL_ADAPTER_START_FAILED",
        category="orchestration",
        retryable=True,
        recommended_action=RecoveryAction.REPAIR_CHANNEL.value,
        recovery_hint="通道适配器启动失败；检查管理员配置、凭据和网络，按有界退避恢复生命周期。",
    ),
    ErrorContract(
        code="CHANNEL_ADAPTER_STOP_FAILED",
        category="orchestration",
        retryable=True,
        recommended_action=RecoveryAction.REPAIR_CHANNEL.value,
        recovery_hint="通道适配器停止失败；保留当前健康事实，完成受控停止后再移交生命周期。",
    ),
    ErrorContract(
        code="CHANNEL_ADAPTER_PID_UNREADABLE",
        category="orchestration",
        retryable=True,
        recommended_action=RecoveryAction.REPAIR_CHANNEL.value,
        recovery_hint="通道进程身份事实不可读；修复状态文件权限或损坏后重新探测，不能猜测为健康。",
    ),
    ErrorContract(
        code="CHANNEL_ADAPTER_STATE_UNREADABLE",
        category="orchestration",
        retryable=True,
        recommended_action=RecoveryAction.REPAIR_CHANNEL.value,
        recovery_hint="通道结构化状态不可读；修复状态发布链后重新探测，不能从日志正文推断健康。",
    ),
    ErrorContract(
        code="CHANNEL_ADAPTER_HEARTBEAT_STALE",
        category="orchestration",
        retryable=True,
        recommended_action=RecoveryAction.REPAIR_CHANNEL.value,
        recovery_hint="通道生命周期心跳已过期；按有界恢复策略重启或接管，再确认新心跳。",
    ),
    ErrorContract(
        code="CHANNEL_HEALTH_PROTOCOL_INVALID",
        category="orchestration",
        retryable=False,
        recommended_action=RecoveryAction.REPAIR_CHANNEL.value,
        recovery_hint="通道发布了未知健康状态；修复适配器与网关之间的结构化协议，不能自动视为健康。",
    ),
    ErrorContract(
        code="CHANNEL_SEND_FAILED",
        category="orchestration",
        retryable=True,
        recommended_action=RecoveryAction.REPAIR_CHANNEL.value,
        recovery_hint="通道适配器明确返回发送失败；保留待投递事实，按通道退避策略重试。",
    ),
    ErrorContract(
        code="CHANNEL_SEND_EXCEPTION",
        category="orchestration",
        retryable=True,
        recommended_action=RecoveryAction.REPAIR_CHANNEL.value,
        recovery_hint="通道发送发生异常；先检查凭据、限流和网络，再按有界退避重试。",
    ),
    ErrorContract(
        code="MCP_PACK_CATALOG_INVALID", category="tool", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="服务返回的工具目录不满足名称、输入描述或数量和字节限制；核对原目录并修正服务后重新启用，不删约束或信任服务自报的只读标记。",
    ),
    ErrorContract(
        code="MCP_PACK_CATALOG_DRIFT", category="tool", retryable=False,
        recommended_action=RecoveryAction.REQUEST_USER_INPUT.value,
        recovery_hint="服务当前工具目录与启用时固定的目录不同，调用没有发送；请用户确认变化，先停用再重新启用以重新固定目录，不自动接受新目录。",
    ),
    ErrorContract(
        code="MCP_PACK_SERVER_UNAVAILABLE", category="tool", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="能力包服务启动或初始化失败，或仍在重启退避期，调用没有发送；核对原启动错误和运行环境，不原样循环调用或重放业务。",
    ),
    ErrorContract(
        code="PLUGIN_IMPORT_SOURCE_INVALID", category="tool", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="导入来源不是路径策略允许的可读目录；核对原来源及授权范围，提供有效目录，不换路径写法或扩大读取范围。",
    ),
    ErrorContract(
        code="PLUGIN_IMPORT_PATH_UNSAFE", category="tool", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="来源树含符号链接、特殊文件或不安全路径，整个导入已拒绝；修正原目录结构后再导入，不跟随链接、跳过异常项或绕过路径限制。",
    ),
    ErrorContract(
        code="PLUGIN_IMPORT_MANIFEST_INVALID", category="tool", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="外部插件或 MCP 清单不是大小限制内的合法 JSON 对象，或组件路径未以 ./ 开头并留在来源目录内；修正原清单后再导入，不忽略错误或放宽限制。",
    ),
    ErrorContract(
        code="PLUGIN_IMPORT_ID_INVALID", category="tool", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="导入得到的包标识不满足插件清单规则；核对来源标识并修正后再导入，不静默改名或替换现有安装。",
    ),
    ErrorContract(
        code="PLUGIN_IMPORT_ID_CONFLICT", category="state", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="同名安装是插件而不是能力包，不能用导入覆盖；核对原安装并使用不冲突的包标识，不删除、停用或改写已有插件来强行导入。",
    ),
    ErrorContract(
        code="PLUGIN_IMPORT_LIMIT_EXCEEDED", category="tool", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="来源成员数、字节数、目录深度或路径长度超过包读取预算；在原授权范围精简来源后再导入，不拆分请求或提高限制绕过预算。",
    ),
    ErrorContract(
        code="PLUGIN_IMPORT_NO_CONTENT", category="tool", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="来源中未找到可导入的技能、命令、代理、文档或支持的服务；核对原来源和支持格式，不补造内容，也不把没有内容当作导入成功。",
    ),
    ErrorContract(
        code="AUDIT_ACCESS_DENIED",
        category="permission",
        retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint=(
            "当前用户的审计权限被管理员关闭，或跨用户审计没有管理员许可；不要换范围或参数绕过，"
            "如实告诉用户需要管理员在 admin_controls 里开启。"
        ),
    ),
    ErrorContract(
        code="NETWORK_ACCESS_DISABLED", category="permission", retryable=False,
        recommended_action=RecoveryAction.REQUEST_USER_INPUT.value,
        recovery_hint="当前 owner 或父代理明确禁网，工具未执行；请管理员核对网络开关，不能换 Shell 或子代理绕过。"),
    *(ErrorContract(code=code, category=category, retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value, recovery_hint=hint)
      for code, category, hint in (
        ('CHANNEL_CONTROL_PROVIDER_REJECTED', 'configuration', '平台明确拒绝原卡片；按provider_code核对字段格式或应用权限，未发送不等于运输未知。'),
        ('CHANNEL_CONTROL_AUTH_UNAVAILABLE', 'configuration', '宿主未取得发送卡片所需的通道认证；核对应用配置或认证服务，不借其它用户身份。'),
    )),
    ErrorContract(
        code="CHANNEL_CONTROL_REJECTED", category="permission", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="宿主拒绝此卡片目标或发送资格；核对当前 owner 与原发起人，不能换成管理员身份。"),
    ErrorContract(
        code="CHANNEL_CONTROL_UNSUPPORTED", category="configuration", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="当前通道不支持私人控制卡，未发送；请使用已配置的原私人通道，不降级发送敏感文本。"),
    ErrorContract(
        code="CHANNEL_CONTROL_IO_FAILED", category="network", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="卡片发送没有可验证回执；先核对原交互和供应商记录，不能假称送达或批准。"),
    ErrorContract(
        code="CHANNEL_CONTROL_RECEIPT_MISSING", category="state", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="供应商未返回准确卡片消息和私聊编号，无法绑定回调；核查原发送记录，不能接受无绑定批准。"),
    ErrorContract(
        code="CLOUD_RESOURCE_NOT_AUTHORIZED", category="permission", retryable=False,
        recommended_action=RecoveryAction.REQUEST_USER_INPUT.value,
        recovery_hint="当前本人或群未获此资源操作授权；共享给本人/当前群并设置对应权限，或请管理员登记准确许可。不索取应用密钥、不借其它 owner。"),
    ErrorContract(
        code="CLOUD_RESOURCE_POLICY_INVALID", category="configuration", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="云资源参数或原用户授权策略不可验证；请管理员核查原记录，不能猜授权或继续写入。"),
    ErrorContract(
        code="FEISHU_CREDENTIAL_UNAVAILABLE", category="configuration", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="宿主飞书应用凭据不可用；请管理员检查原配置，不向模型或各用户分发 app_secret。"),
    ErrorContract(
        code="FEISHU_CLOUD_HTTP_ERROR", category="network", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="飞书云接口拒绝或未确认请求；核查应用权限、文档协作者、额度和原操作状态，未知写入先读回，不能重复追加。"),
    *(ErrorContract(code=code, category='validation', retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint='供应商明确拒绝表格范围或工作表；核对准确sheet_id、range和values形状，再沿原任务修正参数，不误报资源权限。')
      for code in (
        'FEISHU_CLOUD_RANGE_INVALID',
        'FEISHU_CLOUD_SHEET_NOT_FOUND',
    )),
    ErrorContract(
        code="FEISHU_CLOUD_RESPONSE_UNKNOWN", category="state", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="云请求未返回可验证结果；写入可能已发生，先读取准确资源核对原操作，不能自动重放。"),
    ErrorContract(
        code="FEISHU_CLOUD_API_DENIED", category="permission", retryable=False,
        recommended_action=RecoveryAction.REQUEST_USER_INPUT.value,
        recovery_hint="飞书 API 明确拒绝；请管理员核查应用接口权限和这份文档的协作者，不能改用其它 owner 的凭据绕过。"),
    *(ErrorContract(code=code, category='permission', retryable=False,
        recommended_action=RecoveryAction.REQUEST_USER_INPUT.value,
        recovery_hint='无法证明当前本人或群的资源权限；核对准确文档、共享主体和操作权限，不借其它用户凭据或扩权。')
      for code in (
        'CLOUD_RESOURCE_PRINCIPAL_UNAVAILABLE',
        'CLOUD_RESOURCE_PERMISSION_UNKNOWN',
        'FEISHU_CLOUD_RESOURCE_FORBIDDEN',
        'CLOUD_RESOURCE_RANGE_NOT_AUTHORIZED',
    )),
    *(ErrorContract(code=code, category='validation', retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint='资源映射或类型不可验证；核对准确来源和服务端返回，不用猜测编号继续写入。')
      for code in (
        'CLOUD_RESOURCE_MAPPING_INVALID',
        'CLOUD_RESOURCE_TYPE_MISMATCH',
        'FEISHU_CLOUD_RESOURCE_NOT_FOUND',
    )),
    *(ErrorContract(code=code, category='configuration', retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint='宿主应用身份或接口 scope 不足；由管理员核查应用配置，不向模型提供秘密，不换其它 owner 绕过。')
      for code in (
        'FEISHU_CLOUD_SCOPE_REQUIRED',
        'FEISHU_CLOUD_AUTH_INVALID',
    )),
    *(ErrorContract(code=code, category='network', retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint='飞书接口限流、额度不足或暂不可用；先核对原操作。写结果未知时先读回，不自动重复追加。')
      for code in (
        'FEISHU_CLOUD_RATE_LIMITED',
        'FEISHU_CLOUD_QUOTA_EXCEEDED',
        'FEISHU_CLOUD_SERVICE_UNAVAILABLE',
    )),
    ErrorContract(code='FEISHU_CLOUD_REDIRECT_REFUSED', category='permission', retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint='带宿主认证的请求拒绝重定向；不得将 token 发往另一个地址，请管理员检查原官方入口。'),
    *(ErrorContract(code=code, category='permission', retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint='仅订阅当前群准确原消息证明的其他机器人；核对原引用、接收应用与来源类型。缺平台权限请部署者检查，不改用昵称、正文或其它 owner 绕过。')
      for code in (
        'FEISHU_PROVIDER_AUTH_UNAVAILABLE',
        'FEISHU_PROVIDER_UNAVAILABLE',
        'FEISHU_PROVIDER_SCOPE_REQUIRED',
        'FEISHU_PROVIDER_READ_REJECTED',
        'FEISHU_PROVIDER_RESPONSE_INVALID',
        'FEISHU_SOURCE_MESSAGE_UNVERIFIED',
        'FEISHU_SOURCE_MESSAGE_SCOPE_MISMATCH',
        'FEISHU_SOURCE_MESSAGE_REQUIRED',
        'FEISHU_OTHER_BOT_SOURCE_REQUIRED',
        'FEISHU_BOT_GROUP_MEMBERSHIP_REQUIRED',
        'FEISHU_GROUP_ROLES_UNVERIFIED',
        'FEISHU_GROUP_MEMBERS_INCOMPLETE',
        'FEISHU_OBSERVATION_SCOPE_MISMATCH',
        'FEISHU_BOT_LOOP_SUPPRESSED',
    )),
    ErrorContract(
        code="REMOTE_AGENT_PUSH_NETWORK_DISABLED", category="permission", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="当前任务或用户禁用网络，未发送远端推送；核对原宿主权限，不换入口、节点别名或他人身份绕过。"),
    *(ErrorContract(code=code, category="permission", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="核对准确节点配置、Token范围和来源；不要放宽SSRF、借他人身份或把外部事件当作真人授权。")
      for code in (
        "REMOTE_PUSH_SOURCE_THREAD_DENIED",
        "REMOTE_PUSH_ENDPOINT_DENIED",
        "REMOTE_PUSH_REDIRECT_DENIED",
        "REMOTE_PUSH_TOKEN_SCOPE_DENIED",
        "REMOTE_PUSH_SOURCE_IP_DENIED",
    )),
    *(ErrorContract(code=code, category="configuration", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="推送未确认接收；先核对原幂等键和远端节点状态，不自动重放POST，不展示凭据或远端错误正文。")
      for code in (
        "REMOTE_PUSH_UNAVAILABLE",
        "REMOTE_PUSH_ENDPOINT_NOT_CONFIGURED",
        "REMOTE_PUSH_ENDPOINT_INVALID",
        "REMOTE_PUSH_HTTP_REJECTED",
        "REMOTE_PUSH_RECEIPT_INVALID",
        "REMOTE_PUSH_CONTEXT_TOO_LARGE",
        "REMOTE_PUSH_SCHEMA_INVALID",
        "REMOTE_PUSH_TARGET_INVALID",
    )),
    ErrorContract(
        code="EXTERNAL_PROCESS_FAILED", category="tool", retryable=True,
        recommended_action=RecoveryAction.RETRY_AFTER_BACKOFF.value,
        recovery_hint="外部进程启动或初始化失败；核对 exit_code、部署命令与依赖，并确认原进程状态后再决定重试。",
    ),
    ErrorContract(
        code="CHANNEL_MESSAGES_UNAVAILABLE", category="capability", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="当前通道消息能力未就绪；请先调用 channel_messages(action=status) 查看缺失的具体通道配置或连接状态，不要盲目重试。"),
    ErrorContract(
        code="MCP_REMOTE_ERROR", category="tool", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="远端 MCP 工具返回错误，请先阅读远端错误文本定位原因；若为变更类远端工具，发起新调用前须先核实目标当前状态，禁止原样重复提交同一调用。"),
    ErrorContract(
        code='AUDIT_GROUP_ADMIN_ONLY',
        category='authorization',
        retryable=False,
        recommended_action=RecoveryAction.REQUEST_PERMISSION.value,
        recovery_hint='权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    ErrorContract(
        code='AUDIT_GROUP_EXECUTION_UNAVAILABLE',
        category='runtime',
        retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint='依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    ErrorContract(
        code='CHANNEL_DELIVERY_FAILED',
        category='acceptance',
        retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint='执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
    ),
    ErrorContract(
        code='MCP_ADMISSION_UNAVAILABLE',
        category='configuration',
        retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint='依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    ErrorContract(
        code='MCP_PROTOCOL_ERROR',
        category='configuration',
        retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint='执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
    ),
    ErrorContract(
        code='NETWORK_PORT_INVALID',
        category='network',
        retryable=False,
        recommended_action=RecoveryAction.REPAIR_TOOL_ARGUMENTS.value,
        recovery_hint='目标 URL 协议或端口不符合访问限制；未发起网络写入，请核对目标地址参数并修正。',
    ),
    ErrorContract(
        code='NETWORK_SCHEME_BLOCKED',
        category='network',
        retryable=False,
        recommended_action=RecoveryAction.REPAIR_TOOL_ARGUMENTS.value,
        recovery_hint='目标 URL 协议或端口不符合访问限制；未发起网络写入，请核对目标地址参数并修正。',
    ),
    ErrorContract(
        code='PLUGIN_CHANGED',
        category='configuration',
        retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint='目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    ErrorContract(
        code='PLUGIN_CLEANUP_UNCONFIRMED',
        category='configuration',
        retryable=False,
        recommended_action=RecoveryAction.MANUAL_REVIEW.value,
        recovery_hint='操作或状态结果尚未确认；请先只读查询权威状态或回执核实实际结果，严禁直接原样重试。',
    ),
    ErrorContract(
        code='PLUGIN_EVENT_COMMAND_ASSEMBLY_FAILED',
        category='configuration',
        retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint='执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
    ),
    ErrorContract(
        code='PLUGIN_EVENT_GATEWAY_CONTEXT_FAILED',
        category='configuration',
        retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint='执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
    ),
    ErrorContract(
        code='PLUGIN_EVENT_PROMPT_ASSEMBLY_FAILED',
        category='configuration',
        retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint='执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
    ),
    ErrorContract(
        code='PLUGIN_EVENT_PROMPT_OWNER_UNAVAILABLE',
        category='configuration',
        retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint='依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    ErrorContract(
        code='PLUGIN_EVENT_TURN_END_ASSEMBLY_FAILED',
        category='configuration',
        retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint='执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
    ),
    ErrorContract(
        code='PLUGIN_EVENT_TURN_START_ASSEMBLY_FAILED',
        category='configuration',
        retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint='执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
    ),
    ErrorContract(
        code='PLUGIN_MANAGEMENT_FAILED',
        category='configuration',
        retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint='执行未成功完成；请先检查错误详情与副作用状态，调整参数或排查失败原因后再继续。',
    ),
    ErrorContract(
        code='PLUGIN_MESSAGE_SCOPE_MISMATCH',
        category='configuration',
        retryable=False,
        recommended_action=RecoveryAction.REQUEST_PERMISSION.value,
        recovery_hint='权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    ErrorContract(
        code='PLUGIN_TASK_SCOPE_MISMATCH',
        category='configuration',
        retryable=False,
        recommended_action=RecoveryAction.REQUEST_PERMISSION.value,
        recovery_hint='权限或归属范围校验未通过；未越权写入，请核实当前身份与允许范围，或向直属授权方申请权限。',
    ),
    ErrorContract(
        code='PLUGIN_TOKEN_INVALID',
        category='configuration',
        retryable=False,
        recommended_action=RecoveryAction.REPAIR_TOOL_ARGUMENTS.value,
        recovery_hint='请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    ErrorContract(
        code='PUSH_NETWORK_ERROR',
        category='network',
        retryable=True,
        recommended_action=RecoveryAction.RETRY_AFTER_BACKOFF.value,
        recovery_hint='遇到暂时性服务或网络波动；请按退避间隔重试，若多次失败请上报阻塞并核实当前状态。',
    ),
    ErrorContract(
        code='REMOTE_PUSH_BODY_TOO_LARGE',
        category='network',
        retryable=False,
        recommended_action=RecoveryAction.REPAIR_TOOL_ARGUMENTS.value,
        recovery_hint='请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    ErrorContract(
        code='REMOTE_PUSH_CAPACITY_EXCEEDED',
        category='network',
        retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint='运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    ErrorContract(
        code='REMOTE_PUSH_HEADER_INVALID',
        category='network',
        retryable=False,
        recommended_action=RecoveryAction.REPAIR_TOOL_ARGUMENTS.value,
        recovery_hint='请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    ErrorContract(
        code='REMOTE_PUSH_IDEMPOTENCY_CONFLICT',
        category='network',
        retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint='目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    ErrorContract(
        code='REMOTE_PUSH_JSON_INVALID',
        category='network',
        retryable=False,
        recommended_action=RecoveryAction.REPAIR_TOOL_ARGUMENTS.value,
        recovery_hint='请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    ErrorContract(
        code='REMOTE_PUSH_NONCE_REPLAYED',
        category='network',
        retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint='运行时返回受控错误；请先读取错误详情确认权威状态并评估下一步处理方案。',
    ),
    ErrorContract(
        code='REMOTE_PUSH_RATE_LIMITED',
        category='resource',
        retryable=True,
        recommended_action=RecoveryAction.RETRY_AFTER_BACKOFF.value,
        recovery_hint='遇到上游限流；未产生冲突副作用时，请按退避间隔稍后重试。',
    ),
    ErrorContract(
        code='REMOTE_PUSH_RECEIPTS_UNAVAILABLE',
        category='network',
        retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint='依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    ErrorContract(
        code='REMOTE_PUSH_RECEIPT_CONFLICT',
        category='network',
        retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint='目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    ErrorContract(
        code='REMOTE_PUSH_SIGNATURE_INVALID',
        category='network',
        retryable=False,
        recommended_action=RecoveryAction.REPAIR_TOOL_ARGUMENTS.value,
        recovery_hint='请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    ErrorContract(
        code='REMOTE_PUSH_SUBSCRIPTIONS_UNAVAILABLE',
        category='network',
        retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint='依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    ErrorContract(
        code='REMOTE_PUSH_TARGET_UNAVAILABLE',
        category='network',
        retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint='依赖组件、配置或上游服务当前不可用；请先检查配置与服务健康状态或换用可用路径，避免重复失败调用。',
    ),
    ErrorContract(
        code='REMOTE_PUSH_THREAD_CONFLICT',
        category='network',
        retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint='目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    ErrorContract(
        code='REMOTE_PUSH_TIMESTAMP_EXPIRED',
        category='network',
        retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint='目标状态、版本或条件已变化或存在冲突；请先重新读取最新权威状态再调整后续步骤，禁止原样重复提交。',
    ),
    ErrorContract(
        code='REMOTE_PUSH_TOKEN_INVALID',
        category='network',
        retryable=False,
        recommended_action=RecoveryAction.REPAIR_TOOL_ARGUMENTS.value,
        recovery_hint='请求参数或结构不符合契约要求；未完成生效操作，请对照接口契约修正参数或字段后重新提交。',
    ),
    ErrorContract(
        code="AUDIT_SOURCE_READ_UNAVAILABLE", category="storage", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="本页审计来源读取失败，未修改原记录；检查回执 cause 与来源可用性，保持未读范围为 unknown，勿把空页当作无事件。",
    ),
    ErrorContract(
        code="CHANNEL_ATTACHMENT_BUDGET_EXHAUSTED", category="resource", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="附件校验超过通道预算，消息未发送；核对原通道合同并缩减附件后提交同一消息意图。",
    ),
    ErrorContract(
        code="FEISHU_PASSWORD_CARD_USERNAME_FIELD_STALE", category="state", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="旧飞书密码卡缺少当前必填的登录账号名字段，凭据和锁状态未变。请重新发送一条飞书私聊消息打开新密码卡。",
    ),
    ErrorContract(
        code="NETWORK_TIMEOUT", category="network", retryable=False,
        recommended_action=RecoveryAction.MANUAL_REVIEW.value,
        recovery_hint="旧步骤回执记录网络超时，远端状态未获核验。先查询原调用的投递和效果凭据，再决定是否继续。",
    ),
    ErrorContract(
        code="PORTAL_AUTH_REQUIRED", category="permission", retryable=False,
        recommended_action=RecoveryAction.REQUEST_PERMISSION.value,
        recovery_hint="缺少或无效的门户凭据。请向宿主管理员申请经 my-agent credentials portal-create 签发的门户令牌。",
    ),
    ErrorContract(
        code="PORTAL_TRANSPORT_FORBIDDEN", category="permission", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="跨主机门户调用须经 TLS；请改经本机回环（如同机反向代理）调用门户认证接口。",
    ),
    ErrorContract(
        code="PORTAL_ORIGIN_FORBIDDEN", category="permission", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="门户认证接口只供门户后端调用，不接受浏览器跨源请求；请从门户服务端发起。",
    ),
    ErrorContract(
        code="PORTAL_AUTH_REQUEST_INVALID", category="validation", retryable=False,
        recommended_action=RecoveryAction.REPAIR_TOOL_ARGUMENTS.value,
        recovery_hint="门户认证请求格式不符合合同；按文档补齐字段、修正类型后重新提交。",
    ),
    ErrorContract(
        code="PORTAL_AUTH_UNAVAILABLE", category="storage", retryable=True,
        recommended_action=RecoveryAction.RETRY_AFTER_BACKOFF.value,
        recovery_hint="宿主身份存储或审计账暂不可用，本次未完成核验；稍后重试，持续失败请管理员检查宿主存储。",
    ),
    ErrorContract(
        code="PORTAL_ID_INVALID", category="validation", retryable=False,
        recommended_action=RecoveryAction.REPAIR_TOOL_ARGUMENTS.value,
        recovery_hint="门户编号须为 2–32 位小写字母、数字、下划线或连字符；修正后重新执行。",
    ),
    ErrorContract(
        code="PORTAL_CREDENTIAL_EXISTS", category="state", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="该门户已登记；要更换密钥请使用 my-agent credentials portal-rotate。",
    ),
    ErrorContract(
        code="PORTAL_CREDENTIAL_NOT_FOUND", category="state", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="该门户尚未登记；先用 my-agent credentials portal-create 签发。",
    ),
    ErrorContract(
        code="PORTAL_CREDENTIAL_LIMIT_REACHED", category="resource", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="门户凭据已达上限；先吊销不再使用的门户再签发。",
    ),
    ErrorContract(
        code="PORTAL_CREDENTIAL_STORE_INVALID", category="storage", retryable=False,
        recommended_action=RecoveryAction.MANUAL_REVIEW.value,
        recovery_hint="门户凭据文件无法读取或格式无效，所有门户调用失败关闭；请管理员检查宿主 config 目录或从备份恢复。",
    ),

    # 生产入口已发射并有独立恢复动作的错误。
    ErrorContract(
        code="ASSET_DEPENDENCY_INVALID", category="contract", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="审计组资产依赖不能通过类型或绑定核验；核对原资产版本和依赖记录后重新请求。",
    ),
    ErrorContract(
        code="ASSET_DISABLED", category="state", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="当前目标资产已停用；请资产 owner 核对该版本的启用状态和原许可。",
    ),
    ErrorContract(
        code="AUDIT_GROUP_ACCESS_DENIED", category="permission", retryable=False,
        recommended_action=RecoveryAction.REQUEST_PERMISSION.value,
        recovery_hint="当前请求人无审计组或所需操作权限；向原审计组管理员申请对应角色并重新发起。",
    ),
    ErrorContract(
        code="AUDIT_GROUP_ARTIFACT_CHANGED", category="state", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="用于审计组调用的源产物已变化；重新读取已授权的产物快照并绑定准确版本。",
    ),
    ErrorContract(
        code="AUDIT_GROUP_ARTIFACT_FORMAT_UNSUPPORTED", category="validation", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="审计组现有读取入口不支持实际产物格式；查看资产声明支持的输入格式并提供对应产物。",
    ),
    ErrorContract(
        code="AUDIT_GROUP_ASSET_NOT_INVOCABLE", category="capability", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="该审计组资产没有授权调用入口；改用该资产允许的只读查看动作。",
    ),
    ErrorContract(
        code="AUDIT_GROUP_DATASOURCE_BLACKBOX_UNSUPPORTED", category="capability", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="该数据源未提供审计组黑盒执行入口；沿授权的数据源只读查看入口核对。",
    ),
    ErrorContract(
        code="AUDIT_GROUP_EXECUTION_CLEANUP_UNVERIFIED", category="execution", retryable=False,
        recommended_action=RecoveryAction.MANUAL_REVIEW.value,
        recovery_hint="审计组隔离执行的清理结果尚不可核验；保留原执行回执并核对宿主进程退出，再决定后续。",
    ),
    ErrorContract(
        code="AUDIT_GROUP_EXECUTION_FAILED", category="execution", retryable=False,
        recommended_action=RecoveryAction.MANUAL_REVIEW.value,
        recovery_hint="审计组隔离执行失败；核对原运行结果、清理状态与已登记产物后修正调用。",
    ),
    ErrorContract(
        code="AUDIT_GROUP_INTERPRETER_UNSUPPORTED", category="configuration", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="审计组声明的解释器不受当前隔离宿主支持；由资产 owner 核对原资产和允许运行的解释器。",
    ),
    ErrorContract(
        code="AUDIT_GROUP_INVALID_OUTPUT", category="contract", retryable=False,
        recommended_action=RecoveryAction.REPAIR_AGAINST_CONTRACT_FINDINGS.value,
        recovery_hint="审计组黑盒执行输出未满足原输出合同；核对原执行回执和资产输出 schema 后修复。",
    ),
    ErrorContract(
        code="AUDIT_GROUP_MONITOR_BLACKBOX_UNSUPPORTED", category="capability", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="该审计组监控资产不支持黑盒执行；查看许可范围内的运行观测或规则配置。",
    ),
    ErrorContract(
        code="AUDIT_GROUP_OUTPUT_LIMIT", category="resource", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="审计组输出超出容量限制；核对原运行及输出状态，再由原资产入口缩小输出。",
    ),
    ErrorContract(
        code="AUDIT_GROUP_POLICY_UNAVAILABLE", category="configuration", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="当前审计组访问策略不可读取或验证；请管理员检查组记录和该资产的准确授权。",
    ),
    ErrorContract(
        code="AUDIT_GROUP_QUOTA_DENIED", category="resource", retryable=False,
        recommended_action=RecoveryAction.WAIT_FOR_EXISTING_OPERATION.value,
        recovery_hint="审计组调用额度不足；查看原调用占用与组配额，额度有效后再提交。",
    ),
    ErrorContract(
        code="AUDIT_GROUP_RULE_CONDITION_UNMET", category="state", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="监控规则当前条件未满足；核对原规则条件与观测事实，维持本轮未执行。",
    ),
    ErrorContract(
        code="AUDIT_GROUP_RULE_REQUIRED", category="validation", retryable=False,
        recommended_action=RecoveryAction.REPAIR_TOOL_ARGUMENTS.value,
        recovery_hint="调用监控资产要求已授权的具体规则；选择该资产对应的 rule_id 后重新请求。",
    ),
    ErrorContract(
        code="AUDIT_GROUP_SANDBOX_UNAVAILABLE", category="capability", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="该审计组隔离执行宿主尚不可用；请管理员检查支持的隔离能力，恢复后从原入口执行。",
    ),
    ErrorContract(
        code="AUDIT_GROUP_SELF_INVOCATION_UNSUPPORTED", category="permission", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="原黑盒调用不接受资产归属者借用组代理入口；请按资产所有者的原有授权入口处理。",
    ),
    ErrorContract(
        code="AUDIT_GROUP_SKILL_BLACKBOX_UNSUPPORTED", category="capability", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="该审计组技能不支持黑盒执行；按已授权的技能入口查看能力及调用限制。",
    ),
    ErrorContract(
        code="AUDIT_GROUP_STRUCTURED_CONTRACT_REQUIRED", category="contract", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="审计组资产缺少可信结构化输入或输出合同；由资产 owner 补齐并重新绑定版本。",
    ),
    ErrorContract(
        code="AUDIT_GROUP_TIMEOUT", category="execution", retryable=False,
        recommended_action=RecoveryAction.MANUAL_REVIEW.value,
        recovery_hint="审计组隔离执行超时；先核对原运行的退出、清理和产生的结果，确认前勿重发。",
    ),
    ErrorContract(
        code="AUDIT_GROUP_WORKFLOW_UNSUPPORTED", category="capability", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="当前工作流类型无法在审计组黑盒支持范围内执行；查阅该资产的已授权查看或执行入口。",
    ),
    ErrorContract(
        code="AUDIT_TOPIC_SCOPE_UNSUPPORTED", category="validation", retryable=False,
        recommended_action=RecoveryAction.REPAIR_TOOL_ARGUMENTS.value,
        recovery_hint="审计主题查询不支持要求的范围；核对 audit_records 的主题与 scope 字段，再从当前获准范围查询。",
    ),
    ErrorContract(
        code="CHANNEL_MESSAGES_DISABLED", category="configuration", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="飞书历史读取已关闭，本次未发起查询；请管理员或当前 owner 核查 feishu_chat_history_enabled。",
    ),
    ErrorContract(
        code="CHANNEL_MESSAGES_GROUP_REQUIRED", category="validation", retryable=False,
        recommended_action=RecoveryAction.REPAIR_TOOL_ARGUMENTS.value,
        recovery_hint="当前会话缺少有效飞书群上下文；请在已授权群中查询，或在个人助手中用 selector=user 先列可见会话。",
    ),
    ErrorContract(
        code="CHANNEL_MESSAGES_SCOPE_UNVERIFIED", category="permission", retryable=False,
        recommended_action=RecoveryAction.REQUEST_PERMISSION.value,
        recovery_hint="当前身份与历史选择范围不匹配；回到原飞书会话，使用该身份获准的 selector 和 chat_id。",
    ),
    ErrorContract(
        code="FEISHU_CLOUD_RESPONSE_INVALID", category="contract", retryable=False,
        recommended_action=RecoveryAction.MANUAL_REVIEW.value,
        recovery_hint="飞书云接口响应不符合当前协议；核对原接口回执及目标对象状态，确认前勿重复提交可能已执行的写操作。",
    ),
    ErrorContract(
        code="FEISHU_EVENT_INFLIGHT", category="state", retryable=False,
        recommended_action=RecoveryAction.WAIT_FOR_EXISTING_OPERATION.value,
        recovery_hint="同一飞书事件正在处理；按原事件标识查询消费状态与原回执。",
    ),
    ErrorContract(
        code="FEISHU_FRAGMENT_RECONCILIATION_REQUIRED", category="state", retryable=False,
        recommended_action=RecoveryAction.MANUAL_REVIEW.value,
        recovery_hint="飞书分段发送待对账；核对原消息和各分段回执，仅处理确认未发送的部分。",
    ),
    ErrorContract(
        code="FEISHU_GROUP_EVENT_SDK_UNAVAILABLE", category="configuration", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="飞书群事件 SDK 入口不可用；核对当前宿主依赖与原应用配置。",
    ),
    ErrorContract(
        code="FEISHU_GROUP_EVENT_UNAVAILABLE", category="state", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="无法核验飞书群事件所需的可信身份或事件记录；核对原事件和绑定。",
    ),
    ErrorContract(
        code="FEISHU_GROUP_OWNER_UNVERIFIED", category="permission", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="飞书群 owner 无法由原平台事实确认；请管理员核对群绑定和当前应用身份。",
    ),
    ErrorContract(
        code="FEISHU_GROUP_TENANT_UNVERIFIED", category="permission", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="飞书群租户身份无法确认；核对当前应用和原群的可信租户绑定。",
    ),
    ErrorContract(
        code="FEISHU_INGRESS_UNAVAILABLE", category="state", retryable=True,
        recommended_action=RecoveryAction.RETRY_AFTER_BACKOFF.value,
        recovery_hint="入站处理未返回明确受理回执，运输未标记完成，入站记录或业务动作可能已产生。"
                      "确认尚未受理时，只由飞书以同一 message_id 有界退避重投。"
                      "已受理、效果未明或达到重投上限时，按原编号核对入站和效果回执，勿手工补发。",
    ),
    ErrorContract(
        code="FEISHU_PROVIDER_HTTP_REJECTED", category="network", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="飞书平台拒绝当前查询；核对原 HTTP 诊断、应用配置和调用范围。",
    ),
    ErrorContract(
        code="FEISHU_PROVIDER_TRANSPORT_UNAVAILABLE", category="network", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="飞书平台查询无法完成传输；核对原应用接入和网络诊断后重新查询。",
    ),
    ErrorContract(
        code="FEISHU_QUOTED_MEDIA_AUTH_UNAVAILABLE", category="permission", retryable=False,
        recommended_action=RecoveryAction.REQUEST_PERMISSION.value,
        recovery_hint="引用附件查询无法取得当前飞书授权；检查原应用和用户的附件读取权限。",
    ),
    ErrorContract(
        code="FEISHU_QUOTED_MEDIA_CHAT_MISMATCH", category="permission", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="被引用附件所属会话与当前授权会话不符；回到原会话重新引用获准附件。",
    ),
    ErrorContract(
        code="FEISHU_QUOTED_MEDIA_DELETED", category="state", retryable=False,
        recommended_action=RecoveryAction.REQUEST_USER_INPUT.value,
        recovery_hint="飞书原引用消息或附件已经删除；请用户重新附上文件。",
    ),
    ErrorContract(
        code="FEISHU_QUOTED_MEDIA_ID_MISMATCH", category="state", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="飞书返回的引用消息标识不符；核对原消息 ID，请用户重新引用原消息。",
    ),
    ErrorContract(
        code="FEISHU_QUOTED_MEDIA_INVALID", category="validation", retryable=False,
        recommended_action=RecoveryAction.REQUEST_USER_INPUT.value,
        recovery_hint="飞书引用附件参数无效；请用户重新引用原消息或直接附上文件。",
    ),
    ErrorContract(
        code="FEISHU_QUOTED_MEDIA_NO_RESOURCE", category="source", retryable=False,
        recommended_action=RecoveryAction.REQUEST_USER_INPUT.value,
        recovery_hint="当前引用消息没有可读取的附件资源；请用户重新选择含附件的消息或直接上传。",
    ),
    ErrorContract(
        code="FEISHU_QUOTED_MEDIA_READ_UNAVAILABLE", category="source", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="飞书引用消息读取接口不可用；核查原应用连接、身份和原消息，再读取。",
    ),
    ErrorContract(
        code="FEISHU_QUOTED_MEDIA_RESOURCE_UNAVAILABLE", category="source", retryable=False,
        recommended_action=RecoveryAction.REQUEST_USER_INPUT.value,
        recovery_hint="原消息的引用附件无法下载；核对原附件访问权限或请用户重传文件。",
    ),
    ErrorContract(
        code="FEISHU_QUOTED_MEDIA_TOPIC_MISMATCH", category="permission", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="引用附件与当前获准话题不符；在原话题重新引用获准消息。",
    ),
    ErrorContract(
        code="GOVERNANCE_EXECUTION_DENIED", category="permission", retryable=False,
        recommended_action=RecoveryAction.REQUEST_PERMISSION.value,
        recovery_hint="治理策略拒绝当前调用人执行原资产；联系原组或资产管理员核对具体授权。",
    ),
    ErrorContract(
        code="GOVERNANCE_POLICY_CHANGED", category="state", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="执行前治理策略已变化；读取原组最新授权快照，重新核验同一动作并发起新请求。",
    ),
    ErrorContract(
        code="IM_GROUP_MEMBERSHIP_BUDGET_EXCEEDED", category="resource", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="群成员核验超出读取预算；缩小所需原群和成员范围后重新核验。",
    ),
    ErrorContract(
        code="INBOUND_MEDIA_DOWNLOAD_INCOMPLETE", category="network", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="入站附件未完成下载；核对原通道回执，请发送者在同一会话重传附件。",
    ),
    ErrorContract(
        code="INBOUND_MEDIA_OWNER_UNAVAILABLE", category="permission", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="无法为入站附件核实当前 owner；检查原会话绑定及消息来源。",
    ),
    ErrorContract(
        code="INBOUND_MEDIA_REFERENCE_INVALID", category="validation", retryable=False,
        recommended_action=RecoveryAction.REQUEST_USER_INPUT.value,
        recovery_hint="入站附件引用不完整或不合法；请用户在原会话重新添加附件。",
    ),
    ErrorContract(
        code="MAILBOX_ACTOR_MISMATCH", category="permission", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="跨代理邮箱事件与预期执行身份不符；核对原发件者和原线程绑定。",
    ),
    ErrorContract(
        code="MAILBOX_APPLY_IO_ERROR", category="storage", retryable=False,
        recommended_action=RecoveryAction.MANUAL_REVIEW.value,
        recovery_hint="邮箱事件应用失败，消费状态未获确认；检查原事件标识和业务回执后仅恢复尚未处理阶段。",
    ),
    ErrorContract(
        code="MAILBOX_INBOX_IO_ERROR", category="storage", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="跨代理邮箱的原收件记录不可读取；核查原邮箱状态，保留未确认事件。",
    ),
    ErrorContract(
        code="MCP_CANCELLED", category="state", retryable=False,
        recommended_action=RecoveryAction.NONE.value,
        recovery_hint="MCP 调用已取消；以原操作回执确认是否执行，等待输送与清理状态结算。",
    ),
    ErrorContract(
        code="MCP_CLEANUP_UNKNOWN", category="execution", retryable=False,
        recommended_action=RecoveryAction.MANUAL_REVIEW.value,
        recovery_hint="MCP 原调用超时后的退出或清理尚不可核实；检查原服务进程及操作回执，确认前勿重发。",
    ),
    ErrorContract(
        code="MCP_CONFIG_INVALID", category="configuration", retryable=False,
        recommended_action=RecoveryAction.CHANGE_STRATEGY.value,
        recovery_hint="MCP 服务配置或工具声明不合法；按原诊断核对 mcp_servers 下对应服务的字段和值，再由获授权宿主重新加载。",
    ),
    ErrorContract(
        code="MCP_SERVER_START_FAILED", category="execution", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="MCP 服务启动失败；核对原服务启动命令、运行环境和本次启动诊断，启动成功后刷新目录。",
    ),
    ErrorContract(
        code="MCP_TIMEOUT", category="network", retryable=False,
        recommended_action=RecoveryAction.MANUAL_REVIEW.value,
        recovery_hint="MCP 调用在预算内未收到回复；先读取原操作结果并核对服务状态，确认副作用前勿原样重发。",
    ),
    ErrorContract(
        code="OAUTH_RUNTIME_ERROR", category="configuration", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="飞书 OAuth 授权流程未取得可验证结果；用原账号查看授权状态并核查宿主配置。",
    ),
    ErrorContract(
        code="REMOTE_PUSH_REDACTION_MARKER_UNAVAILABLE", category="configuration", retryable=False,
        recommended_action=RecoveryAction.REPORT_BLOCKER.value,
        recovery_hint="远程推送无法签发原脱敏证明；核查宿主脱敏设施，保持未确认投递状态。",
    ),
)
