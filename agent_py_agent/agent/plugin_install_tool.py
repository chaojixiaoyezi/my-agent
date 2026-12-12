# LLM: 安装 handler 只能由已授权宿主经原 ToolExecutor 调用；只读一次授权包字节，安装事实仍归 PluginInstallStore。
# 模块用途: 默认停用安装沿原工具副作用合同；内容和程序均可公开，但发布资格归原Store核验。

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

from .capability.external_plugin_import import (
    ExternalImportError,
    ExternalImportRequest,
    ExternalImportResult,
    import_claude_plugin,
)
from .path_access_policy import PathAccessPolicy
from .plugin_install_store import PluginInstallStore
from .plugin_installation import PluginInstallationError, PluginInstallRequest
from .plugin_manifest import PluginPackageError
from .plugin_package import PackageReadLimits, PluginPackageSnapshot, inspect_plugin_package
from .plugin_sources import (
    PluginSourceError,
    open_plugin_source_directory,
    plugin_source_error_envelope,
    plugin_source_is_directory,
    read_plugin_source,
)
from .tooling.models import (
    ApprovalPolicy,
    BaseTool,
    EffectResolverPolicy,
    IdempotencyPolicy,
    ToolHandlerOutcome,
    ToolModelSpec,
    ToolRuntimePolicy,
)

PLUGIN_INSTALL_TOOL = "plugin_install"


def plugin_mutation_spec(
    name: str, description: str, required: tuple[str, ...], *, optional: tuple[str, ...] = (),
) -> tuple[ToolModelSpec, ToolRuntimePolicy]:
    spec = ToolModelSpec(name, description, {
        "type": "object", "properties": {key: {"type": "string"} for key in (*required, *optional)},
        "required": list(required), "additionalProperties": False,
    })
    return spec, ToolRuntimePolicy(
        effect_resolver=EffectResolverPolicy("mutating"), approval_policy=ApprovalPolicy("never"),
        idempotency_policy=IdempotencyPolicy("operation"), mutates_workspace=False,
    )


def load_plugin_package(
    tool_name: str, params: dict, workspace: Path, policy: PathAccessPolicy, *,
    next_action: str, expected_id: str | None = None,
) -> tuple[PluginPackageSnapshot, ExternalImportResult | None] | ToolHandlerOutcome:
    imported = None
    try:
        limits = PackageReadLimits()
        if plugin_source_is_directory(params["source"], workspace):
            source = open_plugin_source_directory(params["source"], workspace, policy)
            imported = import_claude_plugin(ExternalImportRequest(source, path_check=policy.check))
            package = inspect_plugin_package(imported.built.payload, limits=limits)
            if expected_id is not None and package.manifest.plugin_id != expected_id:
                raise ExternalImportError("PLUGIN_IMPORT_ID_CONFLICT", "update_id_mismatch")
        else:
            package = inspect_plugin_package(read_plugin_source(
                params["source"], workspace, policy, max_bytes=limits.archive_bytes,
            ), limits=limits)
    except ExternalImportError as exc:
        return ToolHandlerOutcome(tool_name, False, f"外部插件目录未导入：{exc.code}（{exc.detail}）。",
                                  error_code=exc.code, effect_outcome="not_started",
                                  result_envelope={tool_name: {"reason": "import_" + exc.code.lower()}})
    except PluginSourceError as exc:
        # 来源问题按结构化原因分开告知：不存在（含解析基准）、越权、链接；不把三者混成一句。
        return ToolHandlerOutcome(tool_name, False, str(exc), error_code="TOOL_INVALID_ARGUMENTS",
                                  effect_outcome="not_started",
                                  result_envelope={tool_name: plugin_source_error_envelope(exc, policy)})
    except PluginPackageError as exc:
        return ToolHandlerOutcome(tool_name, False, f"插件包格式无效：{exc}", error_code="TOOL_INVALID_ARGUMENTS",
                                  effect_outcome="not_started",
                                  result_envelope={tool_name: {"reason": f"package_{exc.reason}"}})
    except (OSError, ValueError, RuntimeError) as exc:
        details: dict[str, object] = {"exception_type": type(exc).__name__, "stage": "read_package"}
        if isinstance(exc, OSError) and exc.errno is not None:
            details["errno"] = exc.errno
        return ToolHandlerOutcome(
            tool_name,
            False,
            f"插件包来源不可读或格式无效（{type(exc).__name__}）。",
            error_code="TOOL_INVALID_ARGUMENTS",
            effect_outcome="not_started",
            next_action=next_action,
            result_envelope={"error_details": details},
        )
    return package, imported


# LLM: 模型不可见由组装处 exposure 明确指定；never 只免重复询问已明确提交的管理员安装，不豁免身份、输入或路径硬门。
# 类用途: 执行一次静态包保存，不创建虚拟环境、不导入或启动插件。
class PluginInstallTool(BaseTool):
    # LLM: 依赖是宿主固定的 owner Store、路径策略、工作根和操作 ID，不接受模型或包自报 owner。
    # 函数用途: 准备本次安装工具声明，构造不读写文件。
    def __init__(self, store: PluginInstallStore, policy: PathAccessPolicy,
                 workspace: Path, operation_id: str) -> None:
        self.store, self.policy, self.workspace, self.operation_id = store, policy, workspace, operation_id
        self.model_spec, self.runtime_policy = plugin_mutation_spec(
            PLUGIN_INSTALL_TOOL, "保存经过授权的本地插件包，默认停用。",
            ("source", "catalog_revision", "workspace", "permission_digest"), optional=("scope",),
        )

    # LLM: 源严格打开先于写入；scope只限定枚举，公共管理员门仍在原Store，不因程序格式旁路。
    # 函数用途: 读取包、检查当前安装版本并提交默认停用记录，返回可对账的领域回执。
    def execute(self, params: dict) -> ToolHandlerOutcome:
        loaded = load_plugin_package(
            PLUGIN_INSTALL_TOOL, params, self.workspace, self.policy,
            next_action="请检查插件包来源路径、读取权限及归档格式后重新发起安装。",
        )
        if isinstance(loaded, ToolHandlerOutcome):
            return loaded
        package, imported = loaded
        scope = str(params.get("scope") or "private")
        if scope not in {"private", "public"}:
            return ToolHandlerOutcome(PLUGIN_INSTALL_TOOL, False, "范围必须是 private 或 public。",
                                      error_code="TOOL_INVALID_ARGUMENTS", effect_outcome="not_started")
        try:
            previous = next((entry for entry in self.store.snapshot()
                             if entry.manifest.plugin_id == package.manifest.plugin_id), None)
            if imported is not None and previous is not None and not previous.manifest.is_capability_pack:
                return ToolHandlerOutcome(PLUGIN_INSTALL_TOOL, False, "同名的是插件，能力包不会覆盖它。",
                                          error_code="PLUGIN_IMPORT_ID_CONFLICT", effect_outcome="not_started",
                                          result_envelope={PLUGIN_INSTALL_TOOL: {"reason": "import_plugin_import_id_conflict"}})
            installed = self.store.install(PluginInstallRequest(
                package, self.operation_id, previous.revision if previous is not None else 0,
                installation_scope=scope,
            ))
        except PluginInstallationError as exc:
            effect = "not_started" if exc.commit_state == "not_committed" else ("unknown" if exc.commit_state == "unknown" else "failed")
            if effect == "not_started":
                message = f"插件安装未提交（{exc.reason}），当前已安装状态未变化。"
                code = "TOOL_INVALID_ARGUMENTS" if exc.reason in {"plugin_missing", "plugin_conflict"} else "TOOL_RUNTIME_ERROR"
                next_action = "请核对目录版本、插件包内容与安装条件后重新发起安装。"
            elif effect == "unknown":
                message = f"插件安装结果尚未确认（{exc.reason}），请先查询该请求状态。"
                code = "TOOL_OPERATION_OUTCOME_UNKNOWN"
                next_action = "请先查询原安装请求和当前插件目录，确认状态后再决定后续操作。"
            else:
                message = f"插件安装失败（{exc.reason}），请查看该请求状态。"
                code = "TOOL_RUNTIME_ERROR"
                next_action = "请检查失败原因后由管理员重新处理。"
            return ToolHandlerOutcome(
                PLUGIN_INSTALL_TOOL, False, message,
                error_code=code, effect_outcome=effect, next_action=next_action,
                result_envelope={
                    "plugin_install": {"reason": exc.reason, "commit_state": exc.commit_state,
                                       "receipt": asdict(exc.receipt) if exc.receipt else None},
                    "error_details": {"exception_type": type(exc).__name__, "reported_cause": exc.reason, "stage": "install"},
                },
            )
        except Exception as exc:  # noqa: BLE001 进入安装存储后意外异常保留未知，不自动执行第二次
            details = {"exception_type": type(exc).__name__, "stage": "install"}
            if isinstance(exc, OSError) and exc.errno is not None:
                details["errno"] = exc.errno
            return ToolHandlerOutcome(
                PLUGIN_INSTALL_TOOL, False, f"插件安装结果尚未确认（{type(exc).__name__}）。",
                error_code="TOOL_OPERATION_OUTCOME_UNKNOWN", effect_outcome="unknown",
                next_action="请先查询原安装请求状态与插件目录，勿直接重放安装请求。",
                result_envelope={"error_details": details},
            )
        return ToolHandlerOutcome(
            PLUGIN_INSTALL_TOOL, True, "插件包已保存，当前停用。",
            result_envelope={"plugin_install": {
                "plugin_id": installed.installation.manifest.plugin_id, "enabled": False,
                "installation_scope": installed.installation.installation_scope,
                "outcome": installed.outcome, "commit_state": installed.commit_state,
                "receipt": asdict(installed.receipt) if installed.receipt else None,
                **({"import_receipt": imported.receipt} if imported is not None else {}),
            }},
        )
