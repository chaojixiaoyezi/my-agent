# LLM: 能力默认只保留实际控制项；决策覆盖归原模型目录，任务结束授权固定到期，不保留无效的关闭开关。
# 模块用途: 集中读取协作能力设置，同stat文件复用解析且返回隔离副本；缓存不改变路径选择、非法值拒绝或权限。
from __future__ import annotations

"""能力路由与子代理运行投影配置加载工具。

这个模块专门放 skill / tool / 子代理授权、能力上抛和子代理运行状态投影相关配置。
它刻意和 `agent_config.yaml` 分开，避免主配置文件越来越像一个杂物间。
"""

import stat
import threading
from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path

from ..common import step_looks
from ..common.cache_freshness import cache_entry_trustworthy
from ..common.config_paths import PACKAGE_ROOT
from .config_diagnostics import ConfigParseDiagnostic
from .config_io import load_simple_yaml

_CAPABILITY_CONFIG_CACHE_LOCK = threading.RLock()
_CAPABILITY_CONFIG_CACHE: OrderedDict[
    tuple[str, int, int, int, int, int], tuple[CapabilityConfig, tuple[ConfigParseDiagnostic, ...]]
] = OrderedDict()
# 能力路由配置进程内缓存的最大条目数。
_CAPABILITY_CONFIG_CACHE_MAX_SIZE = 64

_BUNDLED_CAPABILITY_CONFIG_PATH = (PACKAGE_ROOT / 'config' / 'capability_config.yaml').resolve()

# 本人身份（user_access_token）各能力需要的飞书用户 scope，唯一来源：默认申请清单、授权指引、消息/云文档读取的
#   权限事实与报错都从这张表取，不在别处另写。新增本人能力只改这里，再同步模板 YAML 与部署说明。
FEISHU_USER_SCOPES = {
    'list_own_chats': ('im:chat:read',),
    'verify_own_group_membership': ('im:chat:readonly',),
    'read_own_private_history': ('im:message:readonly', 'im:message.p2p_msg:get_as_user'),
    'read_own_group_history': ('im:message:readonly', 'im:message.group_msg:get_as_user'),
    'search_own_messages': ('search:message',),
    'list_own_chat_members': ('im:chat.members:read',),
    'search_own_docs': ('search:docs:read', 'drive:drive:readonly'),
    'resolve_own_wiki_nodes': ('wiki:wiki:readonly',),
    'read_own_docx_text': ('docx:document:readonly',),
    'read_own_sheets': ('sheets:spreadsheet:readonly',),
    'read_own_bitable': ('bitable:app:readonly',),
    'resolve_user_names': ('contact:contact.base:readonly', 'contact:user.base:readonly'),
}
# 默认不申请的增强 scope：管理员未开通的 scope 会让一键授权失败，只有部署者把它写进 feishu_oauth_scopes 才使用。
FEISHU_USER_OPTIONAL_SCOPES = {
    'read_own_docs_metadata': ('drive:drive.metadata:readonly',),
}
# 默认申请清单 = offline_access（自动刷新）+ 上表全部 scope（按表内顺序去重）。清单变化会让已保存授权显示
#   configuration_changed，用户须重新点授权卡；部署者可用 feishu_oauth_scopes 收窄或加入可选 scope。
DEFAULT_FEISHU_OAUTH_SCOPES = tuple(dict.fromkeys(
    ('offline_access', *(scope for scopes in FEISHU_USER_SCOPES.values() for scope in scopes))))

# LLM: 包准备默认关闭，方法沿用默认开；凭据期限不改变owner/任务授权；默认与YAML须保持同源。
# 类用途: 定义子代理能力和包上下文设置；推荐只展示摘要，选包会消耗模型用量并记录原任务，数值配额为零仍受模型窗口限制。
@dataclass
class CapabilityConfig:
    """能力路由与子代理运行配置总表。

    既有额度数字项：0 表示不限制；点位决策等待与模型引用只在决策设置覆盖层按点位设置，默认继承通用值。
    决策关闭由 mode=off 表达，不把零解释为无限等待。"""

    # my-agent 经 user_config decision_patch 自调决策等待时间的上下限（整数秒）；0 表示该侧不限制，用户菜单修改不受限。
    decision_agent_timeout_min_seconds: int = field(default=1, metadata={"deployment": True})
    decision_agent_timeout_max_seconds: int = field(default=30, metadata={"deployment": True})
    # 会话间消息与派活（第一期只开给管理员）。判定只读结构化 owner_kind 与这些开关，不看文本。
    # 管理员（owner_kind=main，含 IM 绑定管理员私聊）之间的会话发消息开关；默认开。
    session_messaging_admin_enabled: bool = field(default=True, metadata={"live": True})
    # 本机管理员可以主动发送到自己绑定身份的渠道；空列表关闭，不授权任意用户或群。
    admin_message_channels: list[str] = field(default_factory=lambda: ["feishu"])
    im_scheduled_tasks_background: bool = field(default=True, metadata={"live": True})
    im_task_delegation_enabled: bool = field(default=True, metadata={"live": True})
    # 部署默认只决定是否逐次确认；用户显式选择优先，不改变文件、网络、资源授权。
    owner_default_permission_mode: str = field(
        default="auto",
        metadata={
            "deployment": True,
            "host_capability": True,
            "boundary_reason": '部署默认确认策略；仅部署者修改，模型不能扩大自身执行策略',
            "choices": ("ask", "auto"),
        },
    )
    # 交互审批的绝对截止；续租、卡片或换代不得延长，0 不表示无限。
    tool_approval_timeout_seconds: int = field(
        default=1800,
        metadata={
            "deployment": True,
            "host_capability": True,
            "boundary_reason": '工具确认绝对截止；模型不能延长或关闭保护',
            "bounds": (1, None),
            "strict_int_error": '必须为正整数。',
            "allow_digit_text": True,
        },
    )
    # 命令审批过滤默认关闭；关闭时保留原 ActionPolicy 判断，不额外执行策略。
    command_approval_filter_enabled: bool = field(
        default=False,
        kw_only=True,
        metadata={
            "effect": 'immediate',
            "host_capability": True,
            "action_policy": True,
            "live": True,
            "read_on_use": True,
            "boundary_reason": '共享部署的命令审批过滤开关；仅部署者修改',
        },
    )
    # 目标范围策略默认关闭；开关本身不授予文件、网络或目标访问权限。
    target_scope_policy_enabled: bool = field(
        default=False,
        kw_only=True,
        metadata={
            "effect": 'immediate',
            "host_capability": True,
            "action_policy": True,
            "live": True,
            "read_on_use": True,
            "boundary_reason": '共享部署的目标范围约束开关；仅部署者修改',
        },
    )
    # 飞书云操作使用随包受控 CLI 后端；关闭时沿原宿主 HTTP，不开放模型裸 CLI。
    feishu_cli_backend_enabled: bool = field(
        default=True,
        metadata={
            "deployment": True,
            "host_capability": True,
            "live": True,
            "boundary_reason": '决定宿主飞书请求后端；模型不能自行切换执行后端',
            "strict_bool": True,
        },
    )
    # 本人 OAuth 只使用此部署回调及 scopes；空回调明确未配置，不借管理员登录。
    feishu_user_oauth_enabled: bool = field(
        default=True,
        metadata={
            "deployment": True,
            "host_capability": True,
            "live": True,
            "boundary_reason": '本人OAuth功能的部署开关，模型不能自行启用',
            "strict_bool": True,
        },
    )
    feishu_oauth_redirect_uri: str = field(
        default="",
        metadata={
            "deployment": True,
            "host_capability": True,
            "boundary_reason": 'OAuth准确回调地址，模型不能修改认证去向',
        },
    )
    # 内网部署可另开只服务 OAuth 回调的监听（如 "0.0.0.0:18990"）；空值不开，回调仍走 Gateway 主端口。
    feishu_oauth_callback_listen: str = field(
        default="",
        metadata={
            "deployment": True,
            "host_capability": True,
            "boundary_reason": '决定对外暴露的OAuth回调监听地址；模型不能开放端口或改认证去向',
        },
    )
    feishu_oauth_scopes: list[str] = field(
        default_factory=lambda: list(DEFAULT_FEISHU_OAUTH_SCOPES),
        metadata={
            "deployment": True,
            "host_capability": True,
            "boundary_reason": '部署允许申请的本人飞书授权范围，模型不能扩权',
        },
    )
    # 无 TUI 的主子代理工具审批发到原发起人的私人卡片；具体批准仍回原请求/claim/attempt。
    im_tool_approvals_enabled: bool = field(default=True, metadata={"live": True})
    # 原群/本人私聊任务凭据卡及宿主 HTTP 引用注入；可先收集后配置认证，不把密码交给模型或 shell。
    im_task_credentials_enabled: bool = field(default=True, metadata={"live": True})
    # 新填凭据提交后的默认有效秒数；0 持续使用到认证拒绝或撤销，不改变卡片填写期限。
    im_task_credentials_ttl_seconds: int = field(
        default=0,
        metadata={
            "bounds": (60, 31536000),
            "strict_int_error": '必须为0或60秒到一年的整数。',
            "allow_zero": True,
        },
    )
    # 新群卡默认供本群助手复用；实际填写人优先自己的账号，撤销后才恢复群公共账号，不改变个人凭据。
    im_group_shared_credentials_enabled: bool = field(
        default=True,
        metadata={
            "live": True,
            "strict_bool": True,
        },
    )
    # 认证明确被拒时沿原任务向原来源提醒用户；不改变正常巡检静默，也不自动收集新密码。
    background_user_action_notice_enabled: bool = field(
        default=True,
        metadata={
            "live": True,
            "strict_bool": True,
        },
    )
    # IM 模型选择与原发起人私人配置卡；仅改变本 owner 目录，不允许普通用户发布全机模型。
    im_model_cards_enabled: bool = field(
        default=True,
        metadata={
            "deployment": True,
            "host_capability": True,
            "live": True,
            "boundary_reason": '私人模型配置卡的部署开关；模型不能自行启用密钥输入控制面',
        },
    )
    # 群新建/恢复监控与持久配置，须由当前群主或已证邀请人明确授权；停用不受此门限制。
    im_group_authorization_required: bool = field(
        default=True,
        metadata={
            "deployment": True,
            "host_capability": True,
            "live": True,
            "boundary_reason": '群能力显式授权的部署安全边界；模型不能关闭或绕过',
            "strict_bool": True,
        },
    )
    # 仅订阅准确机器人身份的群消息，沿原调度账本运行；没有订阅时不增加模型调用或轮询。
    feishu_bot_subscriptions_enabled: bool = field(
        default=True,
        metadata={
            "deployment": True,
            "host_capability": True,
            "live": True,
            "boundary_reason": '群机器人消息订阅的部署安全边界；模型不能自行扩大接收范围',
            "strict_bool": True,
        },
    )
    # 指定群成员订阅仍须原群授权和官方消息/成员核验。
    feishu_user_subscriptions_enabled: bool = field(
        default=True,
        metadata={
            "deployment": True,
            "host_capability": True,
            "live": True,
            "boundary_reason": '群成员消息订阅的部署安全边界；模型不能自行扩大接收范围',
            "strict_bool": True,
        },
    )
    # 默认开放只读历史入口；用户身份仍须本人OAuth和平台权限，和事件订阅相互独立。
    feishu_chat_history_enabled: bool = field(
        default=True,
        metadata={
            "live": True,
            "strict_bool": True,
        },
    )
    # 跨owner投递/一次复刻仍需双端真人确认精确清单，不能复制权限或秘密。
    skill_transfers_enabled: bool = field(
        default=True,
        metadata={
            "effect": 'immediate',
            "live": True,
            "read_on_use": True,
            "boundary_reason": '跨owner内容导出/接收控制面开关；模型不能自行启用或代替双端本人确认',
        },
    )
    # 有限只读工具计划，内部调用继续原权限/审计/取消，默认按需加载；关闭不影响普通工具批次。
    tool_program_enabled: bool = field(
        default=True,
        metadata={
            "live": True,
            "strict_bool": True,
        },
    )
    # 父级在原执行轮内对待裁决申请合批做一次无工具判断，不改变用户确认规则。
    parent_capability_review_enabled: bool = field(default=True, kw_only=True, metadata={
        "live": True, "strict_bool": True, "deployment": True, "host_capability": True,
        "boundary_reason": "父级额外模型调用开关，仅由部署者设置",
    })
    # 协调代理的只读未决申请收件箱；关闭后下一轮起模型看不到也调不了（同一进程内现读生效），不影响 resolve_capability_requests 裁决。
    orchestration_pending_inbox_enabled: bool = field(
        default=True,
        metadata={
            "effect": 'immediate',
            "live": True,
            "read_on_use": True,
            "strict_bool": True,
        },
    )
    # 收件箱每页默认条数；0 表示不另设限制，仍受单页硬上限 200 约束。
    orchestration_pending_inbox_page_limit: int = 50
    # 进展观察可选读取的 git 仓库（绝对路径、须在工作区根内、无符号链接、归本用户）；空列表=不观察 git。
    orchestration_git_progress_repos: list[str] = field(default_factory=list)
    # 子代理进展 git 观察总开关，默认关；关着时即使登记了仓库也不启动任何 git 进程。只接受 true/false，下一轮现读生效。
    orchestration_git_progress_enabled: bool = field(
        default=False,
        metadata={
            "effect": 'immediate',
            "live": True,
            "read_on_use": True,
            "strict_bool": True,
        },
    )
    # list_agents 一次最多给多少个子代理做进展分类；0 表示用默认 20，负数或非整数按配置错误处理（不会变成不限）。
    orchestration_progress_check_child_limit: int = field(
        default=0,
        metadata={
            "bounds": (0, None),
            "strict_int_error": '必须为非负整数；0 表示默认 20。',
        },
    )
    # 后台过程等待默认30秒交回控制；0不加工作片限制，仍受工具协议600秒与取消边界约束。
    process_session_wait_slice_seconds: int = field(
        default=30,
        metadata={
            "deployment": True,
            "bounds": (0, 600),
            "strict_int_error": '必须为0到600的整数。',
        },
    )
    # 整机跨owner安全阀，仅宿主注入或main配置可覆盖；普通owner私有同名键不影响整机；0不限，可设32或64。
    max_parallel_tool_calls_global: int = field(
        default=0,
        metadata={
            "deployment": True,
            "bounds": (0, None),
            "strict_int_error": '必须为非负整数。',
        },
    )
    # 云资源工具使用宿主凭据；准确许可或当前可信用户/群的实时协作者权限决定资源范围。
    feishu_cloud_tools_enabled: bool = field(default=True, metadata={"live": True})
    # 表格写入后用相同身份和后端只读核验一次，未知/不一致不自动重放写入。
    feishu_cloud_verify_sheet_writes_enabled: bool = field(
        default=True,
        metadata={
            "deployment": True,
            "host_capability": True,
            "live": True,
            "boundary_reason": '云表格写后核验的部署策略；模型不能关闭核验后声称已验证',
        },
    )
    # 新增云端只读权限查询；只核对真实 owner 对应的准确成员，不继承管理员应用的资源范围。
    feishu_cloud_collaborator_authorization_enabled: bool = field(default=True, metadata={"live": True})
    public_capability_packages_enabled: bool = field(default=True, metadata={"live": True})
    # 普通用户（owner_kind=user）发消息开关；默认关，做用户隔离时再打开。
    session_messaging_user_enabled: bool = field(default=False, metadata={"live": True})
    # 管理员（owner_kind=main）之间的会话派任务开关；默认开。
    session_task_admin_enabled: bool = field(default=True, metadata={"live": True})
    # 派活链深度上限：由对端任务触发的任务会沿着 origin_task_id 链累计，超过就拒绝；0 表示不限制。
    session_task_max_chain_depth: int = 4
    # 每对会话（发送会话, 接收会话）每小时的消息上限；任务回报与取消通知也计入；0 表示不限制。
    session_pair_hourly_limit: int = field(default=60, metadata={"deployment": True})
    enable_capability_package_recommendations: bool = field(
        default=True,
        metadata={
            "live": True,
            "capability_write_reason": '只控制展示相关能力包摘要，不授予能力、不执行资源',
        },
    )
    enable_capability_package_selection: bool = field(
        default=False,
        metadata={
            "effect": 'immediate',
            "settings_write": True,
            "live": True,
            "read_on_use": True,
            "boundary_reason": '决定模型能否在新任务里一次选择能力包（C16：开不开由用户决定）；仅用户经 /settings 修改，模型不能改',
        },
    )
    # 会话方法沿用只记主会话成功读取，压缩后按原授权带回入口及资料清单；用户开关现读。
    conversation_method_carry_enabled: bool = field(
        default=True,
        metadata={
            "effect": 'immediate',
            "settings_write": True,
            "live": True,
            "read_on_use": True,
            "boundary_reason": '决定是否往模型提示里带本会话在用的方法（用户决定）',
        },
    )
    capability_package_selection_max_input_tokens: int = field(
        default=3000,
        metadata={
            "capability_write_reason": '选包请求的输入预算上限（0 不设独立配额），纯数量',
        },
    )
    capability_candidate_limit: int = field(default=5, metadata={"capability_write_reason": '推荐/选包共用的候选数上限，纯数量'})
    capability_bundle_max_tokens: int = field(default=3000, metadata={"capability_write_reason": '装配入口的 token 预算（0 仍受模型窗口限制），纯数量'})
    # 会话方法连续带回这么多轮仍未被主动读取就停止带回；主动读取后清零恢复，0 表示从不停止。
    conversation_method_carry_stop_rounds: int = field(
        default=20, metadata={"capability_write_reason": '连续带回却未被主动使用时停止带回的轮数（0 不停止），纯次数'})
    # 定时轮次使用统计（工具调用、脚本/工作流/skill 使用）按 owner 多久刷新一次（秒）；0 表示只随每日留存维护刷新。
    asset_usage_refresh_seconds: int = field(
        default=900, metadata={"capability_write_reason": '定时轮次使用统计的刷新间隔秒数（0 只随每日维护刷新），纯间隔'})
    # 监控重复操作自动固化为资产时回看的天数窗口（1–90），窗口外的轮次不计入。
    asset_promotion_window_days: int = field(
        default=3, metadata={"capability_write_reason": '固化候选回看的天数窗口（1–90），纯窗口'})
    # 同一脚本/文档/脚本序列在窗口内至少出现在这么多个不同轮次才自动固化（至少 2）。
    asset_promotion_min_rounds: int = field(
        default=3, metadata={"capability_write_reason": '自动固化所需的最少不同轮次数（至少 2），纯次数'})
    # 存量资产描述回填（R3）：维护拍里给没有描述的监控、工作流、固定脚本、自建/学习来的 skill 补写 agent 描述。
    asset_description_backfill_enabled: bool = field(
        default=True, metadata={"live": True,
                                "capability_write_reason": '存量资产描述回填开关，只补没有描述的资产且不覆盖用户写的描述'})
    # 每个 owner 每遍最多补写几个资产的描述；模型在后台生成，不占维护拍。
    asset_description_backfill_max_assets: int = field(
        default=5, metadata={"capability_write_reason": '每遍最多补写描述的资产数，纯数量上限'})
    subagent_heartbeat_timeout: int = field(default=0, metadata={"capability_write_reason": '心跳停滞检查秒数（0 关闭），纯超时'})
    subagent_run_timeout: int = field(default=0, metadata={"capability_write_reason": '任务超时秒数（0 关闭），纯超时'})
    subagent_no_progress_attempt_limit: int = field(default=4, metadata={"capability_write_reason": '无进展熔断次数（0 关闭），纯次数'})
    # 仅显式产物合同子代理：连续只读调用到此次数提醒一次；写尝试或阶段产物更新清零，0 关闭提醒。
    subagent_readonly_stall_hint_calls: int = field(
        default=30,
        kw_only=True,
        metadata={
            "bounds": (0, None),
            "strict_int_error": '必须为非负整数；0 关闭对应只读空转观察。',
        },
    )
    # 同一只读连续段到此次数阻塞交直属父级；0 关闭熔断，不改变工具授权或模型路由。
    subagent_readonly_stall_halt_calls: int = field(
        default=80,
        kw_only=True,
        metadata={
            "bounds": (0, None),
            "strict_int_error": '必须为非负整数；0 关闭对应只读空转观察。',
        },
    )
    # 慢模型流式活动投影：只写时间、阶段和字符计数，不保存正文。
    subagent_stream_activity_projection_enabled: bool = field(
        default=True,
        metadata={
            "live": True,
            "capability_write_reason": '只写时间/阶段/字符计数、不保存正文的展示投影开关',
        },
    )
    # 同一模型流阶段写 canonical child state 的最小间隔，避免逐 token 落盘。
    subagent_stream_activity_interval_seconds: int = field(default=15, metadata={"capability_write_reason": '流活动投影最小间隔秒数，纯间隔'})
    # 使用既有 runner 心跳做阶段化提醒；不改变执行超时、终态或重试，关闭时不产生提醒。
    subagent_activity_notices_enabled: bool = field(
        default=True,
        metadata={
            "live": True,
            "capability_write_reason": '阶段提醒开关（复用心跳、不调模型、不判失败）',
        },
    )
    # 首 token/退避后长期无事件、已开始流的静默、长工具分别提醒；0 关闭相应阶段提醒。
    subagent_first_token_notice_seconds: int = field(default=600, metadata={"capability_write_reason": '首 token 提醒秒数（0 关闭），纯超时'})
    subagent_stream_idle_notice_seconds: int = field(default=180, metadata={"capability_write_reason": '流静默提醒秒数（0 关闭），纯超时'})
    subagent_tool_wait_notice_seconds: int = field(default=900, metadata={"capability_write_reason": '长工具提醒秒数（0 关闭），纯超时'})
    # 执行器已退出且这一轮无结果时，默认给直属父级附结构化接替提示。
    subagent_takeover_hint_enabled: bool = field(default=True, metadata={"settings_write": True, "live": True})
    # 派子代理时允许按 media_ref 把本会话附件交给子代理（第 14 条）：会改变模型看到的工具说明与本轮附件清单，默认关闭。
    subagent_input_media_enabled: bool = field(default=False, metadata={"settings_write": True, "live": True})
    # 能力包宿主核验：宿主自动运行钉住包里声明的原版检查程序；执行包内代码属于安全边界，默认关闭。
    capability_pack_host_verification_enabled: bool = field(
        default=False,
        metadata={
            "settings_write": True,
            "live": True,
            "boundary_reason": '决定宿主是否自动运行能力包里的检查程序（执行包内代码，属于安全边界）；仅用户经 /settings 修改，模型不能改',
        },
    )
    # 能力包自动装（learnpack）：她自己打好的能力包不经确认直接装；关着时给用户一行确认。默认关，仅管理员 /settings 可改。
    capability_pack_self_install_enabled: bool = field(
        default=False,
        metadata={
            "effect": 'immediate',
            "settings_write": True,
            "live": True,
            "read_on_use": True,
            "self_install": True,
            "boundary_reason": '决定她能否不经确认自己装上她做的能力包（learnpack，装不装由用户决定）；仅用户经 /settings 修改，模型不能改',
        },
    )
    # 插件自动装（learnpack）：她自己造的插件不经确认直接装并启用；包里的宿主检查程序也跟它走。默认关，仅管理员可改。
    plugin_self_install_enabled: bool = field(
        default=False,
        metadata={
            "effect": 'immediate',
            "settings_write": True,
            "live": True,
            "read_on_use": True,
            "self_install": True,
            "boundary_reason": '决定她能否不经确认自己装上并启用她造的插件（插件会运行程序，装不装由用户决定）；仅用户经 /settings 修改，模型不能改',
        },
    )
    # action_candidate 决策点采用建议后，宿主自动执行一次只凭候选编号的动作（如 click_candidate）；会替用户点击，默认关闭。
    action_candidate_auto_execute_enabled: bool = field(default=False, metadata={"settings_write": True, "live": True})
    # 失败自省自动拆分：should_split + 拆分建议存在时自动 split_task 重新派工。
    # 默认关闭——拆分会创建新任务并改变原任务状态，需用户显式开启。
    subagent_failure_auto_split_enabled: bool = field(default=False, metadata={"live": True})
    # 失败自省自动拆分的最大深度；0 表示不限制（统一约定）。
    subagent_failure_split_max_depth: int = 2
    capability_grant_max_skills: int = 0
    capability_grant_max_tools: int = 0
    # 加载时累积的告警（已删/未知键等）；只用于诊断展示，不参与路由判断。
    config_warnings: list[str] = field(default_factory=list, metadata={"security_boundary": True, "list_hidden_loader": True})


class InvalidCapabilityPolicySwitch(ValueError):
    """审批策略开关值无效，错误回执只携带已知字段名和解析类型。"""

    def __init__(self, field: str, value: object) -> None:
        self.field = field
        self.value_type = type(value).__name__
        super().__init__(f"{field} 必须为布尔值（true/false、yes/no、on/off 或 1/0），"
                         f"当前解析为不受支持的 {self.value_type} 值。")


def _parse_bool(value: object, *, allow_nonbinary_int: bool) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        token = value.strip().lower()
        if token in {"true", "1", "yes", "on"}:
            return True
        if token in {"false", "0", "no", "off"}:
            return False
    if isinstance(value, int) and (allow_nonbinary_int or value in (0, 1)):
        return value != 0
    return None


def _coerce_int(value: object, default: int) -> int:
    if isinstance(value, bool):  # bool 是 int 子类,别把 True 当 1
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return default


def _strict_capability_int(field_name, value, metadata):
    error = metadata["strict_int_error"]
    if metadata.get("allow_digit_text"):
        if isinstance(value, bool) or not isinstance(value, (str, int)) or not str(value).isdigit():
            raise ValueError(f"{field_name} {error}")
        value = int(value)
    lower, upper = metadata["bounds"]
    if type(value) is not int or (
        not (metadata.get("allow_zero") and value == 0)
        and (value < lower or upper is not None and value > upper)
    ):
        raise ValueError(f"{field_name} {error}")
    return value


# LLM: 安全开关（含群历史）、期限及整机额度严格校验；群历史只接受真 bool，未知值不能打开读取能力。
# 函数用途: 按唯一dataclass归一配置，非法安全参数或整机额度明确拒绝加载，保持YAML默认一致。
def _coerce_capability_value(field_name: str, value: object) -> object:
    """按 dataclass 声明类型归一配置值,不依赖 parse_scalar 的引号类型推断。

    自建 yaml 里带引号的标量按 YAML 语义是字符串(qq_app_id: "190…" 等纯数字 ID 必须保字符串),
    普通策略按 dataclass 类型归一；新增审批和认证部署边界严格校验，未知值不能静默打开能力。"""
    item = CapabilityConfig.__dataclass_fields__[field_name]
    if "strict_int_error" in item.metadata:
        return _strict_capability_int(field_name, value, item.metadata)
    if "choices" in item.metadata and (not isinstance(value, str) or value not in item.metadata["choices"]):
        raise ValueError(f"{field_name} 必须为 {' 或 '.join(item.metadata['choices'])}。")
    if item.metadata.get("strict_bool"):
        if not isinstance(value, bool):
            raise ValueError(f"{field_name} 必须为布尔值，不能以未知配置打开能力。")
        return value
    default = item.default
    if isinstance(default, bool):
        action_policy = bool(item.metadata.get("action_policy"))
        parsed = _parse_bool(value, allow_nonbinary_int=not action_policy)
        if parsed is not None:
            return parsed
        if action_policy:
            raise InvalidCapabilityPolicySwitch(field_name, value)
        return default
    if isinstance(default, int):
        return _coerce_int(value, default)
    return value


# LLM: capability 配置文件只有两个角色：随包默认（打包进发布物，只读）与用户位置
#   （<owner home>/config/capability_config.yaml，参数中心写入与展示的唯一目标）。
#   P18 验收发现旧实现把 <root>/agent_py_agent/config/capability_config.yaml 也当候选，
#   开发模式下 root 是仓库目录时它就是随包默认文件，参数中心可能写进随包默认；
#   生产 owner home 下参数中心又新建在旧第一候选，和文档 <owner home>/config/ 不一致，
#   且有人在 <owner home>/config/ 下放文件会被旧候选静默盖住。因此去掉候选逻辑。
# 函数用途: 返回唯一的用户 capability 配置位置（<root>/config/capability_config.yaml）。
def default_capability_config_path(root: str | Path) -> Path:
    return Path(root) / "config" / "capability_config.yaml"


# LLM: 随包位置仅在模块导入时解析，热路径不反复realpath；返回路径只读，不作为用户写入目标。
# 函数用途: 返回预计算的随包默认capability路径，保留原调用入口。
def bundled_capability_config_path() -> Path:
    return _BUNDLED_CAPABILITY_CONFIG_PATH


# 函数用途: 本步看一眼用户的能力配置在不在。看不清（没有权限等）照旧报错，不能当成“没有”去用默认配置。
def user_config_present(path: Path) -> bool:
    info = step_looks.entry(path)
    return info is not None and (not stat.S_ISLNK(info.st_mode) or path.exists())


# LLM: 运行时“实际读哪一份”的统一答案：用户位置存在就用用户位置（写进去重启就能读到），
#   否则回落随包默认（只读、永不被写）。展示层 running_value 与运行时入口共用，
#   保证“默认值、运行值、写入目标”三者语义一致。
# 函数用途: 解析运行时实际读取的 capability 配置路径（用户位置优先，缺失时随包默认）。
def resolve_capability_config_path(user_path: Path | None = None, *, root: str | Path | None = None) -> Path:
    user = Path(user_path) if user_path is not None else (
        default_capability_config_path(root) if root is not None else None)
    if user is not None and user_config_present(user):
        return user
    bundled = bundled_capability_config_path()
    return bundled if _config_stat_key(bundled)[1] != -1 else (user if user is not None else bundled)


# LLM: 只缓存成功解析的准确stat，RLock覆盖冷装载、容量64；交回可变字段副本，显式缺失仍抛错，不借默认开启能力。
# 函数用途: 复用未变化的能力配置；省略路径才由原解析器选择默认，磁盘改变立即重新加载。
def load_capability_config(config_path: str | Path | None = None) -> CapabilityConfig:
    return load_capability_config_report(config_path)[0]


# LLM: B1-R1：同一次解析同时交回结构化解析诊断（行号/码，不含原文），与配置同一 stat 代次缓存；原有调用方只取配置，
#   行为不变。安全开关据此区分“合法的部分配置用默认值”和“选中的文件有坏行”。
# 函数用途: 加载能力配置并返回该文件的解析诊断。
def load_capability_config_report(
    config_path: str | Path | None = None,
) -> tuple[CapabilityConfig, tuple[ConfigParseDiagnostic, ...]]:
    path = Path(config_path) if config_path is not None else resolve_capability_config_path()
    config, diagnostics = step_looks.file_look(path, _config_report, lambda: _config_report(path))
    return _copy_capability_config(config), diagnostics


def _config_report(path: Path):
    if step_looks.require_owner_directory(path.parent) is not None:
        entry = step_looks.entry(path)
        if entry is not None and stat.S_ISLNK(entry.st_mode):
            raise ValueError(f"个人能力配置为符号链接，未加载。请恢复普通文件 {path}")
    stat_key = _config_stat_key(path)
    cacheable = stat_key[1] != -1 and cache_entry_trustworthy(max(stat_key[-2:]) + step_looks.looked_ago_ns())
    with _CAPABILITY_CONFIG_CACHE_LOCK:
        if cacheable and stat_key in _CAPABILITY_CONFIG_CACHE:
            _CAPABILITY_CONFIG_CACHE.move_to_end(stat_key)
            return _CAPABILITY_CONFIG_CACHE[stat_key]
        result, diagnostics = _load_capability_config(path)
        if cacheable:
            _CAPABILITY_CONFIG_CACHE[stat_key] = (result, diagnostics)
            if len(_CAPABILITY_CONFIG_CACHE) > _CAPABILITY_CONFIG_CACHE_MAX_SIZE:
                _CAPABILITY_CONFIG_CACHE.popitem(last=False)
        return result, diagnostics


# LLM: 签名含dev/inode/size/mtime/ctime；缺失或失败返回哨兵且不复用旧成功配置，供缓存与旧位置诊断共用。
# 函数用途: 只读文件版本，识别原子替换、同大小修改和权限变化，不读取正文。
def _config_stat_key(resolved_path: Path, *, fresh: bool = False) -> tuple[str, int, int, int, int, int]:
    missing = (str(resolved_path), -1, -1, -1, -1, -1)
    try:
        info = resolved_path.stat() if fresh else step_looks.entry(resolved_path)
        if info is None:
            return missing
        if stat.S_ISLNK(info.st_mode):
            info = step_looks.file_look(resolved_path, _config_stat_key, resolved_path.stat)
    except OSError:  # absent: 文件代次无法核实，不能沿用旧的成功结果。
        return missing
    return str(resolved_path), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


# LLM: 告警和其它可变配置字段不能与LRU共享；保留原dataclass类型，不改变归一或授权。
# 函数用途: 复制能力配置的列表/字典，避免调用方修改污染后续读者。
def _copy_capability_config(config: CapabilityConfig) -> CapabilityConfig:
    return replace(config, **{key: deepcopy(value) for key, value in vars(config).items()
                              if isinstance(value, (list, dict))})


# LLM: 原标准库 YAML 与安全开关校验保持；失败不缓存，决策迁移只由显式离线流程执行。
# 函数用途: 加载正式能力配置，已删/未知字段记告警，不把旧决策变成运行默认。
def _load_capability_config(config_path: str | Path) -> tuple[CapabilityConfig, tuple[ConfigParseDiagnostic, ...]]:
    """加载能力路由配置；未知字段只记告警并忽略（与主配置一致），非法值仍报错。"""

    path = Path(config_path)
    if not path.exists():
        raise FileNotFoundError(f"能力路由配置文件不存在: {path}")
    diagnostics: list[ConfigParseDiagnostic] = []
    raw = load_simple_yaml(path, diagnostics=diagnostics)
    allowed = set(CapabilityConfig.__dataclass_fields__.keys())
    # 参数减量的约定：已删的键只告警、不迁移，也不能拦住加载；用户配置里残留旧键是常态。
    config_warnings = [
        f"unknown capability config key: {key!r}; ignored" for key in sorted(set(raw) - allowed)
    ]
    clean = {key: _coerce_capability_value(key, value) for key, value in raw.items() if key in allowed}
    config = CapabilityConfig(**clean)
    config.config_warnings = config_warnings
    return config, tuple(diagnostics)
