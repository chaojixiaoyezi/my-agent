# LLM: 后台工具策略是无副作用的结构化计算；初次展示折叠不撤销授权，owner/task 策略只收紧目录，不授予执行权限。
# 模块用途: 按唤醒事实和策略计算续跑可见工具，保持终端操作可续接；修改时联合后台运行、快照和工具回归。
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..subagents.role_templates import (
    DIRECT_CHILD_CONTROL_TOOLS,
    OWNER_TASK_TOOLS,
    SELF_DISCOVERY_TOOLS,
    SHELL_SESSION_TOOLS,
    active_model_subagent_tools,
)
from ..tooling.registry_auth import (
    CATALOG_ONLY_TOOL_GRANT,
    action_ceilings,
    intersect_tool_grants,
    normalize_tool_grants,
)
from ..tooling.versioned_input_decoder import (
    business_domain_actions,
    retired_tool_aliases,
)
from .models import SESSION_TASK_WAKE_REASON, SUBAGENT_LIFECYCLE_WAKE_REASONS

# 后台唤醒继续同一 Agent；本表提供默认目录，owner/task 策略在此基础上收紧。
_BACKGROUND_WORK_TOOLS = (
    *SELF_DISCOVERY_TOOLS,
    *OWNER_TASK_TOOLS,
    "read_artifact",
    "read_business_asset",
    "session_search",
    "apply_patch",
    "web_search",
    "web_fetch",
    "skill_search",
    "remember",
    "update_persona",
    "read_file",
    "list_files",
    "search_text",
    "write_file",
    "edit_file",
    *SHELL_SESSION_TOOLS,
    "watch_stream",
    "task_progress",
    # 原生资产执行与独立审核仍由各工具的 owner/scope/effect 门授权；后台目录不能漏掉它们。
    "scripts",
    "workflows",
    "manage_requirement_provenance",
    "resolve_capability_requests",
    "list_pending_requests",
    "cancel_subagents",
    # learnpack（用户 2026-10-06 定方案 A）：学外部 agent 时她常把写包文件派给子代理，子代理写完后的续跑要能打包、按开关安装或
    #   开待确认安装单。两个工具只注册给本机管理员；这里保留授权闭包，初次展示另按结构化唤醒选择，不强制前台直出。
    "package_build",
    "package_install",
)

DEFAULT_BACKGROUND_ALLOWED_TOOLS = (
    "send_guidance",
    "create_subagents",
    *_BACKGROUND_WORK_TOOLS,
)

# 后台主代理默认目录补上计划管理；不加入全局“始终直出”豁免集合，前台仍保持原按需加载。
_BACKGROUND_MANAGEMENT_TOOLS = ("schedule",)

# 发现已经由生产方持久化；上报轮沿既有工具表增加主动投递，仍受 owner/task 和通道路由收紧。
AUDIT_FINDING_ALLOWED_TOOLS = (
    *DEFAULT_BACKGROUND_ALLOWED_TOOLS,
    "send_message",
)

# 唤醒原因选择上下文标签，实际能力仍由 owner/task 策略收紧。
SCHEDULED_BACKGROUND_ALLOWED_TOOLS = DEFAULT_BACKGROUND_ALLOWED_TOOLS

# 会话间派活唤醒：目标会话要在这个回合里"接单、干活、回报"，所以除了通用后台工具，
#   还要能看到会话互通那组工具（与交互式入口共用同一套 owner/权限判定；这里只给候选目录）。
#   缺了这组工具，派活链就到不了第二层，链深守卫在真实链路上也永远不会触发。
SESSION_TASK_WAKE_ALLOWED_TOOLS = (
    *DEFAULT_BACKGROUND_ALLOWED_TOOLS,
    "create_session_task",
    "send_session_message",
    "get_session_task",
    "cancel_session_task",
    "list_owner_sessions",
    # 业务派活（tasks.assign/submit）也走 session_task 唤醒：后台代理/总控接单后可只读查看空间与团队、
    #   再分派或追问；tasks.submit 与身份生命周期仍不放入，避免总控自递归与后台改团队编制。
    "business_space",
    "business_execution",
    "business_space:spaces.get",
    "business_space:spaces.list",
    "business_space:spaces.capabilities.resolve",
    "business_space:spaces.usage.list",
    "business_space:spaces.packages.catalog",
    "business_execution:background_agents.list",
    "business_execution:background_agents.get",
    "business_execution:tasks.assign",
    "business_execution:tasks.follow_up",
    "business_execution:tasks.get",
    "business_execution:tasks.list",
    "business_execution:messages.list",
)

# 持续目标读写工具；线程任务存在 active goal 时随线程状态出现，不随唤醒原因切换。
_GOAL_REGIME_TOOLS = ("get_goal", "update_goal")

GOAL_BACKGROUND_ALLOWED_TOOLS = (
    *DEFAULT_BACKGROUND_ALLOWED_TOOLS,
    *_GOAL_REGIME_TOOLS,
)

# 根任务下已登记子代理（运行中或已结束）的结构化阶段；该阶段决定直属下级管理工具是否随线程状态出现。
SUBAGENT_WORK_PHASES = frozenset({"subagents_active", "subagents_terminal"})

# LLM: 直属下级管理面只在子代理角色合同里定义一次（DIRECT_CHILD_CONTROL_TOOLS）；这里只在原目录末尾按原顺序补缺，
#   原有工具顺序不变。补进来的只是候选目录，owner/task 策略、显式配置与退休过滤仍只做减法。
# 函数用途: 给子代理整合档和 goal 子代理档补齐创建、只读状态、插话、取消和权限答复这组直属管理工具。
def _with_direct_child_controls(tools: tuple[str, ...]) -> tuple[str, ...]:
    # 交接参与不再等同于派生权限；原整合轮的交接工具及其顺序仍须保留。
    return tuple(dict.fromkeys((*tools, *DIRECT_CHILD_CONTROL_TOOLS, "manage_handoff_board")))


# 子代理生命周期唤醒与 goal 子代理阶段都在管理直属下级，必须拿到完整一组管理工具（含只读的 list_agents）。
SUBAGENT_INTEGRATION_ALLOWED_TOOLS = _with_direct_child_controls(DEFAULT_BACKGROUND_ALLOWED_TOOLS)
GOAL_SUBAGENTS_ACTIVE_ALLOWED_TOOLS = _with_direct_child_controls(GOAL_BACKGROUND_ALLOWED_TOOLS)
GOAL_SUBAGENTS_TERMINAL_ALLOWED_TOOLS = GOAL_SUBAGENTS_ACTIVE_ALLOWED_TOOLS

# LLM: 仅保留给旧测试/调用方的授权候选并集；生产预载不得读取它，展示唯一入口为background_initially_presented_tools。
BACKGROUND_CONTINUATION_REQUIRED_TOOLS = frozenset({
    *DEFAULT_BACKGROUND_ALLOWED_TOOLS,
    *AUDIT_FINDING_ALLOWED_TOOLS,
    *SESSION_TASK_WAKE_ALLOWED_TOOLS,
    *GOAL_BACKGROUND_ALLOWED_TOOLS,
    *SUBAGENT_INTEGRATION_ALLOWED_TOOLS,
})

# 扩展目录处理方式。默认 profile 只能枚举核心工具，而插件/普通 MCP 代理是开放目录（名字随安装变化），
# 所以由后台运行构造方按注册表的结构化类型事实并入（inherit）；显式配置或任务 allowed_tools 是精确名单，
# 不并入（none）。这里只产出决策字段，不读注册表。
EXTENSION_TOOLS_INHERIT = "inherit"
EXTENSION_TOOLS_NONE = "none"

CONTROL_ACTION_DESCRIPTIONS = {
    "skill_search": "检索或读取当前轮已经授权的 Skill 正文。",
    "remember": "把当前 owner 的长期事实写入其隔离记忆。",
    "update_persona": "维护当前 owner 的 USER/AGENTS 人格约定；SOUL 仍需用户确认。",
    "send_guidance": "给正在运行的代理追加软提示。",
    "create_subagents": "创建并启动新的下级代理。",
    "read_file": "读取子代理产出的文件/产物,用于整合与验收。",
    "list_files": "查看子代理在工作区写了哪些产物。",
    "search_text": "在子代理产物里检索内容。",
    "write_file": "写最终交付物,或把子代理产物整合成成品。",
    "edit_file": "修订/整合已有交付文件。",
    "run_command": "运行 import/测试做交付前自检。",
    "process_session": "查询、有界等待或停止当前用户会话启动的后台命令。",
    "terminal_session": "在当前权限范围内启动、读取、输入或关闭交互终端。",
    "watch_stream": "读取有持久游标和覆盖账的数据源；Audit 模式按完整记录和 ack/source_ref 对账。",
    "task_progress": "更新任务清单进展。",
    "resolve_capability_requests": "批准或拒绝子代理的能力申请,让它能继续干。",
    "list_pending_requests": "只读查看直属子代理还有哪些能力申请在等父级处理。",
    "manage_handoff_board": "管理跨代理原生交接板（Handoff Board）项目生命周期与外部助手安全邮箱同步。",
    "manage_requirement_provenance": "管理与查询需求项、输入版本、单测范围、独立评审及最终验收溯源（ORCH-05）。",
    "cancel_subagents": "打断并结束一个不应继续运行的直属子代理；它不负责轮询、推动或验收。",
    "package_build": "把（子代理）写好的能力包或插件目录打成包，不安装；回执写现在装着的版本和提醒。",
    "package_install": "按自动装开关安装她打的包；开关关着只开待确认安装单，把回执里的确认行原样交给用户。",
    "list_agents": "只读查看直属子代理的当前状态和结果引用；不等待、不推进，子代理的变化仍由宿主唤醒送达。",
    "send_message": "向当前 owner 的已绑定通道发送一条模型撰写的消息；证据型后台事件必须原样携带其 evidence_refs。",
    "get_goal": "读取当前 /goal 持续目标及其权威状态。",
    "update_goal": "仅在持续目标真正完成或确实阻塞时写入 complete/blocked 终态。",
}


# LLM: 输入只来自宿主配置、持久目标和唤醒事实；调用方须在执行前解析投递能力，不能以自然语言扩大权限。
# 类用途: 显式收集后台一轮工具目录计算所需的信息，不读取文件或运行 Agent。
@dataclass(frozen=True)
class BackgroundToolPolicyRequest:
    """Facts used to choose the background main-agent control tool profile."""

    business_controller: bool = field(default=False, kw_only=True)
    reason: str = ""
    wake_signal: dict[str, Any] | None = None
    config: object | None = None
    owner_policy: object | None = None
    policy_snapshot: dict[str, Any] | None = None
    # These fields come only from the persisted goal/task/subagent records. They
    # never depend on model prose or natural-language intent classification.
    # 二者是线程状态（regime）：后台运行构造方对每个带任务的唤醒都采样同一组事实，目录按状态而非唤醒原因组成。
    active_goal: bool = False
    goal_subagent_phase: str = ""
    # Resolved before model execution. False means the current owner route has
    # no provider receipt path, so send_message must not appear in schemas,
    # tool search, or final execution. None preserves standalone policy probes.
    proactive_delivery_available: bool | None = None
    # 已冻结的运行期上界只做展示交集，None与显式空表不同，不替换后台授权策略。
    allowed_tools: tuple[str, ...] | None = None


# LLM: 决策只描述本次核心目录、限制来源和扩展目录处理方式（extension_tools）；allowed_tools 不含插件/MCP 名，
#   并入由 runtime 的后台 RunParams 构造方按注册表事实完成。工具执行器仍核对权限，结果不能充当额外授权或任务状态。
# 类用途: 保存可见工具、策略标签、剔除原因和是否并入扩展目录，供运行时与展示读取。
@dataclass(frozen=True)
class BackgroundToolPolicyDecision:
    """Final background tool list plus where each restriction came from."""

    allowed_tools: tuple[str, ...]
    profile: str
    sources: tuple[str, ...]
    removed_tools: tuple[str, ...] = ()
    extension_tools: str = EXTENSION_TOOLS_INHERIT

    # LLM: 展示投影保留版本、限制来源和扩展目录方式，必须与模型实际目录同源，不产生新的权威状态；v2 新增 extension_tools。
    # 函数用途: 把决策转换为可序列化数据，不写文件或修改原决策。
    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": "background-tool-policy.v2",
            "profile": self.profile,
            "allowed_tools": list(self.allowed_tools),
            "sources": list(self.sources),
            "removed_tools": list(self.removed_tools),
            "extension_tools": self.extension_tools,
        }


# LLM: 列表调用方复用唯一决策入口，不能在此另算权限；需同步后台 prompt 与执行目录回归。
# 函数用途: 从完整策略结果取得工具名称列表，供只需要目录的调用方使用。
def background_allowed_tools(
    config: object | None = None,
    request: BackgroundToolPolicyRequest | None = None,
) -> list[str]:
    return list(background_tool_policy_decision(config, request=request).allowed_tools)


CREDENTIAL_INPUT_PRELOAD_TOOLS: tuple[str, ...] = (
    "request_credentials",
    "run_command",
    "web_fetch",
)


def credential_wake_preload_tools(wake: object, *, reason: str = "") -> tuple[str, ...]:
    """仅当结构化唤醒为已验证 ready 凭据结算时返回三个目标预载工具。"""
    if not isinstance(wake, dict):
        return ()
    effective_reason = str(reason or wake.get("reason") or "").strip().lower()
    if effective_reason != "task_input_resolved":
        return ()
    metadata = wake.get("metadata")
    if (
        not isinstance(metadata, dict)
        or metadata.get("schema_version") != "task-input-event.v1"
        or metadata.get("input_provider") != "credential"
        or metadata.get("input_status") != "ready"
    ):
        return ()
    from .input_dependencies import _validated_credential_result

    cred = _validated_credential_result(metadata.get("credential_result"))
    refs = wake.get("evidence_refs")
    clean_refs = (
        {ref.strip() for ref in refs if isinstance(ref, str) and ref.strip()}
        if isinstance(refs, (list, tuple))
        else set()
    )
    if cred is None or (clean_refs and cred["credential_ref"] not in clean_refs):
        return ()
    return CREDENTIAL_INPUT_PRELOAD_TOOLS


# LLM: 初次展示取原授权闭包与显式运行上界交集；记忆/画像等重工具只按结构化唤醒预载，授权仍可按需发现，不解析正文。
#   goal 与直属下级管理工具已按线程状态并入授权闭包，允许即展示：同一线程状态下各类唤醒的原生工具表逐字相同，
#   状态变化（目标设立/结束、出现子代理）才增减这组工具。进度策略唤醒是宿主续跑片，不预载用户计划工具 schedule。
# 函数用途: 为后台首次模型请求选择所需工具，未展示的允许工具仍能按需发现。
def background_initially_presented_tools(request: BackgroundToolPolicyRequest) -> frozenset[str]:
    allowed_grants = background_allowed_tools(request=request)
    if request.allowed_tools is not None:
        allowed_grants = intersect_tool_grants(allowed_grants, list(request.allowed_tools))
    allowed = frozenset(item for item in allowed_grants if ":" not in item)
    if "tool_search" not in allowed or CATALOG_ONLY_TOOL_GRANT in allowed_grants:
        return allowed
    heavy = {"watch_stream", "schedule", "package_build", "package_install", "remember", "update_persona"}
    wake = request.wake_signal if isinstance(request.wake_signal, dict) else {}
    reason = str(request.reason or wake.get("reason") or "").strip().lower()
    raw_targets = [
        *tool_names(wake.get("tool_names")),
        *tool_names(wake.get("required_tools")),
        *tool_names(wake.get("tool_name")),
        *credential_wake_preload_tools(wake, reason=reason),
    ]
    targets = {item for item in normalize_tool_grants(raw_targets) if ":" not in item}
    if reason in heavy:
        targets.add(reason)
    if reason in {"audit_finding", "audit_continue", "audit_source"}:
        targets.add("watch_stream")
    if reason in SCHEDULED_WAKE_REASONS and reason not in PROGRESS_POLICY_WAKE_REASONS:
        targets.add("schedule")
    return (allowed - heavy) | (allowed & targets)


# LLM: 后台轮工具表必须先淘汰旧子代理控制面，再套 owner/task/delivery 减法；
# 存量配置不能把已注销工具重新带回模型 prompt。默认 profile 才并入扩展目录（extension_tools=inherit）；
# 显式配置或任务 allowed_tools 是精确名单，标 none。改动时同步 runtime._background_run_allowed_tools 与扩展目录回归。
#   默认 profile 由唤醒原因给出事件目录，再按线程状态（active goal、根任务下的子代理）补齐同一组状态工具。
# 函数用途: 根据唤醒类型、线程状态和结构化策略计算后台主代理本轮可见的核心工具，并给出是否并入插件/MCP 工具。
def background_tool_policy_decision(
    config: object | None = None,
    request: BackgroundToolPolicyRequest | None = None,
) -> BackgroundToolPolicyDecision:
    if request is None:
        request = BackgroundToolPolicyRequest(config=config)
    wake_meta = (request.wake_signal.get("metadata") or {}) if isinstance(request.wake_signal, dict) else {}
    policy_meta = request.policy_snapshot if isinstance(request.policy_snapshot, dict) else {}
    if (
        wake_meta.get("tool_policy") == "none"
        or wake_meta.get("plugin_origin")
        or policy_meta.get("tool_policy") == "none"
        or policy_meta.get("plugin_origin")
    ):
        return BackgroundToolPolicyDecision(
            allowed_tools=(),
            profile="plugin_goal_zero_tools",
            sources=("plugin_origin:tool_policy=none",),
            removed_tools=(),
            extension_tools=EXTENSION_TOOLS_NONE,
        )
    config = request.config if request.config is not None else config
    configured = tool_names(getattr(config, "background_main_agent_allowed_tools", None))
    if configured:
        tools = configured
        profile = "configured"
        sources = ["agent_config.background_main_agent_allowed_tools"]
    else:
        profile, default_tools = _default_profile_for_request(request)
        default_tools, regime_sources = _with_thread_regime_tools(default_tools, request)
        tools = list(dict.fromkeys((*default_tools, *_BACKGROUND_MANAGEMENT_TOOLS)))
        sources = [f"default_profile:{profile}", *regime_sources]
    tools = active_model_subagent_tools(tools)
    tools, removed = _apply_policy_limits(tools, request)
    if removed:
        sources.append("owner_or_task_policy")
    if request.proactive_delivery_available is False and "send_message" in tools:
        tools = [tool for tool in tools if tool != "send_message"]
        removed = [*removed, "send_message"]
        sources.append("delivery_route_capability")
    explicit_catalog = bool(configured) or bool(_task_allowed_tools(request))
    return BackgroundToolPolicyDecision(
        allowed_tools=tuple(tools),
        profile=profile,
        sources=tuple(sources),
        removed_tools=tuple(removed),
        extension_tools=EXTENSION_TOOLS_NONE if explicit_catalog else EXTENSION_TOOLS_INHERIT,
    )


# LLM: 中文描述仅作模型上下文，不参与机器授权；可见名称必须来自同一轮结构化决策。
# 函数用途: 给后台提示词生成已允许工具的用途说明，不加载工具或执行动作。
def background_control_action_lines(
    config: object | None = None,
    request: BackgroundToolPolicyRequest | None = None,
) -> list[str]:
    lines: list[str] = []
    for name in background_allowed_tools(config, request=request):
        description = CONTROL_ACTION_DESCRIPTIONS.get(name)
        if description:
            lines.append(f"- {name}: {description}")
    return lines


# LLM: 这里只解析显式配置中的名称列表，不从自然语言推断工具；保持既有字符串和序列配置格式。
# 函数用途: 去除空名称并按原顺序去重，供任务和 owner 策略合并使用。
def tool_names(value: object) -> list[str]:
    if isinstance(value, str):
        raw_items = value.split(",")
    elif isinstance(value, (list, tuple)):
        raw_items = value
    else:
        return []
    return list(dict.fromkeys(str(item).strip() for item in raw_items if str(item).strip()))


# LLM: 默认 profile 仅由持久 Goal 与宿主 wake reason 选择；标签不强制工作流，需联合各类唤醒回归。
#   线程状态工具不在这里按原因切换，由 _with_thread_regime_tools 统一补齐。
# 函数用途: 选择本轮默认工具目录和可解释标签，显式配置由上层入口优先处理。
def _default_profile_for_request(
    request: BackgroundToolPolicyRequest,
) -> tuple[str, tuple[str, ...]]:
    # Structured state selects context/profile labels, not a required workflow.
    reason = str(request.reason or "").strip().lower()
    if request.active_goal and (
        reason == "thread_goal_continue" or reason in SUBAGENT_LIFECYCLE_WAKE_REASONS
    ):
        if request.goal_subagent_phase == "subagents_active":
            return "thread_goal_subagents_active", GOAL_SUBAGENTS_ACTIVE_ALLOWED_TOOLS
        if request.goal_subagent_phase == "subagents_terminal":
            return "thread_goal_subagents_terminal", GOAL_SUBAGENTS_TERMINAL_ALLOWED_TOOLS
    if reason == "thread_goal_continue":
        return "thread_goal", GOAL_BACKGROUND_ALLOWED_TOOLS
    if reason == "audit_finding":
        return "audit_finding", AUDIT_FINDING_ALLOWED_TOOLS
    if _is_subagent_lifecycle_wake(request):
        return "subagent_integration", SUBAGENT_INTEGRATION_ALLOWED_TOOLS
    # 会话间派活：目标会话要接单、干活、回报，必须拿到会话互通那组工具。
    if _is_session_task_wake(request):
        return "session_task", (*SESSION_TASK_WAKE_ALLOWED_TOOLS,
            *(("business_execution:background_agents.create",) if request.business_controller else ()))
    if _is_urgent_wake(request):
        return "urgent", DEFAULT_BACKGROUND_ALLOWED_TOOLS
    if _is_scheduled_progress(request):
        return "scheduled_progress", SCHEDULED_BACKGROUND_ALLOWED_TOOLS
    return "default", DEFAULT_BACKGROUND_ALLOWED_TOOLS


# LLM: 线程状态只读持久 Goal 与子代理阶段两项结构化事实，同一状态下任何唤醒原因得到同一组附加工具；只在原目录末尾按原顺序
#   补缺，原 profile 已含的工具不重复也不改来源。补进来的仍是候选目录，owner/task 策略、显式配置与退休过滤之后照旧只做减法。
# 函数用途: 按线程是否有 active goal、根任务下是否已有子代理，补齐 goal 读写与直属下级管理工具，并返回实际补入的状态来源。
def _with_thread_regime_tools(
    tools: tuple[str, ...],
    request: BackgroundToolPolicyRequest,
) -> tuple[tuple[str, ...], list[str]]:
    sources: list[str] = []
    result = tuple(tools)
    if request.active_goal:
        extended = tuple(dict.fromkeys((*result, *_GOAL_REGIME_TOOLS)))
        if extended != result:
            sources.append("thread_state:active_goal")
            result = extended
    if request.goal_subagent_phase in SUBAGENT_WORK_PHASES:
        extended = _with_direct_child_controls(result)
        if extended != result:
            sources.append("thread_state:subagent_work")
            result = extended
    return result, sources


def _subtract_disabled_grants(
    grants: list[str],
    raw_disabled: list[str],
) -> list[str]:
    if not grants or not raw_disabled:
        return list(grants)
    aliases = retired_tool_aliases()
    domain_actions = business_domain_actions()
    disabled_bare: set[str] = set()
    disabled_actions: dict[str, set[str]] = {}
    for entry in raw_disabled:
        if entry in aliases:
            target, act = aliases[entry]
            disabled_actions.setdefault(target, set()).add(act)
        elif entry == "list_tools":
            disabled_actions.setdefault("tool_search", set()).add("catalog")
        elif ":" in entry:
            tool, sep, act = entry.partition(":")
            if sep and tool and act and ":" not in act:
                disabled_actions.setdefault(tool, set()).add(act)
        else:
            disabled_bare.add(entry)

    bare_list = [item for item in grants if ":" not in item]
    ceilings = action_ceilings(grants)
    kept_bare: list[str] = []
    kept_tokens: list[str] = []
    for tool in bare_list:
        if tool in disabled_bare:
            continue
        blocked = disabled_actions.get(tool)
        current = ceilings.get(tool)
        if not blocked:
            kept_bare.append(tool)
            if current is not None:
                kept_tokens.extend(f"{tool}:{act}" for act in sorted(current))
            continue
        if current is not None:
            remaining = set(current) - blocked
            if not remaining:
                continue
            kept_bare.append(tool)
            kept_tokens.extend(f"{tool}:{act}" for act in sorted(remaining))
            continue
        full: tuple[str, ...] | None = domain_actions.get(tool)
        if full is None and tool == "tool_search":
            full = ("search", "catalog")
        if full is None:
            kept_bare.append(tool)
            continue
        remaining = set(full) - blocked
        if not remaining:
            continue
        kept_bare.append(tool)
        if len(remaining) < len(full):
            kept_tokens.extend(f"{tool}:{act}" for act in sorted(remaining))
    return [*kept_bare, *kept_tokens]


# LLM: 任务允许列表与 owner/task 禁用项只能收紧候选目录，不能加入新能力；保持原顺序与限制投影。
# 函数用途: 计算结构化策略过滤后的工具及剔除结果，不修改原配置。
def _apply_policy_limits(
    tools: list[str],
    request: BackgroundToolPolicyRequest,
) -> tuple[list[str], list[str]]:
    initial = normalize_tool_grants(tools)
    allowed = list(initial)
    task_policy = request.policy_snapshot if isinstance(request.policy_snapshot, dict) else {}
    task_allowed = _task_allowed_tools(request)
    if task_allowed:
        allowed = intersect_tool_grants(allowed, task_allowed)
    raw_disabled = [
        *_disabled_tools_from_owner(request.owner_policy),
        *tool_names(task_policy.get("disabled_tools")),
    ]
    filtered = _subtract_disabled_grants(allowed, raw_disabled)
    filtered_set = set(filtered)
    removed = [tool for tool in initial if tool not in filtered_set]
    return filtered, removed


# LLM: 任务白名单只来自持久 task policy_snapshot 的结构化字段；非空即视为精确名单，决策据此关闭扩展目录并入。
# 函数用途: 读出任务级显式允许工具列表，供目录收紧与扩展目录判定共用同一来源。
def _task_allowed_tools(request: BackgroundToolPolicyRequest) -> list[str]:
    task_policy = request.policy_snapshot if isinstance(request.policy_snapshot, dict) else {}
    return tool_names(task_policy.get("allowed_tools"))


# LLM: owner policy 由调用方提前读取；缺省表示没有额外禁用项，不表示 Full Access 或越权许可。
# 函数用途: 取得并规范化 owner 的工具禁用列表，不再次访问持久配置。
def _disabled_tools_from_owner(owner_policy: object | None) -> list[str]:
    return tool_names(getattr(owner_policy, "disabled_tools", ()))


# LLM: 紧急程度只读取宿主 wake 字段和规范原因码，不解析用户或模型正文；需同步观察路由测试。
# 函数用途: 判断当前结构化唤醒是否使用紧急策略标签。
def _is_urgent_wake(request: BackgroundToolPolicyRequest) -> bool:
    wake = request.wake_signal if isinstance(request.wake_signal, dict) else {}
    urgency = str(wake.get("urgency") or "").strip().lower()
    reason = str(request.reason or wake.get("reason") or "").strip().lower()
    # 紧急标签来自宿主结构化事件，仅选择策略标签，不增加或取消 owner 权限。
    return urgency == "urgent" or reason in {
        "urgent_wake_signal",
        "wake_signal",
        "observation_requires_main_agent",
    }


# 定时类唤醒 reason 的权威名单:工具策略(_is_scheduled_progress)与提示词分支
#   (background_prompt → _scheduled_continuation_prompt)共用,防两处漂移。
SCHEDULED_WAKE_REASONS = frozenset(
    {"scheduled_progress_report", "progress_policy_due", "due_progress_policy", "scheduled_job_due", "scheduled_task_due"}
)
# 其中由宿主进度策略产生的续跑片（_progress_policy_wake_payload）；它们不是用户计划到点，用户计划工具 schedule 不随之预载。
PROGRESS_POLICY_WAKE_REASONS = frozenset({"scheduled_progress_report", "progress_policy_due", "due_progress_policy"})


# LLM: 定时唤醒原因与运行时提示选择共用同一常量，不创建独立的调度身份或续跑入口。
# 函数用途: 判断本轮是否属于已有定时进度唤醒。
def _is_scheduled_progress(request: BackgroundToolPolicyRequest) -> bool:
    return str(request.reason or "").strip().lower() in SCHEDULED_WAKE_REASONS


# LLM: 会话间派活原因来自派活工具写进唤醒信封的结构化 reason，不是报告文字；供目录策略选择使用。
# 函数用途: 判断本轮是否由会话间派活唤醒。
def _is_session_task_wake(request: BackgroundToolPolicyRequest) -> bool:
    wake = request.wake_signal if isinstance(request.wake_signal, dict) else {}
    reason = str(request.reason or wake.get("reason") or "").strip().lower()
    return reason == SESSION_TASK_WAKE_REASON


# LLM: 子代理→主代理的"生命周期"推送:完成/卡住/失败(subagent_runner_finished)、申请能力
# (subagent_capability_request_open)、能力获批可续跑(subagent_capability_granted)。
# 这些唤醒叫回主代理是为了真整合收口/批能力,所以要给整合工具集(见 SUBAGENT_INTEGRATION_ALLOWED_TOOLS)。
# LLM: 子代理生命周期原因来自既有模型合同，不能用报告文字推断结束、失败或能力变更。
# 函数用途: 判断本轮是否由子代理结构化事件唤醒，供目录策略选择使用。
def _is_subagent_lifecycle_wake(request: BackgroundToolPolicyRequest) -> bool:
    wake = request.wake_signal if isinstance(request.wake_signal, dict) else {}
    reason = str(request.reason or wake.get("reason") or "").strip().lower()
    return reason in SUBAGENT_LIFECYCLE_WAKE_REASONS
