# LLM: 公共命令目录只拥有声明、词法边界和展示事实；帮助用规范catalog入口，调用方仍负责权限、控制及副作用。
#   /effort 帮助列出用户八档，实际可发送值仍归 reasoning_control 的唯一换算表。
# 模块用途: 统一 TUI/IM 命令目录；/new 只切会话不停止后台，用户管理与插件保留各自鉴权。

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from .command_arguments import ArgumentSpec, CommandActionSpec


# LLM: 尾部正则保留核心自由正文，actions 描述结构化参数；两者不能从 usage/summary 反推或互相替代。
#   sensitive_input 是声明事实：命令正文可能带管理员密码，入口不得持久化原文（适配器不进持久入站队列、
#   TUI 不写输入历史、Gateway 回执只存脱敏正文）；它不授予任何权限。
# 类用途: 保存命令语法、角色/入口可见性和用法，帮助与执行共同读取这些声明，不持有处理器或运行状态。
@dataclass(frozen=True)
class CommandSpec:
    name: str
    usage: str
    summary: str
    aliases: tuple[str, ...] = ()
    help_variants: tuple[tuple[str, str], ...] = ()
    submit_on_enter: bool = False
    conversation_suffix: str | None = None
    multiline: bool = False
    namespace_separators: tuple[str, ...] = ()
    actions: tuple[CommandActionSpec, ...] = ()
    sensitive_input: bool = False
    admin_only: bool = False
    private_only: bool = False
    surfaces: tuple[str, ...] = ()
    available_locked: bool = False
    admin_actions: tuple[str, ...] = ()


COMMAND_CATALOG = (
    CommandSpec("space", "/space [list|get <编号>|use <空间ID>|clear|create <名称>|call <JSON>]", "查看或管理本人业务空间",
        submit_on_enter=True, conversation_suffix=r"(?:\s+(.*))?$"),
    CommandSpec("team", "/team [list|get <编号>|call <JSON>]", "查看或管理本人后台团队",
        submit_on_enter=True, conversation_suffix=r"(?:\s+(.*))?$"),
    CommandSpec("users", "/users [list|info|create|password|enable|disable|feishu-info|feishu-bind|feishu-clear]",
        "管理本地普通用户与飞书用户登录账号名（仅管理员）",
        help_variants=(
            ("/users list", "列出所有本地普通用户及其状态、Owner ID（管理员，TUI/IM 可用）"),
            ("/users info <用户名>", "查看指定本地普通用户的详情、密码状态与配额控制"),
            ("/users create <用户名> <密码> [显示名称]", "创建本地普通用户及登录密码与独立 Owner 空间"),
            ("/users password <用户名> <新密码>", "重置本地普通用户的登录密码"),
            ("/users disable <用户名> [原因]", "停用本地普通用户并请求终止其活动任务"),
            ("/users enable <用户名>", "重新启用已停用的本地普通用户"),
            ("/users feishu-info <目标>", "按规范 owner_id、open_id、登录账号名或唯一显示名查看飞书账号"),
            ("/users feishu-bind <目标> <登录账号名>", "绑定或更改目标飞书账号名，含空格的显示名请加引号"),
            ("/users feishu-clear <目标>", "清空目标飞书登录账号名"),
        ), submit_on_enter=True, conversation_suffix=r"(?:\s+(.*))?$", sensitive_input=True, admin_only=True),
    CommandSpec("account", "/account [set|password]", "查看飞书登录账号名，或在私人卡片中管理账号名及解锁密码",
        help_variants=(("/account", "查看本人登录账号名的绑定状态"),
                       ("/account set", "打开管理账号名的私人卡片"),
                       ("/account password", "打开更改解锁密码的私人卡片，请勿在消息正文发送密码")),
        conversation_suffix=r"(?:\s+(.*))?$", private_only=True, surfaces=("im",), available_locked=True),
    CommandSpec("agents", "/agents [show|refresh|source|reset|write|confirm|receipt]", "查看规则来源或显式预览确认修改",
        submit_on_enter=True, conversation_suffix=r"(?:\s+(.*))?$"),
    CommandSpec("dir", "/dir [<路径>|reset]", "查看、切换或重置当前会话的显式工作目录（仅管理员）",
        submit_on_enter=True, conversation_suffix=r"(?:\s+(.*))?$", admin_only=True),
    CommandSpec("fork", "/fork [--at <序号>] [--title <标题>]", "从当前会话或指定消息序号派生独立分支会话",
        submit_on_enter=True, conversation_suffix=r"(?:\s+(.*))?$"),
    CommandSpec("new", "/new [新会话标题]", "在当前目录原地开启空白会话，保留历史与后台任务",
        submit_on_enter=True, conversation_suffix=r"(?:\s+(.*))?$"),
    CommandSpec("group", "/group", "查看当前群的监控授权", surfaces=("im",),
                submit_on_enter=True, conversation_suffix=r"(?:\s+(.*))?$",
                help_variants=(("/group 监控 @某人|全群", "群主或邀请人授权监控；全群包含以后入群的成员"),
                               ("/group revoke <grant_id>", "撤销准确群授权，不中断已运行任务"))),
    CommandSpec("schedule", "/schedule [job编号]", "本人监控列表与规则详情", submit_on_enter=True, conversation_suffix=r"(?:\s+(.*))?$",
                help_variants=(("/schedule history job01", "最近3次执行"), ("/schedule pause|resume job01 [rule1]", "原地停止或恢复整体计划或单条规则"),
                ("/schedule run job01 [rule1]", "立即试跑规则"), ("/schedule delete job01", "删除本人监控并请求停止当前整树执行"),
                ("/schedule takeover job01", "管理员私聊接管本机监控未来通知，保留当前执行"),
                ("/schedule execution job01", "查看准确执行、等待与取消状态"), ("/schedule cancel job01", "停止当前规则，保留未来计划"),
                ("/schedule recover job01", "重新核对死亡执行与等待状态，不启动新工作"), ("/schedule notify job01 origin|local|none", "后续回执通知方式"),
                ("/schedule shadow job01", "影子运行最近 10 轮比对与差异"))),
    CommandSpec("workflow", "/workflow [ID]", "本人工作流列表与详情（只读）", submit_on_enter=True,
                conversation_suffix=r"(?:\s+(.*))?$",
                help_variants=(("/workflow <ID>", "查看描述、版本、步骤、引用、被哪些监控使用和运行摘要"),)),
    CommandSpec("script", "/script [ID]", "本人固定脚本列表与详情（只读）", submit_on_enter=True,
                conversation_suffix=r"(?:\s+(.*))?$",
                help_variants=(("/script <ID>", "查看描述、版本、引用、被谁引用和运行摘要"),)),
    CommandSpec("skill", "/skill [ID]", "本人可用 skill 列表与详情（只读；管理学习候选用 /skills）", submit_on_enter=True,
                conversation_suffix=r"(?:\s+(.*))?$",
                help_variants=(("/skill <ID>", "查看描述、版本、生命周期、引用和使用情况"),)),
    CommandSpec("route", "/route true|false|status", "持久设置当前会话主控模式；默认 false",
                submit_on_enter=True, conversation_suffix=r"(?:\s+(.*))?$"),
    CommandSpec("help", "/help [命令]", "查看本身份的可用命令和单项用法", submit_on_enter=True,
                conversation_suffix=r"(?:\s+(.*))?$", available_locked=True),
    CommandSpec(
        "sessions",
        "/sessions",
        "列出当前用户最近会话和精确恢复命令",
        help_variants=(
            ("/sessions threads", "列出可接收会话消息的会话（ConversationThread）"),
            ("/sessions inbox", "列出本会话收到的会话间消息与派活任务及其来源"),
            ("/sessions control <thread_id> /status|/stop|/steer <内容>|/recover <动作>", "管理员从 IM 管理本人原会话，无需原 TUI 在线"),
            ("/sessions control <thread_id> /approve <管理员密码>|/deny", "绑定管理员私聊批准或拒绝本人原 TUI 的唯一等待操作"),
        ),
        submit_on_enter=True,
        conversation_suffix=r"(?:\s+(.*))?$",
        admin_actions=("control",),
    ),
    CommandSpec(
        "tell",
        '/tell "<目标会话> <消息>"',
        "给同一用户下的另一个本地会话发消息（第一期仅管理员）",
        submit_on_enter=True,
        conversation_suffix=r"(?:\s+(.*))?$",
        admin_only=True,
    ),
    CommandSpec(
        "status",
        "/status",
        "查看当前窗口状态",
        submit_on_enter=True,
        conversation_suffix=r"(?:\s+(.*))?$",
    ),
    CommandSpec(
        "context",
        "/context",
        "查看真实上下文用量",
        submit_on_enter=True,
        conversation_suffix=r"(?:\s+(.*))?$",
    ),
    CommandSpec("attach", '/attach "<图片或视频路径>"', "添加图片或视频附件（TUI）"),
    CommandSpec(
        "model",
        "/model",
        "新增或选择模型、接口和上下文窗口",
        help_variants=(
            ("/model <编号>", "为当前会话选择一个自己的或管理员共享的模型（IM 可用）"),
            ("/model default <编号>", "把一个模型设为新会话默认（IM 可用）"),
        ),
        submit_on_enter=True,
        conversation_suffix=r"(?:\s+(.*))?$",
    ),
    CommandSpec(
        "admin",
        "/admin <管理员密码>",
        "在 IM 私聊中验证管理员身份，之后本私聊按本机管理员运行",
        help_variants=(
            ("/admin status", "查看本私聊是否已绑定管理员身份（IM 私聊）"),
            ("/admin logout", "解除本私聊的管理员身份（IM 私聊）"),
        ),
        conversation_suffix=r"(?:\s+(.*))?$",
        sensitive_input=True,
        private_only=True, available_locked=True,
    ),
    CommandSpec(
        "approve",
        "/approve <管理员密码>",
        "在 IM 私聊中批准本会话当前唯一等待确认的工具操作（仅本次）",
        conversation_suffix=r"(?:\s+(.*))?$",
        sensitive_input=True,
        admin_only=True, private_only=True,
    ),
    CommandSpec(
        "deny",
        "/deny",
        "在 IM 私聊中拒绝本会话当前唯一等待确认的工具操作",
        submit_on_enter=True,
        conversation_suffix=r"(?:\s+(.*))?$",
        sensitive_input=True,
        private_only=True,
    ),
    CommandSpec(
        "permissions",
        "/permissions",
        "选择默认确认、自主工作或管理员 Full Access（F4）",
        submit_on_enter=True,
    ),
    CommandSpec(
        "compact",
        "/compact [补充要求]",
        "立即压缩已完成的对话历史",
        submit_on_enter=True,
        conversation_suffix=r"(?:\s*(.*))?$",
        multiline=True,
    ),
    CommandSpec(
        "effort",
        "/effort [auto|off|low|medium|high|xhigh|max|ultra|default|probe|revert <编号>]",
        "查看或设置本会话的智能程度（推理强度），检测当前模型是否支持调节",
        submit_on_enter=True,
        conversation_suffix=r"(?:\s+(\S+(?:\s+\S+)?))?\s*$",
    ),
    CommandSpec(
        "btw", "/btw <内容>", "向当前运行回合插入一条补充要求", conversation_suffix=r"(?:\s+(.*))?$"
    ),
    CommandSpec(
        "stop",
        "/stop",
        "停止当前任务并收回其所属资源",
        submit_on_enter=True,
        conversation_suffix=r"(?:\s+(.*))?$",
    ),
    CommandSpec(
        "interrupt",
        "/interrupt",
        "中断本轮；活动 Goal 仍可继续",
        submit_on_enter=True,
        conversation_suffix=r"(?:\s+(.*))?$",
    ),
    CommandSpec(
        "recover",
        "/recover",
        "查看并处置本会话或管理员 owner 历史中结果未确认的执行轮",
        help_variants=(
            ("/recover recorded", "已核实操作生效并记下，解除阻塞"),
            ("/recover confirmed_noop", "已核实操作没有生效，解除阻塞"),
            ("/recover abandoned", "不再核对、接受未知后果，解除阻塞"),
            ("/recover <处置> <编号>", "多条待核对时按查看清单中的编号逐条处置"),
            ("/recover owner", "仅管理员：查看不挂会话线程的 owner 历史未知执行轮"),
            ("/recover owner <处置>", "仅管理员：预览 owner 历史批量处置并生成确认码"),
            ("/recover owner <处置> --confirm <确认码>", "仅管理员：确认目标集合未变后批量处置"),
        ),
        submit_on_enter=True,
        conversation_suffix=r"(?:\s+(.*))?$",
        admin_actions=("owner",),
    ),
    CommandSpec(
        "restart",
        "/restart",
        "安全重启 Gateway（仅管理员）：先排空在跑的回合和工具，再换新进程",
        help_variants=(("/restart <原因>", "附带一句原因，写进 Gateway 日志"),),
        submit_on_enter=True,
        conversation_suffix=r"(?:\s+(.*))?$",
        admin_only=True,
    ),
    CommandSpec(
        "endtask",
        "/endtask",
        "列出卡在等待中的定时会话任务（仅管理员）",
        help_variants=(
            ("/endtask <任务ID>", "预览结束这条定时会话任务会做什么，不做改动"),
            ("/endtask <任务ID> confirm", "确认结束：会话任务记为 cancelled，并结算它堵住的定时执行"),
        ),
        submit_on_enter=True,
        conversation_suffix=r"(?:\s+(.*))?$",
        admin_only=True,
    ),
    CommandSpec(
        "wakes",
        "/wakes",
        "列出反复失败、已结案不再领取的后台唤醒（仅管理员）",
        help_variants=(
            ("/wakes quarantined", "同上，列出已结案的后台唤醒"),
            ("/wakes replay <唤醒ID>", "预览重放这条已结案唤醒会做什么，不做改动"),
            ("/wakes replay <唤醒ID> confirm", "确认重放：按原内容放回待处理队列，失败计数清零"),
        ),
        submit_on_enter=True,
        conversation_suffix=r"(?:\s+(.*))?$",
        admin_only=True,
    ),
    CommandSpec(
        "goal",
        "/goal <时长> <名称> <任务>",
        "启动一个有名称的持续目标",
        help_variants=(
            ("/goal <名称> clear", "清除指定持续目标"),
            ("/goal pause|resume|clear", "控制当前目标的自动续跑"),
            ("/goal edit <目标>", "修改当前持续目标"),
        ),
        conversation_suffix=r"(?:\s+(.*))?$",
    ),
    CommandSpec(
        "verbose",
        "/verbose [off|on|full|stream]",
        "查看或切换详细过程显示",
        help_variants=(("/verbose stream", "逐段显示可撤回的正文；新 TUI 会话默认开启，IM 短预览默认最多100字符"),
                       ("/verbose on", "逐步展示工具进展"), ("/verbose off", "关闭详细过程，长工具仍给极简状态与更新时间")),
        submit_on_enter=True,
        conversation_suffix=r"(?:\s+(\S+))?\s*$",
    ),
    CommandSpec(
        "skills",
        "/skills",
        "查看待确认的技能提案与自动总结的 Skill（IM 可用）",
        help_variants=(
            ("/skills learned proposals", "查看待确认学习候选，proposal-show看内容，confirm|reject带准确编号/修订（IM可用）"),
            ("/skills learned pin|unpin|disable|enable|restore <名称>", "固定、停用或恢复自己托管的方法；结果反馈用learned feedback准确hash/任务编号"),
            ("/skills show <提案编号>", "查看一条提案的来源、触发原因、拟保存内容与适用场景（IM 可用）"),
            ("/skills confirm <提案编号> <版本>", "确认并安装一条提案；版本号取列表或详情里显示的当前版本（IM 可用）"),
            ("/skills reject <提案编号> <版本>", "拒绝一条提案（IM 可用）"),
            ("/skills proposals [all]", "列出待确认的提案，加 all 列出全部状态（IM 可用）"),
            ("/skills learned [show|revert|remove <名称>]", "查看、回滚或删除自动总结的 Skill（IM 可用）"),
            ("/skills using", "列出本会话在用的包和 Skill，包附已读资料数（IM 可用）"),
            ("/skills using remove <名字>", "只移除本会话的沿用登记，不停用包或 Skill（IM 可用）"),
        ),
        submit_on_enter=True,
        conversation_suffix=r"(?:\s+(.*))?$",
    ),
    CommandSpec(
        "settings",
        "/settings",
        "查看常用参数（管理员，IM 可用）",
        help_variants=(
            ("/settings all", "查看全部参数、改过的参数与最近修改（管理员，IM 可用）"),
            ("/settings search <关键词>", "按参数名或中文说明找参数（管理员，IM 可用）"),
            ("/settings show <参数名>", "查看参数说明、默认值、当前值与能否修改（管理员，IM 可用）"),
            ("/settings set <参数名> <值>", "修改非安全参数，记入修改记录；重启 Gateway 后生效（管理员，IM 可用）"),
            ("/settings reset <参数名>", "删除覆盖，恢复默认值（管理员，IM 可用）"),
            ("/settings history [参数名]", "查看修改记录（管理员，IM 可用）"),
            ("/settings revert <记录编号>", "回滚一次修改（管理员，IM 可用）"),
        ),
        submit_on_enter=True,
        conversation_suffix=r"(?:\s+(.*))?$",
    ),
    CommandSpec("expand", "/expand [last|编号]", "展开一条已折叠的助手回复", submit_on_enter=True),
    CommandSpec("exit", "/exit", "退出聊天界面", submit_on_enter=True),
    CommandSpec("memory", "/memory candidates [list|show|preview|confirm|reject|cancel|receipt]", "人工审核本人记忆候选",
        submit_on_enter=True, conversation_suffix=r"\s+(candidates(?:\s+.*)?)\s*$",
        help_variants=(("/memory candidates preview <候选ID>", "完整预览后按预览编号confirm、reject或cancel，正式保存只认当前本人确认"),
                       ("/memory [查询内容]", "仅终端：查询正式记忆；IM用candidates人工审核候选"))),
    CommandSpec("remember", "/remember <内容>", "保存一条记忆"),
    CommandSpec("prompt-file", "/prompt-file <路径>", "添加提示文件"),
    CommandSpec("show-prompt", "/show-prompt <问题>", "显示最终 Prompt 和回答"),
    CommandSpec(
        "plugins",
        "/plugins [管理动作]",
        "查看与管理插件（TUI、IM 可用；公共插件发布仅管理员，私有插件按各自 Owner 隔离）",
        help_variants=(("/plugins@<插件ID> [动作] [参数]", "使用已启用插件的动作（TUI、IM 共用权限和纯文本回执）"),
                       ("/plugins enable <插件ID> --confirm <确认码>", "含可执行文件或外部解释器的包先预览，再按回执确认"),
                       ("/plugins#[包名] [查看|启用|停用|删除|退回|安装 <单号>]",
                        "管理能力包（TUI、IM 共用）：不带包名列出全部并标出 my-agent 自己做的")),
        namespace_separators=("@", "#"),
        actions=(
            CommandActionSpec("help", "查看管理动作的参数说明", (ArgumentSpec("action", "管理动作名称"),)),
            CommandActionSpec("list", "列出已安装插件", (
                ArgumentSpec("enabled", "只列已启用插件", options=("-e", "--enabled"), value_type="boolean"),
            ), available=False),
            CommandActionSpec("info", "查看插件说明和状态", (
                ArgumentSpec("plugin", "插件 ID", required=True),
            ), available=False),
            CommandActionSpec("install", "安装本地包，默认停用", (
                ArgumentSpec("source", "本地包路径", required=True, path=True),
                ArgumentSpec("scope", "安装范围 private 或 public（公共仅内容能力包）", options=("--scope",)),
            ), available=False),
            CommandActionSpec("configure", "保存停用插件的完整配置", (
                ArgumentSpec("plugin", "插件 ID", required=True),
                ArgumentSpec("source", "私有 JSON 配置文件", options=("-f", "--file"), required=True, path=True),
            ), available=False),
            CommandActionSpec("status", "查询当前会话的管理请求", (
                ArgumentSpec("request", "原请求编号", required=True),
            ), available=False),
            CommandActionSpec("confirm", "确认 my-agent 准备好的安装单：装上她打的包并启用（同一张单只执行一次）", (
                ArgumentSpec("order", "安装单号（lp- 开头，照她给的原样填）", required=True),
            ), available=False),
            CommandActionSpec("revert", "把 my-agent 做的包退回到她做的旧版本：先只发包名看会退到哪一版，再照回执发带版本的那一行", (
                ArgumentSpec("plugin", "插件或能力包 ID", required=True),
                ArgumentSpec("target", "版本摘要（照预览回执里那一行原样填）"),
            ), available=False),
            CommandActionSpec("enable", "管理员确认授权后启用；重新启用先撤销并清理旧代", (
                ArgumentSpec("plugin", "插件 ID", required=True),
                ArgumentSpec("read_roots", "授权读取的规范绝对目录，可重复", options=("--read-root",), multiple=True, path=True),
                ArgumentSpec("write_roots", "授权写入的规范绝对目录，可重复；包含目录内其它子项", options=("--write-root",), multiple=True, path=True),
                ArgumentSpec("network", "授权全部网络：回环、公网和监听", options=("--network",), value_type="boolean"),
                ArgumentSpec("program_roots", "额外程序文件或有限目录前缀，可重复", options=("--program-root",), multiple=True, path=True),
                ArgumentSpec("authorization", "原完整预览给出的确认请求编号，按确认命令原样填写", options=("--authorization",)),
                ArgumentSpec("authorization_revision", "原完整预览的目录摘要，重送时保持原值", options=("--authorization-revision",)),
                ArgumentSpec("confirm", "确认码：启用含可执行文件或外部解释器的插件时，先看回执再原样填入",
                             options=("--confirm",)),
            ), available=False),
            CommandActionSpec("disable", "停用插件并保留安装包", (
                ArgumentSpec("plugin", "插件 ID", required=True),
            ), available=False),
            CommandActionSpec("remove", "停用并卸载插件，保留用户产物", (
                ArgumentSpec("plugin", "插件 ID", required=True),
            ), available=False),
            CommandActionSpec("update", "用同一插件的新版本包替换已停用插件，配置结构不变时保留私有配置", (
                ArgumentSpec("plugin", "插件 ID", required=True),
                ArgumentSpec("source", "新版本本地包路径", required=True, path=True),
            ), available=False),
        ),
        admin_only=True,
    ),
)


# LLM: 派生索引拒绝重复名称和别名，不能让后声明覆盖原身份；只在模块导入时处理静态数据。
# 函数用途: 构建不可修改的名称索引，让别名解析和入口提示共享同一条声明。
def _command_index(commands: tuple[CommandSpec, ...]) -> Mapping[str, CommandSpec]:
    index: dict[str, CommandSpec] = {}
    for spec in commands:
        for name in (spec.name, *spec.aliases):
            if name in index:
                raise ValueError(f"命令名称或别名重复：{name}")
            index[name] = spec
    return MappingProxyType(index)


COMMAND_INDEX = _command_index(COMMAND_CATALOG)


# LLM: 角色和入口是调用方已认证的结构化事实；本类型不解析用户正文、不读取密钥、不授予任何身份。
# 类用途: 给帮助、补全和实际控制提供同一份可见性上下文。
@dataclass(frozen=True)
class CommandAccessContext:
    surface: str
    is_admin: bool
    private_chat: bool = False
    locked: bool = False


# LLM: 帮助与实际控制共享声明；作用域仍由各控制服务复核，隐藏菜单不能替代鉴权，未知名称由原不支持入口处理。
# 函数用途: 判断某身份是否能在当前入口使用指定命令或管理员子动作。
def command_access_error(spec: CommandSpec, context: CommandAccessContext, action: str = "") -> str:
    if context.locked and not spec.available_locked:
        return "COMMAND_REQUIRES_UNLOCK"
    if spec.admin_only and not context.is_admin or action in spec.admin_actions and not context.is_admin:
        return "COMMAND_ADMIN_REQUIRED"
    if spec.surfaces and context.surface not in spec.surfaces:
        return "COMMAND_SURFACE_UNSUPPORTED"
    if spec.private_only and (context.surface != "im" or not context.private_chat):
        return "COMMAND_PRIVATE_CHAT_REQUIRED"
    if context.surface == "im" and spec.conversation_suffix is None and not spec.namespace_separators:
        return "COMMAND_SURFACE_UNSUPPORTED"
    return ""


# LLM: 只投影公共目录和权限声明；能力自查引导tool_search的catalog动作，管理员子动作仍按结构字段过滤。
# 函数用途: 生成本身份的简明帮助或单项说明，未解锁只列基础入口。
def render_command_help(context: CommandAccessContext, topic: str = "") -> str:
    topic = decode_slash_v1_input("/" + topic.strip().lstrip("/")).lstrip("/") if topic.strip() else ""
    selected = COMMAND_INDEX.get(topic) if topic else None
    if topic and (selected is None or command_access_error(selected, context)):
        return "当前身份或入口没有这个可用命令。输入 /help 查看列表。"
    role = "未解锁，基础帮助" if context.locked else "管理员" if context.is_admin else "普通用户"
    lines = [f"{role} · 可用命令："]
    for spec in ((selected,) if selected else COMMAND_CATALOG):
        if command_access_error(spec, context):
            continue
        variants = ((spec.usage, spec.summary), *spec.help_variants) if selected else ((spec.usage, spec.summary),)
        for usage, summary in variants:
            parts = usage.split()
            action = parts[1] if len(parts) > 1 else ""
            if not command_access_error(spec, context, action):
                lines.append(f"{usage}：{summary}")
    if context.locked:
        lines.append("请在机器人私聊中设置或验证个人解锁密码后继续任务。")
    elif not topic:
        lines.append('想了解助手当前能力或失败原因，可请它用 tool_search(action="catalog") 自查；具体工具由 tool_search 按需加载。')
    return "\n".join(lines)
_CONVERSATION_MATCHERS = tuple(
    (
        spec,
        re.compile(
            r"^/(?:"
            + "|".join(re.escape(name) for name in (spec.name, *spec.aliases))
            + ")"
            + spec.conversation_suffix,
            re.IGNORECASE | (re.DOTALL if spec.multiline else 0),
        ),
    )
    for spec in COMMAND_CATALOG
    if spec.conversation_suffix is not None
)
_NAMESPACE_COMMANDS = tuple(spec for spec in COMMAND_CATALOG if spec.namespace_separators)
_SYSTEM_SLASH = re.compile(r"^/([a-z][a-z0-9_-]*)(?:\s|$)", re.IGNORECASE)


# LLM: 仅发布N的三个精确Slash旧名在输入边界转换；不进入规范目录，也不解码logout或扩展自然语言。
# 函数用途: 把仍承诺的user/v/quit输入转换为规范名称，保留正文与大小写边界。
def decode_slash_v1_input(raw: str) -> str:
    match = _SYSTEM_SLASH.match(raw)
    names = {"user": "users", "v": "verbose", "quit": "exit"}
    name = match.group(1).casefold() if match is not None else ""
    return "/" + names[name] + raw[match.end(1):] if name in names else raw


# LLM: 只返回规范名和原捕获正文，不执行 shlex、路径转换或正文修饰；Goal 的语义仍归会话模块。
# 函数用途: 按目录中的既有语法匹配会话命令，保留无空格 Compact、多行和显式别名行为。
def match_conversation_command(raw: str) -> tuple[str, str | None] | None:
    raw = decode_slash_v1_input(raw)
    for spec, pattern in _CONVERSATION_MATCHERS:
        match = pattern.match(raw)
        if match is not None:
            return spec.name, match.group(1) if match.lastindex else None
    return None


# LLM: 这里只认消息开头的协议标记；保留插件后缀大小写且捕获异常 ID，避免错误命令落入模型或插话。
# 函数用途: 给所有入口提供统一的系统命令判据；普通文件路径和正文内斜杠不命中。
def system_slash_command_name(text: object) -> str:
    raw = decode_slash_v1_input(str(text or "").strip())
    for spec in _NAMESPACE_COMMANDS:
        if any(raw.lower().startswith("/" + spec.name + separator) for separator in spec.namespace_separators):
            head = raw.split(maxsplit=1)[0]
            return spec.name + head[len(spec.name) + 1 :]
    match = _SYSTEM_SLASH.match(raw)
    return str(match.group(1) or "").lower() if match is not None else ""


# LLM: 只按命令目录和 sessions control 的明确嵌套语法识别敏感输入；不解析普通文本或插件正文。
# 函数用途: 判断一条输入是否可能带管理员密码，供适配器、TUI 输入历史决定不落原文。
def sensitive_command_name(text: object) -> str:
    spec = COMMAND_INDEX.get(system_slash_command_name(text))
    if spec is not None and spec.name == "sessions":
        parts = str(text or "").strip().split(maxsplit=3)
        if len(parts) == 4 and parts[1].casefold() == "control":
            nested = COMMAND_INDEX.get(system_slash_command_name(parts[3]))
            if nested is not None and nested.sensitive_input:
                return spec.name
    return spec.name if spec is not None and spec.sensitive_input else ""


# LLM: 此错误只负责未知核心命令；插件参数结果归 plugin_commands，不能再增加第二套命名空间文案。
# 函数用途: 为未知系统命令生成中文提示，不尝试任何执行或聊天回退。
def unavailable_command_message(name: str) -> str:
    if name.casefold().lstrip("/") == "logout":
        return "logout 含义不明确：退出界面请用 /exit；解除管理员认证请用 /admin logout。本次未执行任何动作。"
    return f"不支持的系统命令：/{name}。输入 /help 查看当前界面支持的命令。"
