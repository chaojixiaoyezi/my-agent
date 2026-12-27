
# LLM: MCP 客户端固定插件代次，托管启动失败未知不能消失；收发归 transport，联测原注册、关闭和旧代理拒绝。
# 模块用途: 组织普通及托管 MCP 的启动、发现、调用和重连，保留原资源清理事实，不用重连更换激活。
from __future__ import annotations

"""标准库实现的 MCP (Model Context Protocol) stdio 客户端。

这个文件让 my-agent 能连接外部 MCP server（社区现成的 GitHub/DB/Slack 等工具），
用 subprocess 起 server 子进程，按 JSON-RPC 2.0 over stdio（换行分隔的 JSON）收发消息，
完成 initialize 握手 → tools/list 发现工具 → tools/call 调用。

为什么不用官方 mcp SDK：标杆 长期助手 用官方 SDK（ClientSession/stdio_client），但本环境
没装该 SDK。MCP stdio 传输本质就是「子进程 + 按行收发 JSON-RPC」，标准库 subprocess 足矣，
零新增依赖。这里只实现 stdio tools 链路（同步、单连接、每请求总期限），不声称覆盖完整 MCP。

设计取舍（对齐严格约束）：
- 可选加法：没配 mcp_servers 就完全不起任何子进程（零开销）。
- 不破坏现有工具：MCP 工具动态注册成独立 BaseTool，名字加 ``mcp__<server>__<tool>`` 前缀防冲突。
- server 异常不崩主流程：server 起不来 / 握手超时 / 协议错 / 调用超时一律转成结构化错误，
  绝不向上抛裸异常打断主循环。
- 凭证不泄露：错误文本复用进程级统一脱敏边界（统一错误脱敏）；
  日志里 server env 的 secret 只打键名不打值。
- 进程生命周期：每条 transport 固定进程出生身份；stop() 永久撤销后按原进程树回执清理。

并发模型：每条 transport 使用自己的请求锁串行化，不代表 JSON-RPC 不能多路复用。
后台读线程按在途 ID 投递响应；tools/list_changed 推进目录代次，下一运行边界重新完整发现工具。
请求排队、写入和等待共享 deadline；超时取消通知不代表远端动作一定已经停止或回滚。
"""

import atexit
import hashlib
import json
import logging
import os
import queue
import random
import re
import subprocess
import threading
import time
import weakref
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import Context
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from ..common.log_redaction import redact_sensitive_output_text
from ..common.process_spawn import spawn_popen
from ..common.subprocess_admission import SUBPROCESS_LATE_EXIT_POLL_SECONDS
from .background_process_launch import BackgroundLaunchError, _StartupAuthorityTimeout
from .mcp_declarations import MCPPublication, parse_tool_approvals, parse_tool_observations
from .mcp_protocol import MCPError, bounded_mcp_lock, require_mcp_wait
from .mcp_transport import (
    MCPCleanupReceipt,
    MCPTransport,
    is_temporary_managed_cleanup_error,
    native_mcp_cleanup_has_retry_target,
    terminate_native_mcp_process,
)
from .process_registry import (
    ProcessTerminationReceipt,
    _process_instance_terminated,
    serialize_cleanup_receipt,
)
from .process_session_cleanup import (
    ProcessSessionCleanup,
    ProcessSessionCleanupError,
    _extract_prior_obligations,
    _PriorCleanupObligations,
    stop_process_session,
)
from .process_session_records import MANAGED_PROCESS_SESSION_SCHEMAS, merge_process_record
from .process_session_store import ProcessSessionStore, process_session_store_root

if TYPE_CHECKING:
    from ..plugin_activation_ref import PluginActivationRef
    from ..plugin_observation import PluginToolObservation, PluginToolObservationRef
    from ..user_space.owner_resolver import OwnerHomeResult, OwnerIdentity

# my-agent 侧协商的 MCP 协议版本。2024-11-05 是稳定且被绝大多数 server 接受的版本；
# server 在 initialize 回包里必须返回已支持版本；未知版本不能按成功握手继续。
MCP_PROTOCOL_VERSION = "2024-11-05"
_SUPPORTED_PROTOCOL_VERSIONS = frozenset({"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"})

# MCP 初始化握手超时 30 秒：慢 server 也够用，又不让卡死拖住调用。
_DEFAULT_CONNECT_TIMEOUT_SECONDS = 30.0  # initialize 握手超时（秒）
# MCP 单次 tools/call 超时 60 秒：正常工具调用足够，防止失控 server 占住线程。
_DEFAULT_TOOL_TIMEOUT_SECONDS = 60.0     # 单次 tools/call 超时（秒）
# 仅限制独立 preview；完整 content 与 blocks 交给统一工具输出归档，不能在协议归一化阶段丢正文。
_DEFAULT_MAX_CONTENT_CHARS = 16 * 1024
# 读 server stdout 的单行字符上限（纯防 OOM 安全底线）。话痨/失控/被入侵的 server 吐一行超大 JSON
# 时，readline 会无上限读进内存；这里超限即丢弃该消息，绝不让一行把 agent 内存撑爆。
_DEFAULT_MAX_LINE_CHARS = 1024 * 1024

# 只放行给 stdio 子进程的安全基线环境变量（显式安全环境名单）：
# 不把父进程里的 API key/token 等敏感变量整盘漏给 MCP server 子进程。
_SAFE_ENV_KEYS = frozenset(
    {"PATH", "HOME", "USER", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "SHELL", "TMPDIR"}
)

# 全局 mcp_servers 条目的调用者身份凭据模式：off（缺省，环境与原行为一致）或 owner_readonly（只读解析绑定 owner 本人）。
HOST_IDENTITY_OWNER_READONLY = "owner_readonly"
_HOST_IDENTITY_MODES = frozenset({"off", HOST_IDENTITY_OWNER_READONLY})

# Issue #213：宿主给普通 mcp_servers 子进程注入的只读调用者身份变量名。值只取注册层冻结的规范 OwnerIdentity：
#   PROVIDER / KIND / ID 依次是 OwnerIdentity.provider / owner_kind / owner_id，三者合起来唯一确定 owner
#   （local+main+main、local+user+<uid>、feishu+user+<open_id>、feishu+group+<chat_id>）；
#   ROLE 仅规范 local/main 为 admin，其余为 user。配置 env 里的同名键一律剥离，模型参数、插件与用户配置都不能指定或覆盖。
HOST_OWNER_PROVIDER_ENV = "MY_AGENT_OWNER_PROVIDER"
HOST_OWNER_KIND_ENV = "MY_AGENT_OWNER_KIND"
HOST_OWNER_ID_ENV = "MY_AGENT_OWNER_ID"
HOST_CALLER_ROLE_ENV = "MY_AGENT_CALLER_ROLE"
HOST_OWNER_IDENTITY_ENV_NAMES = frozenset({
    HOST_OWNER_PROVIDER_ENV, HOST_OWNER_KIND_ENV, HOST_OWNER_ID_ENV, HOST_CALLER_ROLE_ENV,
})


def sanitize_credentials(text: str) -> str:
    """Compatibility name for the process-wide credential redactor."""

    return redact_sensitive_output_text(
        text,
        redacted_marker="[REDACTED]",
        redact_assignment_labels=True,
    )


# LLM: 默认继承先擦除宿主准确凭据来源；显式 env 属原受管 MCP/native 配置授权，仍按原合同单独叠加，不接受工具参数透传。
# 函数用途: 为 MCP 服务保留普通安全基线与明确授予的环境值，避免 XDG 等默认变量携带宿主密钥。
def build_safe_env(user_env: dict[str, str] | None, *, host_credential_env_names: frozenset[str] = frozenset()) -> dict[str, str]:
    """构造给 stdio 子进程的隔离环境：只继承安全基线变量 + 用户显式声明的变量。

    默认 **不** 把父进程整盘 os.environ 漏给 MCP server，
    只放行 PATH/HOME 等无害基线和 XDG_*，再叠加 server 配置里 env 段显式声明的变量
    （那些是用户有意传给该 server 的凭证，如 GITHUB_PERSONAL_ACCESS_TOKEN）。
    """
    env: dict[str, str] = {}
    for key, value in os.environ.items():
        if key in _SAFE_ENV_KEYS or key.startswith("XDG_"):
            env[key] = value
    from ._subprocess_env_scrub import scrub_subprocess_env

    env = scrub_subprocess_env(env, host_credential_env_names=host_credential_env_names)
    for key, value in (user_env or {}).items():
        env[str(key)] = str(value)
    return env


# LLM: 角色与 plugin_host.mcp_identity.live_owner_facts / auth.models.Role 同口径：仅规范 local/main 为 admin，
#   本地普通、飞书用户与飞书群一律 user；审计组成员是可随时变化的账号事实，不冻结进启动期环境。
#   只认 OwnerIdentity 精确类型，其它对象（含缺省 None）一律返回空（失败关闭，不猜身份）。
# 函数用途: 由宿主冻结的规范身份生成子进程只读身份变量。
def host_owner_identity_env(identity: object) -> dict[str, str]:
    from ..user_space.owner_resolver import OwnerIdentity

    if type(identity) is not OwnerIdentity:
        return {}
    return {
        HOST_OWNER_PROVIDER_ENV: identity.provider,
        HOST_OWNER_KIND_ENV: identity.owner_kind,
        HOST_OWNER_ID_ENV: identity.owner_id,
        HOST_CALLER_ROLE_ENV: "admin" if identity == OwnerIdentity.local_main() else "user",
    }


@dataclass
class MCPToolInfo:
    """一个从 server ``tools/list`` 发现的工具（name/description/inputSchema）。"""

    name: str
    description: str
    input_schema: dict[str, Any] = field(default_factory=dict)


# LLM: This config is the canonical per-server MCP declaration. Catalog placement only affects
# model exposure; host 环境上界只由创建期 DTO 携带，raw 映射不能改 effect/审批/身份或擦洗来源。
# 类用途: 保存一个 MCP 服务的启动、超时、展示分类和逐工具风险配置，供注册与断线重连复用。
@dataclass
class MCPServerConfig:
    """单个 stdio MCP server 的连接声明。

    ``command`` + ``args`` 起子进程；``env`` 是显式传给该 server 的额外环境变量
    （叠加在安全基线之上）；``timeout`` / ``connect_timeout`` 是按 server 的超时覆盖。
    """

    name: str
    command: str
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    timeout: float = _DEFAULT_TOOL_TIMEOUT_SECONDS
    connect_timeout: float = _DEFAULT_CONNECT_TIMEOUT_SECONDS
    cwd: str = ""
    max_content_chars: int = _DEFAULT_MAX_CONTENT_CHARS  # 工具结果喂模型的文本上限,超截断
    max_line_chars: int = _DEFAULT_MAX_LINE_CHARS        # 读 stdout 单行字符上限,超丢弃(防 OOM)
    # 默认 MCP 工具继续进入渐进披露；部署者可为必须首轮可见的受控服务声明独立目录分类。
    # 该字段只影响模型工具目录，不授予权限，也不改变 effect/approval。
    catalog_category: str = "mcp"
    # MCP server 是外部执行边界，工具真实 effect 未知时按最严 dangerous 处理。
    # 只有部署者显式配置的逐工具声明才可降低风险；server 自报 metadata 不具授权效力。
    default_effect: str = "dangerous"
    tool_effects: dict[str, str] = field(default_factory=dict)
    # 逐工具审批模式（部署者声明，只能等于或严于默认 dangerous：dangerous / mutating / always；never 配置非法）。
    # 未声明的工具沿用 ApprovalPolicy 默认的 dangerous；声明不授予权限，也不改变 effect。
    tool_approvals: dict[str, str] = field(default_factory=dict)
    # 逐工具观察声明（和插件 manifest v5 同形）：{tool: {"observation": {...}} | {"observation_ref": {...}}}。
    # observation 只能挂只读工具，observation_ref 的 param 必须是该工具 schema 里可选的 string 参数，发布前按发现到的工具核对。
    tool_observations: dict[str, PluginToolObservation | PluginToolObservationRef] = field(default_factory=dict)
    # 只由 Root config/Registry/插件宿主构造注入，from_mapping 不读取这个内部字段。
    host_credential_env_names: frozenset[str] = field(default_factory=frozenset, repr=False)
    # 部署者在全局 mcp_servers 条目显式写 owner_readonly 才发放调用者身份凭据；缺省 off，不注入宿主 API 地址与凭据
    #   （Issue #213 的四项只读身份变量与本项无关，普通条目一律按核实的 owner 注入）。
    host_identity_mode: str = "off"
    # 只由宿主 MCP 注册层按本 Agent 的规范 owner 注入；from_mapping 不读取，配置、插件与模型都不能指定。
    host_identity_owner: OwnerHomeResult | None = field(default=None, repr=False)
    runtime_owner_id: str = field(default="", repr=False)
    # 部署者可选的接入面策略：allowed_surfaces 为 None 表示不限制（旧行为）；声明后只有列出的接入面能看到或搜索该服务工具。
    # eager_surfaces 中的接入面首轮直出该服务工具。两者只收窄目录或改变展示时机，不授予权限，也不改变 effect/approval。
    allowed_surfaces: tuple[str, ...] | None = None
    eager_surfaces: tuple[str, ...] = ()
    # 部署者在宿主全局条目显式写布尔 true 才投影给本地受管普通账号（Issue #213）；缺省 false，管理员与飞书装配不变。
    shared_to_managed_users: bool = False
    # 只由宿主 MCP 注册层按本注册表的规范 owner 注入（Issue #213）；from_mapping 不读取，配置、插件与模型都不能指定。
    host_owner_identity: OwnerIdentity | None = field(default=None, repr=False)

    # LLM: Parse deployment-owned structure only. Reject malformed catalog categories instead of
    # silently changing whether a server's tools are direct or deferred.
    # 函数用途: 从配置映射构造 MCP 服务声明，并校验超时、展示分类和风险等级。
    @classmethod
    def from_mapping(cls, name: str, raw: object, *, default_timeout: float | None = None) -> MCPServerConfig:
        """从 config 的一条 ``mcp_servers.<name>`` 映射构造，做最小健壮性归一化。"""
        if not isinstance(raw, dict):
            raise MCPError(
                f"MCP server '{name}' 配置必须是映射，实际是 {type(raw).__name__}",
                code="MCP_CONFIG_INVALID",
            )
        command = str(raw.get("command") or "").strip()
        if not command:
            raise MCPError(
                f"MCP server '{name}' 缺少 command（stdio 传输必须指定要启动的 server 命令）",
                code="MCP_CONFIG_INVALID",
            )
        args_raw = raw.get("args") or []
        if not isinstance(args_raw, (list, tuple)):
            raise MCPError(f"MCP server '{name}' 的 args 必须是数组", code="MCP_CONFIG_INVALID")
        env_raw = raw.get("env") or {}
        if not isinstance(env_raw, dict):
            raise MCPError(f"MCP server '{name}' 的 env 必须是映射", code="MCP_CONFIG_INVALID")
        default_effect = _configured_effect(
            raw.get("default_effect", "dangerous"),
            server_name=name,
            field_name="default_effect",
        )
        tool_effects = _configured_tool_effects(raw.get("tool_effects"), server_name=name)
        tool_approvals = parse_tool_approvals(raw.get("tool_approvals"), server_name=name)
        tool_observations = parse_tool_observations(raw.get("tool_observations"), server_name=name)
        effective_default_timeout = (
            float(default_timeout)
            if default_timeout is not None and float(default_timeout) > 0
            else _DEFAULT_TOOL_TIMEOUT_SECONDS
        )
        env = {str(k): str(v) for k, v in env_raw.items()}
        allowed_surfaces, eager_surfaces = _configured_surface_policy(raw, server_name=name)
        return cls(
            name=name,
            command=command,
            args=[str(item) for item in args_raw],
            env=env,
            timeout=_coerce_timeout(raw.get("timeout"), effective_default_timeout),
            connect_timeout=_coerce_timeout(raw.get("connect_timeout"), _DEFAULT_CONNECT_TIMEOUT_SECONDS),
            cwd=str(raw.get("cwd") or "").strip(),
            max_content_chars=_coerce_positive_int(raw.get("max_content_chars"), _DEFAULT_MAX_CONTENT_CHARS),
            max_line_chars=_coerce_positive_int(raw.get("max_line_chars"), _DEFAULT_MAX_LINE_CHARS),
            catalog_category=_configured_catalog_category(
                raw.get("catalog_category", "mcp"),
                server_name=name,
            ),
            allowed_surfaces=allowed_surfaces,
            eager_surfaces=eager_surfaces,
            default_effect=default_effect,
            tool_effects=tool_effects,
            tool_approvals=tool_approvals,
            tool_observations=tool_observations,
            host_identity_mode=_configured_host_identity_mode(
                raw.get("host_identity_mode", "off"), server_name=name, env=env),
            shared_to_managed_users=_configured_shared_to_managed_users(
                raw.get("shared_to_managed_users", False), server_name=name),
        )

    def effect_for_tool(self, tool_name: str) -> str:
        """Return the administrator-declared effect for a discovered tool."""

        return self.tool_effects.get(tool_name, self.tool_effects.get("*", self.default_effect))

    # 函数用途: 返回部署者声明的审批模式；未声明沿用 ApprovalPolicy 默认的 dangerous（可用 "*" 兜底）。
    def approval_for_tool(self, tool_name: str) -> str:
        return self.tool_approvals.get(tool_name, self.tool_approvals.get("*", "dangerous"))


_VALID_MCP_EFFECTS = frozenset({"read_only", "mutating", "dangerous"})
_VALID_CATALOG_CATEGORY = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


# LLM: Catalog category is a presentation/retrieval identifier, not an authorization label.
# 函数用途: 校验 MCP 工具目录分类，避免拼写错误静默改变首轮工具可见性。
def _configured_catalog_category(value: object, *, server_name: str) -> str:
    category = str(value or "").strip().lower()
    if not _VALID_CATALOG_CATEGORY.fullmatch(category):
        raise MCPError(
            f"MCP server '{server_name}' 的 catalog_category 必须是 "
            "1-64 位小写字母开头的字母、数字或下划线",
            code="MCP_CONFIG_INVALID",
        )
    return category


# LLM: 接入面策略只能收窄目录或让已授权工具首轮直出；非法值整条服务按配置错误跳过（失败关闭），不降级成不限制。
# 函数用途: 校验 MCP 服务的 allowed_surfaces / eager_surfaces 配置。
def _configured_surface_policy(raw: dict, *, server_name: str) -> tuple[tuple[str, ...] | None, tuple[str, ...]]:
    from .mcp_surface import SurfaceIdentifierError, validated_surface_policy

    try:
        return validated_surface_policy(raw.get("allowed_surfaces"), raw.get("eager_surfaces"))
    except SurfaceIdentifierError as exc:
        raise MCPError(
            f"MCP server '{server_name}' 的接入面策略无效：{exc}。该服务未启动，请修正配置后重启 Gateway",
            code="MCP_CONFIG_INVALID",
        ) from None


# LLM: 安全边界字段严格解析：只接受缺省或精确字符串 off / owner_readonly，大小写、空白、布尔都拒绝，整条服务不启动。
#   开启时 env 不得自带宿主 API 地址或令牌，凭据只能由宿主逐子进程发放。
# 函数用途: 校验全局 MCP 条目的调用者身份凭据模式。
def _configured_host_identity_mode(value: object, *, server_name: str, env: dict[str, str]) -> str:
    if type(value) is not str or value not in _HOST_IDENTITY_MODES:
        raise MCPError(
            f"MCP server '{server_name}' 的 host_identity_mode 无效（实际类型 {type(value).__name__}）："
            "只接受带引号的字符串 \"off\" 或 \"owner_readonly\"（区分大小写，不接受布尔、空值或其它写法）。"
            "该服务未启动（not_started），请修正 desktop.yaml 的这一项后重启 Gateway",
            code="MCP_CONFIG_INVALID",
        )
    if value == HOST_IDENTITY_OWNER_READONLY:
        from ..plugin_host_api import HOST_API_TOKEN_ENV, HOST_API_URL_ENV

        if HOST_API_URL_ENV in env or HOST_API_TOKEN_ENV in env:
            raise MCPError(
                f"MCP server '{server_name}' 开启 host_identity_mode 时 env 不能自带 {HOST_API_URL_ENV} 或 "
                f"{HOST_API_TOKEN_ENV}；身份凭据只由宿主为每个子进程发放。该服务未启动，请删除这两项后重启 Gateway",
                code="MCP_CONFIG_INVALID",
            )
    return value


# LLM: 共享开关与 host_identity_mode 同口径严格解析：只接受缺省或布尔 true / false；字符串、数字、空值一律按配置错误，
#   整条服务不启动，不把拼写错误猜成共享或不共享。
# 函数用途: 校验全局 MCP 条目是否显式共享给本地受管普通账号。
def _configured_shared_to_managed_users(value: object, *, server_name: str) -> bool:
    if type(value) is not bool:
        raise MCPError(
            f"MCP server '{server_name}' 的 shared_to_managed_users 无效（实际类型 {type(value).__name__}）："
            "只接受布尔 true 或 false（不接受字符串、数字或空值）。"
            "该服务未启动（not_started），请修正 desktop.yaml 的这一项后重启 Gateway",
            code="MCP_CONFIG_INVALID",
        )
    return value


def _configured_effect(value: object, *, server_name: str, field_name: str) -> str:
    effect = str(value or "").strip().lower()
    if effect not in _VALID_MCP_EFFECTS:
        raise MCPError(
            f"MCP server '{server_name}' 的 {field_name} 必须是 "
            "read_only、mutating 或 dangerous",
            code="MCP_CONFIG_INVALID",
        )
    return effect


def _configured_tool_effects(value: object, *, server_name: str) -> dict[str, str]:
    if value in (None, ""):
        return {}
    if not isinstance(value, dict):
        raise MCPError(
            f"MCP server '{server_name}' 的 tool_effects 必须是映射",
            code="MCP_CONFIG_INVALID",
        )
    return {
        str(tool_name): _configured_effect(
            effect,
            server_name=server_name,
            field_name=f"tool_effects.{tool_name}",
        )
        for tool_name, effect in value.items()
        if str(tool_name).strip()
    }


def _coerce_timeout(value: object, default: float) -> float:
    """把 config 里可能是字符串/None 的超时值安全转成正浮点，非法回退默认。"""
    if value is None or value == "":
        return default
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    if result <= 0:
        return default
    return result


def _coerce_positive_int(value: object, default: int) -> int:
    """把 config 里可能是字符串/None 的字符上限安全转成正整数,非法/非正回退默认。"""
    try:
        result = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return result if result > 0 else default


# LLM: 本函数只是文本投影，原始 typed blocks 另行保留；未适配的模态不能假装已经看懂。
# 函数用途: 提取 MCP 文本及内嵌资源正文，其它模态显示类型提示。
def _render_content_block(block: object) -> str:
    """把一个 MCP content 块渲染成一行文本（非 dict / 未知类型返回空串）。"""
    if not isinstance(block, dict):
        return ""
    btype = block.get("type")
    if btype == "text":
        return str(block.get("text") or "")
    if btype in ("image", "audio"):
        return f"[{btype} content, mimeType={block.get('mimeType') or 'application/octet-stream'}]"
    if btype == "resource":
        res = block.get("resource")
        uri = res.get("uri") if isinstance(res, dict) else ""
        text = res.get("text") if isinstance(res, dict) else None
        return f"[resource {uri}]" + (f"\n{text}" if isinstance(text, str) else "")
    return ""


# LLM: 保留完整 canonical content 后才由 ToolExecutor 做预览/归档；协议错误不能归一化成空成功。
# 函数用途: 校验工具结果结构，保留 typed blocks 和全文，同时给出独立有界预览。
def _normalize_call_result(result: object, max_chars: int = _DEFAULT_MAX_CONTENT_CHARS) -> dict[str, Any]:
    if (not isinstance(result, dict) or not isinstance(result.get("content"), list)
            or not isinstance(result.get("isError", False), bool)
            or any(not isinstance(block, dict) or not isinstance(block.get("type"), str) for block in result["content"])):
        raise MCPError("MCP tools/call 返回无效的 CallToolResult", code="MCP_PROTOCOL_ERROR")
    parts = [text for block in result["content"] if (text := _render_content_block(block))]
    text = "\n".join(parts)
    normalized: dict[str, Any] = {
        "content": text,
        "content_blocks": result["content"],
        "preview": _truncate_content(text, max_chars),
        "isError": bool(result.get("isError")),
    }
    if result.get("structuredContent") is not None:
        normalized["structuredContent"] = result["structuredContent"]
    return normalized


# LLM: 仅创建可丢弃的展示预览，调用方必须同时保留 canonical content。
# 函数用途: 缩短单独的 MCP 预览字段，不修改完整结果。
def _truncate_content(content: str, max_chars: int) -> str:
    if max_chars <= 0 or len(content) <= max_chars:
        return content
    return content[:max_chars] + f"\n…[MCP 结果过长,已截断到 {max_chars} 字符]"


# LLM: 目录发现共享总 deadline；循环游标、重复名称和非法 schema 均拒绝发布，不降为空 schema。
# 函数用途: 遍历 tools/list 并校验完整工具表；网络调用仍由传入的唯一客户端请求入口负责。
def _discover_tools(request, timeout: float) -> list[MCPToolInfo]:
    tools: dict[str, MCPToolInfo] = {}
    deadline = time.monotonic() + timeout
    cursor = ""
    seen: set[str] = set()
    for _page in range(100):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise MCPError("MCP 工具发现超过总期限", code="MCP_TIMEOUT")
        result = request("tools/list", {"cursor": cursor} if cursor else {}, timeout=remaining)
        if not isinstance(result, dict) or not isinstance(result.get("tools"), list):
            raise MCPError("MCP tools/list 返回格式错误", code="MCP_PROTOCOL_ERROR")
        for item in result["tools"]:
            tool = _parse_tool_info(item)
            if tool.name in tools:
                raise MCPError("MCP 工具名称重复", code="MCP_PROTOCOL_ERROR")
            tools[tool.name] = tool
        cursor = result.get("nextCursor")
        if cursor is None:
            return list(tools.values())
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            raise MCPError("MCP tools/list 游标错误或循环", code="MCP_PROTOCOL_ERROR")
        seen.add(cursor)
    raise MCPError("MCP tools/list 超过分页安全上限", code="MCP_PROTOCOL_ERROR")


# LLM: 远端工具定义属于不可信协议输入；此处验证形状，不扩大其 effect/approval 权限。
# 函数用途: 将合法的 tools/list 条目转换为本地只读定义，错误条目保留协议失败语义。
def _parse_tool_info(item: object) -> MCPToolInfo:
    if not isinstance(item, dict):
        raise MCPError("MCP 工具定义不是对象", code="MCP_PROTOCOL_ERROR")
    name = item.get("name")
    schema = item.get("inputSchema")
    description = item.get("description", "")
    if not isinstance(name, str) or not name.strip() or not isinstance(schema, dict) or not isinstance(description, str):
        raise MCPError("MCP 工具名称、说明或 inputSchema 格式错误", code="MCP_PROTOCOL_ERROR")
    return MCPToolInfo(name=name, description=description, input_schema=schema)


_Publication = TypeVar("_Publication")

_LIVE_MCP_CLIENTS: weakref.WeakSet[MCPStdioClient] = weakref.WeakSet()
_PENDING_MCP_CLEANUP: set[MCPStdioClient] = set()
# H17D-08：与上面两份全宿主登记同步维护的按 runtime_owner_id 分桶索引；/status 只快照本 owner 的桶，空桶即删。
_LIVE_MCP_CLIENTS_BY_OWNER: dict[str, weakref.WeakSet[MCPStdioClient]] = {}
_PENDING_MCP_CLEANUP_BY_OWNER: dict[str, set[MCPStdioClient]] = {}
# 客户端未经确认清理就被回收时，GC 回调只调用可重入的 C SimpleQueue.put 记下 owner、不取锁；
#   之后持 _EXIT_HOOK_LOCK 的生命周期入口（/status 计数与客户端启动）再剪掉已无存活成员的桶，按 owner 的键不随回收累积。
_COLLECTED_MCP_OWNERS: queue.SimpleQueue[str] = queue.SimpleQueue()
_EXIT_HOOK_LOCK = threading.Lock()
_EXIT_HOOK_REGISTERED = False
_SHARED_SERVERS: dict[tuple, _SharedMCPServer] = {}
_SHARED_DRAINING = False
_MCP_REAPER_RUNNING = False
# H17D-06：回收线程启动失败后不早于该单调时刻再试（None 表示没有待退避的失败），线程耗尽时不让每个入口都重复尝试。
_MCP_REAPER_RETRY_AT: float | None = None


def _reset_mcp_lifecycle_after_fork() -> None:
    global _SHARED_SERVERS, _SHARED_DRAINING
    _SHARED_DRAINING = False
    _SHARED_SERVERS = {}
    global _LIVE_MCP_CLIENTS, _PENDING_MCP_CLEANUP, _EXIT_HOOK_LOCK, _MCP_REAPER_RUNNING
    global _LIVE_MCP_CLIENTS_BY_OWNER, _PENDING_MCP_CLEANUP_BY_OWNER, _COLLECTED_MCP_OWNERS, _MCP_REAPER_RETRY_AT
    _LIVE_MCP_CLIENTS = weakref.WeakSet()
    _PENDING_MCP_CLEANUP = set()
    _LIVE_MCP_CLIENTS_BY_OWNER = {}
    _PENDING_MCP_CLEANUP_BY_OWNER = {}
    _COLLECTED_MCP_OWNERS = queue.SimpleQueue()
    _EXIT_HOOK_LOCK = threading.Lock()
    _MCP_REAPER_RUNNING = False
    _MCP_REAPER_RETRY_AT = None


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_mcp_lifecycle_after_fork)


# LLM: 分桶键取首次登记时的 runtime_owner_id 并固定在客户端上，撤销登记不受之后配置对象替换影响；空 owner 不分桶（计数入口对空 owner 恒为 0）。
# 函数用途: 返回客户端在按 owner 索引里的固定键。
def _lifecycle_owner_key(client: MCPStdioClient) -> str:
    owner = getattr(client, "_lifecycle_owner", "")
    if not owner:
        owner = str(getattr(client.config, "runtime_owner_id", "") or "")
        client._lifecycle_owner = owner
    return owner


# 函数用途: GC 回调，只把 owner 放进无锁队列，GC 调用栈里绝不取 MCP 锁。
def _note_collected_mcp_owner(owner: str) -> None:
    _COLLECTED_MCP_OWNERS.put(owner)


# 函数用途: 判断弱引用桶里是否已没有存活客户端（已死但尚未移除的弱引用不算成员）。
def _live_bucket_empty(bucket: weakref.WeakSet[MCPStdioClient]) -> bool:
    for _client in bucket:
        return False
    return True


# LLM: 调用方持 _EXIT_HOOK_LOCK；只做集合与字典操作，不调用客户端方法或取客户端锁。终结器每个客户端只登记一次，不随重连增长。
#   每次启动先排空 GC 记下的 owner（摊销 O(1)），即使长期没有 /status，空桶与队列积压也不超过峰值存活客户端数。
# 函数用途: 登记已启动的客户端及其 owner 分桶。
def _track_live_client_locked(client: MCPStdioClient) -> None:
    _prune_collected_owner_buckets_locked()
    _LIVE_MCP_CLIENTS.add(client)
    owner = _lifecycle_owner_key(client)
    if not owner:
        return
    bucket = _LIVE_MCP_CLIENTS_BY_OWNER.get(owner)
    if bucket is None:
        bucket = _LIVE_MCP_CLIENTS_BY_OWNER[owner] = weakref.WeakSet()
    bucket.add(client)
    if getattr(client, "_owner_index_finalizer", None) is None:
        finalizer = weakref.finalize(client, _note_collected_mcp_owner, owner)
        finalizer.atexit = False
        client._owner_index_finalizer = finalizer


# 函数用途: 撤销已确认清理的客户端登记，空桶即删（调用方持 _EXIT_HOOK_LOCK）。
def _untrack_live_client_locked(client: MCPStdioClient) -> None:
    _LIVE_MCP_CLIENTS.discard(client)
    owner = getattr(client, "_lifecycle_owner", "")
    bucket = _LIVE_MCP_CLIENTS_BY_OWNER.get(owner) if owner else None
    if bucket is not None:
        bucket.discard(client)
        if _live_bucket_empty(bucket):
            del _LIVE_MCP_CLIENTS_BY_OWNER[owner]


# 函数用途: 把未确认退出的客户端交给后台回收并登记到其 owner 分桶（调用方持 _EXIT_HOOK_LOCK）。
def _add_pending_cleanup_locked(client: MCPStdioClient) -> None:
    _PENDING_MCP_CLEANUP.add(client)
    owner = _lifecycle_owner_key(client)
    if owner:
        _PENDING_MCP_CLEANUP_BY_OWNER.setdefault(owner, set()).add(client)


# 函数用途: 移出已回收或不再可重试的客户端，空桶即删（调用方持 _EXIT_HOOK_LOCK）。
def _discard_pending_cleanup_locked(client: MCPStdioClient) -> None:
    _PENDING_MCP_CLEANUP.discard(client)
    owner = getattr(client, "_lifecycle_owner", "")
    bucket = _PENDING_MCP_CLEANUP_BY_OWNER.get(owner) if owner else None
    if bucket is not None:
        bucket.discard(client)
        if not bucket:
            del _PENDING_MCP_CLEANUP_BY_OWNER[owner]


# LLM: 调用方持 _EXIT_HOOK_LOCK；只处理 GC 记下的 owner，每个回收事件摊销 O(1)，不扫描全部分桶。
# 函数用途: 剪掉成员已全部被回收的存活分桶。
def _prune_collected_owner_buckets_locked() -> None:
    while True:
        try:
            owner = _COLLECTED_MCP_OWNERS.get_nowait()
        except queue.Empty:
            return
        bucket = _LIVE_MCP_CLIENTS_BY_OWNER.get(owner)
        if bucket is not None and _live_bucket_empty(bucket):
            del _LIVE_MCP_CLIENTS_BY_OWNER[owner]


# LLM: 调用方持 _EXIT_HOOK_LOCK；只在有待回收客户端、没有回收线程且不在启动失败退避期内时认领唯一启动资格，进程内至多一个回收线程。
# 函数用途: 决定本入口是否负责（重新）启动后台回收线程。
def _claim_mcp_reaper_locked() -> bool:
    global _MCP_REAPER_RUNNING
    if _MCP_REAPER_RUNNING or not _PENDING_MCP_CLEANUP:
        return False
    if _MCP_REAPER_RETRY_AT is not None and time.monotonic() < _MCP_REAPER_RETRY_AT:
        return False
    _MCP_REAPER_RUNNING = True
    return True


# LLM: 只在锁外启动线程；启动失败（如线程数耗尽）交还启动资格并记退避时刻，待回收客户端原样留在登记里，
#   由之后 stop_owned_mcp_client / active_mcp_subprocess_count / 客户端 start 的惰性检查重试；不另起计时线程，也不在调用方原地 stop。
# 函数用途: 启动后台回收线程，失败时保留重试入口。
def _start_mcp_reaper() -> None:
    global _MCP_REAPER_RUNNING, _MCP_REAPER_RETRY_AT
    started = False
    try:
        reaper = threading.Thread(target=_reap_pending_mcp_clients, name="mcp-reaper", daemon=True)
        Context().run(reaper.start)
        started = True
    except RuntimeError as exc:
        logging.getLogger(__name__).warning("MCP_REAPER_START_FAILED: %s", type(exc).__name__)
    finally:
        if not started:
            with _EXIT_HOOK_LOCK:
                _MCP_REAPER_RUNNING = False
                _MCP_REAPER_RETRY_AT = time.monotonic() + SUBPROCESS_LATE_EXIT_POLL_SECONDS


# 函数用途: 在客户端生命周期入口做一次回收线程惰性重启检查，无待回收客户端时只是一次短锁。
def _ensure_mcp_reaper() -> None:
    with _EXIT_HOOK_LOCK:
        reaper = _claim_mcp_reaper_locked()
    if reaper:
        _start_mcp_reaper()


# LLM: H17D-08：锁内只取本 owner 两个分桶的快照（O(本 owner 客户端)），不复制全宿主登记；has_unreaped_process 在锁外逐个读。
#   同一次短锁顺带做回收线程的惰性重启检查（H17D-06），真正起线程在锁外。
def active_mcp_subprocess_count(owner_id: str) -> int:
    """统计本宿主当前 owner 已启动且尚未回收的 MCP 子进程。"""
    if not owner_id:
        return 0
    with _EXIT_HOOK_LOCK:
        _prune_collected_owner_buckets_locked()
        clients = set(_PENDING_MCP_CLEANUP_BY_OWNER.get(owner_id, ()))
        bucket = _LIVE_MCP_CLIENTS_BY_OWNER.get(owner_id)
        if bucket is not None:
            live = list(bucket)
            if live:
                clients.update(live)
            else:
                del _LIVE_MCP_CLIENTS_BY_OWNER[owner_id]
        reaper = _claim_mcp_reaper_locked()
    if reaper:
        _start_mcp_reaper()
    return sum(client.has_unreaped_process() for client in clients)


# LLM: 只在锁内快照弱引用，锁外逐个stop避免重入；退出收尾异常不能妨碍其余实例清理。
# 函数用途: 进程退出时停止仍被业务持有的MCP客户端，不靠atexit延长实例寿命。
def _stop_live_mcp_clients() -> None:
    with _EXIT_HOOK_LOCK:
        clients = set(_LIVE_MCP_CLIENTS) | _PENDING_MCP_CLEANUP
    for client in clients:
        try:
            client.stop()
        except Exception:
            pass


def stop_owned_mcp_client(client: MCPStdioClient) -> None:
    """永久撤销连接，若进程尚未确认退出则移交原客户端供后台继续回收。"""
    try:
        receipt = client.stop()
        if receipt is None or receipt.confirmed:
            return
        reason = ("authority_missing" if isinstance(receipt, ProcessSessionCleanup) and receipt.authority_missing
                  else getattr(receipt, "method", type(receipt).__name__))
    except Exception as exc:
        if not is_temporary_managed_cleanup_error(exc):
            logging.getLogger(__name__).warning("MCP_CLEANUP_UNCONFIRMED: %s", type(exc).__name__)
            return
        reason = type(exc).__name__
    logging.getLogger(__name__).warning("MCP_CLEANUP_UNCONFIRMED: %s", reason)
    if not isinstance(client, MCPStdioClient) or not client.cleanup_has_retry_target():
        return
    with _EXIT_HOOK_LOCK:
        _add_pending_cleanup_locked(client)
        reaper = _claim_mcp_reaper_locked()
    if reaper:
        _start_mcp_reaper()


def _reap_pending_mcp_clients() -> None:
    global _MCP_REAPER_RUNNING
    while True:
        with _EXIT_HOOK_LOCK:
            if not _PENDING_MCP_CLEANUP:
                _MCP_REAPER_RUNNING = False
                return
            clients = tuple(_PENDING_MCP_CLEANUP)
        for client in clients:
            try:
                if not client.stop().confirmed and client.cleanup_has_retry_target():
                    continue
            except Exception as exc:
                logging.getLogger(__name__).warning("MCP_CLEANUP_UNCONFIRMED: %s", type(exc).__name__)
                if is_temporary_managed_cleanup_error(exc) and client.cleanup_has_retry_target():
                    continue
            with _EXIT_HOOK_LOCK:
                _discard_pending_cleanup_locked(client)
        time.sleep(SUBPROCESS_LATE_EXIT_POLL_SECONDS * random.uniform(0.5, 1.5))


# LLM: 每次启动子进程各一份，撤销不可恢复；存活只看租约未撤销、客户端未永久关闭、本连接读端未EOF，不poll/wait子进程，
#   以免提前回收组长破坏原进程树清理。客户端未经stop即被回收时，终结器同样把令牌从原令牌表删除。
# 类用途: 把一枚MCP身份凭据绑定到发放它的客户端实例与子进程连接。
class _HostIdentityLease:
    # 函数用途: 弱引用发放凭据的客户端，连接与令牌在启动过程中补登记。
    def __init__(self, client: MCPStdioClient):
        self._client = weakref.ref(client)
        self.transport: MCPTransport | None = None
        self._revoked = False
        self._finalizer: weakref.finalize | None = None

    # 函数用途: 登记宿主发放的令牌，并让客户端被回收时自动撤销。
    def bind_token(self, client: MCPStdioClient, token: str) -> None:
        from ..plugin_host_api import revoke_identity_token

        self._finalizer = weakref.finalize(client, revoke_identity_token, token)

    # 函数用途: 判断凭据当前仍属于未关闭客户端的未断开子进程。
    def alive(self) -> bool:
        client = self._client()
        transport = self.transport
        return (not self._revoked and client is not None and not client.is_closed()
                and (transport is None or not transport.inbox.closed.is_set()))

    # 函数用途: 永久撤销凭据并立即从原令牌表删除，重复调用无副作用。
    def revoke(self) -> None:
        self._revoked = True
        finalizer = self._finalizer
        if finalizer is not None:
            finalizer()


# LLM: 客户端持有唯一当前连接和永久关闭状态；所有 IO 绑定固定 transport，永久关闭不能被运行边界恢复。
# 类用途: 管理 MCP 的启动、握手、临时重连和最终关闭，供注册层发布同连接的工具目录。
class MCPStdioClient:
    # LLM: activation 来自可信组合入口并永久固定；插件只能托管启动，未提供时保持普通 MCP 路径，构造不启动进程。
    # 函数用途: 保存服务声明、原激活及当前连接，防止旧客户端重连时换绑新代。
    def __init__(self, config: MCPServerConfig, *, activation: PluginActivationRef | None = None):
        self.config = config
        self._activation = activation
        self._transport: MCPTransport | None = None
        self._connect_lock = threading.RLock()
        self._state_lock = threading.RLock()
        self._closed = threading.Event()
        self._starting = False
        self._unclaimed_process: subprocess.Popen | None = None
        self._unclaimed_birth_token = ""
        self._unclaimed_receipt: ProcessTerminationReceipt | None = None
        self._pre_transport_cleanup_lock = threading.Lock()
        self._launch_failure: BackgroundLaunchError | ProcessSessionCleanupError | None = None
        self._launch_failure_process: subprocess.Popen | None = None
        self._launch_cleanup_receipt: ProcessSessionCleanup | None = None
        self._launch_cleanup_pending: tuple[dict[str, object], list[dict[str, Any]]] | None = None
        # 当前子进程的调用者身份凭据租约；只有宿主注册层绑定 owner 且部署者显式开启时才存在。
        self._identity_lease: _HostIdentityLease | None = None
        # 按 owner 生命周期索引的固定键与回收终结器；首次登记时填写，只由模块生命周期函数在 _EXIT_HOOK_LOCK 内读写。
        self._lifecycle_owner = ""
        self._owner_index_finalizer: weakref.finalize | None = None
        # 最近一次目录发布的结构化结果（published / rejected / unavailable），由注册层写，状态投影只读
        self.publication: MCPPublication | None = None

    # LLM: 永久关闭是本客户端终态，不由进程存活、目录缓存或后续重连覆盖。
    # 函数用途: 供注册层跳过已明确关闭的客户端。
    def is_closed(self) -> bool:
        return self._closed.is_set()

    # LLM: 可用性只读当前连接，不握手、不重启；进程退出不自动恢复旧快照。
    # 函数用途: 判断当前客户端是否有可用的已握手连接。
    def is_running(self) -> bool:
        with self._state_lock:
            return not self.is_closed() and self._transport is not None and self._transport.is_running()

    def has_unreaped_process(self) -> bool:
        with self._state_lock:
            transport = self._transport
            process = self._unclaimed_process if transport is None else transport.binding.process
            # 状态只读取 Popen 事实，不能借 poll 提前回收原进程组长。
            return process is not None and process.returncode is None

    def cleanup_has_retry_target(self) -> bool:
        with self._state_lock:
            transport, unclaimed, starting = self._transport, self._unclaimed_process, self._starting
            receipt = self._unclaimed_receipt
        if transport is not None:
            return transport.cleanup_has_retry_target()
        return starting or (unclaimed is not None and native_mcp_cleanup_has_retry_target(unclaimed, receipt))

    # LLM: 通知计数属于当前 transport，旧 reader 不可改变这里的新连接投影。
    # 函数用途: 告诉注册层是否需要重新读取当前服务的工具目录。
    @property
    def tools_changed(self) -> bool:
        with self._state_lock:
            return self._transport is not None and self._transport.inbox.tools_changed

    # LLM: 握手数据只从当前连接读取；返回副本，调用方不能改变连接的协议事实。
    # 函数用途: 展示当前服务声明的名称与版本。
    @property
    def server_info(self) -> dict[str, Any]:
        with self._state_lock:
            return dict(self._transport.server_info) if self._transport is not None else {}

    # LLM: 能力仅是协议声明，不授予权限；旧连接数据不复制到新连接。
    # 函数用途: 展示当前握手返回的能力列表。
    @property
    def capabilities(self) -> dict[str, Any]:
        with self._state_lock:
            return dict(self._transport.capabilities) if self._transport is not None else {}

    # LLM: 启动串行化但不持状态锁等待握手；退出钩子仅注册一次模块函数并弱追踪，stop撤销后候选不可发布。
    #   入口先在不持客户端锁时做一次回收线程惰性重启检查，之前启动失败而滞留的待回收客户端借此重试。
    # 函数用途: 启动一个服务并返回本次固定连接，失败只清理本次候选。
    def start(self) -> MCPTransport:
        global _EXIT_HOOK_REGISTERED
        _ensure_mcp_reaper()
        deadline = time.monotonic() + self.config.connect_timeout
        with bounded_mcp_lock(self._connect_lock, deadline, closed=self._closed):
            with self._state_lock:
                if self.is_closed():
                    raise MCPError("MCP 客户端已永久关闭", code="MCP_CONNECTION_CLOSED")
                if self._launch_failure is not None:
                    raise self._launch_failure
                if self.is_running():
                    assert self._transport is not None
                    return self._transport
                if self._transport is not None:
                    raise MCPError("MCP 旧连接已断开，须在运行边界重连", code="MCP_CONNECTION_CLOSED")
                if self._unclaimed_process is not None:
                    raise MCPError("MCP 启动进程清理尚未确认，须在运行边界重连", code="MCP_CLEANUP_UNKNOWN")
                self._starting = True
                with _EXIT_HOOK_LOCK:
                    _track_live_client_locked(self)
                    if not _EXIT_HOOK_REGISTERED:
                        atexit.register(_stop_live_mcp_clients)
                        _EXIT_HOOK_REGISTERED = True
            return self._start_transport()

    def _terminal_cleanup_observer(self) -> Callable[[MCPTransport], None] | None:
        return None

    # LLM: 插件只走原托管启动；两种进程都先擦洗 host 默认继承再叠加原 native env，来源不从 RPC 参数读取。
    #   普通 MCP 在擦洗与配置 env 之后先剥离同名保留身份键、再叠加注册层绑定的只读身份（Issue #213）；
    #   仅在显式开启身份模式且注册层绑定 owner 时，再叠加本子进程专属身份凭据；启动失败即撤销。
    # 函数用途: 启动固定来源的进程和读线程，完成握手并保留未知清理事实。
    def _start_transport(self) -> MCPTransport:
        transport = None
        managed = None
        lease = None
        process = None
        try:
            if self._activation is not None:
                from .mcp_managed_process import ManagedMCPProcess

                managed = ManagedMCPProcess.launch(
                    self._activation, argv=[self.config.command, *self.config.args], cwd=Path(self.config.cwd),
                    environment=build_safe_env(self.config.env, host_credential_env_names=self.config.host_credential_env_names), timeout=self.config.connect_timeout,
                )
                process = managed.hosted.process
            else:
                env = build_safe_env(self.config.env, host_credential_env_names=self.config.host_credential_env_names)
                self._apply_host_owner_identity(env)
                lease = self._issue_host_identity(env)
                process = spawn_popen(
                    [self.config.command, *self.config.args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, env=env, cwd=self.config.cwd or None,
                    text=True, encoding="utf-8", errors="replace", bufsize=1, start_new_session=True,
                )
            transport = MCPTransport(process, self.config.name, max_line_chars=self.config.max_line_chars,
                                     connect_timeout=self.config.connect_timeout, managed=managed,
                                     terminal_cleanup_observer=self._terminal_cleanup_observer())
            if lease is not None:
                lease.transport = transport
            with self._state_lock:
                self._transport = transport
                self._starting = False
                self._require_current(transport)
                transport.start_readers()
            self._handshake(transport)
            with self._state_lock:
                self._require_current(transport)
                transport.ready = True
            return transport
        except BaseException as exc:
            failure = exc
            if lease is not None:
                lease.revoke()
            try:
                if transport is not None:
                    transport.terminate(grace_seconds=0)
                elif managed is not None:
                    managed.close_unclaimed()
                elif process is not None:
                    with self._state_lock:
                        self._unclaimed_process = process
                    self._stop_unclaimed_process(process)
            except BaseException as cleanup_error:
                failure = cleanup_error
                raise
            finally:
                with self._state_lock:
                    self._starting = False
                    if transport is None and (isinstance(failure, ProcessSessionCleanupError)
                            or isinstance(failure, BackgroundLaunchError) and not failure.cleanup_confirmed):
                        self._launch_failure = failure
                        self._launch_failure_process = process
            if isinstance(exc, OSError):
                raise MCPError(f"MCP server '{self.config.name}' 启动失败：{exc}", code="MCP_SERVER_START_FAILED") from exc
            raise

    def _stop_unclaimed_process(
        self, process: subprocess.Popen, *, grace_seconds: float | None = None,
    ) -> ProcessTerminationReceipt:
        """回收尚未交付给 transport 的直系进程及其管道。"""
        with self._pre_transport_cleanup_lock:
            with self._state_lock:
                if self._unclaimed_process is not process:
                    return ProcessTerminationReceipt("already_reaped", True, process.returncode, 0)
                previous, birth = self._unclaimed_receipt, self._unclaimed_birth_token
            try:
                # 启动失败仍立即清理。根已回收后只重试原回执的确切后代，沿用正常 stop
                # 的宽限，避免把 TERM 退出中的瞬间当作第二次树快照的观察缺口。
                if previous is None or process.returncode is None:
                    grace_seconds = 0
                receipt, birth = terminate_native_mcp_process(
                    process, birth, previous, grace_seconds=3.0 if grace_seconds is None else grace_seconds,
                )
                with self._state_lock:
                    self._unclaimed_birth_token, self._unclaimed_receipt = birth, receipt
                    if receipt.confirmed:
                        self._unclaimed_process = None
                        self._unclaimed_birth_token = ""
                        self._unclaimed_receipt = None
                return receipt
            finally:
                for stream in (process.stdin, process.stdout, process.stderr):
                    if stream is not None and not stream.closed:
                        stream.close()

    # LLM: 只改普通 MCP 子进程环境：先剥离配置 env 带来的同名保留键（只记键名，不记值），再叠加注册层冻结的规范身份；
    #   未绑定身份时只剥离不注入（失败关闭，不猜 owner）。不改 argv、cwd、路径、网络或审批；插件托管启动不经过这里。
    # 函数用途: 把宿主核实的调用者只读身份写入本次子进程环境，配置不能覆盖。
    def _apply_host_owner_identity(self, env: dict[str, str]) -> None:
        dropped = sorted(name for name in HOST_OWNER_IDENTITY_ENV_NAMES if env.pop(name, None) is not None)
        if dropped:
            logging.getLogger(__name__).warning(
                "MCP server '%s' 的 env 自带宿主保留身份变量 %s，已忽略；调用者身份只由宿主按本 owner 注入",
                self.config.name, ", ".join(dropped))
        env.update(host_owner_identity_env(self.config.host_owner_identity))

    # LLM: 只有注册层绑定规范owner且部署者显式owner_readonly才发放；未绑定owner、群owner或宿主API未运行均不注入任何变量。
    #   每次启动都先换下并撤销旧租约（重连替换子进程即作废旧令牌），同一客户端任何时刻至多一枚有效凭据。
    #   换租约与 stop 共用状态锁：stop 已先关闭时立即撤销新租约并中止启动，不再启动子进程；否则由 stop 撤销已登记的租约。
    # 函数用途: 为本次子进程签发只读身份凭据，把回环地址和令牌叠加到已擦洗的环境。
    def _issue_host_identity(self, env: dict[str, str]) -> _HostIdentityLease | None:
        owner = self.config.host_identity_owner
        if self.config.host_identity_mode != HOST_IDENTITY_OWNER_READONLY:
            return None
        from ..plugin_host_api import HOST_API_TOKEN_ENV, issue_identity_env

        lease = _HostIdentityLease(self)
        issued = issue_identity_env(owner, lease) if owner is not None else {}
        if issued:
            lease.bind_token(self, issued[HOST_API_TOKEN_ENV])
        else:
            logging.getLogger(__name__).warning(
                "MCP server '%s' 已开启 host_identity_mode=owner_readonly，但本次没有可绑定的单一用户 owner 或宿主 API 未运行，"
                "子进程未注入身份凭据（其余启动照常）；请在单一用户 owner 的 Gateway 会话中使用该服务", self.config.name)
        with self._state_lock:
            closed = self.is_closed()
            previous, self._identity_lease = self._identity_lease, (lease if issued and not closed else None)
        if previous is not None:
            previous.revoke()
        if not issued:
            return None
        if closed:
            lease.revoke()
            raise MCPError("MCP 客户端已在启动期间永久关闭，身份凭据已撤销，子进程未启动", code="MCP_CONNECTION_CLOSED")
        env.update(issued)
        return lease

    # LLM: 只撤销属于传入连接的租约；未知连接或无租约不动当前凭据。
    # 函数用途: 在连接被撤销或清理前同步作废它的身份凭据。
    def _revoke_host_identity(self, transport: MCPTransport | None) -> None:
        lease = self._identity_lease
        if lease is not None and (transport is None or lease.transport is transport):
            lease.revoke()

    # LLM: 只接受支持的协议及对象能力；initialize 和 initialized 始终使用同一候选连接。
    # 函数用途: 完成三步握手，把返回的服务信息保存在本连接。
    def _handshake(self, transport: MCPTransport) -> None:
        result = transport.request("initialize", {
            "protocolVersion": MCP_PROTOCOL_VERSION, "capabilities": {},
            "clientInfo": {"name": "my-agent", "version": "1.0"},
        }, timeout=self.config.connect_timeout)
        if (not isinstance(result, dict) or result.get("protocolVersion") not in _SUPPORTED_PROTOCOL_VERSIONS
                or not isinstance(result.get("capabilities"), dict) or not isinstance(result.get("serverInfo"), dict)):
            raise MCPError("MCP 握手版本或能力结构不受支持", code="MCP_PROTOCOL_ERROR")
        transport.server_info = result["serverInfo"]
        transport.capabilities = result["capabilities"]
        transport.notify("notifications/initialized", {})

    def _retry_launch_cleanup(self) -> ProcessSessionCleanup:
        # 两个 stop 可以同时看到失败，但只能一个重放原记录；不在状态锁内访问 Store。
        with self._pre_transport_cleanup_lock:
            with self._state_lock:
                failure = self._launch_failure
                process = self._launch_failure_process
                if failure is None:
                    assert self._launch_cleanup_receipt is not None
                    return self._launch_cleanup_receipt
            record = failure.record
            activation = self._activation
            if (activation is None or record.get("schema") not in MANAGED_PROCESS_SESSION_SCHEMAS
                    or not record.get("session_id")):
                raise failure
            owner = activation.owner()
            store = ProcessSessionStore(process_session_store_root(owner.home_dir, owner.home_dir))
            if isinstance(failure, BackgroundLaunchError) and failure.process is not None:
                process = failure.process
            # 证据分支可能提前退出，先刷新确切子进程的退出状态。
            if process is not None:
                process.poll()
            report = failure.report if isinstance(failure, ProcessSessionCleanupError) else failure.cleanup_error
            if self._launch_cleanup_pending is None:
                pending = list((report or {}).get("termination_receipts", ()))
            else:
                observed_record, pending = self._launch_cleanup_pending
                merge_process_record(record, observed_record)
                if observed_record.get("spawn_nonce") != record.get("spawn_nonce"):
                    return ProcessSessionCleanup(record, False)
            startup_proven = (
                isinstance(failure, BackgroundLaunchError)
                and isinstance(failure.cause, _StartupAuthorityTimeout)
                and process is failure.process
                and process is not None
                and process.returncode is not None
                and len(pending) == 1
                and pending[0]["confirmed"] is True
                and pending[0].get("tree_observation_complete") is True
                and pending[0]["observed_processes"] > 0
                and pending[0]["return_code"] == process.returncode
                and not pending[0].get("unresolved_pids")
                and not pending[0].get("unresolved_instances")
            )
            evidence = _extract_prior_obligations(
                {"termination": {"cleanup": {"instances": pending}}},
            )
            if startup_proven or evidence.tree_incomplete or evidence.unresolved_instances or evidence.bare_unresolved_pids:
                evidence_settled = (
                    (process is None or process.returncode is not None)
                    and not evidence.tree_incomplete and not evidence.bare_unresolved_pids
                    and all(_process_instance_terminated(int(item["pid"]), str(item["birth_token"]))
                            for item in evidence.unresolved_instances)
                )
                if not self._persist_launch_cleanup_evidence(
                    store, record, evidence, startup_proven=startup_proven, evidence_settled=evidence_settled,
                ):
                    return ProcessSessionCleanup(record, False)
                self._launch_cleanup_pending = (record, [])
            try:
                receipt = stop_process_session(store, record, host_process=process)
            except ProcessSessionCleanupError as exc:
                self._launch_cleanup_pending = (exc.record, list(exc.report["termination_receipts"]))
                raise
            if (receipt.confirmed or receipt.authority_missing) and process is not None and process.poll() is None:
                return ProcessSessionCleanup(record, False, receipt.terminations)
            if receipt.confirmed and not receipt.authority_missing:
                with self._state_lock:
                    self._launch_cleanup_receipt = receipt
                    self._launch_failure = None
                    self._launch_failure_process = None
                    self._launch_cleanup_pending = None
            return receipt

    @staticmethod
    def _persist_launch_cleanup_evidence(
        store: ProcessSessionStore, selected: dict[str, object], evidence: _PriorCleanupObligations,
        *, startup_proven: bool, evidence_settled: bool,
    ) -> bool:
        # 锁内只合并同一会话的原始观察。原清理入口负责按出生身份检查和核销。
        with store.transaction() as transaction:
            current = transaction.load(str(selected["session_id"]))
            if current is None:
                # 已被正式释放消费时，保留原入口的 authority_missing，仍由调用方核对释放凭据。
                return evidence_settled
            merge_process_record(selected, current)
            if current.get("spawn_nonce") != selected.get("spawn_nonce"):
                return False
            termination = current.get("termination") or {}
            cleanup = termination.get("cleanup") or {}
            no_host = (
                not current["pid"] and not current["child_pid"] and not current["child_launch_started"]
                and not current["handoff_confirmed"]
            )
            if startup_proven:
                if not no_host or cleanup.get("confirmed"):
                    return True
                if (cleanup.get("instances") or cleanup.get("unresolved_instances")
                        or cleanup.get("tree_observation_complete") is False):
                    return False
                if selected.get("spawn_nonce") and current["status"] in {"starting", "unknown"}:
                    transaction.write({
                        **current, "stop_requested": True, "status": "not_started",
                        "finished_at": current["finished_at"] or time.time(),
                        "termination": {**termination, "confirmed": True, "method": "launch_aborted"},
                    })
                return True
            if cleanup.get("confirmed") or (no_host and termination.get("confirmed")):
                return evidence_settled
            prior = _extract_prior_obligations(
                current, include_top_level_bare=(current["status"] == "unknown"),
            )
            instances = {
                (item["pid"], item["birth_token"]): item
                for item in (*prior.unresolved_instances, *evidence.unresolved_instances)
            }
            bare = set(evidence.bare_unresolved_pids)
            if cleanup:
                bare.difference_update(prior.bare_unresolved_pids)
            else:
                bare.update(prior.bare_unresolved_pids)
            receipts = list(cleanup.get("instances", ()))
            if bare:
                receipts.append(serialize_cleanup_receipt(
                    ProcessTerminationReceipt("unresolved_launch_instances", False, None, 0, tuple(sorted(bare))),
                ))
            merged = {**cleanup, "confirmed": False, "instances": receipts}
            if instances:
                merged["unresolved_instances"] = list(instances.values())
            if prior.tree_incomplete or evidence.tree_incomplete:
                merged["tree_observation_complete"] = False
            if merged != cleanup or not current["stop_requested"]:
                transaction.write({
                    **current, "stop_requested": True, "termination": {**termination, "cleanup": merged},
                })
            return True

    # LLM: 先撤销再清理；仅确认清理后移除弱追踪，启动pending和未知异常留在集合，不改报not_started。
    # 函数用途: 永久关闭客户端，返回原资源或进程树回执，禁止后续重连。
    def stop(self, *, grace_seconds: float | None = None) -> MCPCleanupReceipt:
        with self._state_lock:
            self._closed.set()
            transport, starting, failure = self._transport, self._starting, self._launch_failure
            unclaimed = self._unclaimed_process
            launch_cleanup = self._launch_cleanup_receipt
            self._revoke_host_identity(None)
            if transport is not None:
                transport.revoke()
        if transport is not None:
            receipt = transport.terminate() if grace_seconds is None else transport.terminate(grace_seconds=grace_seconds)
            if receipt.confirmed:
                with _EXIT_HOOK_LOCK:
                    _untrack_live_client_locked(self)
            return receipt
        if unclaimed is not None:
            return self._stop_unclaimed_process(unclaimed, grace_seconds=grace_seconds)
        if launch_cleanup is not None:
            return launch_cleanup
        if failure is not None:
            receipt = self._retry_launch_cleanup()
            if receipt.confirmed:
                with _EXIT_HOOK_LOCK:
                    _untrack_live_client_locked(self)
            return receipt
        if not starting:
            with _EXIT_HOOK_LOCK:
                _untrack_live_client_locked(self)
        return ProcessTerminationReceipt("launch_pending" if starting else "not_started", not starting, None, 0)

    # LLM: 临时失败只关闭调用方持有的 transport；传入旧连接不能改变或清理新连接。
    # 函数用途: 清理一次失败的握手后发现或调用连接，保留客户端在下轮重连的资格。
    def disconnect(self, *, transport: MCPTransport) -> MCPCleanupReceipt:
        self._revoke_connection(transport)
        return transport.terminate()

    def _revoke_connection(self, transport: MCPTransport) -> bool:
        with self._state_lock:
            self._revoke_host_identity(transport)
            revoked = transport.revoke()
            identity = self._identity_lease
            return (revoked is True and self._transport is transport and not self.is_closed()
                    and (identity is None or (identity.transport is transport and not identity.alive())))

    # LLM: 重连先确认原树清理；未知保留原句柄，不启动替代进程。新连接不复用队列和事件。
    # 函数用途: 清理断开的原连接并创建下一条连接，返回新的固定句柄。
    def reconnect(self) -> MCPTransport:
        deadline = time.monotonic() + self.config.connect_timeout
        with bounded_mcp_lock(self._connect_lock, deadline, closed=self._closed):
            with self._state_lock:
                previous = self._transport
                if previous is not None and self.is_running() and not previous.native_root_has_exited():
                    return self.connection()
                unclaimed = self._unclaimed_process
            if previous is not None:
                receipt = self.disconnect(transport=previous)
                if not receipt.confirmed:
                    raise MCPError("MCP 原连接进程清理尚未确认，拒绝重连", code="MCP_CLEANUP_UNKNOWN")
            if unclaimed is not None and not self._stop_unclaimed_process(unclaimed).confirmed:
                raise MCPError("MCP 启动进程清理尚未确认，拒绝重连", code="MCP_CLEANUP_UNKNOWN")
            with self._state_lock:
                if self.is_closed():
                    raise MCPError("MCP 客户端已永久关闭", code="MCP_CONNECTION_CLOSED")
                self._transport = None
            return self.start()

    # LLM: 调用前冻结当前已握手连接，之后所有排队与收发只使用返回值；不能事后重取 current。
    # 函数用途: 为一次业务调用或目录发现获取固定连接。
    def connection(self) -> MCPTransport:
        with self._state_lock:
            transport = self._transport
            self._require_current(transport)
            if transport is None or not transport.ready:
                raise MCPError("MCP 尚未完成握手", code="MCP_CONNECTION_CLOSED")
            return transport

    # LLM: 必须在状态锁内核对原对象；连接 EOF、显式断开、替换或永久关闭都不能继续发布。
    # 函数用途: 拒绝过期或已关闭的候选连接。
    def _require_current(self, transport: MCPTransport | None) -> None:
        if (self.is_closed() or transport is None or self._transport is not transport
                or transport.inbox.closed.is_set()):
            raise MCPError("MCP 连接已关闭或被替换", code="MCP_CONNECTION_CLOSED")

    # LLM: 发布仅替换内存目录，插件必须先已提交 active；停用竞态后的旧目录仍受实际发送准入约束，不据目录授予执行权。
    # 函数用途: 复查原连接和激活后发布候选工具目录，禁止准备中或撤销代向普通调用方发布。
    def publish_tools(self, transport: MCPTransport, publisher: Callable[[], _Publication]) -> _Publication:
        with self._state_lock:
            with transport.admission_lock:
                self._require_current(transport)
                if not transport.is_running():
                    raise MCPError("MCP 连接在目录发布前已退出", code="MCP_CONNECTION_CLOSED")
                if self._activation is not None:
                    self._activation.require()
                return publisher()

    # LLM: 所有分页固定同一 transport；发布前仍须由注册层调用 publish_tools 校验有效性。
    # 函数用途: 获取完整工具目录，保留发现期间发生的目录变更通知。
    def list_tools(self, *, transport: MCPTransport | None = None) -> list[MCPToolInfo]:
        selected = transport if transport is not None else self.connection()
        with self._state_lock:
            self._require_current(selected)
        generation = selected.inbox.tools_generation
        tools = _discover_tools(selected.request, self.config.connect_timeout)
        with selected.inbox.condition:
            selected.inbox.tools_changed = generation != selected.inbox.tools_generation
        return tools

    # LLM: 已发布代理冻结 transport；请求元数据与 arguments 分离，旧连接失败不转投新实例，发送后的副作用仍由 transport 裁决。
    # 函数用途: 调用固定 MCP 工具并传递本次可选元数据，规范化完整结果。
    def call_tool(self, tool_name: str, arguments: dict[str, Any], *, transport: MCPTransport | None = None,
                  authority_check: Callable[[], None] | None = None,
                  request_meta: dict[str, object] | None = None,
                  parallel_safe: bool | None = None) -> dict[str, Any]:
        reconnected = False
        is_standalone = self._activation is None and transport is None
        try:
            if is_standalone and not self._closed.is_set():
                with self._state_lock:
                    current_transport = self._transport
                    is_initial_start = current_transport is None
                    needs_reconnect = (
                        current_transport is not None
                        and (
                            not current_transport.is_running()
                            or current_transport.native_root_has_exited()
                        )
                    )
                if needs_reconnect:
                    if authority_check is not None:
                        authority_check()
                    selected = self.reconnect()
                    reconnected = True
                elif is_initial_start:
                    if authority_check is not None:
                        authority_check()
                    selected = self.reconnect()
                else:
                    selected = self.connection()
            else:
                selected = transport if transport is not None else self.connection()
                with self._state_lock:
                    self._require_current(selected)
        except MCPError as exc:
            exc.effect_outcome = "not_started"
            raise

        options = {"authority_check": authority_check}
        if parallel_safe is True or (parallel_safe is None and self.config.effect_for_tool(tool_name) == "read_only"):
            options["parallel_safe"] = True
        params = {"name": tool_name, "arguments": arguments or {}}
        if request_meta is not None:
            params["_meta"] = request_meta

        try:
            result = selected.request("tools/call", params,
                                      timeout=self.config.timeout, **options)
        except MCPError as exc:
            if is_standalone and not self._closed.is_set() and exc.code == "MCP_CONNECTION_CLOSED" and exc.effect_outcome == "not_started":
                try:
                    self.disconnect(transport=selected)
                except Exception:
                    pass
                if authority_check is not None:
                    authority_check()
                try:
                    selected = self.reconnect()
                    reconnected = True
                    result = selected.request("tools/call", params,
                                              timeout=self.config.timeout, **options)
                except MCPError as retry_exc:
                    if not retry_exc.effect_outcome:
                        retry_exc.effect_outcome = "not_started"
                    raise
            else:
                raise
        normalized = _normalize_call_result(result, self.config.max_content_chars)
        if reconnected and isinstance(normalized, dict):
            normalized["reconnected"] = True
            normalized["reconnect_warning"] = (
                "MCP 服务连接中断后已自动重连；此前该 MCP 进程内的内存会话态已重置，请结合当前结果核对上下文。"
            )
            warning_suffix = "\n[提示：MCP 连接已自动重连，此前进程内会话态已重置]"
            if "preview" in normalized and isinstance(normalized["preview"], str):
                normalized["preview"] += warning_suffix
            elif "preview" not in normalized:
                normalized["preview"] = warning_suffix.lstrip()
            if isinstance(normalized.get("content"), str):
                normalized["content"] += warning_suffix
        return normalized


def _shared_mcp_key(config, root, catalog):
    # 包含不可由 raw 声明覆盖的宿主身份、环境过滤和目录。索引与日志不保存明文启动参数。
    effective = asdict(config)
    effective["host_credential_env_names"] = sorted(config.host_credential_env_names)
    effective["env"] = build_safe_env(config.env, host_credential_env_names=config.host_credential_env_names)
    effective["cwd"] = str(Path(config.cwd).absolute())
    payload = json.dumps([root, effective, catalog], sort_keys=True, default=str, ensure_ascii=False)
    return config.runtime_owner_id, config.name, hashlib.sha256(payload.encode()).digest()


@dataclass(frozen=True, eq=False)
class _SharedCatalog:
    transport: MCPTransport
    tools: list[MCPToolInfo]


class _SharedMCPServer(MCPStdioClient):
    def __init__(self, config, key, idle):
        super().__init__(config)
        self.key = key
        self.idle = idle
        self.users = weakref.WeakSet()
        self.last_used = time.monotonic()
        self.busy = 0
        self.retiring = False
        self.catalog: _SharedCatalog | None = None
        self.failure: tuple[str, str] | None = None
        self.attempts = 0
        self.retry_at = 0.0

    def _refusal(self, code, exc):
        detail = sanitize_credentials(str(exc))[:400] if isinstance(exc, MCPError) else type(exc).__name__
        return code, (f"服务 {self.config.name} 无法提供工具目录（{code}）：{detail}。本次工具未执行。"
                      "可以先用其他可用工具，或询问用户是否稍后再试；服务恢复后将自动重新连接。")

    def discover(self, lease: RegistryMCPClient, *, claim=None) -> _SharedCatalog:
        deadline = time.monotonic() + self.config.connect_timeout
        # 原连接锁只串行化启动和分页发现。tools/call 继续使用 transport 的逐请求 ID 和读写准入。
        with bounded_mcp_lock(self._connect_lock, deadline, closed=self._closed):
            lease.require_open()
            if self.failure and time.monotonic() < self.retry_at:
                code, message = self.failure
                raise MCPError(message, code=code, effect_outcome="not_started")
            current = self.catalog
            if current and self.is_running() and not self.tools_changed:
                return current
            cold = (claim is not None and current is None and self._transport is None
                    and self.failure is None and lease.published_catalog is None)
            transport = None
            try:
                transport = self.reconnect()
                tools = self.list_tools(transport=transport)
                lease.validate_catalog(tools)
                self.catalog = self.publish_tools(transport, lambda: _SharedCatalog(transport, tools))
            except Exception as exc:
                code = exc.code if isinstance(exc, MCPError) else "MCP_SERVER_START_FAILED"
                # 调用者取消/排队超时不能撤销别人的连接。未完成的目录由下一位重新发现。
                if code in {"MCP_CANCELLED", "MCP_TIMEOUT"} and current and current.transport is transport:
                    raise
                self.catalog = None
                denial = None
                if transport is not None:
                    if cold and code == "MCP_REMOTE_ERROR":
                        # 确认本连接和身份已撤销后，只向原认领投影确定的失败。原连接锁、busy、
                        # 完成事件与退避时钟仍等实际清理，不能因此重试或放行任何代理。
                        revoked = self._revoke_connection(transport)
                        try:
                            if revoked and lease._server is self and not lease.is_closed():
                                denial = self._refusal(code, exc)
                                lease._closing_denial = claim, self, denial
                        finally:
                            transport.terminate()
                    else:
                        self.disconnect(transport=transport)
                if code == "MCP_CANCELLED" or self.is_closed():
                    raise
                _, message = denial or self._refusal(code, exc)
                delay = min(60, 2 ** min(self.attempts, 6))
                self.attempts += 1
                self.retry_at = time.monotonic() + delay
                self.failure = code, message
                logging.getLogger(__name__).warning(
                    "MCP_DISCOVERY_BACKOFF server=%s code=%s retry_seconds=%s reason=%s", self.config.name, code, delay, message)
                raise MCPError(message, code=code, effect_outcome="not_started") from exc
            self.attempts, self.retry_at, self.failure = 0, 0.0, None
            require_mcp_wait(deadline, self._closed)
            return self.catalog

    def reap(self, now):
        with _EXIT_HOOK_LOCK:
            if self.retiring or self.busy:
                return
            if self.failure:
                if now < self.retry_at + 60:
                    return
            elif self.users and (not self.idle or now - self.last_used < self.idle):
                return
            self.retiring = True
        self.retire("MCP_IDLE")

    def stop(self, *, grace_seconds=3.0):
        receipt = super().stop(grace_seconds=grace_seconds)
        if receipt.confirmed:
            with _EXIT_HOOK_LOCK:
                if _SHARED_SERVERS.get(self.key) is self:
                    del _SHARED_SERVERS[self.key]
        return receipt

    def retire(self, reason):
        grace = 0 if _SHARED_DRAINING else 3.0
        receipt = self.stop(grace_seconds=grace)
        if not receipt.confirmed and receipt.method == "launch_pending":
            # Popen 尚未交付句柄。stop 已封闭准入，等原启动者交还同一进程再确认。
            with self._connect_lock:
                receipt = self.stop(grace_seconds=grace)
        if not receipt.confirmed and self.cleanup_has_retry_target():
            with _EXIT_HOOK_LOCK:
                _add_pending_cleanup_locked(self)
            _ensure_mcp_reaper()
        logging.getLogger(__name__).info("%s server=%s confirmed=%s", reason, self.config.name, receipt.confirmed)
        return receipt


class RegistryMCPClient:
    """一个注册表的一份租约。共享原始目录，不共享代理、观察库、授权或请求上下文。"""

    def __init__(self, config: MCPServerConfig, *, root=None, idle=600, catalog=None):
        self.config = config
        self.key = _shared_mcp_key(config, root, catalog)
        self.idle = idle
        self.pid = os.getpid()
        self._server = None
        self._released = False
        self.catalog_requested = False
        self.published_catalog: _SharedCatalog | None = None
        self._closing_denial: tuple[object, _SharedMCPServer, tuple[str, str]] | None = None
        self.publication = None

    def is_closed(self):
        return self._released or self.pid != os.getpid() or getattr(self, "_registry_policy_retiring", False)

    def require_open(self):
        if _SHARED_DRAINING or self.is_closed():
            raise MCPError("MCP 注册已撤销，请从新一轮目录选择工具", code="MCP_CONNECTION_CLOSED",
                           effect_outcome="not_started")

    @contextmanager
    def reserve_call(self, *, acquire=True):
        with _EXIT_HOOK_LOCK:
            self.require_open()
            server = _SHARED_SERVERS.get(self.key)
            if not acquire and (server is None or server is not self._server):
                raise MCPError("原服务已停止，请在下一轮重新发现工具", code="MCP_CONNECTION_CLOSED",
                               effect_outcome="not_started")
            if server is None:
                server = _SHARED_SERVERS[self.key] = _SharedMCPServer(self.config, self.key, self.idle)
            if server.retiring:
                raise MCPError("原服务正在退出，请稍后重试", code="MCP_CLEANUP_UNKNOWN", effect_outcome="not_started")
            self._server = server
            server.users.add(self)
            server.busy += 1
        try:
            yield server
        finally:
            with _EXIT_HOOK_LOCK:
                server.busy -= 1
                server.last_used = time.monotonic()

    @property
    def last_used(self):
        return self._server.last_used if self._server else 0.0

    def in_backoff(self, now: float) -> bool:
        # 新注册表也直接投影拒绝，不为每次快照创建连接线程。
        with _EXIT_HOOK_LOCK:
            server = _SHARED_SERVERS.get(self.key)
            failure = server.failure if server else None
            if failure is None or now >= server.retry_at or server.retiring:
                return False
            self._server = server
            server.users.add(self)
            if not self.publication or self.publication.status != "rejected":
                self.publication = MCPPublication("unavailable", code=failure[0])
            return True

    @property
    def failed_before(self) -> bool:
        """这个服务上一次没有连上；重连期间也算，连上才清掉。新注册表看同一份共享服务，不必各自先等一遍。"""
        with _EXIT_HOOK_LOCK:
            server = _SHARED_SERVERS.get(self.key)
            return server is not None and server.failure is not None

    @property
    def refusal(self):
        server = self._server
        if server is None or self.is_closed():
            return None
        denial = self._closing_denial
        return denial[2] if denial is not None and denial[1] is server else server.failure

    def discovery_denied_for(self, claim):
        denial = self._closing_denial
        return (denial is not None and denial[0] is claim and denial[1] is self._server
                and self.published_catalog is None and not self.is_closed())

    @property
    def tools_changed(self):
        server = self._server
        return server is not None and (server.tools_changed or self.published_catalog is not server.catalog)

    def is_running(self):
        server = self._server
        return (not self.is_closed() and server is not None and self.published_catalog is not None
                and self.published_catalog is server.catalog and server.is_running())

    def validate_catalog(self, tools):
        from .mcp_declarations import MCPDeclarationError, resolve_server_declarations

        try:
            resolve_server_declarations(self.config, tools)
        except MCPDeclarationError as exc:
            self.publication = MCPPublication("rejected", code=exc.code, reasons=exc.reasons)
            raise

    def reconnect(self, *, claim=None):
        with self.reserve_call() as server:
            try:
                catalog = server.discover(self, claim=claim)
            except MCPError as exc:
                if not self.publication or self.publication.status != "rejected":
                    self.publication = MCPPublication("unavailable", code=exc.code)
                raise
            finally:
                denial = self._closing_denial
                if denial is not None and denial[0] is claim:
                    self._closing_denial = None
            self.require_open()
            self.published_catalog = catalog
            return catalog.transport

    def connection(self):
        self.require_open()
        if not self.is_running():
            raise MCPError("目录对应的连接已失效，请从下一轮目录重新选择", code="MCP_CONNECTION_CLOSED",
                           effect_outcome="not_started")
        return self.published_catalog.transport

    def list_tools(self, *, transport):
        catalog = self.published_catalog
        if not catalog or catalog.transport is not transport:
            raise MCPError("MCP 目录已换代", code="MCP_CONNECTION_CLOSED")
        return deepcopy(catalog.tools)

    def publish_tools(self, transport, publisher):
        server = self._server

        def publish():
            self.require_open()
            if server.catalog is not self.published_catalog:
                raise MCPError("MCP 目录已换代，请重新读取目录", code="MCP_CONNECTION_CLOSED")
            return publisher()

        return server.publish_tools(transport, publish)

    def call_tool(self, tool_name: str, arguments: dict[str, Any], *, transport: MCPTransport | None = None,
                  authority_check: Callable[[], None] | None = None, catalog: _SharedCatalog | None = None,
                  request_meta: dict[str, object] | None = None,
                  parallel_safe: bool | None = None) -> dict[str, Any]:
        with self.reserve_call(acquire=False) as server:
            selected = transport if transport is not None else self.connection()

            expected = catalog if catalog is not None else self.published_catalog

            def check():
                if authority_check is not None:
                    authority_check()
                # 权限回调期间可能撤销租约，或在同一 transport 上换过目录。
                self.require_open()
                if expected is None or expected is not server.catalog or expected.transport is not selected:
                    raise MCPError("原连接或目录已失效，请在下一轮重新选择工具", code="MCP_CONNECTION_CLOSED",
                                   effect_outcome="not_started")

            return server.call_tool(tool_name, arguments, transport=selected, authority_check=check,
                                    request_meta=request_meta, parallel_safe=parallel_safe)

    def idle_stop_if_due(self, now, idle_stop_seconds):
        server = self._server
        if server is not None and not self.is_closed() and not server.is_closed():
            server.reap(now)

    def stop(self):
        with _EXIT_HOOK_LOCK:
            self._released = True
            if self.pid != os.getpid():
                return ProcessTerminationReceipt("foreign_process", True, None, 0)
            server = self._server
            if server is not None:
                server.users.discard(self)
            if server is None or server.users or server.failure or server.retiring:
                return ProcessTerminationReceipt("lease_released", True, None, 0)
            server.retiring = True
        return server.retire("MCP_LAST_LEASE")


def reap_idle_mcp_servers() -> None:
    with _EXIT_HOOK_LOCK:
        servers = tuple(_SHARED_SERVERS.values())
    for server in servers:
        try:
            server.reap(time.monotonic())
        except Exception as exc:
            logging.getLogger(__name__).warning("MCP_IDLE_CLEANUP_FAILED server=%s error=%s", server.config.name, type(exc).__name__)


def open_gateway_mcp_pool():
    global _SHARED_DRAINING
    with _EXIT_HOOK_LOCK:
        _SHARED_DRAINING = False


def seal_shared_mcp_servers():
    """撤销新连接和发送准入。旧进程由宿主在锁外交给原客户端清理。"""
    global _SHARED_DRAINING
    with _EXIT_HOOK_LOCK:
        _SHARED_DRAINING = True
        servers = list(_SHARED_SERVERS.values())
        for server in servers:
            server.retiring = True
        return servers


def unsettled_shared_mcp_count() -> int:
    with _EXIT_HOOK_LOCK:
        return len(_SHARED_SERVERS)
