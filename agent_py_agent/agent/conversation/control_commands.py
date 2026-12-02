# LLM: 会话控制保留原类型、参数语义和回执格式；插件只保留公共命名空间和原输入，参数与执行归共享插件服务。
# /audit 准备轮为任务命令：参数冻结进 system_task，只有任务正文进入模型。
# /admin、/approve 的密码只在 command.value 中，任何持久化之前经 persisted_control_command_text 脱敏。
# /effort 的八档白名单取唯一换算表，TUI/IM 共用解析，不按模型名或展示文字扩大取值。
# /dir和/fork只解析结构化参数，执行必须另由已认证owner调用工作区领域服务，不从路径授予管理员身份。
# 模块用途: 解析显式控制及原地新会话；/new 的标题仅作展示，不授权停止、换目录或更改投递。

from __future__ import annotations

import hashlib
import json
import re
import shlex
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Literal

from ..backends.reasoning_control import REASONING_LEVELS
from ..command_catalog import (
    match_conversation_command,
    system_slash_command_name,
    unavailable_command_message,
)
from ..common.fast_dataclass import fast_frozen
from ..common.opaque_id import is_opaque_id
from ..plugin_commands import plugin_namespace
from ..runtime_db.operations import ATTEMPT_EFFECT_DISPOSITIONS
from .authority import (
    CONVERSATION_AUDIT_PREPARE_ATTR,
    CONVERSATION_CANCELLATION_SCOPE_ATTR,
    CONVERSATION_WORK_KIND_ATTR,
    CONVERSATION_WORK_NAME_ATTR,
)
from .channels import redact_host_absolute_paths

ControlKind = Literal[
    "new",
    "delivery",
    "dir",
    "fork",
    "help",
    "group",
    "delegate",
    "route",
    "schedule",
    "sessions",
    "status",
    "context",
    "compact",
    "effort",
    "steer",
    "stop",
    "goal",
    "audit",
    "verbose",
    "recover",
    "model",
    "restart",
    "endtask",
    "wakes",
    "admin",
    "approve",
    "deny",
    "skills",
    "agents",
    "memory",
    "settings",
    "plugins",
    "users",
    "space",
    "team",
    "unsupported",
]
TaskCommandKind = Literal["audit_prepare"]

_AUDIT_UNIT_SECONDS = {"d": 86400, "h": 3600, "m": 60}
# 审计窗口最大 400 天（秒）：防止误传超大窗口拖垮查询。
_AUDIT_WINDOW_MAX_SECONDS = 400 * 86400
# 任务工作名最多 64 字符：限制命令入参长度。
_WORK_NAME_MAX_CHARS = 64


# LLM: 控制命令只承载入口已解析的结构化参数；recover 的 target_id 和 confirmation_code 不从正文或回执反推，
#   并保持末尾默认字段，避免破坏既有位置构造。
# 类用途: 表示一条已识别的即时会话控制命令及其安全解析结果。
@fast_frozen
@dataclass(frozen=True, slots=True)
class ConversationControlCommand:
    kind: ControlKind
    value: str = ""
    operation: str = ""
    name: str = ""
    duration_seconds: int | None = None
    valid: bool = True
    usage: str = ""
    target_id: str = ""
    confirmation_code: str = ""
    # 仅表示消息ID参数是否显式出现；不保存第二份ID，不能把显式空值当作最新位置。
    message_id_explicit: bool = False
    # /fork --at N：第 N 条用户消息（从 1 计）连同其回复为分叉截止点；0 表示未给出。
    fork_at: int = 0
    recover_operations_page: tuple[int, int] | None = field(default=None, kw_only=True)
    recover_pending_limit: int | None = field(default=None, kw_only=True)
    recover_pending_cursor: str = field(default="", kw_only=True)
    recover_operation_id: str = field(default="", kw_only=True)
    recover_operation_disposition: str = field(default="", kw_only=True)


# LLM: 显式会话控制协议；解析与渲染不从普通正文获得权限，修改须同步CLI和Gateway运输。
# 类用途: 承载由显式斜杠命令产生的普通模型任务，不让任意正文获得控制权。
@dataclass(frozen=True)
class ConversationTaskCommand:
    """One explicit slash command that launches an ordinary model turn."""

    kind: TaskCommandKind
    prompt: str = ""
    attributes: dict[str, object] | None = None
    valid: bool = True
    usage: str = ""

    # LLM: 显式会话控制协议；解析与渲染不从普通正文获得权限，修改须同步CLI和Gateway运输。
    # 函数用途: 把已校验的任务命令转成请求载荷，不新增调用方身份。
    def to_request_payload(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "attributes": dict(self.attributes or {}),
        }


ConversationCommand = ConversationControlCommand | ConversationTaskCommand


# LLM: /status 是显式控制面；上下文、匿名请求计时及子代理只取原数字事实，角色来自 owner，未知不补零。
# 类用途: 汇总当前任务、模型、上下文、压缩和权限，供 TUI 与 IM 共用展示，未知事实不能填成当前零值。
@fast_frozen
@dataclass(frozen=True, slots=True)
class ConversationTaskStatus:
    state: Literal["idle", "queued", "running", "stopping"] = "idle"
    task: str = ""
    elapsed_seconds: float = 0.0
    # 以下可为 None 的字段：None 表示只读视图无法证明（未知），渲染时省略或标“未核验”，绝不显示成 0；TUI 全量路径照旧给数字。
    queued_count: int | None = 0
    recent_progress: str = ""
    subagent_total: int | None = 0
    subagent_running: int | None = 0
    subagent_done: int | None = 0
    subagent_failed: int | None = 0
    # “异常”子代理按界面标签的细分（宿主停机中断、额度不足、失败等），标签来自 runner_display_projection。
    subagent_other_labels: tuple[tuple[str, int], ...] = ()
    model_name: str | None = ""
    context_usage: dict[str, object] = field(default_factory=dict)
    user_role: str = ""
    permission_mode: str = ""
    im_task_status: dict[str, object] | None = field(default_factory=dict)
    compact_generation: int | None = None
    verbose_level: str = ""
    durable_work: tuple[NamedConversationWorkStatus, ...] | None = ()
    # 本 owner 已结案、不再自动领取的后台唤醒条数（唤醒毒丸结案，不含已归档的）；0 时 /status 不显示这一行。
    quarantined_wakes: int = 0
    monitors: dict[str, object] | None = field(default_factory=dict)
    model_timing: dict[str, int] = field(default_factory=dict)
    model_usage: dict[str, object] = field(default_factory=dict)
    background_roots: list[dict[str, object]] = field(default_factory=list)


# LLM: 显式会话控制协议；解析与渲染不从普通正文获得权限，修改须同步CLI和Gateway运输。
# 类用途: 保存一个具名持续工作的结构化状态，供控制回执展示。
@fast_frozen
@dataclass(frozen=True, slots=True)
class NamedConversationWorkStatus:
    kind: Literal["audit", "goal"]
    name: str
    status: str
    elapsed_seconds: float = 0.0


# LLM: 控制回复分别保留任务状态、运输投递及类型化错误身份；ok 表示命令语义，error_code 区分中断、繁忙与失败，不解析本地化文案。
# 类用途: 表示一条会话控制命令的结构化结果，并在跨进程边界保留投递三态和错误码。
@fast_frozen
@dataclass(frozen=True, slots=True)
class ConversationControlResult:
    kind: ControlKind
    ok: bool
    message: str
    request_id: str = ""
    status: ConversationTaskStatus | None = None
    delivery_status: Literal["", "accepted", "rejected", "unknown"] = ""
    guidance_dedupe_key: str = ""
    operation_id: str = ""
    control_state: str = ""
    error_code: str = ""
    details: dict[str, object] | None = None
    # 只由宿主按 S12 事实设置为 full：审批回执沿目标请求的冻结值，其它控制回复按本次查看者（已核实管理员私聊 +
    #   full-access）；其它取值不出字段，任务状态里的路径也按 basename，IM 出口同样按 basename。
    host_path_display: str = ""

    # LLM: HTTP及IM边界只接收普通类型化投影，不接收数据类的 repr 展示字符串。
    # 函数用途:把控制结果转换成可以安全跨进程传输的普通字典。
    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "kind": self.kind,
            "ok": self.ok,
            "message": self.message,
            "request_id": self.request_id,
        }
        if self.delivery_status:
            payload["delivery_status"] = self.delivery_status
        if self.guidance_dedupe_key:
            payload["guidance_dedupe_key"] = self.guidance_dedupe_key
        if self.operation_id:
            payload["operation_id"] = self.operation_id
        if self.control_state:
            payload["control_state"] = self.control_state
        if self.error_code:
            payload["error_code"] = self.error_code
        if self.details is not None:
            payload["details"] = dict(self.details)
        if self.host_path_display == "full":
            payload["host_path_display"] = "full"
        if self.status is not None:
            task_status = asdict(self.status)
            for key in ("task", "recent_progress"):
                text = str(task_status.get(key) or "")
                task_status[key] = text if self.host_path_display == "full" else redact_host_absolute_paths(text)
            payload["task_status"] = task_status
        return payload


# LLM: 斜杠控制是显式协议，普通中文正文绝不因此获得控制权。
# 函数用途:只识别完整斜杠命令，并把缺参数或多参数归成确定的用法错误。
def parse_conversation_control(
    text: object,
    *,
    reject_unknown_slash: bool = False,
    allow_scoped_stop: bool = False,
) -> ConversationControlCommand | None:
    command = parse_conversation_command(
        text, reject_unknown_slash=reject_unknown_slash, allow_scoped_stop=allow_scoped_stop,
    )
    return command if isinstance(command, ConversationControlCommand) else None


# LLM: 仅按公共目录已识别的显式命令名分派；解析不签权、不读正文猜审批，真正写入仍核当前宿主封印。
# 函数用途: 复用原Persona与Memory各自解析器，主命令解析层保持轻量。
def _personal_storage_command(name, trailing):
    from ..gateway_parts.agents_control_service import parse_agents_command
    from ..gateway_parts.memory_candidate_control import parse_memory_candidate_command

    parser = parse_memory_candidate_command if name == "memory" else parse_agents_command
    return parser(trailing)


# LLM: 投递/目录/分叉仅解析显式固定语法；投递处理器另绑定宿主身份，不从command.value取得发送身份。
#   /admin、/approve 的参数是密码，只进 command.value，调用方持久化前必须经 persisted_control_command_text 脱敏。
# 函数用途: 区分即时控制与模型任务，保留暂停目标、中断本轮和停止资源三种语义；/recover 只解析结构化处置值，
# /endtask 只解析任务 ID 与 confirm，/wakes 只解析 quarantined、replay、唤醒 ID 与 confirm，/model 只解析编号，
# /restart 的尾随文字只作为展示用原因；/group 只承载人工固定语法，普通对话不能产生群授权。
# /memory仅显式candidates子树进入人工控制；/new 只携带标题，忙态和继任由宿主裁决；/compact status是只读，threshold/reset不落入摘要说明。
def parse_conversation_command(
    text: object,
    *,
    reject_unknown_slash: bool = False,
    allow_scoped_stop: bool = False,
) -> ConversationCommand | None:
    raw = str(text or "").strip()
    # 旧写法都只返回迁移提示，不能作为普通模型任务。
    if re.match(r"^/delegate(?:\s|$)", raw, re.IGNORECASE):
        return ConversationControlCommand("delegate", value=raw[len("/delegate"):].strip())
    from .control_delivery_command import parse_delivery_command

    delivery = parse_delivery_command(raw)
    if delivery is not None:
        return delivery
    workspace_command = _workspace_control_command(raw)
    if workspace_command is not None:
        return workspace_command
    if plugin_namespace(raw) is not None:
        return ConversationControlCommand("plugins", value=raw)
    name, trailing = match_conversation_command(raw) or ("", None)
    if name in {"space", "team"}:
        return ConversationControlCommand(name, value=str(trailing or "").strip(), operation="business")
    if name == "route":
        from .route_mode import parse_route_mode

        value = str(trailing or "").strip()
        try:
            parse_route_mode(value)
            valid = True
        except ValueError:
            valid = False
        return ConversationControlCommand("route", value=value, valid=valid, usage="用法：/route true|false|status")
    if name == "new":
        title = str(trailing or "").strip()
        return ConversationControlCommand("new", value=title, valid=len(title) <= 200 and "\n" not in title,
                                          usage="用法：/new [新会话标题（不超过200字）]")
    if name in {"help", "delegate", "schedule", "memory", "agents", "group", "sessions"}:
        return _catalog_front_command(name, trailing)
    if name == "status":
        return _argumentless_command("status", trailing, "/status")
    if name == "context":
        return _argumentless_command("context", trailing, "/context")
    if name == "compact":
        instructions = str(trailing or "").strip()
        if instructions == "status":
            return ConversationControlCommand("compact", value="status", operation="status")
        from .compact_threshold_policy import parse_compact_threshold_command

        threshold = parse_compact_threshold_command(instructions)
        if threshold is not None:
            return threshold
        return ConversationControlCommand(
            "compact",
            value=instructions,
            operation="run",
            usage="用法：/compact [可选的摘要要求]",
        )
    if name == "effort":
        return _effort_command(trailing)
    if name == "stop":
        if allow_scoped_stop and trailing:
            words = trailing.split()
            usage = "用法：/stop | /stop all | /stop thread <线程编号>"
            if words == ["all"]:
                return ConversationControlCommand("stop", operation="session", usage=usage)
            if len(words) == 2 and words[0] == "thread":
                return ConversationControlCommand("stop", operation="thread", target_id=words[1], usage=usage)
            return _argumentless_command("stop", trailing, usage.removeprefix("用法："))
        return _argumentless_command("stop", trailing, "/stop")
    if name == "interrupt":
        return ConversationControlCommand(
            "stop", operation="interrupt", valid=not str(trailing or "").strip(),
            usage="用法：/interrupt（中断本轮；活动 Goal 仍会继续）",
        )
    if name == "btw":
        value = str(trailing or "").strip()
        return ConversationControlCommand(
            "steer",
            value=value,
            valid=bool(value),
            usage="用法：/btw 你的补充要求",
        )
    parser = _TRAILING_PARSERS.get(name)
    if parser is not None:
        return parser(trailing)
    if name == "restart":
        return ConversationControlCommand("restart", value=str(trailing or "").strip()[:200], operation="apply")
    if name == "approve":
        password = str(trailing or "").strip()
        return ConversationControlCommand(
            "approve", value=password, operation="approve", valid=bool(password), usage=_APPROVE_USAGE,
        )
    if name == "deny":
        return ConversationControlCommand(
            "deny", operation="deny", valid=not str(trailing or "").strip(), usage=_DENY_USAGE,
        )
    if name == "audit":
        return _audit_command(raw)
    if name == "verbose":
        value = str(trailing or "").strip().lower()
        return ConversationControlCommand(
            "verbose",
            value=value,
            operation="set" if value else "view",
            valid=not value or value in {"off", "on", "full", "stream"},
            usage="用法：/verbose off、on、full 或 stream（同一条进度持续更新，最终另发）。",
        )
    if raw.lower().startswith("/btw"):
        return ConversationControlCommand(
            "steer",
            valid=False,
            usage="用法：/btw 你的补充要求",
        )
    if raw.lower().startswith("/effort"):
        return ConversationControlCommand("effort", valid=False, usage=_EFFORT_USAGE)
    if reject_unknown_slash and (name := system_slash_command_name(raw)):
        return ConversationControlCommand(
            "unsupported",
            operation=name,
            valid=False,
            usage=unavailable_command_message(name),
        )
    return None


# LLM: /audit 只在入口解析一次，只有不作协议解析的任务正文可送给模型。
# 函数用途:把保证档命令拆成普通任务正文和结构化运行属性，命令词本身不进入上下文。
def parse_conversation_task_command(text: object) -> ConversationTaskCommand | None:
    command = parse_conversation_command(text)
    return command if isinstance(command, ConversationTaskCommand) else None


# LLM: 运行时任务属性只投影自类型化命令载荷，不从自然语言重新推断。
# 函数用途:校验系统任务载荷并生成允许进入 RunParams 的最小结构化属性。
def conversation_task_attributes(system_task: object) -> dict[str, object]:
    if not isinstance(system_task, dict):
        return {}
    kind = str(system_task.get("kind") or "").strip()
    if kind != "audit_prepare":
        return {}
    raw_attributes = system_task.get("attributes")
    raw_attributes = raw_attributes if isinstance(raw_attributes, dict) else {}
    name = str(raw_attributes.get(CONVERSATION_WORK_NAME_ATTR) or "").strip()
    if not name or len(name) > _WORK_NAME_MAX_CHARS:
        return {}
    return {
        CONVERSATION_AUDIT_PREPARE_ATTR: True,
        CONVERSATION_WORK_KIND_ATTR: "audit",
        CONVERSATION_WORK_NAME_ATTR: name,
        CONVERSATION_CANCELLATION_SCOPE_ATTR: "foreground",
    }


# LLM: 只解析明确的目标生命周期语法，目标正文仍是模型或用户文本，不参与协议解析。
# 函数用途: 将 `/goal` 后缀解析为查看、创建、修改、暂停、恢复或清除操作。
# LLM: 显式 slash command 才有控制权；名称或 goal ID 只作为结构化选择器，不从目标正文猜状态。
# 函数用途: 解析持续目标的建立与精确暂停、恢复、清除命令，未命名目标仍可用简写。
def _goal_command(trailing: object) -> ConversationControlCommand:
    value = str(trailing or "").strip()
    if not value:
        return ConversationControlCommand("goal", operation="view")
    duration_seconds, remainder = _duration_prefix(value)
    if duration_seconds is not None:
        name, separator, objective = remainder.partition(" ")
        return ConversationControlCommand(
            "goal",
            value=objective.strip(),
            operation="create",
            name=name.strip(),
            duration_seconds=duration_seconds,
            valid=bool(
                name.strip()
                and len(name.strip()) <= _WORK_NAME_MAX_CHARS
                and separator
                and objective.strip()
            ),
            usage="用法：/goal 时长 名称 任务内容，例如 /goal 7d 周报整理 整理本周资料",
        )
    name, separator, action = value.partition(" ")
    if separator and action.strip().casefold() in {"pause", "resume", "clear"}:
        return ConversationControlCommand(
            "goal",
            operation=action.strip().casefold(),
            name=name.strip(),
            valid=bool(name.strip()),
            usage="用法：/goal 名称或目标编号 pause|resume|clear",
        )
    operation, _, remainder = value.partition(" ")
    operation = operation.lower()
    remainder = remainder.strip()
    if operation in {"pause", "resume", "clear"}:
        return ConversationControlCommand(
            "goal",
            operation=operation,
            valid=not remainder,
            usage="用法：/goal [目标] | /goal pause | /goal resume | /goal clear | /goal edit 新目标",
        )
    if operation == "edit":
        return ConversationControlCommand(
            "goal",
            value=remainder,
            operation="edit",
            valid=bool(remainder),
            usage="用法：/goal edit 新目标",
        )
    return ConversationControlCommand("goal", value=value, operation="create")


_MODEL_USAGE = ("用法：/model 查看可选模型；/model <编号> 选为本会话模型；/model default <编号> 设为新会话默认；"
                "/model vector 查看向量模型（语义记忆），/model vector <编号> 选用，/model vector off 关闭（管理员）。")
_EFFORT_USAGE = (f"用法：/effort [{'|'.join(REASONING_LEVELS)}|default]；/effort probe 检测当前模型是否支持调节；"
                 "/effort revert <编号> 撤销检测写入的档案修改。")
_EFFORT_WORDS = frozenset((*REASONING_LEVELS, "default", "help", "probe"))


# LLM: 档位取值直接来自 backends/reasoning_control.REASONING_LEVELS，含 xhigh/ultra；default 清除本会话设置；probe 手动检测当前模型
#   （settings/reasoning_probe）；revert 只接一个至少 6 位的字母数字编号。current/status 视同查看。
# 函数用途: 把 `/effort` 的各种写法解析成结构化控制（查看、设置、帮助、检测、撤销）。
def _effort_command(trailing: object) -> ConversationControlCommand:
    value = str(trailing or "").strip().lower()
    value = "" if value in {"current", "status"} else value
    words = value.split()
    if words[:1] == ["revert"]:
        change_id = " ".join(words[1:])  # 多于一个词时含空格，校验不通过
        return ConversationControlCommand("effort", value=change_id, operation="revert",
                                          valid=len(change_id) >= 6 and change_id.isalnum(), usage=_EFFORT_USAGE)
    operation = value if value in {"help", "probe"} else "set" if value else "view"
    return ConversationControlCommand("effort", value=value, operation=operation,
                                      valid=not value or value in _EFFORT_WORDS, usage=_EFFORT_USAGE)


# LLM: 文字形式只做查看、会话选择、默认值和向量模型（vector：查看、按编号选用、off 关闭）几件事，目标是列表编号或精确配置编号；
#   新增/密钥永远不走聊天。vector 的权限（只给管理员）由执行端 settings.embedding_selection 裁决，这里只解析结构。
# 函数用途: 把 `/model`、`/model <编号>`、`/model default <编号>`、`/model vector [编号|off]` 解析成结构化模型控制。
def _model_command(trailing: object) -> ConversationControlCommand:
    value = str(trailing or "").strip()
    if not value:
        return ConversationControlCommand("model", operation="view", usage=_MODEL_USAGE)
    head, _, rest = value.partition(" ")
    if head.lower() == "vector":
        target = rest.strip()
        return ConversationControlCommand(
            "model", value=target, operation="vector", valid=len(target.split()) <= 1, usage=_MODEL_USAGE,
        )
    if head.lower() == "default":
        target = rest.strip()
        return ConversationControlCommand(
            "model", value=target, operation="set_default",
            valid=bool(target) and len(target.split()) == 1, usage=_MODEL_USAGE,
        )
    return ConversationControlCommand(
        "model", value=value, operation="select", valid=len(value.split()) == 1, usage=_MODEL_USAGE,
    )


_SKILLS_USAGE = (
    "学习候选：/skills learned proposals、proposal-show <编号>、confirm|reject <编号> <修订>；维护：pin|unpin|disable|enable|restore <名称>。"
    "用法：/skills 查看待确认的技能提案与自动总结的 Skill；/skills proposals [all] 列出提案；"
    "/skills show <提案编号>；/skills confirm <提案编号> <版本>；/skills reject <提案编号> <版本>；"
    "/skills learned 列出自动总结的 Skill；/skills learned show|revert|remove <名称>；"
    "/skills using 列出本会话在用的方法；/skills using remove <名字> 移除沿用。"
)
# 提案编号是 24 位十六进制，聊天里允许用至少 6 位的前缀；自动总结 Skill 的名字沿用生成合同的安全名字规则。
_SKILL_PROPOSAL_REF = re.compile(r"[0-9a-f]{6,24}")
_LEARNED_SKILL_NAME = re.compile(r"[a-z0-9][a-z0-9-]{1,62}[a-z0-9]")
_SKILLS_SIMPLE = {"": "overview", "help": "help", "proposals": "proposals", "learned": "learned"}


# LLM: 只做词法解析：子命令、提案编号前缀（十六进制）、版本号（正整数）与 Skill 名（安全名字）都在这里拒绝式校验，
#   不合规时 valid=False 并给出用法，绝不把任意文字当成编号或路径交给服务。using 名称保持大小写，只在账本精确匹配。
#   value 保存规范化后的参数，TUI 据此还原命令文本；联测 conversation_method_commands。
# 函数用途: 把 `/skills …` 解析成结构化的技能提案/自动 Skill 控制。
def _skills_command(trailing: object) -> ConversationControlCommand:
    raw = str(trailing or "").split()
    if raw and raw[0].casefold() == "transfer":
        return ConversationControlCommand("skills",value=" ".join(raw),operation="transfer",valid=len(raw)>=2,usage="用法：/skills transfer authorize|accept <编号>")
    if raw and raw[0].casefold() == "using":
        return _skills_using_command(raw[1:])
    # 参数统一小写：提案编号是十六进制、Skill 名按合同只含小写，子命令大小写不敏感。
    tokens = str(trailing or "").casefold().split()
    head, rest = (tokens[0] if tokens else ""), tokens[1:]
    if head in _SKILLS_SIMPLE and not (head == "learned" and rest):
        valid = not rest or (head == "proposals" and rest == ["all"])
        return ConversationControlCommand("skills", value=" ".join(tokens), operation=_SKILLS_SIMPLE[head],
                                          valid=valid, usage=_SKILLS_USAGE)
    if head in {"show", "confirm", "reject"}:
        ref_ok = bool(rest) and bool(_SKILL_PROPOSAL_REF.fullmatch(rest[0]))
        shape_ok = len(rest) == 1 if head == "show" else len(rest) == 2 and rest[1].isdigit() and int(rest[1]) > 0
        return ConversationControlCommand("skills", value=" ".join(tokens), operation=head,
                                          valid=ref_ok and shape_ok, usage=_SKILLS_USAGE)
    action = rest[0] if head == "learned" and rest else ""
    if action in {"proposals", "proposal-show", "confirm", "reject"}:
        valid = (len(rest)==1 if action == "proposals" else len(rest)==2 if action == "proposal-show" else len(rest)==3 and rest[2].isdigit() and int(rest[2])>0)
        if action != "proposals":
            valid = valid and len(rest)>=2 and bool(re.fullmatch(r"learning-proposal-[0-9a-f]{32}",rest[1]))
        return ConversationControlCommand("skills",value=" ".join(tokens),operation="learning_proposal",valid=valid,usage="用法：/skills learned proposals；/skills learned proposal-show <编号>；/skills learned confirm|reject <编号> <修订>")
    if action in {"pin", "unpin", "disable", "enable", "restore", "feedback"}:
        valid = len(rest)==(5 if action == "feedback" else 2) and bool(_LEARNED_SKILL_NAME.fullmatch(rest[1]))
        if action == "feedback":
            valid = valid and bool(re.fullmatch(r"[0-9a-f]{64}",rest[2])) and rest[3] in {"effective","ineffective","environment","unknown"}
        return ConversationControlCommand("skills",value=" ".join(tokens),operation="learning_maintenance",valid=valid,usage="用法：/skills learned pin|unpin|disable|enable|restore <名称>；/skills learned feedback <名称> <hash> effective|ineffective|environment|unknown <任务编号>")
    known = action in {"show", "revert", "remove"}
    valid = known and len(rest) == 2 and bool(_LEARNED_SKILL_NAME.fullmatch(rest[1]))
    return ConversationControlCommand("skills", value=" ".join(tokens), operation=f"learned_{action}" if known else "unknown",
                                      valid=valid, usage=_SKILLS_USAGE)


# LLM: using 是用户显式控制语法，名字仅用于账本匹配、不用于路径；大小写保持，支持结构化稳定编号解除重名。
# 函数用途: 解析查看或移除本会话在用方法，并保留 TUI 原样往返所需参数。
def _skills_using_command(tokens: list[str]) -> ConversationControlCommand:
    if not tokens:
        return ConversationControlCommand("skills", value="using", operation="using", usage=_SKILLS_USAGE)
    action = tokens[0].casefold()
    value = "using " + " ".join([action, *tokens[1:]])
    return ConversationControlCommand("skills", value=value, operation="using_remove" if action == "remove" else "unknown",
                                      valid=action == "remove" and len(tokens) > 1, usage=_SKILLS_USAGE)


_SETTINGS_USAGE = (
    "用法：/settings 查看常用参数；/settings all 查看全部参数与改过的项；/settings search <关键词> 找参数；"
    "/settings show <参数名> 看说明与当前值；"
    "/settings set <参数名> <值> 修改；/settings reset <参数名> 恢复默认；/settings history [参数名] 看修改记录；"
    "/settings revert <记录编号> 回滚一次修改；/settings internal <关键词> 查代码里的常数（只读，改动需改代码）。"
    "只有管理员可用，修改在重启 Gateway 后生效（发 /restart）。"
)
# 参数名沿用 AgentConfig 字段命名；修改记录编号是 12 位十六进制，聊天里允许用至少 6 位前缀。
_SETTING_KEY = re.compile(r"[a-z][a-z0-9_]{1,79}")
_SETTING_CHANGE_REF = re.compile(r"[0-9a-f]{6,12}")
# 设置值字符串最多 500 字符：防止超长注入。
_SETTING_VALUE_MAX_CHARS = 500


# LLM: 只做词法解析：子命令大小写不敏感，参数名与记录编号小写后拒绝式校验；set 的值保留原样（可含空格与中文），
#   但不许换行、不超过 500 字。不合规时 valid=False 并给出用法。value 保存规范化后的完整参数，TUI 据此还原命令文本。
#   不带参数是常用视图（overview），all 是全部参数视图，二者都不接受多余参数。
# 函数用途: 把 `/settings …` 解析成结构化的参数查看/修改控制。
def _settings_command(trailing: object) -> ConversationControlCommand:
    text = str(trailing or "").strip()
    head, _, rest = text.partition(" ")
    head, rest = head.casefold(), rest.strip()
    if head in {"", "help", "all"}:
        return ConversationControlCommand("settings", value=head, operation=head or "overview", valid=not rest,
                                          usage=_SETTINGS_USAGE)
    if head == "set":
        key, _, value = rest.partition(" ")
        key, value = key.casefold(), value.strip()
        valid = bool(_SETTING_KEY.fullmatch(key)) and 0 < len(value) <= _SETTING_VALUE_MAX_CHARS and "\n" not in value
        return ConversationControlCommand("settings", value=f"set {key} {value}", operation="set", valid=valid,
                                          usage=_SETTINGS_USAGE)
    argument = rest.casefold() if head != "search" else rest
    checks = {
        "search": lambda: 0 < len(argument) <= 80 and "\n" not in argument,
        "internal": lambda: 0 < len(argument) <= 80 and "\n" not in argument,
        "show": lambda: bool(_SETTING_KEY.fullmatch(argument)),
        "reset": lambda: bool(_SETTING_KEY.fullmatch(argument)),
        "history": lambda: not argument or bool(_SETTING_KEY.fullmatch(argument)),
        "revert": lambda: bool(_SETTING_CHANGE_REF.fullmatch(argument)),
    }
    check = checks.get(head)
    return ConversationControlCommand("settings", value=f"{head} {argument}".strip(),
                                      operation=head if check else "unknown", valid=bool(check and check()),
                                      usage=_SETTINGS_USAGE)


_ADMIN_USAGE = "用法：/admin <管理员密码> 在 IM 私聊中验证管理员身份；/admin status 查看；/admin logout 解除。"
_APPROVE_USAGE = "用法：/approve <管理员密码> 批准本会话当前唯一等待确认的操作（仅本次）；拒绝请发 /deny。"
_DENY_USAGE = "用法：/deny（拒绝本会话当前唯一等待确认的操作，不需要密码）"
_REDACTED_SECRET = "******"
_USERS_USAGE = ("用法（仅管理员）：/users list；/users info <用户名>；/users create <用户名> <密码> [显示名称]；"
                "/users password <用户名> <新密码>；/users enable <用户名>；/users disable <用户名> [原因]。密码不能含空白。"
                "飞书登录账号名：/users feishu-info <目标>；/users feishu-bind <目标> <账号名>；"
                "/users feishu-clear <目标>。目标支持规范 Owner ID、open_id、登录账号名或唯一显示名，含空格时加引号。")


# LLM: 密码仅在 value 中保留；无效 create/password 也保留操作标记以确保回执脱敏，别名统一到标准动作。
# 函数用途: 解析本地用户和飞书登录账号名管理，不推断管理员身份。
def _users_command(raw_arg: str | None) -> ConversationControlCommand:
    raw = str(raw_arg or "").strip()
    parts = raw.split()
    head = parts[0].casefold() if parts else "list"
    operation = {"get": "info", "show": "info", "passwd": "password", "set-password": "password",
                 "reset-password": "password"}.get(head, head)
    if operation in {"feishu-info", "feishu-bind", "feishu-clear"}:
        try:
            quoted = shlex.split(raw)
        except ValueError:
            quoted = []
        required = 3 if operation == "feishu-bind" else 2
        valid = len(quoted) == required and all(quoted[1:]) and "\n" not in raw and "\r" not in raw
        return ConversationControlCommand(
            "users", value=shlex.join([operation, *quoted[1:]]) if valid else "",
            operation=operation, name=quoted[1] if valid else "", valid=valid, usage=_USERS_USAGE,
        )
    count = len(parts)
    valid = {"list": count <= 1, "info": count == 2, "create": count >= 3, "password": count == 3,
             "enable": count == 2, "disable": count >= 2}.get(operation, False)
    value = " ".join([operation, *parts[1:]]) if parts else "list"
    return ConversationControlCommand("users", value=value, operation=operation, name=parts[1] if count >= 2 else "",
        valid=valid and "\n" not in raw and "\r" not in raw, usage=_USERS_USAGE)


# LLM: status/logout 是精确子命令，其余整段正文都当作一次性密码放进 command.value，只在内存中供 Gateway 校验一次；
#   密码最短 8 位，不会与两个子命令同名。解析器不校验密码对错，也不记录它。
# 函数用途: 把 `/admin <密码>`、`/admin status`、`/admin logout` 解析成结构化管理员身份控制。
def _admin_command(trailing: object) -> ConversationControlCommand:
    value = str(trailing or "").strip()
    operation = value.casefold() if value.casefold() in {"status", "logout"} else "login"
    return ConversationControlCommand(
        "admin",
        value=value if operation == "login" else "",
        operation=operation,
        valid=bool(value),
        usage=_ADMIN_USAGE,
    )


# LLM: 只看结构化 kind/operation；无效 users 无法可靠辨认参数位置，保守视为含秘密；嵌套命令沿同一解析器判断。
# 函数用途: 判断管理员绑定、批准或用户密码设置是否含秘密，包含嵌套与无效语法。
def control_command_carries_secret(command: ConversationControlCommand) -> bool:
    if command.kind == "sessions" and command.operation == "control":
        parts = command.value.split(maxsplit=2)
        inner = parse_conversation_control(parts[2]) if len(parts) == 3 else None
        return bool(inner and control_command_carries_secret(inner))
    return (command.kind == "approve" or (command.kind == "admin" and command.operation == "login")
            or command.kind == "users" and (not command.valid or command.operation in {"create", "password"}))


# LLM: 管理员密码只在内存里的 command.value 中用于一次校验；控制回执、摘要和日志落盘前必须改用这里的脱敏正文。
#   有效命令保留非秘密参数；无效 users 整体抹除，不能误把密码当作用户名保留；嵌套控制同样处理。
# 函数用途: 对用户管理和管理员认证生成脱敏回执，错误语法也不保留可疑参数。
def persisted_control_command_text(command: ConversationControlCommand, text: object) -> str:
    if control_command_carries_secret(command):
        if command.kind == "users":
            if not command.valid:
                return f"/users {_REDACTED_SECRET}"
            parts = command.value.split(maxsplit=3)
            display = f" {parts[3]}" if command.valid and command.operation == "create" and len(parts) == 4 else ""
            return f"/users {command.operation} {command.name} {_REDACTED_SECRET}".rstrip() + display
        if command.kind == "sessions":
            parts = command.value.split(maxsplit=2)
            inner = parse_conversation_control(parts[2])
            return f"/sessions control {parts[1]} {persisted_control_command_text(inner, parts[2])}"
        return f"/{command.kind} {_REDACTED_SECRET}"
    return str(text or "")


_ENDTASK_USAGE = ("用法：/endtask 列出卡在等待中的定时会话任务；/endtask <任务ID> 预览结束会做什么；"
                  "/endtask <任务ID> confirm 确认结束（仅管理员）。")
_ENDTASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")


# LLM: 只认一个任务 ID 和可选的 confirm 词，不接受正文或其它参数；无参数是列候选，只给 ID 是只读预览，带 confirm 才是结束请求。
#   任务 ID 只做字符集校验，是不是定时执行由执行端按定时账本等结构化事实判断。
# 函数用途: 把 `/endtask`、`/endtask <任务ID>`、`/endtask <任务ID> confirm` 解析为列表、预览或结束请求。
def _endtask_command(trailing: object) -> ConversationControlCommand:
    parts = str(trailing or "").split()
    if not parts:
        return ConversationControlCommand("endtask", operation="list", usage=_ENDTASK_USAGE)
    confirm = [part.lower() for part in parts[1:]] == ["confirm"]
    return ConversationControlCommand(
        "endtask",
        value=parts[0],
        operation="apply" if confirm else "view",
        valid=bool(_ENDTASK_ID.fullmatch(parts[0])) and (len(parts) == 1 or confirm),
        usage=_ENDTASK_USAGE,
    )


_WAKES_USAGE = ("用法：/wakes 或 /wakes quarantined 列出已结案的后台唤醒；/wakes replay <唤醒ID> 预览重放会做什么；"
                "/wakes replay <唤醒ID> confirm 确认重放（仅管理员）。")


# LLM: 只认固定子命令词和一个唤醒 ID，不接受正文：无参数或 quarantined 是列表，replay <ID> 是只读预览，
#   replay <ID> confirm 才是重放请求。唤醒 ID 只做字符集校验（与 /endtask 同一字符集），是否存在、能否重放由执行端按结案记录判断。
# 函数用途: 把 `/wakes`、`/wakes quarantined`、`/wakes replay <ID>`、`/wakes replay <ID> confirm` 解析为列表、预览或重放请求。
def _wakes_command(trailing: object) -> ConversationControlCommand:
    parts = str(trailing or "").split()
    if not parts or [part.lower() for part in parts] == ["quarantined"]:
        return ConversationControlCommand("wakes", operation="list", usage=_WAKES_USAGE)
    if parts[0].lower() != "replay" or len(parts) < 2:
        return ConversationControlCommand("wakes", operation="list", valid=False, usage=_WAKES_USAGE)
    confirm = [part.lower() for part in parts[2:]] == ["confirm"]
    return ConversationControlCommand(
        "wakes",
        value=parts[1],
        operation="apply" if confirm else "view",
        valid=bool(_ENDTASK_ID.fullmatch(parts[1])) and (len(parts) == 2 or confirm),
        usage=_WAKES_USAGE,
    )


# 确认码固定 12 位十六进制字符，与宿主其它结构化预览确认保持一致。
_RECOVER_CONFIRM_CODE = re.compile(r"^[0-9a-f]{12}$")
_RECOVER_EFFECT_ALIASES = {
    "1": "recorded", "已生效": "recorded", "生效": "recorded",
    "2": "confirmed_noop", "未生效": "confirmed_noop", "没生效": "confirmed_noop", "noop": "confirmed_noop",
    "3": "abandoned", "继续": "abandoned", "跳过": "abandoned", "不再核对": "abandoned", "auto": "abandoned",
}
_RECOVER_USAGE = (
    "用法：/recover 查看；/recover --limit <1-50> [--offset <条数>] 分页查看工具操作；"
    "/recover <处置> [编号]；/recover owner；"
    "/recover owner --limit <1-50> [--cursor <游标>]；"
    "/recover owner operation <操作编号> <处置> [--confirm <确认码>]；"
    "/recover owner <处置> [--confirm <确认码>]。处置为 "
    + "|".join(ATTEMPT_EFFECT_DISPOSITIONS)
    + "。"
)


# LLM: 处置、目标编号和 owner 确认码都在入口做拒绝式结构化解析；编号只走 opaque ID 校验，不能从正文猜目标。
#   owner 处置先产生绑定当前目标集合的预览码，只有显式 --confirm 才进入写入口。
#   中文/数字只在显式命令的处置位置归一化，仍须通过原枚举及目标校验。
# 函数用途: 解析本会话恢复的友好简写、精确编号和管理员owner历史命令。
def _recover_command(trailing: object) -> ConversationControlCommand:
    parts = str(trailing or "").split()
    if not parts:
        return ConversationControlCommand("recover", operation="view", usage=_RECOVER_USAGE)
    if parts[0].lower() == "owner":
        return _owner_recover_command(parts[1:])
    if parts[0] == "--limit":
        page = _recover_operations_page(parts)
        return ConversationControlCommand(
            "recover", operation="view", valid=page is not None, usage=_RECOVER_USAGE,
            # 原 CLI 序列化消费 value，宿主执行只读下面的结构化分页字段。
            value=" ".join(parts) if page is not None else "",
            recover_operations_page=page,
        )
    disposition = _RECOVER_EFFECT_ALIASES.get(parts[0].lower(), parts[0].lower())
    target_id = parts[1] if len(parts) == 2 else ""
    valid_target = not target_id or is_opaque_id(target_id, kind="run_id")
    return ConversationControlCommand(
        "recover",
        value=disposition,
        operation="apply",
        valid=len(parts) <= 2 and disposition in ATTEMPT_EFFECT_DISPOSITIONS and valid_target,
        usage=_RECOVER_USAGE,
        target_id=target_id,
    )


def _recover_operations_page(parts: list[str]) -> tuple[int, int] | None:
    if len(parts) not in {2, 4} or (len(parts) == 4 and parts[2] != "--offset"):
        return None
    try:
        limit = int(parts[1])
        offset = int(parts[3]) if len(parts) == 4 else 0
    except ValueError:
        return None
    return (limit, offset) if 1 <= limit <= 50 and 0 <= offset <= sys.maxsize else None


# LLM: owner 语法固定为查看、预览、确认三态；确认码只接受宿主生成的 12 位十六进制摘要，不接受位置变体或自由文字。
#   与线程入口共用处置别名，不改变确认码及管理员权限合同。
# 函数用途: 解析 `/recover owner` 的友好处置简写、只读预览和带确认码执行。
def _owner_recover_command(parts: list[str]) -> ConversationControlCommand:
    if not parts:
        return ConversationControlCommand("recover", operation="owner_view", usage=_RECOVER_USAGE)
    if parts[0] == "--limit":
        cursor = parts[3] if len(parts) == 4 and parts[2] == "--cursor" else ""
        page = _recover_operations_page(parts[:2]) if len(parts) == 2 or cursor else None
        valid = page is not None and (not cursor or is_opaque_id(cursor, kind="pending_verification_cursor"))
        return ConversationControlCommand(
            "recover", operation="owner_pending", valid=valid, usage=_RECOVER_USAGE,
            value="owner " + " ".join(parts) if valid else "",
            recover_pending_limit=page[0] if page else None, recover_pending_cursor=cursor,
        )
    if parts[0] == "operation":
        return _owner_operation_recover_command(parts[1:])
    disposition = _RECOVER_EFFECT_ALIASES.get(parts[0].lower(), parts[0].lower())
    confirmation = parts[2].lower() if len(parts) == 3 and parts[1].lower() == "--confirm" else ""
    operation = "owner_apply" if confirmation else "owner_preview"
    valid = disposition in ATTEMPT_EFFECT_DISPOSITIONS and (
        len(parts) == 1 or (len(parts) == 3 and bool(_RECOVER_CONFIRM_CODE.fullmatch(confirmation)))
    )
    return ConversationControlCommand(
        "recover", value=disposition, operation=operation, valid=valid,
        usage=_RECOVER_USAGE, confirmation_code=confirmation,
    )


def _owner_operation_recover_command(parts: list[str]) -> ConversationControlCommand:
    target, raw = parts[:2] if len(parts) >= 2 else ("", "")
    identifier = target.removeprefix("tool_operation:")
    disposition = _RECOVER_EFFECT_ALIASES.get(raw.lower(), raw.lower())
    confirmation = parts[3].lower() if len(parts) == 4 and parts[2] == "--confirm" else ""
    valid = (is_opaque_id(identifier, kind="tool_operation_id") and disposition in ATTEMPT_EFFECT_DISPOSITIONS
             and (len(parts) == 2 or bool(_RECOVER_CONFIRM_CODE.fullmatch(confirmation))))
    # value 仅给旧 CLI 恢复命令序列化，写入口只消费解析后的字段。
    return ConversationControlCommand(
        "recover", operation="owner_operation_apply" if confirmation else "owner_operation_preview",
        value="owner operation " + " ".join(parts) if valid else "",
        valid=valid, usage=_RECOVER_USAGE, confirmation_code=confirmation,
        recover_operation_id=target, recover_operation_disposition=disposition,
    )


# LLM: 显式会话控制协议；解析与渲染不从普通正文获得权限，修改须同步CLI和Gateway运输。
# 函数用途: 解析显式Audit命令和运行参数，保留任务正文与控制字段分界。
def _audit_command(raw: str) -> ConversationCommand:
    usage = (
        "用法：/audit help；/audit 名称 prepare 内容；/audit 时长 名称 任务内容；"
        "/audit 名称 status；/audit 名称 resume；/audit 名称 clear"
    )
    trailing = raw[len("/audit") :].strip()
    if not trailing:
        return ConversationControlCommand("audit", valid=False, usage=usage)
    first, remainder = _split_head(trailing)
    separator = bool(remainder)
    if first.lower() == "help" and not remainder.strip():
        return ConversationControlCommand("audit", operation="help")

    duration_seconds, after_duration = _duration_prefix(trailing)
    if duration_seconds is not None:
        name, prompt = _split_head(after_duration)
        valid = bool(name and prompt and len(name) <= _WORK_NAME_MAX_CHARS)
        return ConversationControlCommand(
            "audit",
            value=prompt,
            operation="start",
            name=name,
            duration_seconds=duration_seconds,
            valid=valid,
            usage=(
                f"Audit 名称不能超过 {_WORK_NAME_MAX_CHARS} 个字符。"
                if len(name) > _WORK_NAME_MAX_CHARS
                else usage
            ),
        )

    name = first.strip()
    action, prompt = _split_head(remainder)
    lowered_action = action.lower()
    if separator and lowered_action in {"status", "clear", "resume"} and not prompt.strip():
        return ConversationControlCommand(
            "audit",
            operation=lowered_action,
            name=name,
            valid=bool(name and len(name) <= _WORK_NAME_MAX_CHARS),
            usage=usage,
        )
    if separator and lowered_action == "prepare":
        prompt = prompt.strip()
        return ConversationTaskCommand(
            "audit_prepare",
            prompt=prompt,
            attributes={
                CONVERSATION_AUDIT_PREPARE_ATTR: True,
                CONVERSATION_WORK_KIND_ATTR: "audit",
                CONVERSATION_WORK_NAME_ATTR: name,
                CONVERSATION_CANCELLATION_SCOPE_ATTR: "foreground",
            },
            valid=bool(
                name
                and len(name) <= _WORK_NAME_MAX_CHARS
                and prompt
            ),
            usage=(
                f"Audit 名称不能超过 {_WORK_NAME_MAX_CHARS} 个字符。"
                if len(name) > _WORK_NAME_MAX_CHARS
                else usage
            ),
        )
    return ConversationControlCommand("audit", valid=False, usage=usage)


# LLM: 显式会话控制协议；解析与渲染不从普通正文获得权限，修改须同步CLI和Gateway运输。
# 函数用途: 从命令前缀读取时长参数，不解释普通任务正文。
def _duration_prefix(value: str) -> tuple[int | None, str]:
    match = re.match(r"^(\d+)\s*([dhm])(?:\s+|$)(.*)$", value, re.IGNORECASE | re.DOTALL)
    if match is None:
        return None, value
    seconds = int(match.group(1)) * _AUDIT_UNIT_SECONDS[match.group(2).lower()]
    return min(seconds, _AUDIT_WINDOW_MAX_SECONDS), str(match.group(3) or "").strip()


# LLM: 显式会话控制协议；解析与渲染不从普通正文获得权限，修改须同步CLI和Gateway运输。
# 函数用途: 把命令头与余下参数分开，供同一显式协议解析器使用。
def _split_head(value: str) -> tuple[str, str]:
    parts = str(value or "").strip().split(None, 1)
    return (parts[0], parts[1].strip() if len(parts) == 2 else "") if parts else ("", "")


# LLM: 状态及停止命令拒绝尾随正文，不能静默改变命令作用域。
# 函数用途:构造不接参数的控制命令；多余内容会返回明确用法。
def _argumentless_command(
    kind: Literal["status", "context", "stop"],
    trailing: object,
    usage: str,
) -> ConversationControlCommand:
    value = str(trailing or "").strip()
    return ConversationControlCommand(kind, valid=not value, usage=f"用法：{usage}")


# LLM: 详细输出设置的确认是确定性的控制面文案，不是模型生成的声明。
# 函数用途:根据当前档位和已解析命令生成系统设置回执，说明 IM 关闭详细过程仍保留最小存活展示。
def render_verbose_control(current_level: str, command: ConversationControlCommand) -> str:
    if not command.valid:
        return command.usage
    level = command.value or str(current_level or "off").strip().lower()
    if not command.value:
        labels = {"off": "关闭", "on": "开启", "full": "完整", "stream": "流式更新"}
        return f"当前详细过程模式：{labels.get(level, '关闭')}。"
    if level == "off":
        return "详细过程已关闭；IM 长工具默认保留极简状态与更新时间。"
    if level == "stream":
        return "流式过程已开启：同一条进度消息持续更新，完成后另发最终结果。"
    if level == "on":
        return "详细过程已开启：执行任务时会发送工具步骤摘要。"
    return "完整过程已开启：除工具步骤摘要外，还会发送经过脱敏和长度限制的工具结果。"


# LLM: 中断登记键在本地与Gateway执行链中必须一致稳定。
# 函数用途:为一轮主任务生成进程内协作中断登记名。
def conversation_request_interrupt_name(request_id: object) -> str:
    return f"conversation-request:{str(request_id or '').strip()}"


# LLM: 会话间派活片的可中断名必须与前台请求的 `conversation-request:{id}` **不可能撞名**：
#   前缀带独立的 session-task 标记，名字只由**这条派活片**注册（按认领时写下的会话任务绑定）。
#   停止控制沿"会话任务 → 绑定的 request → 这个名字"去找；它不碰 task_id 语义。
# 函数用途: 生成派活片专用的可中断名（与前台请求名不同空间）。
def session_task_interrupt_name(turn_id: object) -> str:
    return f"session-task-turn:{str(turn_id or '').strip()}"


# LLM: 手动压缩取消以已认证通道身份、会话及原始不透明客户端消息身份限定；摘要键只是进程内路由数据，不用于查用户或所有者。
# 该边界防止一个TUI指定另一用户的压缩工作者。
# 函数用途:为一条手动 Compact 控制操作生成不泄露用户标识的进程内中断登记名。
def conversation_compact_interrupt_name(
    user_id: object,
    channel: object,
    conversation_id: object,
    client_message_id: object,
) -> str:
    identity = json.dumps(
        {
            "user_id": str(user_id or "").strip(),
            "channel": str(channel or "").strip(),
            "conversation_id": str(conversation_id or "").strip(),
            "client_message_id": str(client_message_id or "").strip(),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return "conversation-compact:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]


# LLM: 状态仅渲染结构化运行事实；监控坏记录保留未知而不补零，guidance和历史正文不参与裁决。
#   preserve_host_paths 只由宿主按本次查看者的 S12 事实传入（已核实管理员私聊 + full-access），缺省按 basename 展示。
# 函数用途:把原任务状态、后台运行和不占执行资源的待输入整理成可读文本，不泄露内部命令、路径或秘密。
def render_conversation_task_status(status: ConversationTaskStatus, *, preserve_host_paths: bool = False) -> str:
    keep = preserve_host_paths is True
    labels = {
        "idle": "空闲",
        "queued": "排队中",
        "running": "运行中",
        "stopping": "正在停止",
    }
    lines = [f"状态：{labels.get(status.state, '空闲')}"]
    if status.user_role:
        lines.append(f"用户身份：{status.user_role}")
    if status.permission_mode:
        lines.append(f"执行权限：{status.permission_mode}")
    if status.task:
        lines.append(f"任务：{_short_text(status.task if keep else redact_host_absolute_paths(status.task), 160)}")
    if status.elapsed_seconds > 0:
        lines.append(f"已运行：{_duration_text(status.elapsed_seconds)}")
    if status.recent_progress:
        lines.append(f"最近进展：{status.recent_progress if keep else redact_host_absolute_paths(status.recent_progress)}")
    lines.append(_execution_status_text(status))
    if status.queued_count:
        lines.append(f"等待中的消息：{status.queued_count}")
    if status.background_roots:
        from ..gateway_parts.status_rendering import render_background_roots

        lines.extend(render_background_roots(status.background_roots, preserve_host_paths=keep))
    if status.monitors:
        facts = status.monitors
        lines.append(_monitor_status_text(facts))
    if status.model_name:
        lines.append(f"模型：{status.model_name}")
    from ..gateway_parts.status_projection import render_session_model_usage
    lines.append(render_session_model_usage(status.model_usage))
    if status.model_timing:
        from ..gateway_parts.status_projection import render_model_timing

        lines.append(render_model_timing(status.model_timing))
    from .context_usage import public_context_usage

    usage = public_context_usage(status.context_usage)
    if usage:
        current, capacity = int(usage["current_tokens"]), int(usage["context_window_tokens"])
        percent = f"（{current / capacity:.1%}）" if capacity else ""
        estimate = "约 " if usage["estimated"] else ""
        lines.append(f"上下文：{estimate}{current:,} / {capacity:,} tokens{percent}")
        lines.append(f"压缩触发点：{int(usage['compact_trigger_tokens']):,} tokens")
    else:
        lines.append("上下文：当前占用未知（尚无本代调用快照）")
    if status.compact_generation is not None:
        lines.append(f"压缩次数：{status.compact_generation}")
    if status.verbose_level:
        lines.append(f"过程显示：{status.verbose_level}")
    if status.im_task_status:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        settings = status.im_task_status
        if settings.get("available") is False:
            lines.append("IM 后台任务：状态读取不可用")
        else:
            enabled = settings.get("route_mode", settings.get("delegation_enabled")) is True
            text = "开启" if enabled else "关闭"
            if enabled and 'route_mode' not in settings:
                expiry = datetime.fromtimestamp(float(settings["expires_at"]), ZoneInfo(str(settings["timezone"])))
                text += f"（到 {expiry.isoformat()}）"
            lines.append(f"主控路由：{text}（来源 {settings.get('route_source', 'legacy')}）")
            if "queued" in settings:
                lines.append(f"独立后台任务：排队 {settings['queued']}；运行/汇总 {settings['running']}；待输入 {settings.get('waiting_input', 0)}（等待不占执行资源）")
            if "subagent_running" in settings:
                root_limit, owner_limit = settings["root_subagent_limit"], settings["owner_subagent_limit"]
                lines.append(f"后台子代理：运行 {settings['subagent_running']}；等待/受阻 {settings.get('subagent_waiting', 0)}（待输入 {settings.get('subagent_waiting_input', 0)}）；每根上限 {root_limit or '不限'}；用户上限 {owner_limit or '不限'}")
    audits = [item for item in status.durable_work or () if item.kind == "audit"]
    goals = [item for item in status.durable_work or () if item.kind == "goal"]
    if audits:
        lines.append("Audit：")
        lines.extend(
            f"- {item.name}｜{_duration_text(item.elapsed_seconds)}｜{item.status}"
            for item in audits
        )
    if goals:
        lines.append("Goal：")
        lines.extend(
            f"- {item.name}｜{_duration_text(item.elapsed_seconds)}｜{item.status}"
            for item in goals
        )
    if status.quarantined_wakes:
        lines.append(f"已结案的后台唤醒：{status.quarantined_wakes} 条（反复失败、不再自动领取；管理员可用 /wakes 查看）")
    if _status_has_unknown_category(status):
        lines.append("部分详情尚未核验。")
    return "\n".join(lines)


# LLM: 子代理计数全部已知时逐字保持原文；只读视图证明不了的计数为 None，只写已知部分并标“未核验”，不补 0。
# 函数用途: 生成 /status 的执行情况行。
def _execution_status_text(status: ConversationTaskStatus) -> str:
    main = f"执行情况：主代理 {'1' if status.state in {'running', 'stopping'} else '0'}；"
    counts = (status.subagent_total, status.subagent_running, status.subagent_done, status.subagent_failed)
    if None not in counts:
        return (main + f"子代理 {status.subagent_total}（运行 {status.subagent_running}，"
                f"完成 {status.subagent_done}，异常 {status.subagent_failed}"
                + _subagent_label_breakdown(status.subagent_other_labels) + "）")
    if status.subagent_running is None:
        return main + "子代理 未核验"
    return main + f"子代理 运行 {status.subagent_running}（总数、完成、异常未核验）"


# LLM: 页脚只由数据决定：任一可显示类别为 None（只读视图证明不了）才算部分详情；TUI 全量路径没有 None，原文逐字不变。
# 函数用途: 判断任务状态里是否有未核验的展示类别。
def _status_has_unknown_category(status: ConversationTaskStatus) -> bool:
    return any(value is None for value in (
        status.queued_count, status.subagent_total, status.subagent_running, status.subagent_done,
        status.subagent_failed, status.model_name, status.im_task_status, status.durable_work, status.monitors,
    ))


# LLM: 只拼接 Gateway 已按 runner_display_projection 算好的标签与计数，不读状态码、不另写失败类型映射；没有细分时返回空串，
#   /status 原文逐字不变。
# 函数用途: 把“异常”子代理的标签细分拼成“：宿主停机中断 1，失败 1”这样的短语。
def _subagent_label_breakdown(labels: tuple[tuple[str, int], ...]) -> str:
    parts = [f"{label} {count}" for label, count in labels if label and count > 0]
    return "：" + "，".join(parts) if parts else ""


# LLM: 时长是确定性的状态事实，不是模型生成的文案。
# 函数用途:把秒数压成紧凑的中文时长。
def _duration_text(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}小时{minutes}分{secs}秒"
    if minutes:
        return f"{minutes}分{secs}秒"
    return f"{secs}秒"


# LLM: 面向用户的状态在跨IM边界前必须限制不可信任务正文的长度。
# 函数用途:压平换行并限制状态里的任务摘要长度。
def _short_text(value: object, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: max(0, limit - 1)] + "…"


# LLM: 从原主解析器搬出互斥的前置命令，不改其参数或有效性语义；不读写会话状态，身份授权仍归执行端。
# 函数用途: 解析帮助、个人存储和会话目录等短命令，保持主解析器在尺寸预算内。
def _catalog_front_command(name, trailing):
    if name == "help":
        topic = str(trailing or "").strip().lstrip("/")
        return ConversationControlCommand("help", value=topic, valid=not any(ch.isspace() for ch in topic),
                                          usage="用法：/help 或 /help <命令>。")
    if name == "delegate":
        value = str(trailing or "status").strip()
        return ConversationControlCommand("delegate", value=value, valid=value in {"enable", "disable", "status"},
                                          usage="用法：/delegate enable、disable 或 status（IM，当天有效）。")
    if name in {"schedule", "group"}:
        return ConversationControlCommand(name, value=str(trailing or "").strip())
    if name in {"memory", "agents"}:
        return _personal_storage_command(name, trailing)
    value = str(trailing or '').strip()
    operation = value.partition(' ')[0] or 'threads'
    return ConversationControlCommand('sessions', value=value, operation=operation,
        valid=operation in {'threads', 'control'},
        usage='用法：/sessions threads 或 /sessions control <thread_id> <原控制命令>。')


# LLM: shlex保留显式空参数并拒绝；消息ID只存value，presence另行记录供领域层复核，不做目录访问或写入。
# 函数用途: 解析目录和分叉，区分省略截止点与显式空ID，错误不进入模型任务。
def _workspace_control_command(raw: str) -> ConversationControlCommand | None:
    match = re.fullmatch(r"/(dir|fork)(?:\s+(.*))?", raw, flags=re.IGNORECASE | re.DOTALL)
    if match is None:
        return None
    kind, trailing = match.group(1).lower(), match.group(2) or ""
    usage = "用法：/dir [目录]" if kind == "dir" else "用法：/fork [--at 序号|消息ID] [--title 标题]"
    try:
        parts = shlex.split(trailing)
        if kind == "dir":
            # 未加引号的含空格目录仍按一个完整目录解释；引号错误则由shlex拒绝。
            value = parts[0] if len(parts) == 1 else trailing.strip()
            return ConversationControlCommand("dir", value=value,
                operation="switch" if value else "show", usage=usage)
        title = ""
        if "--title" in parts:
            index = parts.index("--title")
            if index != len(parts) - 2:
                raise ValueError("标题需要一个参数且位于末尾")
            title = parts[index + 1]
            parts = parts[:index]
        fork_at = 0
        if parts[:1] == ["--at"]:
            # 序号只按 ASCII 正整数接受，且不能与消息ID同时给出。
            if len(parts) != 2 or re.fullmatch(r"[1-9][0-9]{0,8}", parts[1]) is None:
                raise ValueError("序号必须是唯一的正整数")
            fork_at, parts = int(parts[1]), []
        if parts[:1] == ['--from-message']:
            parts = parts[1:]
            if not parts:
                raise ValueError('缺少消息ID')
        if len(parts) > 1 or any(part.startswith("--") for part in parts):
            raise ValueError("分叉只接受一个消息ID")
        if parts and not parts[0].strip():
            raise ValueError('FORK_MESSAGE_NOT_FOUND')
        return ConversationControlCommand("fork", value=parts[0] if parts else "", name=title,
            operation="fork", usage=usage, message_id_explicit=bool(parts), fork_at=fork_at)
    except ValueError:
        return ConversationControlCommand(kind, valid=False, usage=usage, message_id_explicit=kind == 'fork')


# 只把尾部参数交给专门解析函数的命令；名字互不重复，查表与原 if 链等价。新增这类命令时加在这里。
_TRAILING_PARSERS: dict[str, Callable[[object], ConversationControlCommand | ConversationTaskCommand]] = {
    "users": _users_command,
    "goal": _goal_command,
    "recover": _recover_command,
    "endtask": _endtask_command,
    "wakes": _wakes_command,
    "model": _model_command,
    "admin": _admin_command,
    "skills": _skills_command,
    "settings": _settings_command,
}


__all__ = [
    "ConversationControlCommand",
    "ConversationControlResult",
    "ConversationTaskCommand",
    "ConversationTaskStatus",
    "NamedConversationWorkStatus",
    "control_command_carries_secret",
    "conversation_task_attributes",
    "conversation_compact_interrupt_name",
    "conversation_request_interrupt_name",
    "parse_conversation_control",
    "parse_conversation_command",
    "parse_conversation_task_command",
    "persisted_control_command_text",
    "render_conversation_task_status",
    "render_verbose_control",
]


# LLM: 监控计数只是状态投影，原读取错误不能变成零；规则未知仍保留已确认监控计数，不阻塞聊天或控制。
# 函数用途: 显示当前空间监控和规则计数，坏记录时明确未知并指向原查询入口。
def _monitor_status_text(facts):
    if (facts.get('unavailable') or facts.get('job_counts_known') is False
            or facts.get('load_error_codes') and 'job_counts_known' not in facts):
        return '监控：状态暂不可用'
    known = facts.get('run_counts_known', True)
    counts = [facts.get(key, 0) if known else '未知'
        for key in ('running_rules', 'queued_rules', 'waiting_rules')]
    return (f"监控：{facts['total']} 个（开启 {facts['active']}，停止 {facts['paused']}，已结束 {facts.get('completed',0)}）；"
        f"规则：执行 {counts[0]}，排队 {counts[1]}，等待 {counts[2]}；/schedule 查看")
