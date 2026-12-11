# LLM: 管理命令和Host字节安装共用原上下文及唯一安装Store；生命周期仍经原命令/ToolExecutor，不伪造释放。
# 模块用途: 组合插件目录、静态包安装、装卸和请求查询，不借聊天回合或增加安装状态库。

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from .capability_verifier_consent import CONSENT_KIND, verifier_confirmation_message
from .command_catalog import COMMAND_INDEX
from .common.cancellation import CancellationToken
from .path_access_policy import PathAccessPolicy, agent_home_root_for_owner
from .plugin_cleanup import consume_plugin_cleanup
from .plugin_command_service import execute_plugin_command, read_plugin_catalog
from .plugin_commands import (
    PluginEventDetails,
    parse_plugin_command,
    plugin_command_response,
    plugin_namespace,
    render_mcp_server_section,
    render_plugin_event_details,
    render_plugin_use_card,
)
from .plugin_configure_tool import PLUGIN_CONFIGURE_TOOL, PluginConfigureTool
from .plugin_disable_tool import PLUGIN_DISABLE_TOOL, PluginDisableTool
from .plugin_enable_tool import PLUGIN_ENABLE_TOOL, PluginEnablePolicy, PluginEnableTool
from .plugin_install_store import PluginInstallStore
from .plugin_install_tool import PLUGIN_INSTALL_TOOL, PluginInstallTool
from .plugin_installation import PluginInstallationError
from .plugin_invocation import (
    PluginInvocation,
    execute_plugin_invocation,
    plugin_invocation_context,
)
from .plugin_permissions.confirmation import (
    permission_confirmation_message,
    permission_problem_message,
)
from .plugin_permissions.display import permission_listing, permission_summary
from .plugin_permissions.enable import unconfirmed_reenable_observation
from .plugin_permissions.paths import host_exclusive_paths
from .plugin_removal import PLUGIN_REMOVE_TOOL
from .plugin_remove_tool import PluginRemoveTool
from .plugin_runtime import plugin_tool_name
from .plugin_runtime_facts import (
    PluginRuntimeError,
    confirmation_message,
    runtime_problem,
    runtime_reason_message,
    verified_runtime_command,
)
from .plugin_sandbox import (
    PLUGIN_GATEWAY_PORT_ISOLATION_ERROR_CODE,
    PluginInterpreterPaths,
    host_source_arguments,
    plugin_sandbox_problem,
    plugin_v8_sandbox_options,
)
from .plugin_sources import source_unauthorized_message
from .plugin_update import PLUGIN_UPDATE_TOOL
from .plugin_update_tool import PluginUpdateTool
from .runtime_db.host_commands import HostCommandIdentity, HostCommandRequest
from .runtime_db.managed_operation_store import ManagedOperationStore
from .runtime_db.operations import RuntimeConflictError
from .runtime_db.repository import RuntimeRepository
from .runtime_db.schema import runtime_db_path
from .tooling.delegated_scope import is_delegated_read_only
from .tooling.executor import ToolExecutorRequest
from .tooling.host_commands.execution import execute_host_command, query_host_command
from .tooling.models import ToolAvailability, ToolExposure, ToolRuntime, ToolRuntimeSnapshot
from .tooling.runtime_contracts import ToolCall, tool_arguments_hash
from .user_space.owner_resolver import (
    OwnerHomeResult,
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)

_MANAGEMENT_TOOLS = {"install": PLUGIN_INSTALL_TOOL, "configure": PLUGIN_CONFIGURE_TOOL,
                     "enable": PLUGIN_ENABLE_TOOL, "disable": PLUGIN_DISABLE_TOOL, "remove": PLUGIN_REMOVE_TOOL,
                     "update": PLUGIN_UPDATE_TOOL}
# learnpack 安装单要用到的管理工具：缺任何一个被策略禁用，确认就不执行、不占单。
_LEARNPACK_TOOLS = (PLUGIN_INSTALL_TOOL, PLUGIN_UPDATE_TOOL, PLUGIN_ENABLE_TOOL, PLUGIN_DISABLE_TOOL)


# LLM: 身份与来源只来自宿主；凭据来源仅用于 spawn 擦洗，不进入展示或持久授权账，原线程仍是身份权威。
# 类用途: 给插件命令传必要身份、权限和存储依赖，业务调用不借用管理员资格或聊天审批缓存。
@dataclass(frozen=True)
class PluginManagementContext:
    owner: OwnerHomeResult
    actor_id: str
    channel: str
    conversation_id: str
    threads: object
    workspace: Path
    path_policy: PathAccessPolicy
    is_admin: bool
    enabled: bool
    tool_allowed: bool = True
    configure_allowed: bool = True
    disable_allowed: bool = True
    enable_allowed: bool = True
    remove_allowed: bool = True
    business_allowed: bool = True
    disabled_tools: frozenset[str] = frozenset()
    approval_mode: str = "ask"
    # 配置 plugin_process_sandbox：插件进程是否套平台沙箱（启用验收与显式调用都按它启动）
    process_sandbox: bool = False
    # 配置 plugin_events_enabled：M 线事件插件总开关（B7）。关着时 v8 可以安装、不能启用。
    plugin_events_enabled: bool = False
    # 当前 owner 是否是身份完整的本机管理员（local/main）。v8 事件插件第一期只对本机管理员开放。
    events_owner_allowed: bool = False
    # 当前 owner 已加载实例的工具注册表（只读，给 /plugins list 的 MCP 段投影运行与发布事实）；冷入口/未加载为 None，
    # 绝不为了这一段去初始化实例。
    live_registry: object | None = None
    # 插件事件中心（B3，只读统计入口 stats(owner_key)）；Gateway 路径注入进程内唯一 hub，TUI 直连没有 hub 时为 None，
    # 展示层按“暂无记录”降级，绝不为了展示创建 hub 或触发投递。
    event_hub: object | None = None
    legacy_sandbox_default: bool = True
    host_credential_env_names: frozenset[str] = field(default_factory=frozenset, repr=False)
    # 唯一宿主部署配置给出的确认期限；不读 owner workspace 局部配置。
    approval_timeout_seconds: int = 1800
    # 运行包独立安全开关；追加在所有已有位置参数之后，保留 playbook 的位置构造合同。
    capability_pack_mcp_enabled: bool = False
    capability_pack_mcp_idle_stop_seconds: int = 600
    host_exclusive_roots: tuple[Path, ...] = field(default=(), kw_only=True, repr=False)
    # 实时宿主配置提供运行包开关、连接预算和插件客户端的 netns_* 出站参数。
    config: object | None = field(default=None, kw_only=True, repr=False)


# LLM: 冷热共用原权限；宿主独占来源只从可信布局及原配置 schema 投影，管理员仍须显式标记及完整 local/main。
# 函数用途: 从当前私有配置和原线程路径组装命令依赖，不创建 owner、线程或完整 Agent。
def plugin_management_context(
    owner: OwnerHomeResult, home: object, config: object, threads: object, *,
    actor_id: str, channel: str, conversation_id: str, is_admin: bool,
) -> PluginManagementContext:
    from .settings.secret_ref import managed_secret_environment_names
    from .user_space.approval_mode import (
        deployment_approval_config,
        permission_config,
        read_approval_mode,
    )
    from .user_space.owner_access import (
        is_complete_local_admin_owner,
        resolve_owner_scope_and_access,
    )
    from .user_space.owner_policy import resolve_effective_owner_policy

    if not getattr(home, "owner_id", "") and home.root == owner.root:
        home = home_paths_with_owner(home, owner)
    policy = resolve_effective_owner_policy(home)
    allowed = not policy.load_errors and bool(config.enable_tools)
    approval_mode = "ask"
    approval_timeout_seconds = 1800
    try:
        approval_timeout_seconds = deployment_approval_config(home).tool_approval_timeout_seconds
        effective = permission_config(config, home)
        if hasattr(home, "owner_tool_policy_json"):
            approval_mode = read_approval_mode(home)
    except (OSError, ValueError):
        effective, allowed = config, False
    scope, access = resolve_owner_scope_and_access(home, effective, policy)
    path_policy = PathAccessPolicy.from_values(
        mode="full" if access == "full-access" and not scope else effective.path_access_mode,
        dangerous_roots=effective.path_dangerous_roots, owner_scope_root=scope,
        agent_home_root=agent_home_root_for_owner(getattr(home, "owner_home_dir", None)),
    )
    thread, error = threads.resolve_report(channel=channel, channel_conversation_id=conversation_id,
                                           channel_user_id=actor_id)
    if error:
        raise RuntimeConflictError("原会话记录不可读")
    workspace = Path(thread.cwd) if thread is not None and thread.cwd else owner.home_dir
    return PluginManagementContext(owner, actor_id, channel, conversation_id, threads, workspace,
                                   path_policy, bool(is_admin), config.enable_plugins,
                                   allowed and PLUGIN_INSTALL_TOOL not in policy.disabled_tools,
                                   allowed and PLUGIN_CONFIGURE_TOOL not in policy.disabled_tools,
                                   allowed and PLUGIN_DISABLE_TOOL not in policy.disabled_tools,
                                   allowed and PLUGIN_ENABLE_TOOL not in policy.disabled_tools,
                                   allowed and PLUGIN_REMOVE_TOOL not in policy.disabled_tools,
                                   business_allowed=allowed, disabled_tools=frozenset(policy.disabled_tools),
                                   approval_mode=approval_mode,
                                   process_sandbox=(bool(getattr(config, "plugin_process_sandbox", False))
                                                    or owner.identity != OwnerIdentity.local_main()),
                                   plugin_events_enabled=bool(getattr(config, "plugin_events_enabled", False)),
                                   legacy_sandbox_default=bool(getattr(config, "plugin_legacy_sandbox_default", True)),
                                   events_owner_allowed=is_complete_local_admin_owner(home),
                                   host_credential_env_names=managed_secret_environment_names(config),
                                   approval_timeout_seconds=approval_timeout_seconds,
                                   capability_pack_mcp_enabled=getattr(config, "capability_pack_mcp_enabled", False) is True,
                                   capability_pack_mcp_idle_stop_seconds=getattr(config, "capability_pack_mcp_idle_stop_seconds", 600),
                                   host_exclusive_roots=host_exclusive_paths(home, config), config=config)


# LLM: 当前路径策略沿确认与授权落盘传递；宿主来源复用原声明，不以整个数据根误伤 owner 的业务目录。
#   上下文里的配置来源同时交给预检与候选客户端隐藏，三种启动模式不在确认后丢失外部 file: 来源。
# 函数用途: 为一次启用组装策略输入，避免长参数散在调用点。
def _enable_policy(context, arguments) -> PluginEnablePolicy:
    from .user_space.home_layout import home_paths

    home = home_paths_with_owner(home_paths(context.owner.root), context.owner)
    roots = tuple(dict.fromkeys((*host_exclusive_paths(home), *context.host_exclusive_roots)))
    return PluginEnablePolicy(process_sandbox=context.process_sandbox,
                              events_enabled=context.plugin_events_enabled,
                              events_owner_allowed=context.events_owner_allowed,
                              pack_mcp_enabled=getattr(context.config, 'capability_pack_mcp_enabled',
                                                       context.capability_pack_mcp_enabled) is True,
                              pack_mcp_idle_stop_seconds=context.capability_pack_mcp_idle_stop_seconds,
                              legacy_arguments=arguments,
                              legacy_sandbox_default=context.legacy_sandbox_default,
                              legacy_forbidden_roots=roots, host_credential_env_names=context.host_credential_env_names,
                              scope_ceiling=context.path_policy, host_exclusive_roots=context.host_exclusive_roots,
                              config=context.config)


# LLM: 普通 owner 的管理员 HTTP 角色不能撤墙；保留已有更窄上界，不把窄授权扩大到整个 owner home。
# 函数用途: 归一化插件管理上下文的 owner 隔离与沙箱约束。
def _normalize_management_context(context: PluginManagementContext) -> PluginManagementContext:
    if context.owner.identity == OwnerIdentity.local_main():
        return context
    policy = context.path_policy
    scope = policy.owner_scope_root
    if scope is not None and not (scope.is_relative_to(context.owner.home_dir) or context.owner.home_dir.is_relative_to(scope)):
        raise ValueError("当前有效范围与 owner home 没有交集")
    scope = scope if scope is not None and scope.is_relative_to(context.owner.home_dir) else context.owner.home_dir
    workspace = context.workspace if context.workspace.is_relative_to(scope) else scope
    return replace(context, process_sandbox=True, legacy_sandbox_default=True, workspace=workspace,
                   path_policy=PathAccessPolicy.from_values(mode=policy.mode, dangerous_roots=policy.dangerous_roots,
                       owner_scope_root=scope, agent_home_root=context.owner.root))


# LLM: 只使用原安装Store/runtime.db；Host字节入口仍核管理上下文，安装默认停用，启停继续原命令审批。
# 类用途: 承接命令与已授权Host包安装，保留原生命周期及未知收尾事实。
class PluginManagement:
    # LLM: 构造不创建目录；普通owner固定原owner墙和进程沙箱，不因宽配置或管理员HTTP角色提权。
    # 函数用途: 保存这次已鉴权入口的必要依赖。
    def __init__(self, context: PluginManagementContext) -> None:
        self.context = _normalize_management_context(context)
        self.installations = PluginInstallStore(self.context.owner)

    # LLM: bytes已由Host校验来源但这里仍复验包；开关/工具禁用/管理权限先核，更新要求明确CAS且激活已结清。
    # 函数用途: 让Host上传沿唯一安装表保存或更新静态包，不启动插件、不自动批准权限。
    def install_package_bytes(self, content: bytes, *, operation_id: str, expected_revision: int = 0):
        from .plugin_installation import PluginInstallRequest
        from .plugin_package import HOST_PACKAGE_LIMITS, inspect_plugin_package
        from .plugin_update import PluginUpdateRequest
        if not _can_manage(self.context) or not self._allowed(PLUGIN_INSTALL_TOOL):
            raise PluginInstallationError('permission_denied', '当前插件安装不可用。')
        package = inspect_plugin_package(content, limits=HOST_PACKAGE_LIMITS)
        existing = next((row for row in self.installations.snapshot() if row.manifest.plugin_id == package.manifest.plugin_id), None)
        if existing is None:
            return self.installations.install(PluginInstallRequest(package, operation_id, expected_revision))
        if not self._allowed(PLUGIN_UPDATE_TOOL):
            raise PluginInstallationError('permission_denied', '当前插件更新不可用。')
        return self.installations.update_package(PluginUpdateRequest(existing.manifest.plugin_id, package,
            operation_id, expected_revision, installation_scope=existing.installation_scope))

    # LLM: 状态冷读原安装；变更不绕过原管理命令和审批，reload仅在已确认停用后启用；不按文案判定成功。
    # 函数用途: 为Host通用动作复用插件enable/disable/reload/uninstall/status的唯一生命周期。
    def package_lifecycle(self, plugin_id: str, action: str, *, operation_id: str):
        import shlex
        if action not in {'enable', 'disable', 'reload', 'uninstall', 'status'} or not _can_manage(self.context):
            raise PluginInstallationError('permission_denied', '插件管理请求不可执行。')
        entry = next((row for row in self.installations.snapshot() if row.manifest.plugin_id == plugin_id), None)
        if entry is None:
            raise PluginInstallationError('plugin_missing', '插件未安装。')
        if action == 'status':
            return entry, None
        actions = ('disable', 'enable') if action == 'reload' else ('remove' if action == 'uninstall' else action,)
        result = None
        for index, command in enumerate(actions):
            result = self.command('/plugins ' + command + ' ' + shlex.quote(plugin_id),
                revision=self.catalog().revision, request_id=operation_id + '-' + str(index))
            if result.get('state') != 'succeeded':
                break
        current = next((row for row in self.installations.snapshot() if row.manifest.plugin_id == plugin_id), None)
        return current, result

    # LLM: 本人私有优先；仅冷读main公共条目，不显示其他owner私有条目或私有配置。
    # 函数用途: 为帮助与补全读取当前 owner 的公开声明。
    def catalog(self):
        return self._catalog(_visible_entries(self))

    # LLM: 同次快照派生原提交引用以区分重装，避免目录/目标读取竞态；可用性和引用均不授予权限。
    #   不可用的管理动作给出结构化原因：非管理员是权限不足（admin_only），管理员仍不可用才是未开放（not_implemented）。
    # 函数用途: 将当前权限及同一份安装事实投影成不含私有配置的目录。
    def _catalog(self, entries):
        context = self.context
        actions = []
        for action in COMMAND_INDEX["plugins"].actions:
            available = _action_available(context, action.name, self._allowed)
            reason = "" if available else ("admin_only" if not context.is_admin else "not_implemented")
            actions.append(replace(action, available=available, unavailable_reason=reason))
        return replace(read_plugin_catalog(context.owner.identity, channel=context.channel,
                                           conversation_id=context.conversation_id),
                       management_actions=tuple(actions),
                       plugins=tuple(replace(row.manifest.command_spec, installation_revision=row.revision,
                                             installation_ref=row.installation_ref,
                                             enabled=row.enabled, activation_id=row.activation_id)
                                     for row in entries))

    # LLM: 原请求先查原账，同次可见快照不含他人私有；普通私有确认仍绑定原请求，不显示管理员授根。subject 只是卸载/停用说明里的
    #   称呼（能力包命令 /plugins# 转发时传"能力包"），由调用方的结构化路由决定，不参与任何判断。
    # 函数用途: 分派明确的管理或业务命令，不进入聊天；详情说明不启动插件，业务批准只恢复同一原调用。
    def command(self, text: str, *, revision: str, request_id: str,
                request_permission: Callable | None = None,
                cancellation_token: CancellationToken | None = None, subject: str = "插件") -> dict:
        namespace = plugin_namespace(text)
        if namespace is None:
            raise ValueError("不是插件命令")
        if namespace.kind == "plugin" and namespace.plugin_id and is_delegated_read_only():
            prepared = self.prepare_delegated_invocation(text, revision=revision, request_id=request_id)
            if prepared is None:
                return {"kind": "plugin_command", "ok": False, "state": "rejected", "request_id": request_id,
                        "error_code": "DELEGATED_SCOPE_DENIED", "effect_outcome": "not_started",
                        "message": "已安装插件业务工具由宿主按危险效果执行。受托只读请求可查看该插件的 --help。"}
            return prepared
        # learnpack（/plugins confirm、/plugins revert、能力包 /plugins#）在类外分流，最终仍经本服务的同一串管理命令执行；
        # 能力包的启用/停用/删除转成宿主命令后回执已经排好，装在 forwarded_reply 里原样取出，不再包一层。
        routed = learnpack_command_payload(self, text, request_id, revision)
        if routed is not None:
            return routed["forwarded_reply"] if "forwarded_reply" in routed else self._reply(routed)
        if namespace.plugin_id:
            return self._reply(self._business(text, revision, request_id, request_permission, cancellation_token), request_id)
        static = plugin_command_response(text)
        if static.get("reason") not in {None, "not_implemented"}:
            return self._reply(static)
        parsed = parse_plugin_command(text)
        if parsed.help_requested:
            return execute_plugin_command(self.catalog(), text, revision=revision)
        values = parsed.arguments.values
        if parsed.action.name == "status":
            return self._reply(self._query(values["request"]), values["request"])
        if parsed.action.name in _MANAGEMENT_TOOLS:
            tool_name = _MANAGEMENT_TOOLS[parsed.action.name]
            if tool_name == PLUGIN_ENABLE_TOOL and values.get("authorization") and _can_manage(self.context):
                # 下一确认请求已在完整预览冻结，运输重送不改变已确认的激活代。
                request_id = values["authorization"]
            return self._reply(self._submit(tool_name, dict(values), revision, request_id,
                                           request_permission, cancellation_token), request_id, subject)
        entries = _visible_entries(self)
        catalog = self._catalog(entries)
        if not revision or revision != catalog.revision:
            return execute_plugin_command(catalog, text, revision=revision)
        if parsed.action.name == "list":
            listed = [item for item in entries if not values.get("enabled") or item.enabled]
            plugins_text = (permission_listing(listed, self.context.is_admin, self.context.legacy_sandbox_default) or "当前没有符合条件的已安装插件。") + learnpack_list_note(self, listed)
            # MCP 服务段（J16 片 F）：TUI 直连与 Gateway/IM 都经这里，事实只来自已加载实例的注册表
            return self._reply({"ok": True, "message": plugins_text + "\n\n" + render_mcp_server_section(self.context.live_registry)})
        if parsed.action.name == "info":
            plugin = next((item for item in catalog.plugins if item.plugin_id == values["plugin"]), None)
            entry = next((item for item in entries if item.manifest.plugin_id == values["plugin"]), None)
            if plugin is None or entry is None:
                return self._reply({"ok": False, "message": "未找到该插件。"})
            message = (render_plugin_use_card(plugin, entry.manifest.settings_schema)
                       + "\n\n" + render_plugin_event_details(self._event_details(entry))
                       + "\n\n" + permission_summary(
                           entry, admin=self.context.is_admin,
                           sandbox_default=self.context.legacy_sandbox_default))
            return self._reply({"ok": True, "message": message})
        return execute_plugin_command(catalog, text, revision=revision)

    def prepare_delegated_invocation(self, text: str, *, revision: str, request_id: str) -> dict | None:
        """在 HTTP 建立命令流前冻结同一用户的静态回执，不查建线程、操作或审批。"""
        namespace = plugin_namespace(text)
        if namespace is None or namespace.kind != "plugin" or not namespace.plugin_id:
            return None
        selection = self._business_selection(text, revision, static_only=True)
        if not isinstance(selection, dict):
            return None
        return self._reply(selection, request_id)

    # LLM: 先按原身份查冻结请求，再解释当前目录；旧终态不启动新连接，原 pending 只能在原选择仍成立时执行。
    # 函数用途: 让普通授权用户明确调用插件工具，参数与宿主上下文分别登记，管理权限不授予业务执行权。
    def _business(self, text: str, revision: str, request_id: str,
                  request_permission: Callable | None, cancellation_token: CancellationToken | None) -> dict:
        context_digest = plugin_invocation_context(self.context, text, revision)
        thread = self._thread(create=False)
        path = runtime_db_path(self.context.owner.home_dir)
        binding = repo = None
        if request_id and thread is not None and path.is_file():
            _validate_request_id(request_id)
            repo = RuntimeRepository(path)
            binding = repo.find_host_command(self._identity(thread.thread_id, request_id))
        selection = None
        if binding is not None:
            request = replace(binding.request, context_digest=context_digest)
            repo.find_host_command(request)
            if not self.context.enabled:
                return query_host_command(repo, request)
        else:
            selection = self._business_selection(text, revision)
            if isinstance(selection, dict):
                return selection
            _validate_request_id(request_id)
            thread = self._thread(create=True)
            repo = RuntimeRepository(path)
            request = replace(self._request(thread.thread_id, request_id, selection.tool_name, selection.arguments),
                              context_digest=context_digest)

        # LLM: 新请求持原不可变安装，恢复只核对原目录；拒绝结果不伪造选择或把新安装塞入旧请求。
        # 函数用途: 在唯一 HostCommand 执行区间内交付本次确定的插件和参数。
        def select():
            selected = selection if selection is not None else self._business_selection(text, revision)
            if isinstance(selected, dict):
                raise RuntimeConflictError("原插件命令选择已不可执行")
            return selected

        return execute_plugin_invocation(self.context, repo, request, select,
                                         request_permission=request_permission, cancellation_token=cancellation_token)

    # LLM: 同次可见快照绑定安装与参数；本人或public可用不授管理权，包自述不降低策略。
    # 函数用途: 在建立运行和连接前处理静态帮助、目录过期、停用、面板动作与策略拒绝，并取实际工具参数。
    def _business_selection(self, text: str, revision: str, *, static_only: bool = False) -> PluginInvocation | dict | None:
        entries = _visible_entries(self)
        catalog = self._catalog(entries)
        static = execute_plugin_command(catalog, text, revision=revision)
        if static.get("reason") != "not_implemented":
            return static
        parsed = parse_plugin_command(text, plugins=catalog.plugins, management_actions=catalog.management_actions)
        # 安装插件的 MCP 代理统一由宿主按 dangerous 构造，包清单里的 requested_effect 不签发只读权限。
        if static_only and parsed.action.kind == "tool":
            return None
        if not self.context.enabled:
            return {"ok": False, "state": "rejected", "error_code": "PLUGIN_DISABLED"}
        if not parsed.plugin.enabled:
            return {"ok": False, "state": "rejected", "error_code": "PLUGIN_NOT_ENABLED"}
        if parsed.action.kind == "display":
            # 面板动作只切换客户端本地显示，宿主不执行；沿用原静态回执结构，用结构化 reason 区分
            return dict(static, reason="display_client_only",
                        message="这是插件面板动作，只能在支持面板的 TUI 中打开；本次没有执行操作。")
        if parsed.action.kind != "tool" or not parsed.action.available:
            return static
        name = plugin_tool_name(parsed.plugin.plugin_id, parsed.action.target)
        if not _can_manage(self.context) or not self.context.business_allowed or name in self.context.disabled_tools:
            return {"ok": False, "state": "rejected", "error_code": "TOOL_DISABLED"}
        entry = next(row for row in entries if row.manifest.plugin_id == parsed.plugin.plugin_id)
        problem = self._business_sandbox_problem(entry)
        if problem:
            # 非 Python 插件的解释器/平台已不是用户确认时的样子：不建运行、不启动进程，结构化说明原因
            error_code = (PLUGIN_GATEWAY_PORT_ISOLATION_ERROR_CODE if problem == "gateway_port_isolation_unavailable"
                          else "PLUGIN_RUNTIME_UNAVAILABLE")
            return {"ok": False, "state": "rejected", "error_code": error_code, "details": {"reason": problem}}
        arguments = json.loads(json.dumps(dict(parsed.arguments.values), ensure_ascii=False, allow_nan=False))
        return PluginInvocation(entry, name, arguments)

    # LLM: 业务沙箱按安装清单构造，不沿用用户确认前的猜测；任何解释器或网络隔离缺口都在起进程前返回原因。
    #   预检与 execute_plugin_invocation 的实际客户端消费同一份上下文宿主来源。
    # 函数用途: 为当前固定安装版本核对运行时、v8 权限与平台沙箱能力。
    def _business_sandbox_problem(self, entry) -> str:
        is_v8 = entry.manifest.permissions is not None
        if is_v8:
            interpreter, problem = self._business_v8_interpreter(entry)
        else:
            interpreter = None
            problem = runtime_problem(self.context.owner, entry)
        if problem:
            return problem
        v8_sandbox = None
        if is_v8:
            v8_sandbox, problem = plugin_v8_sandbox_options(
                self.context.owner.home_dir,
                network=bool(entry.manifest.permissions.network),
                interpreter=interpreter,
            )
            if problem:
                return problem
        sandbox_enabled = self.context.process_sandbox or is_v8
        roots = self.context.host_exclusive_roots
        if v8_sandbox is None:
            return plugin_sandbox_problem(sandbox_enabled, self.context.owner.home_dir, **host_source_arguments(roots))
        return plugin_sandbox_problem(sandbox_enabled, self.context.owner.home_dir, sandbox_policy=v8_sandbox,
                                      host_exclusive_roots=roots)

    # LLM: 仅 v8 的解释器入口需绑定已激活环境和指纹；其他入口仍走通用运行时检查，不执行插件代码。
    # 函数用途: 从可信激活记录取解释器命令或返回不可用原因。
    def _business_v8_interpreter(self, entry) -> tuple[PluginInterpreterPaths | None, str]:
        manifest_entry = entry.manifest.entry
        if manifest_entry is None or manifest_entry.kind != "interpreter":
            return None, runtime_problem(self.context.owner, entry)
        activation = entry.activation
        if activation is None:
            return None, "sandbox_unavailable"
        environment = self.context.owner.plugins_dir / "environments" / activation.plan.environment_ref
        try:
            command = verified_runtime_command(
                self.context.owner.root, environment, manifest_entry.kind,
                activation.plan.interpreter_fingerprint,
            )
        except PluginRuntimeError as exc:
            return None, exc.reason
        interpreter = PluginInterpreterPaths(manifest_entry.interpreter, Path(command), Path(command))
        return interpreter, ""

    # LLM: 私有生命周期仅本人、公共管理仅main；拒绝先于会话/账本物化，旧请求仍按原身份查账。
    # 函数用途: 按已见目录版本提交管理请求，将当前连接取消信号传给原执行器。
    def _submit(self, tool_name: str, values: dict, revision: str, request_id: str,
                request_permission: Callable | None, cancellation_token: CancellationToken | None) -> dict:
        if not _can_manage(self.context):
            return {"ok": False, "state": "rejected", "error_code": "PLUGIN_PERMISSION_DENIED"}
        denied = _private_management_denial(self, tool_name, values)
        if denied is not None:
            return denied
        try:
            _validate_request_id(request_id)
        except ValueError:
            return {"ok": False, "state": "rejected", "error_code": "INVALID_COMMAND_ARGUMENTS"}
        arguments = self._arguments(tool_name, values, revision)
        thread = self._thread(create=False)
        if thread is not None and runtime_db_path(self.context.owner.home_dir).is_file():
            repo = RuntimeRepository(runtime_db_path(self.context.owner.home_dir))
            request = self._request(thread.thread_id, request_id, tool_name, arguments)
            if repo.find_host_command(request) is not None:
                if not self.context.enabled:
                    return query_host_command(repo, request)
                return self._execute(repo, request, arguments, request_permission, cancellation_token)
        if not self.context.enabled:
            return {"ok": False, "state": "rejected", "error_code": "PLUGIN_DISABLED"}
        if not revision or revision != self.catalog().revision:
            return {"ok": False, "state": "rejected", "error_code": "PLUGIN_CATALOG_STALE"}
        thread = self._thread(create=True)
        repo = RuntimeRepository(runtime_db_path(self.context.owner.home_dir))
        request = self._request(thread.thread_id, request_id, tool_name, arguments)
        return self._execute(repo, request, arguments, request_permission, cancellation_token)

    # LLM: 原 HostCommand 使用当前消费者、令牌与宿主冻结期限；结果严格读回后才消费退出证据，清理失败不翻转成功或重跑。
    # 函数用途: 在原执行区间处理明确管理动作，并分别返回执行结果与退出证据消费情况。
    def _execute(self, repo: RuntimeRepository, request: HostCommandRequest, arguments: dict,
                 request_permission: Callable | None, cancellation_token: CancellationToken | None) -> dict:
        result = execute_host_command(repo, request, lambda binding: replace(
            self._prepare(repo, binding, arguments), cancellation_token=cancellation_token),
            request_permission=request_permission, approval_timeout_seconds=self.context.approval_timeout_seconds)
        cleanup = consume_plugin_cleanup(self.context.owner, repo, request)
        return {**result, "cleanup_consumption": cleanup} if cleanup else result

    # LLM: 查询绑定原操作者和owner，普通私有管理可读本人原结果，不创建或补齐执行。
    # 函数用途: 按稳定请求编号读取本会话的插件管理或调用结果。
    def _query(self, request_id: str) -> dict:
        _validate_request_id(request_id)
        thread = self._thread(create=False)
        path = runtime_db_path(self.context.owner.home_dir)
        if thread is None or not path.is_file():
            if not _can_manage(self.context):
                return {"ok": False, "state": "rejected", "error_code": "PLUGIN_PERMISSION_DENIED"}
            return {"ok": False, "state": "not_found"}
        repo = RuntimeRepository(path, read_only=True)
        identity = self._identity(thread.thread_id, request_id)
        binding = repo.find_host_command(identity)
        if not _can_manage(self.context) and (binding is None or binding.request.command_name in _MANAGEMENT_TOOLS.values()):
            return {"ok": False, "state": "rejected", "error_code": "PLUGIN_PERMISSION_DENIED"}
        return query_host_command(repo, identity)

    # LLM: canonical thread 只从原会话 Store 取得；身份由宿主绑定，输入正文不能提供 thread/owner。
    # 函数用途: 查原线程，首次获授权命令才允许经原入口创建线程。
    def _thread(self, *, create: bool):
        context = self.context
        fields = {"channel": context.channel, "channel_conversation_id": context.conversation_id,
                  "channel_user_id": context.actor_id}
        thread, error = context.threads.resolve_report(**fields)
        if error:
            raise RuntimeConflictError("原会话记录不可读")
        if thread is None and create:
            thread = context.threads.get_or_create({
                **fields, "canonical_user_id": context.actor_id, "owner_id": context.owner.owner_id,
                "owner_home": str(context.owner.home_dir), "title": "插件命令",
            })
        if thread is not None and thread.owner_id != context.owner.owner_id:
            raise RuntimeConflictError("原会话不属于当前 owner")
        return thread

    # LLM: 摘要覆盖明确参数及真实工具权限，功能总开关不改冻结输入；关闭时只读原结果，执行闸仍独立核验。
    # 函数用途: 冻结可被真实 ToolExecutor 验证的管理参数，重送无需重新读配置或包来源。
    def _arguments(self, tool_name: str, values: dict, revision: str) -> dict:
        policy = self.context.path_policy
        permission = {"mode": policy.mode, "owner_root": str(policy.owner_scope_root or ""),
                      "dangerous_roots": [str(path) for path in policy.dangerous_roots],
                      "tool_allowed": _management_tool_allowed(self.context, tool_name)}
        normalized = json.loads(json.dumps(values, ensure_ascii=False, allow_nan=False))
        if tool_name == PLUGIN_ENABLE_TOOL and values.get("authorization") and values.get("authorization_revision"):
            revision = values["authorization_revision"]
        return {**normalized, "catalog_revision": revision, "workspace": str(self.context.workspace),
                "permission_digest": tool_arguments_hash(permission)}

    # LLM: 原身份字段仅取宿主上下文；查询编号不会覆盖 owner/channel/actor。
    # 函数用途: 为提交与查询生成相同可信去重范围。
    def _identity(self, thread_id: str, request_id: str) -> HostCommandIdentity:
        context = self.context
        return HostCommandIdentity(context.owner.owner_id, context.actor_id, context.channel, thread_id, request_id)

    # LLM: 输入摘要与原 ToolCall 参数摘要相同；完整来源字节的身份由安装领域回执另外保存。
    # 函数用途: 为首次执行或完全相同的重送绑定命令输入。
    def _request(self, thread_id: str, request_id: str, tool_name: str, arguments: dict) -> HostCommandRequest:
        return HostCommandRequest(**asdict(self._identity(thread_id, request_id)),
                                  command_name=tool_name,
                                  input_digest=tool_arguments_hash(arguments).removeprefix("sha256:"))

    # LLM: 目标只取本人Store，可见目录同次合公共条目用于版本校验；公共安装不能经本人管理工具修改。
    # 函数用途: 将同源管理员入口接到统一权限上下文，不从正文取管理员或 owner 身份。
    def _management_tool(self, repo: RuntimeRepository, binding, arguments: dict):
        context = self.context
        tool_name = binding.request.command_name
        if tool_name == PLUGIN_INSTALL_TOOL:
            return PluginInstallTool(self.installations, context.path_policy, context.workspace, binding.request.operation_id)
        if tool_name == PLUGIN_UPDATE_TOOL:
            # 更新与安装共用来源读取权限与静态包保存链，不构造激活或环境。
            return PluginUpdateTool(self.installations, context.path_policy, context.workspace, binding.request.operation_id)
        if tool_name not in {PLUGIN_CONFIGURE_TOOL, PLUGIN_DISABLE_TOOL, PLUGIN_ENABLE_TOOL, PLUGIN_REMOVE_TOOL}:
            raise RuntimeConflictError("未知插件管理工具")
        entries = self.installations.snapshot()
        existing = next((row for row in entries if row.manifest.plugin_id == arguments["plugin"]), None)
        catalog_revision = self._catalog(_visible_entries(self, entries)).revision
        if tool_name == PLUGIN_CONFIGURE_TOOL:
            return PluginConfigureTool(self.installations, context.path_policy, context.workspace,
                                       binding.request.operation_id, existing, catalog_revision)
        if tool_name == PLUGIN_ENABLE_TOOL:
            return PluginEnableTool(context.owner, repo, binding, existing, catalog_revision,
                                    policy=_enable_policy(context, arguments))
        if tool_name == PLUGIN_REMOVE_TOOL:
            return PluginRemoveTool(context.owner, repo, binding.request.operation_id, existing, catalog_revision)
        return PluginDisableTool(context.owner, repo, binding.request.operation_id, existing, catalog_revision)

    # LLM: 用户管理入口显式设 host_command 免插件收紧，但仍共用原快照/权限/操作账，不豁免宿主禁用与身份。
    # 函数用途: 将冻结的管理工具接到唯一 ToolExecutor，不创建普通代理或另一执行链。
    def _prepare(self, repo: RuntimeRepository, binding, arguments: dict) -> ToolExecutorRequest:
        context = self.context
        tool_name = binding.request.command_name
        tool = self._management_tool(repo, binding, arguments)
        allowed = self._allowed(tool_name)
        runtime = ToolRuntime(tool.model_spec, tool.runtime_policy, tool, exposure=ToolExposure(model_visible=False),
                              availability=ToolAvailability(allowed, "TOOL_DISABLED" if not allowed else ""))
        names = frozenset({tool_name})
        snapshot = ToolRuntimeSnapshot(binding.run_id, (runtime,), names, (), names if allowed else frozenset())
        call = ToolCall(binding.request.request_id, tool_name, arguments, "native",
                        tool.model_spec.schema_hash, binding.run_id, binding.request.request_id,
                        binding.attempt_id, operation_id=binding.request.operation_id)
        policy = context.path_policy
        return ToolExecutorRequest(
            call, snapshot, context.workspace, path_access_mode=policy.mode,
            path_dangerous_roots=tuple(str(path) for path in policy.dangerous_roots),
            owner_scope_root=str(policy.owner_scope_root or ""), operation_owner_id=context.owner.owner_id,
            operation_store=ManagedOperationStore(repo), operation_store_required=True,
            trusted_run_context={"run_scope": {"task_id": binding.task_id}},
            call_origin="host_command",
        )

    # LLM: 装卸启停遵本人策略和开关，普通用户不因此获得公共管理；未知内部工具关闭。
    # 函数用途: 让每种管理动作分别遵守当前禁用策略。
    def _allowed(self, tool_name: str) -> bool:
        return bool(self.context.enabled and _management_tool_allowed(self.context, tool_name))

    # LLM: 原 UNKNOWN 不暴露未经确认工具结果；重新启用仅附同表原撤权的有限观察，仍 UNKNOWN；成功卡需原结果确认。
    # 函数用途: 分开原结果、已观察撤权和未验证清理，保留原查询编号与授权身份。
    def _reply(self, payload: dict, request_id: str = "", subject: str = "插件") -> dict:
        payload = unconfirmed_reenable_observation(self.installations, dict(payload))
        envelope = payload.pop("result", {})
        if envelope:
            payload["details"] = next((envelope[key] for key in _MANAGEMENT_TOOLS.values() if key in envelope), {})
        business = bool(payload.get("tool_name")) and payload["tool_name"] not in _MANAGEMENT_TOOLS.values()
        if business:
            payload["details"] = envelope
        state = payload.get("state", "")
        result = {"kind": "plugin_command", "request_id": request_id, **payload}
        special = _reason_message(payload.get("details", {}))
        if special:
            result["message"] = special
        result.setdefault("message", _outcome_message(payload, state, _reply_message(payload, state, business, subject)))
        if payload.get("tool_name") in {PLUGIN_INSTALL_TOOL, PLUGIN_UPDATE_TOOL}:
            summary = _import_receipt_summary(payload.get("details", {}))
            if summary:
                result["message"] += "\n" + summary
        self._attach_catalog(result, payload)
        if request_id:
            result["message"] += f"\n查询：/plugins status {request_id}"
        return result

    # LLM: 目录和使用卡使用同次可见快照；渲染失败不改结果，公共可见不泄漏私有配置。
    # 函数用途: 给回执附上当前目录，启用确实完成时在说明末尾追加该插件的使用卡。
    def _attach_catalog(self, result: dict, payload: dict) -> None:
        _attach_catalog_to_result(self, result, payload)

    # LLM: 第四段的两个查询都在这里：runtime.db 只读投影 + 事件中心计数快照；任一不可得都降级为“暂无记录”，
    #   不能让只读展示把 /plugins info 弄失败。owner 隔离：库按 owner home 打开、计数按 owner home 取分区键。
    # 函数用途: 组装某插件四段展示里的事件与账本事实（订阅、收紧、网络、决定、计数）。
    def _event_details(self, entry) -> PluginEventDetails:
        return _build_event_details(self.context, entry)


def _import_receipt_summary(details: dict) -> str:
    """只读取导入回执的结构化状态计数与包 ID；组件正文、路径和名称不进入用户消息。"""
    receipt = details.get("import_receipt")
    if not isinstance(receipt, dict) or receipt.get("schema") != "external_plugin_import_receipt.v1":
        return ""
    components, plugin_id = receipt.get("components"), receipt.get("plugin_id")
    if not isinstance(components, list) or not isinstance(plugin_id, str) or not plugin_id:
        return ""
    counts = {"imported": 0, "mapped": 0, "unsupported": 0}
    for item in components:
        status = item.get("status") if isinstance(item, dict) else None
        if isinstance(status, str) and status in counts:
            counts[status] += 1
    return (f"已导入为能力包：{counts['imported']} 项已导入，{counts['mapped']} 项已映射，"
            f"{counts['unsupported']} 项不支持且未运行；详情：/plugins#{plugin_id} 查看")


# LLM: 目录和使用卡使用同次可见快照；渲染失败不改结果，公共可见不泄漏私有配置。
# 函数用途: 给回执附上当前目录，启用确实完成时在说明末尾追加该插件的使用卡。
def _attach_catalog_to_result(manager: PluginManagement, result: dict, payload: dict) -> None:
    try:
        entries = _visible_entries(manager)
        catalog = manager._catalog(entries)
        result["catalog"] = catalog.to_payload()
        card = _enable_use_card(catalog, entries, payload)
    except (OSError, ValueError):
        result["catalog_error"] = True
        return
    if card:
        result["message"] += "\n" + card


# LLM: runtime.db 只读投影 + 事件中心计数快照；任一不可得都降级为“暂无记录”，owner 隔离按 home 打开。
# 函数用途: 组装某插件四段展示里的事件与账本事实。
def _build_event_details(context: PluginManagementContext, entry) -> PluginEventDetails:
    manifest = entry.manifest
    decisions, unavailable = _gate_ledger(runtime_db_path(context.owner.home_dir), manifest.plugin_id)
    observed = _observed_counts(context.event_hub, context.owner, manifest.plugin_id)
    return PluginEventDetails(manifest.events, manifest.tool_gates, manifest.permissions,
                              tuple(decisions), unavailable, observed,
                              events_disabled=not bool(context.plugin_events_enabled))


# LLM: 只读冷判本地受管账号是否已登记且处于enabled；目录不存在时直接返回False，绝不创建目录或文件。
# 函数用途: 判断当前非管理员owner是否为已启用的本地普通账号。
def _is_enabled_registered_local_user(owner: OwnerHomeResult) -> bool:
    if owner.identity.provider != "local" or owner.identity.owner_kind != "user":
        return False
    if not (owner.root / "local_users").is_dir():
        return False
    from .user_space.local_user_store import LocalUserStore

    try:
        record = LocalUserStore(owner.root).get(owner.identity.owner_id)
    except Exception:  # noqa: BLE001 账号存储损坏或非法ID一律按无权限处理
        return False
    return record is not None and record.status == "enabled"


# LLM: 显式插件管理命令认已认证管理员，或已登记enabled的本地受管普通用户（仅限本人私有范围）。
# 函数用途: 在目录和提交入口统一核验插件管理资格，不从正文或未登记目录授予权限。
def _can_manage(context) -> bool:
    return bool(context.is_admin or _is_enabled_registered_local_user(context.owner))


# LLM: 真实工具权限与插件总开关分开；前者参与冻结输入，后者仅在新执行时检查，旧结果不因关开关变成输入冲突。
# 函数用途: 统一管理员与每种管理工具的策略许可，不创建线程或查询操作账。
def _management_tool_allowed(context, tool_name: str) -> bool:
    return bool(_can_manage(context) and tool_name not in context.disabled_tools and
                {PLUGIN_INSTALL_TOOL: context.tool_allowed, PLUGIN_UPDATE_TOOL: context.tool_allowed,
                 PLUGIN_CONFIGURE_TOOL: context.configure_allowed, PLUGIN_DISABLE_TOOL: context.disable_allowed,
                 PLUGIN_ENABLE_TOOL: context.enable_allowed, PLUGIN_REMOVE_TOOL: context.remove_allowed}.get(tool_name, False))


# LLM: 原Store仍为唯一事实源，只冷读main已公开条目；本人同名私有优先，不创建目录或读他人私有配置。
# 函数用途: 给当前普通用户合并本人私有与可见公共目录。
def _visible_entries(manager, private_entries=None):
    own = manager.installations.snapshot() if private_entries is None else private_entries
    if manager.context.owner.identity == OwnerIdentity.local_main() or manager.context.owner.identity.owner_kind != "user":
        return own
    private = tuple(row for row in own if row.installation_scope == "private")
    admin = resolve_owner_home(manager.context.owner.root, OwnerIdentity.local_main())
    if not admin.plugins_dir.is_dir():
        return private
    ids = {row.manifest.plugin_id for row in private}
    public = tuple(row for row in PluginInstallStore(admin).snapshot()
                   if row.installation_scope == "public" and row.manifest.plugin_id not in ids)
    return (*private, *public)


# LLM: 拒绝先于原thread/HostCommand写入；scope及目标安装都来自原解析值与原Store，不由包自报权限。
# 函数用途: 限定普通用户只能装私有或修改本人私有，不泄漏其他用户安装存在性。
def _private_management_denial(manager, tool_name, values):
    if manager.context.is_admin:
        return None
    code = ""
    if tool_name == PLUGIN_INSTALL_TOOL:
        code = "COMMAND_ADMIN_REQUIRED" if values.get("scope", "private") != "private" else ""
    elif tool_name in _MANAGEMENT_TOOLS.values():
        own = next((row for row in manager.installations.snapshot() if row.manifest.plugin_id == values.get("plugin")), None)
        if own is None:
            public = any(row.manifest.plugin_id == values.get("plugin") for row in _visible_entries(manager))
            code = "COMMAND_ADMIN_REQUIRED" if public else "RESOURCE_NOT_FOUND"
        elif own.installation_scope != "private":
            code = "COMMAND_ADMIN_REQUIRED"
    return {"ok": False, "state": "rejected", "error_code": code} if code else None


# 常量用途: 插件管理请求各结构化状态的默认中文说明；不在表里的状态用通用说明。
_PLUGIN_REPLY_STATE_MESSAGES = {
    "succeeded": "插件管理请求已完成。", "failed": "插件管理请求失败，请核对原因。",
    "cancelled": "插件管理请求已取消，请查看原请求结果。", "rejected": "插件管理请求被拒绝，没有开始执行。",
    "approval_required": "插件管理需要审批，尚未执行。", "pending": "请求已登记，尚未开始执行。",
    "running": "请求正在执行。", "outcome_unknown": "插件管理结果尚未确认，请查询原请求。",
    "not_found": "当前会话没有查到该请求；这不证明其他会话或未确认请求没有执行。",
}
# 常量用途: 插件业务调用（非管理动作）各状态的中文说明；不在表里的状态沿用管理说明。
_PLUGIN_BUSINESS_REPLY_MESSAGES = {
    "succeeded": "插件调用已完成。", "failed": "插件调用失败，请核对原结果。",
    "approval_required": "插件调用需要审批，尚未执行。", "outcome_unknown": "插件调用结果尚未确认，请查询原请求。",
}


# LLM: 只读和查询人人可见；管理要开关、本人资格和工具策略，公共管理另在提交口拒绝；confirm/revert要求
#   install/update/enable/disable 四个管理工具都可用（与 management_ready 同一口径）。纯函数。
# 函数用途: 判断一个 /plugins 管理动作在当前身份下是否可用。
def _action_available(context, name: str, allowed: Callable) -> bool:
    if name in {"help", "list", "info", "status"}:
        return True
    if not (context.enabled and _can_manage(context)):
        return False
    if name in {"confirm", "revert"}:
        return all(allowed(tool) for tool in _LEARNPACK_TOOLS)
    return name in _MANAGEMENT_TOOLS and allowed(_MANAGEMENT_TOOLS[name])


# LLM: learnpack 执行安装单前的前置检查（复审 S1），与目录里 confirm 是否可用同一口径；不满足时调用方不占单。只读。
# 函数用途: 判断这个管理服务现在能不能完整执行一串安装/更新/启用/停用命令。
def management_ready(manager: PluginManagement) -> bool:
    return _action_available(manager.context, "confirm", manager._allowed)


# LLM: learnpack 分流放在类外以免 PluginManagement 超长；延迟导入避免与 capability 模块循环引用。返回 None 表示不是 learnpack 命令。
#   request_id、revision 是用户这次命令的请求编号与目录版本（能力包命令转成宿主命令时原样沿用，重发才能回放原结果）。
# 函数用途: 把 /plugins confirm、/plugins revert 与 /plugins# 交给 learnpack 处理，得到回执。
def learnpack_command_payload(manager: PluginManagement, text: str, request_id: str = "", revision: str = "") -> dict | None:
    from .capability.learnpack_service import learnpack_command

    return learnpack_command(manager, text, request_id, revision)


# LLM: 只读 learnpack 存储；延迟导入同上。读不出存储时不标（列表照常给出）。
# 函数用途: 给 /plugins list 补一行"my-agent 自己做的"。
def learnpack_list_note(manager: PluginManagement, entries: list) -> str:
    from .capability.learnpack_service import self_made_note

    try:
        return self_made_note(manager.context.owner.home_dir, entries)
    except OSError:
        return ""


# LLM: 原结构化 kind 决定确认投影；完整 R/W/N/E 同源运输，中文文案不参与授权判断。
# 函数用途: 展示管理员完整确认、来源越权和运行环境问题，不截断授权内容。
def _reason_message(details: dict) -> str:
    reason = details.get("reason")
    if reason == "confirmation_required" and isinstance(details.get("confirmation"), dict):
        # 启用前的用户确认：展示将要运行的程序与确认码，不套用通用的参数错误说明；能力包检查程序按结构化 kind 分开展示
        confirmation = details["confirmation"]
        if confirmation.get("kind") == CONSENT_KIND:
            return verifier_confirmation_message(confirmation)
        if confirmation.get("kind") == "plugin_legacy_permissions":
            return permission_confirmation_message(confirmation)
        return confirmation_message(confirmation)
    if reason == "source_unauthorized":
        # 来源在当前 owner 范围外：按信封里的 allowed_root/source_base 告诉用户包该放哪里，不读输出文本
        return source_unauthorized_message(details)
    # 平台不符、解释器缺失或被替换：按结构化原因码给出具体说明与下一步（没有对应说明时为空串）
    return permission_problem_message(reason) or runtime_reason_message(reason) or ""


# LLM: 只读回执里的结构化状态与收尾字段选说明，不解析正文；业务调用的输出只经可读化投影后附在说明后面。subject 只换卸载/停用
#   说明里的称呼。
# 函数用途: 按状态、卸载/停用释放、资源回收、业务调用与运行收尾事实拼出插件命令的默认说明。
def _reply_message(payload: dict, state: str, business: bool, subject: str = "插件") -> str:
    details = payload.get("details", {})
    message = _PLUGIN_REPLY_STATE_MESSAGES.get(state, "插件命令已处理。")
    if state == "succeeded":
        message = _release_message(details, subject) or message
    if payload.get("cleanup_consumption", {}).get("state") == "pending":
        message += "资源或包回收尚未确认；重送原请求可继续收尾。"
    if business:
        message = _PLUGIN_BUSINESS_REPLY_MESSAGES.get(state, message)
    if business and payload.get("output"):
        message += "\n" + readable_plugin_output(str(payload["output"]))
    if state in {"succeeded", "failed", "cancelled"} and payload.get("finalization_pending"):
        message = "插件调用已有结果，连接收尾尚未确认。" if business else "插件管理操作已有结果，运行收尾尚未确认。"
    if payload.get("connection_cleanup", {}).get("confirmed") is False:
        message += "\n本次插件连接退出尚未确认；原调用结果保持，请核对资源。"
    return message


# LLM: 账本读取只读打开 owner 的 runtime.db（mode=ro，不初始化、不迁移、不写盘）；文件不存在（冷 owner）或读取失败
#   都返回空结果，由展示层写“暂无记录”。查询异常不能抛给 /plugins info。
# 函数用途: 读取某插件的最近决定与“无法审批”计数；不可得时返回空列表和 0。
def _gate_ledger(path: Path, plugin_id: str) -> tuple[list, int]:
    if not path.is_file():
        return [], 0
    try:
        repo = RuntimeRepository(path, read_only=True)
        return repo.plugin_gate_decisions(plugin_id), repo.plugin_gate_unavailable_count(plugin_id)
    except (OSError, sqlite3.Error, ValueError):
        return [], 0


# LLM: 计数只在事件中心内存里（不写盘）；hub 缺失（TUI 直连没有 Gateway）或读取失败一律按“暂无记录”展示，
#   只读 stats 快照，绝不创建 hub、不触发投递。owner 分区键与事件中心一致（owner home 字符串）。
# 函数用途: 取某 owner 某插件的观察计数快照；不可得时返回 None。
def _observed_counts(hub, owner, plugin_id: str) -> dict | None:
    if hub is None:
        return None
    try:
        snapshot = hub.stats(str(owner.home_dir))
    except Exception:  # noqa: BLE001 展示旁路失败不阻断 info
        return None
    stats = snapshot.get(plugin_id) if isinstance(snapshot, dict) else None
    if not isinstance(stats, dict):
        return None
    cleaned = {str(event_type): dict(counts) for event_type, counts in stats.items() if isinstance(counts, dict)}
    return cleaned or None


# LLM: 只按成功回执里的卸载/停用释放结构化字段选择说明，先命中者优先；都不满足时返回空串交调用方沿用默认说明。subject 是
#   称呼（默认"插件"，能力包命令传"能力包"；生产测试里删能力包回执写成"插件已卸载"）。
# 函数用途: 给成功的卸载、停用待释放和停用已释放三种结果选对应说明。
def _release_message(details: dict, subject: str = "插件") -> str:
    if details.get("removed") is True:
        return f"{subject}已卸载，用户产物与操作历史保留。"
    if details.get("release_pending"):
        return f"{subject}已停用，原准备执行器尚未确认退出；请稍后再次停用以完成环境释放。"
    if details.get("released") is True:
        return f"{subject}已停用并释放，可以再次启用。"
    return ""


# LLM: 只有启用成功、宿主已发布且运行收尾已确认时才出使用卡；插件与安装记录都须来自同一次快照且激活代次一致。
# 函数用途: 返回刚启用插件的使用卡文字，不满足条件时返回空串。
def _enable_use_card(catalog, entries, payload: dict) -> str:
    details = payload.get("details", {})
    if (payload.get("state", "") != "succeeded" or payload.get("tool_name") != PLUGIN_ENABLE_TOOL
            or details.get("enabled") is not True or payload.get("finalization_pending")):
        return ""
    plugin_id = details.get("plugin_id")
    plugin = next((item for item in catalog.plugins if item.plugin_id == plugin_id and item.enabled
                   and item.activation_id == details.get("activation_id")), None)
    entry = next((item for item in entries if item.manifest.plugin_id == plugin_id), None)
    if plugin is None or entry is None:
        return ""
    return render_plugin_use_card(plugin, entry.manifest.settings_schema)


# 常量用途: 插件命令错误码的中文说明；不在表里的码沿用按状态给出的通用说明。
_ERROR_EXPLANATIONS = {
    "PLUGIN_PERMISSION_DENIED": "当前身份没有插件管理权限。",
    "PLUGIN_DISABLED": "插件管理已关闭，原请求结果仍可查询。",
    "PLUGIN_NOT_ENABLED": "插件尚未启用，请先启用后再调用。",
    "PLUGIN_CATALOG_STALE": "目录已经变化或尚未读取，请重新查看帮助后确认输入。",
    "INVALID_COMMAND_ARGUMENTS": "插件命令参数或请求编号无效。",
    "TOOL_DISABLED": "当前用户策略禁止此插件管理操作。",
    "TOOL_INVALID_ARGUMENTS": "插件、来源文件或配置无效，或读取未获授权。",
}


# LLM: 只按结构化 state 与 error_code 取说明，不解析文案。rejected（没有开始执行）时在中文说明后附一行“错误码：X”，
#   TUI、IM 与 Gateway 回执读到的是同一句；其它状态的文案保持原样。改动须联查插件命令的回执文案测试。
# 函数用途: 生成插件命令回执的默认说明句，被拒时附上结构化错误码，方便用户和运维按码核对。
def _outcome_message(payload: dict, state: str, fallback: str) -> str:
    code = payload.get("error_code")
    text = _ERROR_EXPLANATIONS.get(code, fallback) if isinstance(code, str) else fallback
    return f"{text}\n错误码：{code}" if state == "rejected" and isinstance(code, str) and code else text


# LLM: 公共请求编号限制为可直接输入查询命令的结构化 token，不解析自然语言决定身份或操作。
# 函数用途: 拒绝空值、空白或超长请求编号，避免一次写入无法准确查询。
def _validate_request_id(value: str) -> None:
    if not isinstance(value, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", value) is None:
        raise ValueError("插件请求编号无效")


# LLM: 仅用于显式插件命令回执的展示，不改原结果、不参与状态判断；解析失败原样返回。
#   MCP 代理输出形如 {"result": ..., "content": [{"type": "text", "text": ...}]}，取 text 部分，JSON 文本缩进展示。
# 函数用途: 把插件工具的原始输出整理成人能读的文字，避免双重转义的 JSON 直接出现在 TUI。
def readable_plugin_output(output: str) -> str:
    try:
        value = json.loads(output)
    except ValueError:
        return output
    content = value.get("content") if isinstance(value, dict) else None
    texts = [item.get("text") for item in content or () if isinstance(item, dict) and isinstance(item.get("text"), str)]
    if not texts:
        return output
    parts = []
    for text in texts:
        try:
            parts.append(json.dumps(json.loads(text), ensure_ascii=False, indent=2))
        except ValueError:
            parts.append(text)
    return "\n".join(parts)
