# LLM: 本模块只组合原安装投影与原 MCP 客户端集合，不写另一份激活表；调用方持原 Registry prepare 锁。
# 模块用途: 在新运行前接入当前插件，并让每个共享连接的权限视图都获得自己的完整工具目录。

from __future__ import annotations

import logging
import time
from collections import OrderedDict
from dataclasses import replace

from ..common import cache_capacity
from ..common.cache_freshness import cache_entry_trustworthy, cache_stat_signature
from ..common.log_redaction import redact_sensitive_text
from ..plugin_activation_record import PluginActivation
from ..plugin_activation_ref import remember_available_installations
from ..plugin_install_store import PluginInstallStore
from ..plugin_runtime import PluginMCPClient, PluginProxyTool
from .mcp_client import MCPError
from .process_scope import ProcessActivationScope
from .process_session_cleanup import ProcessSessionCleanup

logger = logging.getLogger(__name__)
_INSTALLATION_SNAPSHOTS: OrderedDict[tuple, tuple] = OrderedDict()
_MISSING_ENVIRONMENTS: OrderedDict[tuple, float] = OrderedDict()
_MISSING_ENV_WARNED: OrderedDict[tuple, None] = OrderedDict()
# 插件安装快照及缺失环境提示缓存各自最多保留的条数。
_PLUGIN_CACHE_MAX_ENTRIES = 128
# 缺失插件环境重新检查的最短间隔秒数，不改变激活或安装授权。
_MISSING_ENV_RETRY_SECONDS = 30.0


# LLM: 安装表仍经原 Store 解码；stat 失败不复用旧激活，原子替换/权限变化均使缓存失效。
# 函数用途: 复用未变化的安装快照，返回本轮安装文件戳。
def _discover_plugin_manifests(owner) -> tuple[tuple, tuple]:
    path = owner.plugins_dir / "installations.json"
    try:
        stat = path.stat()
        stamp = (stat.st_mtime_ns, stat.st_size, stat.st_ino, stat.st_ctime_ns, stat.st_mode)
    except OSError:
        return PluginInstallStore(owner).snapshot(), ()
    key = (str(path), *stamp)
    trustworthy = cache_entry_trustworthy(stat.st_mtime_ns)
    if key not in _INSTALLATION_SNAPSHOTS:
        rows = PluginInstallStore(owner).snapshot()
        # 原子替换横跨读取时不缓存；下拍必须重读新表，旧客户端仍须逐个检查撤销。
        after = path.stat()
        if (after.st_mtime_ns, after.st_size, after.st_ino, after.st_ctime_ns, after.st_mode) != stamp:
            return PluginInstallStore(owner).snapshot(), ()
        _INSTALLATION_SNAPSHOTS[key] = rows
        while len(_INSTALLATION_SNAPSHOTS) > cache_capacity.resident_owners(_PLUGIN_CACHE_MAX_ENTRIES):
            _INSTALLATION_SNAPSHOTS.popitem(last=False)
    _INSTALLATION_SNAPSHOTS.move_to_end(key)
    rows = _INSTALLATION_SNAPSHOTS[key]
    # 原解析快照保持复用契约；只对正可用性 memo 应用两秒新写门，发送仍鲜活 require。
    if trustworthy:
        remember_available_installations(owner, rows, cache_stat_signature(stat))
    return rows, stamp


# LLM: 键绑定 owner、安装 revision、原激活代和环境 inode/mtime；未知环境不永久视作缺失。
# 函数用途: 读取本次插件环境的轻量变化戳，恢复目录后立即允许重试。
def _plugin_environment_key(owner, installation, stamp: tuple) -> tuple:
    activation = installation.activation
    if activation is None:
        return (str(owner.home_dir), installation.manifest.plugin_id, installation.revision,
                installation.activation_id, stamp, (None,))
    environment = owner.plugins_dir / "environments" / activation.plan.environment_ref
    try:
        stat = environment.stat()
        env_stamp = (True, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns)
    except FileNotFoundError:
        env_stamp = (False,)
    except OSError:
        env_stamp = (None,)
    return (str(owner.home_dir), installation.manifest.plugin_id, installation.revision,
            installation.activation_id, stamp, env_stamp)


# LLM: 负缓存仅延后缺失或无效环境重试，不跳过上游撤销/stop 或下游工具视图重建；日志按代只报一次。
# 函数用途: 保存有期限的环境失败观察，限制坏插件重复构造与刷屏。
def _remember_missing_environment(key: tuple, *, error: BaseException | None = None) -> None:
    _MISSING_ENVIRONMENTS[key] = time.monotonic() + _MISSING_ENV_RETRY_SECONDS
    warning_key = key[:-1]
    level = logging.DEBUG if warning_key in _MISSING_ENV_WARNED else logging.WARNING
    logger.log(level, "插件业务连接暂不可创建：%s error=%s",
               type(error).__name__ if error is not None else "FileNotFoundError",
               redact_sensitive_text(str(error)) if error is not None else "")
    _MISSING_ENV_WARNED[warning_key] = None
    for cache in (_MISSING_ENVIRONMENTS, _MISSING_ENV_WARNED):
        while len(cache) > _PLUGIN_CACHE_MAX_ENTRIES:
            cache.popitem(last=False)


# LLM: 仅承认原 Store 对准确旧代提交的 release；该 CAS 已核验完整清理再删环境，缺目录或普通 revoke 都不是退出证明。
#   换代只在一种情形算证明：同一插件的安装记录已持有另一个程序激活。准备新一代要求原激活位为空
#   （plugin_activation._validate_transition），而清空只能经核验清理后的 release，卸载也要求先释放；所以新一代存在时
#   旧代必已释放。release 提交随后被升级、退回、重新启用覆盖时，原精确回执不在 last_commit 上，客户端没有别的证据可等。
#   调用方只在原会话记录已被消费（authority_missing）时问这里；记录还在而停止未确认时照旧保留责任。
# 函数用途: 核对旧客户端的清理责任是否已交给原管理释放操作，不制造新的进程停止回执。
def _client_activation_released(owner, client, rows) -> bool:
    previous = client.installation
    if previous.activation is None or client.activation_ref.scope != ProcessActivationScope(
            owner.owner_id, str(owner.home_dir), previous.manifest.plugin_id, previous.activation_id):
        return False
    revoked_digest = replace(previous.activation, phase="revoked").content_sha256
    return any(
        row.manifest.plugin_id == previous.manifest.plugin_id
        and ((row.package_sha256 == previous.package_sha256
              and row.activation is None
              and row.last_commit.action == "release"
              and row.last_commit.before_revision >= previous.revision
              and row.last_commit.activation_sha256 == revoked_digest)
             or (isinstance(previous.activation, PluginActivation)
                 and isinstance(row.activation, PluginActivation)
                 and row.activation_id != previous.activation_id))
        for row in rows
    )


# LLM: 撤销先于负缓存；未知清理保留责任且不启替代；仅原代已提交 release 可接管已消费的资源账，原 stop 回执不改写。
# 函数用途: 将当前 owner 的已启用程序插件同步到原 MCP 集合；纯内容能力包不创建连接，撤销只影响准确旧连接。
def synchronize_plugin_clients(registry) -> None:
    from ..user_space.owner_resolver import OwnerIdentity
    from .registry import (
        _MCP_SHARE_LOCK,
        _report_registry_retirement_unavailable,
        _revoke_registry_connection,
        _unregister_registry_mcp_proxies,
    )

    owner = getattr(registry, "_plugin_owner", registry._construction_params.plugin_owner)
    if owner is None:
        return
    # 调用方持准备锁，目录锁只保护共享连接状态的写入。
    catalog_owner = getattr(registry, "_mcp_catalog_owner", registry)
    catalog_lock = getattr(catalog_owner, "_tool_catalog_lock", _MCP_SHARE_LOCK)
    config = getattr(registry._construction_params, "live_config", None)
    enabled = getattr(registry, "plugins_enabled", bool(getattr(config, "enable_plugins", True) and getattr(config, "enable_tools", True)))
    sandbox = getattr(registry, "plugin_process_sandbox", getattr(registry._construction_params, "plugin_process_sandbox", True))
    rows = ()
    try:
        rows, stamp = _discover_plugin_manifests(owner) if enabled and owner.identity == OwnerIdentity.local_main() else ((), ())
        active = ({row.activation_id: row for row in rows
                   if row.enabled and not row.manifest.is_content_only
                   and (not getattr(row.manifest, "has_mcp_runtime", False)
                        or registry.capability_pack_mcp_enabled is True)}
                  if owner.identity == OwnerIdentity.local_main() else {})
    except (OSError, ValueError) as exc:
        logger.warning("插件安装目录不可读：%s", type(exc).__name__)
        active = {}
    clients = [client for client in registry._mcp_clients if isinstance(client, PluginMCPClient)]
    blocked_plugins = set()
    for client in clients:
        previous_sandbox = getattr(client, "_registry_process_sandbox", getattr(client, "_source_sandbox_spec", None) is not None)
        if (client.activation_ref.scope.activation_id not in active or previous_sandbox != sandbox
                or getattr(client, "_registry_policy_retiring", False)):
            # 先撤销代理；未确认旧树退出时，本轮不得恢复或替换旧客户端。
            with catalog_lock:
                _revoke_registry_connection(catalog_owner, client)
                _unregister_registry_mcp_proxies(catalog_owner, (client,))
            if catalog_owner is not registry:
                _unregister_registry_mcp_proxies(registry, (client,))
            try:
                receipt = client.stop()
            except Exception as exc:  # noqa: BLE001 保留原客户端供下轮继续核实清理
                cleanup_error = exc
            else:
                released = (isinstance(receipt, ProcessSessionCleanup) and receipt.authority_missing
                            and _client_activation_released(owner, client, rows))
                if getattr(receipt, "confirmed", False) or released:
                    with catalog_lock:
                        registry._mcp_clients.remove(client)
                    continue
                cleanup_error = None
            # 按插件 ID 隔离，换代后的 activation_id 仍属于同一插件。
            plugin_id = client.installation.manifest.plugin_id
            blocked_plugins.add(plugin_id)
            _report_registry_retirement_unavailable(client, name=plugin_id, kind="plugin", error=cleanup_error)
    known = {client.activation_ref.scope.activation_id for client in registry._mcp_clients
             if isinstance(client, PluginMCPClient)}
    for identity, installation in active.items():
        if identity in known or installation.manifest.plugin_id in blocked_plugins or registry._mcp_closed.is_set():
            continue
        key = _plugin_environment_key(owner, installation, stamp)
        if time.monotonic() < _MISSING_ENVIRONMENTS.get(key, 0.0):
            logger.debug("插件业务连接暂不可创建：negative_cache_hit")
            continue
        client = None
        try:
            client = PluginMCPClient(owner, installation,
                                     runtime_repo=getattr(registry._construction_params, "runtime_repo", None),
                                     process_sandbox=sandbox,
                                     host_credential_env_names=registry._construction_params.host_credential_env_names,
                                     host_exclusive_roots=tuple(
                                         getattr(registry._construction_params, "host_exclusive_paths", ()) or ()),
                                     config=config)
            client._registry_process_sandbox = sandbox
            client.require_settled_previous_resources()
            with catalog_lock:
                registry._mcp_clients.append(client)
            if registry._mcp_closed.is_set():
                client.stop()
        except (OSError, ValueError, RuntimeError, MCPError) as exc:
            if client is not None:
                client.stop()
            if isinstance(exc, (FileNotFoundError, ValueError)) or key[-1] == (False,):
                _remember_missing_environment(key, error=exc)
            else:
                logger.warning("插件业务连接暂不可创建：%s", type(exc).__name__)


# LLM: 完整目录验收与名称冲突先于任何内存发布，既有普通 MCP/核心工具不能被插件覆盖。
# 函数用途: 经原连接发布门一次保存候选代理，失败交回原 MCP 退避与精确清理链。
def refresh_plugin_client(registry, client: PluginMCPClient, transport) -> None:
    from .registry import _MCP_SHARE_LOCK

    tools = client.discover_tools(transport)
    with getattr(registry, "_tool_catalog_lock", _MCP_SHARE_LOCK):
        catalog = registry.tools.copy()
    occupied = {name for name, tool in catalog.items() if not isinstance(tool, PluginProxyTool)}
    for other in registry._mcp_clients:
        if isinstance(other, PluginMCPClient) and other is not client:
            other_tools = other.pack_tools if getattr(other, "lazy", False) else other.validated_tools
            occupied.update(tool.model_spec.name for tool in other_tools if tool.availability().available)
    if any(tool.model_spec.name in occupied for tool in tools):
        raise MCPError("插件工具与已有目录名称冲突", code="MCP_PROTOCOL_ERROR")
    client.publish_discovered_tools(transport, tools)


# LLM: 每个权限视图都重建自己的映射，不把共享 client 已 running 当成本视图已经同步；旧快照对象绝不原位改写。
# 函数用途: 从原客户端缓存的已验同代代理整体替换插件贡献，停用/坏连接不进入新快照。
def project_plugin_tools(registry) -> None:
    replacement = {name: tool for name, tool in registry.tools.items() if not isinstance(tool, PluginProxyTool)}
    for client in registry._mcp_clients:
        if (not isinstance(client, PluginMCPClient) or client.is_closed()
                or getattr(client, "_registry_policy_retiring", False)):
            continue
        tools = client.pack_tools if getattr(client, "lazy", False) else client.validated_tools
        available = (client.activation_ref.available() and not client.drift) if getattr(client, "lazy", False) else (
            bool(tools) and all(tool.availability().available for tool in tools))
        if not tools or not available:
            continue
        if any(tool.model_spec.name in replacement for tool in tools):
            logger.warning("插件工具名称冲突，本视图未接入该插件")
            continue
        replacement.update((tool.model_spec.name, tool) for tool in tools)
    registry.tools = replacement
