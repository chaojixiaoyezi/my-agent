# LLM: 启用沿用原 HostCommand/ToolExecutor 与安装表；v8 仅在总开关、owner 和共用进程沙箱就绪后继续，拒绝须先于环境副作用。
#   老格式（v1–v6）由宿主冻结的授权上下文确认 R/W/N/E，确认/启动/发布复核固定授权，旧代真实释放后换代，restricted 缺 B7 拒启动。
# 模块用途: 固定安装上安全准备发布；普通owner强制restricted和进程沙箱，不将确认或路径检查当作OS隔离证明。

from __future__ import annotations

import shutil
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from .capability_verifier_consent import (
    verifier_confirmation_code,
    verifier_confirmation_details,
    verifier_consent_sha256,
)
from .path_access_policy import PathAccessPolicy
from .plugin_activation import PLUGIN_ENABLE_TOOL, PluginActivationRequest
from .plugin_activation_record import (
    PluginActivation,
    activation_catalog_digest,
    catalog_digest_of,
    pinned_catalog_json_from_tools,
    pinned_tool_declarations,
    plugin_catalog_digest,
)
from .plugin_content_activation import PluginContentActivation
from .plugin_environment import prepare_plugin_environment
from .plugin_environment_plan import plan_plugin_environment
from .plugin_environment_process import EnvironmentPreparationError, PluginEnvironmentOperation
from .plugin_files_environment import inspect_plugin_files
from .plugin_install_store import PluginInstallStore
from .plugin_installation import PluginInstallationError
from .plugin_package import inspect_plugin_package
from .plugin_permissions.confirmation import permission_confirm_command
from .plugin_permissions.enable import (
    LegacyEnableContext,
    authorization_identity,
    prepare_enable_authorization,
    refresh_enable_authorization,
    require_enable_authorization,
    retire_for_enable,
)
from .plugin_permissions.sandbox import policy_from_grant
from .plugin_permissions.state import canonical_permission_json
from .plugin_runtime import PluginMCPClient, plugin_tool_name
from .plugin_runtime_facts import (
    PluginRuntimeError,
    PluginRuntimeFacts,
    confirmation_code,
    confirmation_details,
    pack_mcp_confirmation_facts,
    resolve_plugin_runtime,
)
from .plugin_sandbox import (
    PLUGIN_GATEWAY_PORT_ISOLATION_ERROR_CODE,
    PluginInterpreterPaths,
    host_source_arguments,
    plugin_sandbox_problem,
    plugin_v8_sandbox_options,
)
from .tooling.background_process_launch import BackgroundLaunchError
from .tooling.mcp_client import MCPError
from .tooling.models import (
    ApprovalPolicy,
    BaseTool,
    EffectResolverPolicy,
    IdempotencyPolicy,
    ResourceScopePolicy,
    ToolHandlerOutcome,
    ToolModelSpec,
    ToolRuntimePolicy,
)
from .user_space.owner_resolver import OwnerIdentity


# LLM: owner/binding/installation 由宿主冻结；v8 的强制沙箱、开关与本机 owner 门均在确认和准备副作用前检查。
# 类用途: 接入明确管理员启用，安全策略未就绪就结构化拒绝，不让插件环境留在 preparing。
# LLM: B7 启用策略：process_sandbox 来自配置 plugin_process_sandbox；events_enabled 是 M 线总开关；
#   events_owner_allowed 是当前 owner 是否本机管理员。三项都是宿主裁决的结构化事实，打包传给启用工具，避免参数过多。
#   老格式授权输入与 host 默认继承擦洗来源同份承运，来源不入授权账，不改变显式插件凭据语义。
#   host_exclusive_roots 只由管理宿主从可信配置注入，供预检与候选客户端隐藏同一来源集合，不展示、不入授权账。
# 类用途: 承载一次插件启用的安全策略判定输入。
@dataclass(frozen=True)
class PluginEnablePolicy:
    process_sandbox: bool = False
    events_enabled: bool = False
    events_owner_allowed: bool = False
    legacy_arguments: dict | None = None
    legacy_sandbox_default: bool = True
    legacy_forbidden_roots: tuple = ()
    host_credential_env_names: frozenset[str] = field(default_factory=frozenset, repr=False)
    scope_ceiling: PathAccessPolicy | None = field(default=None, kw_only=True)
    host_exclusive_roots: tuple[Path, ...] = field(default=(), kw_only=True, repr=False)
    pack_mcp_enabled: bool = field(default=False, kw_only=True)
    pack_mcp_idle_stop_seconds: int = field(default=600, kw_only=True)
    # 宿主配置只供候选客户端承运部署参数（netns_* 出站、运行包连接预算），不参与启用裁决。
    config: object | None = field(default=None, kw_only=True, repr=False)


class _PackCatalogInvalid(ValueError):
    """仅表示候选已确认退出后的目录规范化失败；清理未知不能进入此分类。"""


# LLM: 管理候选只消费宿主固定安装快照和结构化策略；启用预检与运行时复用 plugin_sandbox_spec，不另建平台规则。
#   老格式上下文由管理员宿主冻结，预览不改旧代，确认后沿原撤销链；restricted 缺 B7 不进入候选。
# 类用途: 校验启用门、沙箱与确认码后执行唯一的插件激活流程。
class PluginEnableTool(BaseTool):
    # LLM: never只免重复询问；普通owner不能关闭沙箱或沿旧默认wide，未确认不发布，准备仍走原链。
    #   老格式授权组装成原上下文；宿主环境来源与原准备 claim 一起传递，不给模型正文或插件 env 扩权。
    # 函数用途: 可启用的旧版包在领取前声明环境；关闭的 v8、内容包、已启用或缺失插件均不构造资源域。
    def __init__(self, owner, repository, binding, installation, catalog_revision,
                 *, policy: PluginEnablePolicy | None = None):
        policy = policy or PluginEnablePolicy()
        owner_identity = getattr(owner, "identity", OwnerIdentity.local_main())
        if owner_identity != OwnerIdentity.local_main():
            policy = replace(policy, legacy_sandbox_default=True)
        self.owner, self.repository, self.binding = owner, repository, binding
        self.installation, self.catalog_revision = installation, catalog_revision
        self.events_enabled, self.events_owner_allowed = policy.events_enabled, policy.events_owner_allowed
        self.pack_mcp_enabled = policy.pack_mcp_enabled is True
        self.pack_mcp_idle_stop_seconds = policy.pack_mcp_idle_stop_seconds
        self.host_credential_env_names = policy.host_credential_env_names
        self.config = policy.config
        # 宿主独占来源在这里冻结，不依赖只有老格式才有的 context；v8 与宽读候选同样消费。
        self.host_exclusive_roots = tuple(Path(path) for path in policy.host_exclusive_roots)
        # v8 事件/收紧插件（permissions 非空）强制进沙箱，不管全局 plugin_process_sandbox 开没开（B7 安全底座）。
        self._is_v8 = installation is not None and installation.manifest.permissions is not None
        self._is_pack_runtime = installation is not None and installation.manifest.has_mcp_runtime
        # v1–v6 可执行包（permissions 为空、不是内容包）：宿主冻结的授权输入在这里组装成原授权上下文。
        self._is_legacy = (installation is not None and installation.manifest.permissions is None
                           and not installation.manifest.is_content_only)
        self.process_sandbox = policy.process_sandbox or self._is_v8 or owner_identity != OwnerIdentity.local_main()
        self._verifier_consent = ""
        self.previous_cleanup = None
        self.target = self.plan = self.grant = None
        wiring = _LegacyWiring(self.owner, self.repository, self.binding, self.process_sandbox)
        self.context = _legacy_context(wiring, policy) if self._is_legacy else None
        # v8 与旧版可执行插件一样要构造运行计划（它们都有 entry、不是内容包）；老格式不管激活状态都要预测撤旧后的目标。
        needs_plan = installation is not None and ((self._is_v8 and installation.activation is None)
                                                   or self._is_legacy)
        # 关闭或不支持的 owner 连只读运行解析/计划都不做；execute 返回专用 not_started。
        needs_plan = needs_plan and (not self._is_pack_runtime
                                    or (self.pack_mcp_enabled and owner_identity == OwnerIdentity.local_main()))
        self.runtime, self.runtime_error = _runtime_facts(installation) if needs_plan else (None, "")
        if needs_plan and not self.runtime_error:
            self._prepare_authorization(installation)
        keys = ("plugin", "catalog_revision", "workspace", "permission_digest")
        self.model_spec = ToolModelSpec(PLUGIN_ENABLE_TOOL, "启用已验证内容；可执行插件另行准备环境并核验工具目录。", {
            "type": "object", "properties": {
                **{key: {"type": "string"} for key in (*keys, "confirm", "authorization", "authorization_revision")},
                **{key: {"type": "array", "items": {"type": "string"}} for key in ("read_roots", "write_roots", "program_roots")},
                "network": {"type": "boolean"}},
            "required": list(keys), "additionalProperties": False,
        })
        declared = bool(self.plan) and (self.context is None or bool(self.context.arguments.get("authorization")))
        self.runtime_policy = ToolRuntimePolicy(
            effect_resolver=EffectResolverPolicy("dangerous"), approval_policy=ApprovalPolicy("never"),
            idempotency_policy=IdempotencyPolicy("operation"), mutates_workspace=False,
            resource_scopes=(ResourceScopePolicy("declared", static_scopes=(self.plan.resource_scope,))
                             if declared else ResourceScopePolicy("none")),
        )

    # LLM: 原请求重放由执行器完成；v8 按总开关关闭在确认前返回 not_started/not_committed，旧版失败保持原事实。
    #   老格式先核对权限码与授权身份（漂移另发下一确认请求），确认后才进入撤旧与启用。
    # 函数用途: 先拒绝未具安全底座的订阅包，再处理老格式授权与旧版确认，将实际提交状态交回原工具账。
    def execute(self, params: dict) -> ToolHandlerOutcome:
        failure = _preflight_failure(self, params)
        if failure is not None:
            return failure
        if self.grant is not None:
            confirmation = self._permission_confirmation(params)
            if confirmation is not None:
                return confirmation
        if self.grant is None and self.runtime is not None:
            confirmation = self._confirmation()
            if params.get("confirm") != confirmation["confirm_code"]:
                return _confirmation_required(confirmation)
        if _needs_verifier_consent(self.installation):
            # 能力包 v2：声明了检查程序的内容包，启用即同意宿主自动运行这些包内程序，必须先给管理员看并凭确认码继续
            details = verifier_confirmation_details(self.installation.manifest, self.installation.package_sha256)
            if params.get("confirm") != verifier_confirmation_code(details):
                return _confirmation_required({**details, "confirm_code": verifier_confirmation_code(details)})
            self._verifier_consent = verifier_consent_sha256(details)
        self._enable_side_effect_started = False
        self._enable_stage = "enable"
        try:
            result = self._enable()
        except PluginInstallationError as exc:
            if exc.commit_state == "unknown":
                effect = "unknown"
            elif exc.commit_state == "not_committed" and not self._enable_side_effect_started:
                effect = "not_started"
            else:
                effect = "failed"
            code = "TOOL_OPERATION_OUTCOME_UNKNOWN" if effect == "unknown" else "TOOL_RUNTIME_ERROR"
            return self._failure(
                exc.reason, code, effect, exc.commit_state,
                error_details={
                    "exception_type": type(exc).__name__,
                    "reported_cause": exc.reason,
                    "stage": self._enable_stage,
                },
            )
        except EnvironmentPreparationError as exc:
            effect = "failed" if exc.exit_confirmed else "unknown"
            code = "TOOL_RUNTIME_ERROR" if exc.exit_confirmed else "TOOL_OPERATION_OUTCOME_UNKNOWN"
            return self._failure(
                exc.reason, code, effect,
                error_details={"exception_type": type(exc).__name__, "reported_cause": exc.reason, "stage": "prepare_environment"},
            )
        except _PackCatalogInvalid:
            return self._failure(
                "pack_catalog_invalid", "MCP_PACK_CATALOG_INVALID", "failed",
                error_details={"exception_type": "_PackCatalogInvalid", "reported_cause": "pack_catalog_invalid", "stage": "catalog"},
            )
        except MCPError as exc:
            details: dict[str, object] = {"exception_type": type(exc).__name__, "stage": "endpoint"}
            if getattr(exc, "code", ""):
                details["reported_cause"] = str(exc.code)
            return self._failure("plugin_endpoint_failed", "TOOL_RUNTIME_ERROR", "failed", error_details=details)
        except BackgroundLaunchError as exc:
            effect = "failed" if exc.cleanup_confirmed else "unknown"
            code = "TOOL_RUNTIME_ERROR" if exc.cleanup_confirmed else "TOOL_OPERATION_OUTCOME_UNKNOWN"
            details = {"exception_type": type(exc).__name__, "stage": "launch"}
            if isinstance(exc, OSError) and exc.errno is not None:
                details["errno"] = exc.errno
            return self._failure("plugin_launch_failed", code, effect, error_details=details)
        except Exception as exc:  # noqa: BLE001 原执行链保留未确认结果，不能按异常文本推断已清理或重新准备
            details = {"exception_type": type(exc).__name__, "stage": "enable"}
            if isinstance(exc, OSError) and exc.errno is not None:
                details["errno"] = exc.errno
            return self._failure("activation_unconfirmed", "TOOL_OPERATION_OUTCOME_UNKNOWN", "unknown", "unknown", error_details=details)
        return ToolHandlerOutcome(PLUGIN_ENABLE_TOOL, True, "包版本已启用，新任务将读取该代贡献。",
                                  result_envelope={PLUGIN_ENABLE_TOOL: result})

    # LLM: 构造与执行间刷新 self.* 是有意的；旧码对不上新事实就重给完整预览，只有码/身份匹配最新授权才进入 _enable。
    # 函数用途: 让 _enable 消费用户最后确认的那份授权，不用构造时缓存，刷新无效事实不启动、不撤旧代。
    def _permission_confirmation(self, params: dict):
        if self.grant is None:
            return None
        try:
            # 跨方法刷新固定状态有意保持同源；下方码与身份双重比较失败时只能重新预览，不能自动采用新授权执行。
            self.runtime, self.target, self.plan, self.grant = refresh_enable_authorization(self.context, self.installation)
        except PluginInstallationError as exc:
            return self._failure(
                exc.reason,
                "TOOL_RUNTIME_ERROR",
                "not_started",
                error_details={"exception_type": type(exc).__name__, "reported_cause": exc.reason, "stage": "authorization"},
            )
        confirmation = self._confirmation()
        if params.get("confirm") == confirmation["confirm_code"] and params.get("authorization") == confirmation["authorization_id"]:
            return None
        if params.get("authorization"):
            self.context = replace(self.context, arguments={**self.context.arguments, "authorization": ""})
            self.target, self.plan, self.grant = prepare_enable_authorization(self.context, self.installation, self.runtime)
            confirmation = self._confirmation()
        return _confirmation_required(confirmation)

    # LLM: 按包类型分流：老格式组装授权身份与预测 target 的计划；v8 只按未激活事实生成运行计划。
    # 函数用途: 为启用构造准备计划、授权与撤旧预测；失败原因收进 runtime_error 供 execute 结构化返回。
    def _prepare_authorization(self, installation) -> None:
        if not self._is_legacy:
            self.plan = plan_plugin_environment(installation, self.binding.request.operation_id,
                                                runtime_fingerprint=self.runtime.fingerprint if self.runtime else None)
            return
        try:
            self.target, self.plan, self.grant = prepare_enable_authorization(self.context, installation, self.runtime)
        except PluginInstallationError as exc:
            self.runtime_error = exc.reason
        except (OSError, ValueError):
            self.runtime_error = "legacy_permission_invalid"

    # LLM: 激活 CAS、环境副作用、握手目录和退出确认按序发生；老格式先精确撤旧代并复核预测 target 与清理确认。
    #   原安装先复核 CAS，启动/发布重核固定授权，restricted 缺 B7 拒启动；候选只作验收，确认退出后才发布。
    # 函数用途: 在固定版本上完成启用；安装或权限漂移不发布，旧资源退出未知不开放新代。
    def _enable(self) -> dict:
        store, entry = PluginInstallStore(self.owner), self.installation
        if entry.manifest.is_content_only:
            return self._enable_content(store, entry)
        if self.plan is None:
            if entry.enabled and store.require_activation(entry.manifest.plugin_id, entry.activation_id) == entry:
                return {"plugin_id": entry.manifest.plugin_id, "activation_id": entry.activation_id,
                        "revision": entry.revision, "enabled": True, "outcome": "unchanged"}
            raise PluginInstallationError("activation_unsettled", "原插件激活尚未清理，不能准备新一代。")
        if self._is_legacy:
            if next((row for row in store.snapshot() if row.manifest.plugin_id == entry.manifest.plugin_id), None) != entry:
                raise PluginInstallationError("revision_conflict", "安装事实已变化，请重新取得完整预览。")
            self._require_authorization()
            facts = _LegacyRetireFacts(self.context, self.target)
            if entry.activation is not None:
                self._enable_side_effect_started = True
            self._enable_stage = "retire_previous"
            entry, self.previous_cleanup = _retire_before_enable(entry, facts)
            if self.previous_cleanup is not None:
                self._enable_side_effect_started = True
        self._enable_stage = "prepare_activation"
        package = inspect_plugin_package(store.package_bytes(entry))
        operation = PluginEnvironmentOperation.bind(self.owner, self.repository, self.binding, self.plan,
                                                     host_credential_env_names=self.host_credential_env_names)
        preparing = (PluginActivation(self.plan, "preparing", permission_json=canonical_permission_json(self.grant))
                     if self._is_legacy else PluginActivation(self.plan, "preparing"))
        prepared = store.change_activation(PluginActivationRequest(self.plan.operation_id, entry.revision, preparing))
        self._enable_side_effect_started = True
        self._enable_stage = "authorize"
        self._require_authorization()
        self._enable_stage = "prepare_environment"
        prepare_plugin_environment(self.owner, package, operation)
        operation.authorize()
        self._enable_stage = "verify_candidate"
        tools, cleanup, pinned = self._candidate(operation, prepared.installation)
        self._enable_stage = "authorize"
        self._require_authorization()
        operation.authorize()
        digest = (catalog_digest_of(pinned_tool_declarations(pinned)) if pinned is not None
                  else plugin_catalog_digest(entry.manifest))
        active = replace(prepared.installation.activation, phase="active", catalog_sha256=digest, pinned_catalog_json=pinned)
        assert digest == activation_catalog_digest(entry.manifest, active)
        self._enable_stage = "publish_activation"
        published = store.change_activation(PluginActivationRequest(self.plan.operation_id, prepared.installation.revision, active))
        return {"plugin_id": entry.manifest.plugin_id, "enabled": True, "activation_id": active.activation_id,
                "revision": published.installation.revision, "environment_ref": self.plan.environment_ref,
                "tools": tools if pinned is not None else [tool.model_spec.name for tool in tools],
                "commit_state": published.commit_state,
                **({"previous_cleanup": self.previous_cleanup} if self.previous_cleanup else {}),
                "candidate_cleanup": {"session_id": cleanup.record["session_id"], "confirmed": cleanup.confirmed,
                                      "terminations": [asdict(item) for item in cleanup.terminations]}}

    # LLM: 候选带原宿主来源擦洗并两次复核授权；finally 精确停止本候选，未确认退出 UNKNOWN、不发布。
    # 函数用途: 在固定权限仍成立时核验工具目录，不把候选连接当作已启用。
    def _candidate(self, operation, installation):
        self._require_authorization()
        client = PluginMCPClient(self.owner, installation, process_sandbox=self.process_sandbox,
                                 host_credential_env_names=self.host_credential_env_names,
                                 host_exclusive_roots=self.host_exclusive_roots, config=self.config)
        pinned_mode = (installation.manifest.has_mcp_runtime
                       and installation.manifest.mcp_servers[0].tool_catalog == "pinned_on_enable")
        pinned = None
        try:
            try:
                self._require_authorization()
                transport = client.start()
                if pinned_mode:
                    try:
                        infos = client.list_tools(transport=transport)
                    except MCPError as exc:
                        # 重名/坏 schema 在 MCP 解析层已拒绝；只转换目录阶段的协议错误，启动和超时仍原分类。
                        if exc.code == "MCP_PROTOCOL_ERROR":
                            raise ValueError("MCP_PACK_CATALOG_INVALID") from exc
                        raise
                    pinned = pinned_catalog_json_from_tools(infos)
                    tools = [plugin_tool_name(installation.manifest.plugin_id, item.name)
                             for item in pinned_tool_declarations(pinned)]
                else:
                    tools = client.discover_tools(transport)
                self._require_authorization()
                operation.authorize()
            finally:
                cleanup = client.stop()
                if not cleanup.confirmed:
                    raise EnvironmentPreparationError("candidate_cleanup_unconfirmed", started=True, exit_confirmed=False)
        except ValueError as exc:
            # finally 的退出证明先于错误转换；未确认清理仍由原异常进入 UNKNOWN，不能冒报 failed。
            if pinned_mode and exc.args == ("MCP_PACK_CATALOG_INVALID",):
                raise _PackCatalogInvalid() from exc
            raise
        return tools, cleanup, pinned

    # LLM: 老格式在候选启动与发布前复核固定授权；v8 没有这条授权账，保持原 B7 门。
    # 函数用途: 复核本次授权事实未变，变化时拒绝继续，不自动扩权或换代。
    def _require_authorization(self) -> None:
        if self._is_legacy:
            require_enable_authorization(self.context, self.installation, self.grant)

    # LLM: 内容启用沿原 operation 与安装 CAS，先复验固定 blob，再直接发布无进程代；不调用环境、沙箱或 MCP。
    # 函数用途: 启用纯内容能力包，重复启用只核对同一代，撤销未释放时拒绝重开。
    def _enable_content(self, store, entry) -> dict:
        store.package_bytes(entry)
        if entry.activation is not None:
            if entry.enabled and store.require_activation(entry.manifest.plugin_id, entry.activation_id) == entry:
                return {"plugin_id": entry.manifest.plugin_id, "activation_id": entry.activation_id,
                        "revision": entry.revision, "enabled": True, "outcome": "unchanged", "runtime": "none"}
            raise PluginInstallationError("activation_unsettled", "原内容激活尚未释放。")
        operation_id = self.binding.request.operation_id
        active = PluginContentActivation(operation_id, entry.manifest.plugin_id, entry.package_sha256,
                                         entry.revision, entry.settings_revision,
                                         verifier_consent_sha256=self._verifier_consent)
        self._enable_stage = "publish_content"
        published = store.change_activation(PluginActivationRequest(operation_id, entry.revision, active))
        return {"plugin_id": entry.manifest.plugin_id, "enabled": True, "activation_id": active.activation_id,
                "revision": published.installation.revision, "outcome": published.outcome,
                "commit_state": published.commit_state, "runtime": "none"}

    # LLM: 老格式四维、策略、原安装/旧代、精确未来操作/新代及解释器进同一码，v6 原程序和文件事实一并绑定；
    #   v8 沿用宿主解析的运行时事实生成确认内容，不回显私有配置。
    # 函数用途: 为启用生成完整预览与确认码；老格式附确认命令，v8 保持原确认结构。
    def _confirmation(self) -> dict:
        package = inspect_plugin_package(PluginInstallStore(self.owner).package_bytes(self.installation))
        if self._is_legacy:
            details = {**self.grant, "authorization_id": authorization_identity(self.context).request_id,
                       "catalog_revision": self.catalog_revision,
                       "previous_activation_id": self.installation.activation_id,
                       "previous_installation_ref": self.installation.installation_ref}
            if self.runtime is not None:
                details["runtime"] = confirmation_details(self.installation.manifest, package.sha256, self.runtime,
                                                          inspect_plugin_files(package))
            details["confirm_code"] = confirmation_code(details)
            return {**details, "confirm_command": permission_confirm_command(details)}
        details = confirmation_details(self.installation.manifest, package.sha256, self.runtime, inspect_plugin_files(package))
        if self._is_pack_runtime:
            pack = pack_mcp_confirmation_facts(self.installation.manifest, idle_stop_seconds=self.pack_mcp_idle_stop_seconds)
            # 清单没有文件长度；纯投影不读盘，实际大小沿同次已核包字节补入，全部事实一起进确认码。
            pack["files"] = details["files"]
            details = {**details, **pack}
        return {**details, "confirm_code": confirmation_code(details)}

    # LLM: 失败保存旧代清理事实，UNKNOWN 不洗成未发生；不回显配置或底层异常。
    # 函数用途: 让原请求区分未开始、失败和旧代已撤销、退出未知。
    def _failure(
        self,
        reason,
        error_code,
        effect,
        commit_state="not_committed",
        *,
        error_details: dict[str, object] | None = None,
    ) -> ToolHandlerOutcome:
        if effect == "not_started":
            message = f"插件启用前置校验未通过（{reason}），未触发任何启用或环境变更。"
            next_action = "请核对启用前置策略、目录版本或运行时依赖后再由管理员重新发起。"
        elif effect == "unknown":
            message = f"插件启用结果尚未完全确认（{reason}），请先查询原请求状态。"
            next_action = "请先查看原管理请求与插件激活状态，未确认清理前不要重复发起启用。"
        elif getattr(self, "_enable_side_effect_started", False):
            message = f"插件启用失败（{reason}）：前置旧代停用或环境准备已执行，但最终启用发布未提交。"
            next_action = "请先查看当前插件激活状态（preparing/revoked）与环境残留，清理或确认后再由管理员重新启用。"
        else:
            message = f"插件启用失败（{reason}），请核对失败阶段后再处理。"
            next_action = "请排查上述启用阶段原因后重新检查运行时与沙箱状态。"
        envelope: dict[str, object] = {
            PLUGIN_ENABLE_TOOL: {
                "reason": reason,
                "commit_state": commit_state,
                **({"previous_cleanup": self.previous_cleanup} if self.previous_cleanup else {}),
            }
        }
        if error_details:
            envelope["error_details"] = dict(error_details)
        return ToolHandlerOutcome(
            PLUGIN_ENABLE_TOOL,
            False,
            message,
            error_code=error_code,
            effect_outcome=effect,
            next_action=next_action,
            result_envelope=envelope,
        )


# LLM: 启用前只检查固定快照、宿主策略和本机沙箱能力；拒绝结果不准备环境，也不改变激活状态。
# 函数用途: 把启用前置检查集中起来，保证安全拒绝都发生在确认与副作用之前。
def _preflight_failure(tool, params: dict) -> ToolHandlerOutcome | None:
    if params["catalog_revision"] != tool.catalog_revision:
        return tool._failure("stale_catalog", "PLUGIN_CATALOG_STALE", "not_started")
    if tool.installation is None or tool.installation.manifest.plugin_id != params["plugin"]:
        return tool._failure("plugin_missing", "TOOL_INVALID_ARGUMENTS", "not_started")
    is_pack_runtime = getattr(tool, "_is_pack_runtime", False)
    if is_pack_runtime and not tool.pack_mcp_enabled:
        return tool._failure("pack_mcp_disabled", "PACK_MCP_DISABLED", "not_started")
    if is_pack_runtime and getattr(tool.owner, "identity", OwnerIdentity.local_main()) != OwnerIdentity.local_main():
        return tool._failure("pack_mcp_owner_unsupported", "PACK_MCP_OWNER_UNSUPPORTED", "not_started")
    if tool._is_v8 and not is_pack_runtime and not tool.events_enabled:
        return tool._failure("plugin_events_disabled", "PLUGIN_DISABLED", "not_started")
    if tool._is_v8 and not is_pack_runtime and not tool.events_owner_allowed:
        return tool._failure("plugin_events_owner_not_allowed", "PLUGIN_PERMISSION_DENIED", "not_started")
    if tool.runtime_error:
        return tool._failure(tool.runtime_error, "TOOL_RUNTIME_ERROR", "not_started")
    problem = _sandbox_problem(tool)
    if problem:
        return tool._failure(problem, _sandbox_error_code(problem), "not_started")
    return None


# LLM: 沙箱检查使用 v8 清单中的网络、解释器和隐藏根规格；不能因规格推导失败而退回普通沙箱。
#   老格式 restricted 用固定授权投影的策略走同一就绪门，网络 true 在 Linux 同样要求端口隔离。
# 函数用途: 在启用准备开始前确认当前插件所需的进程沙箱可用。
def _sandbox_problem(tool) -> str:
    if tool.plan is None:
        return ""
    if tool._is_legacy:
        return _legacy_sandbox_problem(tool)
    v8_sandbox = None
    if tool._is_v8:
        v8_sandbox, problem = plugin_v8_sandbox_options(
            tool.owner.home_dir,
            network=bool(tool.installation.manifest.permissions.network),
            interpreter=_v8_interpreter_paths(tool.installation.manifest, tool.runtime),
        )
        if problem:
            return problem
    if v8_sandbox is None:
        return plugin_sandbox_problem(tool.process_sandbox, tool.owner.home_dir,
                                      **host_source_arguments(tool.host_exclusive_roots))
    return plugin_sandbox_problem(tool.process_sandbox, tool.owner.home_dir, sandbox_policy=v8_sandbox,
                                  host_exclusive_roots=tool.host_exclusive_roots)


# LLM: restricted 启用预检沿同一上界与来源投影，不能在确认后退回未收窄的路径；wide 保持原开关语义。
#   三种模式都与 _candidate 的实际客户端消费同一份宿主独占来源，预检规格与启动规格一致。
# 函数用途: 老格式插件的启用前沙箱检查；restricted 用固定授权投影的策略做同一就绪门检查。
def _legacy_sandbox_problem(tool) -> str:
    if tool.grant is None:
        return ""
    if tool.grant["mode"] != "restricted":
        return plugin_sandbox_problem(tool.process_sandbox, tool.owner.home_dir,
                                      **host_source_arguments(tool.host_exclusive_roots))
    return plugin_sandbox_problem(True, tool.owner.home_dir, sandbox_policy=policy_from_grant(
        tool.grant, scope_ceiling=tool.context.scope_ceiling, host_exclusive_roots=tool.context.forbidden_roots),
        host_exclusive_roots=tool.host_exclusive_roots)


# LLM: 组装 LegacyEnableContext 需要 owner/repo/binding 与沙箱档；收成一份冻结线束避免长参数接口。
# 类用途: 承载老格式授权上下文组装用的宿主冻结线束。
@dataclass(frozen=True)
class _LegacyWiring:
    owner: object
    repository: object
    binding: object
    process_sandbox: bool


# LLM: 上下文和范围上界只由管理宿主注入；确认字段不能替代或丢弃当前 owner 的有效范围。
# 函数用途: 把 policy 里的老格式授权输入组装成 LegacyEnableContext。
def _legacy_context(wiring: _LegacyWiring, policy: PluginEnablePolicy) -> LegacyEnableContext:
    return LegacyEnableContext(wiring.owner, wiring.repository, wiring.binding,
                               dict(policy.legacy_arguments or {}), wiring.process_sandbox,
                               policy.legacy_sandbox_default, tuple(policy.legacy_forbidden_roots),
                               scope_ceiling=policy.scope_ceiling)


# LLM: 撤旧校验需要冻结的授权上下文与预测 target；收成一份事实避免长参数接口。
# 类用途: 承载一次老格式撤旧校验的冻结输入。
@dataclass(frozen=True)
class _LegacyRetireFacts:
    context: object
    target: object


# LLM: 撤旧后任何偏差（清理未确认、版本与预测不符）都不发布；restricted 的沙箱施加留给启动复核。
# 函数用途: 执行老格式撤旧并校验清理确认与预测 target，返回实际释放记录供后续发布。
def _retire_before_enable(entry, facts: _LegacyRetireFacts):
    entry, cleanup = retire_for_enable(facts.context, entry)
    if cleanup is not None and (not cleanup["cleanup_confirmed"] or not cleanup["released"]):
        raise PluginInstallationError("previous_cleanup_unconfirmed", "旧代退出尚未确认，未开放新代。", commit_state="unknown")
    if entry != facts.target:
        raise PluginInstallationError("revision_conflict", "清理后安装版本与确认不符。")
    return entry, cleanup


# LLM: 只对尚未激活、声明了检查程序的纯内容包要求执行同意；已激活版本走原“保持不变”分支，不重复询问。
# 函数用途: 判断这次启用是否需要检查程序的执行确认。
def _needs_verifier_consent(entry) -> bool:
    capability = getattr(entry.manifest, "capability", None) if entry is not None else None
    verification = getattr(capability, "verification", None)
    return (entry is not None and entry.activation is None and entry.manifest.is_content_only
            and verification is not None and verification.runs_package_code)


# LLM: 只对尚未激活的 v6 非 Python 包解析运行时事实（读 PATH 与解释器文件，不执行）；失败原因交给 execute 结构化返回。
# 函数用途: 为启用工具取得本机运行时事实或失败原因；Python 包返回 (None, "")。
def _runtime_facts(installation) -> tuple[PluginRuntimeFacts | None, str]:
    if installation.manifest.entry is None:
        return None, ""
    try:
        return resolve_plugin_runtime(installation.manifest), ""
    except PluginRuntimeError as exc:
        return None, exc.reason


# LLM: Python/Node 解释器路径来自启用时解析并固定的 runtime，exec 别名与真实目标一起交给收窄读校验。
# 函数用途: 为 v8 运行时整理宿主已确认的解释器路径；无外部解释器的随包可执行入口返回 None。
def _v8_interpreter_paths(manifest, runtime: PluginRuntimeFacts | None) -> PluginInterpreterPaths | None:
    entry = manifest.entry
    if entry is None or entry.kind != "interpreter" or runtime is None or runtime.kind != "interpreter":
        return None
    candidate = shutil.which(runtime.interpreter_name) or runtime.interpreter_path
    return PluginInterpreterPaths(runtime.interpreter_name, Path(candidate), Path(runtime.interpreter_path))


# LLM: 只有 Linux network:true 的端口边界缺口使用专用 taxonomy code；其余启用拒绝保持原工具失败合同。
# 函数用途: 把沙箱拒绝原因映射成稳定的启用错误码。
def _sandbox_error_code(reason: str) -> str:
    if reason == "gateway_port_isolation_unavailable":
        return PLUGIN_GATEWAY_PORT_ISOLATION_ERROR_CODE
    return "TOOL_RUNTIME_ERROR"


# LLM: 启用前确认预览：结构化 state 供回执层识别，专用错误码不是参数错误；v6 程序确认与能力包检查程序确认共用。
# 函数用途: 生成“需要先确认”的启用回执，不提交任何激活。
def _confirmation_required(confirmation: dict) -> ToolHandlerOutcome:
    return ToolHandlerOutcome(
        PLUGIN_ENABLE_TOOL, False, "启用前需要你确认这个插件会运行的程序。",
        error_code="PLUGIN_CONFIRMATION_REQUIRED", effect_outcome="not_started",
        result_envelope={PLUGIN_ENABLE_TOOL: {"reason": "confirmation_required", "state": "confirmation_required",
                                              "commit_state": "not_committed", "confirmation": confirmation}})
