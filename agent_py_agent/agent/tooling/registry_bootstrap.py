# LLM: 工具注册的装配点，按注册参数构造内置工具；可信来源合同和语法反馈开关由 core 注入，构造不读私有资源，
#   只注册不执行，权限仍由原动作策略逐调用裁决。
# 模块用途: 装配文件、网页与单向推送等工具；推送仅绑定当前owner宿主，构造不解密或外发。
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..contracts.gates.network_safety import GatewayEndpointConfig
from ._filesystem_edit import EditFileTool
from ._filesystem_find import FindFilesTool
from ._filesystem_list import ListFilesTool
from ._filesystem_patch import ApplyPatchTool
from ._filesystem_read import FileSystemTool, ReadFileTool, filesystem_access_options
from ._filesystem_search import SearchTextTool
from ._filesystem_write import WriteFileTool, WriteFileToolOptions
from .artifact import ReadArtifactTool
from .controlled_exec import ControlledExecTool
from .models import (
    HybridToolRetriever,
    KeywordToolSearchProvider,
    VectorToolSearchProvider,
)
from .process_sessions import ProcessSessionTool
from .pty_sessions import TerminalSessionTool
from .shell import ShellTool, ShellToolOptions
from .web import WebFetchTool
from .web_search import WebSearchTool

# LLM: 本模块集中注册基础工具；能力清单必须惰性读取同一个 registry，不能维护平行静态工具列表。
# 模块用途: 把文件、网络、视觉、终端和自我能力工具装入同一 ToolRegistry。


# LLM: retriever 的关键词与向量通道顺序是工具发现合同；embedder 缺失时向量通道应明确降级而非虚报。
# 函数用途: 创建基础工具检索器，让模型按关键词和可选向量检索当前注册工具。
def build_tool_retriever(params: Any) -> HybridToolRetriever:
    return HybridToolRetriever(
        [
            KeywordToolSearchProvider(),
            VectorToolSearchProvider(
                enabled=params.vector_search_enabled,
                embedder=getattr(params, "tool_embedder", None),
            ),
        ]
    )


# LLM: 基础工具只在这里成批装配。
# 函数用途: 注册所有基础工具。
def register_base_tools(registry: Any, params: Any) -> None:
    _register_filesystem_tools(registry, params)
    _register_network_tools(registry, params)




# LLM: 文件类工具与归档读取工具在这里按注册参数构造；source resolver/schema 和语法开关只由宿主注入，三写入口共用配置；
#   关闭插件的实例不绑定包资源解析器或Schema；只注册不执行，逐调用仍由 Registry 裁剪目标权限。
# 函数用途: 把列目录、找文件、读写文件、搜索和归档读取等工具注册进工具表，装配路径、配额、同源输入及可选诊断。
def _register_filesystem_tools(registry: Any, params: Any) -> None:
    workspace_roots = registry.workspace_roots
    access_options = filesystem_access_options(
        path_access_mode=params.path_access_mode,
        path_dangerous_roots=params.path_dangerous_roots,
        owner_scope_root=params.owner_scope_root,
        protected_persona_root=params.protected_persona_root,
        owner_quota_max_bytes=getattr(params, "owner_quota_max_bytes", 0),
        owner_quota_policy_available=getattr(params, "owner_quota_policy_available", True),
        enable_file_syntax_diagnostics=registry.enable_file_syntax_diagnostics,
        live_config=registry,
    )
    # 每个构造器仍然解析当时的环境和链接。仅在这一批内复用相等的冻结策略，
    # 避免每个文件工具长期持有一整套重复的 Path 和路径分段。
    shared_policy = None

    def register_file(tool: FileSystemTool) -> None:
        nonlocal shared_policy
        if shared_policy is None:
            shared_policy = tool.path_access_policy
        elif tool.path_access_policy == shared_policy:
            tool.path_access_policy = shared_policy
        registry.register(tool)

    register_file(ListFilesTool(registry.workspace_root, params.max_entries, workspace_roots, access_options))
    register_file(FindFilesTool(registry.workspace_root, params.max_matches, workspace_roots, access_options))
    register_file(ReadFileTool(registry.workspace_root, params.max_chars, workspace_roots, access_options))
    register_file(SearchTextTool(registry.workspace_root, params.max_matches, workspace_roots, access_options))
    registry.register(
        ReadArtifactTool(
            getattr(params, "artifact_root", None) or registry.workspace_root,
            artifact_read_budget_max_chars=params.artifact_read_budget_max_chars,
            default_read_chars=params.artifact_default_read_chars,
            index_lookup_timeout_ms=getattr(getattr(params, "live_config", None), "tool_artifact_index_lookup_timeout_ms", None),
        )
    )
    register_file(
        WriteFileTool(
            registry.workspace_root,
            workspace_roots,
            WriteFileToolOptions(
                max_inline_content_chars=params.tool_write_inline_max_chars,
                access_options=access_options,
                runtime_fact_roots=_runtime_fact_roots(registry, params),
                source_resolver=getattr(params, "file_source_resolver", None) if registry.plugins_enabled else None,
                source_ref_schema=getattr(params, "file_source_ref_schema", None) if registry.plugins_enabled else None,
            ),
        )
    )
    register_file(ApplyPatchTool(registry.workspace_root, workspace_roots, access_options))
    register_file(EditFileTool(registry.workspace_root, workspace_roots, access_options))
    registry._plugin_file_source_enabled = registry.plugins_enabled


# LLM: 原prepare锁内只在实例开关变化时替换写工具；访问策略/额度/原resolver均保持同源，旧快照对象不原位改写。
# 函数用途: 在下一轮恢复或撤回包资源写Schema，不重建其他文件工具。
def synchronize_file_source_tool(registry: Any) -> None:
    current = getattr(registry, "tools", {}).get("write_file")
    if not isinstance(current, WriteFileTool):
        return
    enabled = registry.plugins_enabled
    if getattr(registry, "_plugin_file_source_enabled", enabled) == enabled:
        return
    params = registry._construction_params
    replacement = WriteFileTool(
        registry.workspace_root, registry.workspace_roots,
        WriteFileToolOptions(
            max_inline_content_chars=current.max_inline_content_chars,
            access_options=current._access_options,
            runtime_fact_roots=current.runtime_fact_roots,
            source_resolver=getattr(params, "file_source_resolver", None) if enabled else None,
            source_ref_schema=getattr(params, "file_source_ref_schema", None) if enabled else None,
        ),
    )
    registry.tools = {**registry.tools, "write_file": replacement}
    registry._plugin_file_source_enabled = enabled


# LLM: 抓取沿原G4门；单向推送另有固定路径/节点凭据/私网门，不变成任意Gateway请求。构造不执行网络；Shell选项在构造时采样。
# 函数用途: 装配网络和单向推送工具，保留命令凭据擦洗与原进程工具链。
def _register_network_tools(registry: Any, params: Any) -> None:
    from .remote_agent_push_tool import RemoteAgentPushTool

    registry.register(RemoteAgentPushTool(getattr(params, "remote_push_agent", None), timeout=params.http_timeout))
    hosts_provider = getattr(params, "allowed_private_hosts_provider", None)
    # web_search 与 web_fetch 用同一份部署私网授权（可为实时读取回调），预检与逐跳判定一致。
    registry.register(WebSearchTool(
        max_results=params.max_matches, timeout=params.http_timeout,
        gateway_endpoint_config=GatewayEndpointConfig(configured_port=getattr(params, "gateway_port", None)),
        allowed_private_hosts=(
            hosts_provider
            if callable(hosts_provider)
            else tuple(getattr(params, "allowed_private_hosts", None) or ())
        ),
    ))
    owner_root = getattr(params, "artifact_root", None)
    registry.register(
        WebFetchTool(
            max_chars=params.web_max_chars,
            timeout=params.http_timeout,
            # 产物根只取宿主给定的 owner 根并沿用 artifacts/web 布局，不回落进程级环境覆盖；
            # 没有 owner 根的独立装配仍走原默认目录。调用副本与访问策略副本都从同一参数得到同一根。
            artifact_root=Path(owner_root) / "artifacts" / "web" if owner_root else None,
            allowed_private_hosts=(
                hosts_provider
                if callable(hosts_provider)
                else tuple(getattr(params, "allowed_private_hosts", None) or ())
            ),
            gateway_endpoint_config=GatewayEndpointConfig(
                configured_port=getattr(params, "gateway_port", None),
            ),
        )
    )
    shell_tool = ShellTool(
        registry.workspace_root,
        options=ShellToolOptions(
            workspace_roots=registry.workspace_roots,
            path_access_mode=params.path_access_mode,
            path_dangerous_roots=params.path_dangerous_roots,
            owner_scope_root=params.owner_scope_root,
            protected_persona_root=params.protected_persona_root,
            artifact_backup_root=params.artifact_backup_root,
            access_mode=params.access_mode,
            default_timeout=params.shell_tool_timeout,
            max_output_chars=params.shell_tool_output_max_chars,
            demote_after_seconds=params.tool_shell_demote_after_seconds,
            demoted_nice=params.tool_shell_demoted_nice,
            listen_scope_enforce=registry.background_process_listen_scope_enforce,
            host_private_roots=params.host_private_roots,
            full_access_other_owner_homes=getattr(params, "full_access_other_owner_homes", "read_only"),
            host_credential_env_names=params.host_credential_env_names,
            sandbox_boundary_facts=registry.shell_sandbox_boundary_facts,
            pty_session_idle_timeout_minutes=getattr(params, "pty_session_idle_timeout_minutes", 30),
            pty_max_sessions=getattr(params, "pty_max_sessions", 32),
            pty_max_sessions_per_owner=getattr(params, "pty_max_sessions_per_owner", 8),
            host_exclusive_paths=tuple(getattr(params, "host_exclusive_paths", ()) or ()),
        ),
    )
    registry.register(shell_tool)
    registry.register(
        ProcessSessionTool(
            params.owner_scope_root,
            registry.workspace_root,
            max_wait_seconds=params.process_session_wait_slice_seconds,
        )
    )
    registry.register(TerminalSessionTool(shell_tool))
    # 空闲超时只随本工具传入新会话；构造registry不改变其它owner的会话或启动巡检线程。
    # controlled_exec is an internal tool used by capability grants.
    # flows, but ToolRegistry hides it from the default model-facing catalog.
    registry.register(ControlledExecTool(host_credential_env_names=params.host_credential_env_names))


def _runtime_fact_roots(registry: Any, params: Any) -> list[Any]:
    roots = [
        *(getattr(params, "runtime_fact_roots", None) or []),
        getattr(params, "artifact_root", None),
        registry.workspace_root,
    ]
    result: list[Any] = []
    seen: set[str] = set()
    for root in roots:
        if not root:
            continue
        key = str(root)
        if key in seen:
            continue
        seen.add(key)
        result.append(root)
    return result


__all__ = ["build_tool_retriever", "register_base_tools"]
