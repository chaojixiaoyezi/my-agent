# LLM: 更新 handler 只能由已授权宿主经原 ToolExecutor 调用；只读一次授权包字节，写入事实归 PluginInstallStore.update_package。
#   模型不可见（组装处 exposure 指定）；never 只免重复询问已明确提交的管理员动作，不豁免身份、输入或路径硬门。
# 模块用途: 把"用新版本包替换已停用插件"接到原工具副作用合同，结果带配置是否保留的结构化事实。

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

from .capability.external_plugin_import import (
    ExternalImportError,
    ExternalImportRequest,
    import_claude_plugin,
)
from .path_access_policy import PathAccessPolicy
from .plugin_install_store import PluginInstallStore
from .plugin_installation import PluginInstallationError
from .plugin_manifest import PluginPackageError
from .plugin_package import PackageReadLimits, inspect_plugin_package
from .plugin_sources import (
    PluginSourceError,
    open_plugin_source_directory,
    plugin_source_error_envelope,
    plugin_source_is_directory,
    read_plugin_source,
)
from .plugin_update import PLUGIN_UPDATE_TOOL, PluginUpdateRequest
from .tooling.models import (
    ApprovalPolicy,
    BaseTool,
    EffectResolverPolicy,
    IdempotencyPolicy,
    ToolHandlerOutcome,
    ToolModelSpec,
    ToolRuntimePolicy,
)


# LLM: 依赖是宿主固定的 owner Store、路径策略、工作根和操作 ID，不接受模型或包自报 owner；目标插件来自显式参数。
# 类用途: 执行一次静态包替换，不创建虚拟环境、不导入或启动插件，不切换激活。
class PluginUpdateTool(BaseTool):
    # 函数用途: 准备本次更新工具声明，构造不读写文件。
    def __init__(self, store: PluginInstallStore, policy: PathAccessPolicy, workspace: Path, operation_id: str) -> None:
        self.store, self.policy, self.workspace, self.operation_id = store, policy, workspace, operation_id
        keys = ("plugin", "source", "catalog_revision", "workspace", "permission_digest")
        self.model_spec = ToolModelSpec(
            PLUGIN_UPDATE_TOOL, "用同一插件的新版本本地包替换已停用插件，配置结构不变时保留私有配置。",
            {"type": "object", "properties": {key: {"type": "string"} for key in keys},
             "required": list(keys), "additionalProperties": False},
        )
        self.runtime_policy = ToolRuntimePolicy(
            effect_resolver=EffectResolverPolicy("mutating"), approval_policy=ApprovalPolicy("never"),
            idempotency_policy=IdempotencyPolicy("operation"), mutates_workspace=False,
        )

    # LLM: 源权限与严格打开先于写入，bytes 固定后不再打开来源；领域失败按 reason/commit_state 结构化返回，
    #   未知提交状态保留 unknown，不由文案推断未执行；成功回执带 settings_restored/settings_reason 与新旧版本号。
    # 函数用途: 读取新包、按当前安装版本提交替换，返回可对账的领域回执。
    def execute(self, params: dict) -> ToolHandlerOutcome:
        plugin_id = str(params["plugin"])
        imported = None
        try:
            limits = PackageReadLimits()
            if plugin_source_is_directory(params["source"], self.workspace):
                source = open_plugin_source_directory(params["source"], self.workspace, self.policy)
                imported = import_claude_plugin(ExternalImportRequest(source, path_check=self.policy.check))
                package = inspect_plugin_package(imported.built.payload, limits=limits)
                if package.manifest.plugin_id != plugin_id:
                    raise ExternalImportError("PLUGIN_IMPORT_ID_CONFLICT", "update_id_mismatch")
            else:
                package = inspect_plugin_package(read_plugin_source(
                    params["source"], self.workspace, self.policy, max_bytes=limits.archive_bytes,
                ), limits=limits)
        except ExternalImportError as exc:
            return ToolHandlerOutcome(PLUGIN_UPDATE_TOOL, False, f"外部插件目录未导入：{exc.code}（{exc.detail}）。",
                                      error_code=exc.code, effect_outcome="not_started",
                                      result_envelope={PLUGIN_UPDATE_TOOL: {"reason": "import_" + exc.code.lower()}})
        except PluginSourceError as exc:
            # 来源问题按结构化原因分开告知：不存在（含解析基准）、越权、链接；不把三者混成一句。
            return ToolHandlerOutcome(PLUGIN_UPDATE_TOOL, False, str(exc), error_code="TOOL_INVALID_ARGUMENTS",
                                      effect_outcome="not_started",
                                      result_envelope={PLUGIN_UPDATE_TOOL: plugin_source_error_envelope(exc, self.policy)})
        except PluginPackageError as exc:
            return ToolHandlerOutcome(PLUGIN_UPDATE_TOOL, False, f"插件包格式无效：{exc}", error_code="TOOL_INVALID_ARGUMENTS",
                                      effect_outcome="not_started",
                                      result_envelope={PLUGIN_UPDATE_TOOL: {"reason": f"package_{exc.reason}"}})
        except (OSError, ValueError, RuntimeError) as exc:
            details: dict[str, object] = {"exception_type": type(exc).__name__, "stage": "read_package"}
            if isinstance(exc, OSError) and exc.errno is not None:
                details["errno"] = exc.errno
            return ToolHandlerOutcome(
                PLUGIN_UPDATE_TOOL, False, f"插件包来源不可读或格式无效（{type(exc).__name__}）。",
                error_code="TOOL_INVALID_ARGUMENTS", effect_outcome="not_started",
                next_action="请检查新版本包路径、读取权限与格式后再提交更新。",
                result_envelope={"error_details": details},
            )
        previous = next((entry for entry in self.store.snapshot() if entry.manifest.plugin_id == plugin_id), None)
        if imported is not None and previous is not None and not previous.manifest.is_capability_pack:
            return ToolHandlerOutcome(PLUGIN_UPDATE_TOOL, False, "同名的是插件，能力包不会覆盖它。",
                                      error_code="PLUGIN_IMPORT_ID_CONFLICT", effect_outcome="not_started",
                                      result_envelope={PLUGIN_UPDATE_TOOL: {"reason": "import_plugin_import_id_conflict"}})
        report = {"plugin_id": plugin_id, "enabled": False,
                  "previous_version": previous.manifest.version if previous is not None else "",
                  "package_version": package.manifest.version}
        try:
            result = self.store.update_package(PluginUpdateRequest(
                plugin_id, package, self.operation_id, previous.revision if previous is not None else 0,
                installation_scope=previous.installation_scope if previous is not None else "private",
            ))
        except PluginInstallationError as exc:
            report.update(reason=exc.reason, commit_state=exc.commit_state, receipt=asdict(exc.receipt) if exc.receipt else None)
            effect = "unknown" if exc.commit_state == "unknown" else ("not_started" if exc.commit_state == "not_committed" else "failed")
            if effect == "not_started":
                message = f"插件更新未提交（{exc.reason}），原安装未发生变化。"
                next_action = "请核对插件标识、停用状态与目录修订版本后重新提交更新。"
            elif effect == "unknown":
                message = f"插件更新结果尚未确认（{exc.reason}），请先查询该请求状态。"
                next_action = "请先查询原更新请求和已安装插件版本，勿直接重放更新。"
            else:
                message = f"插件更新失败（{exc.reason}），请查看该请求状态。"
                next_action = "请核对更新失败原因后由管理员处理。"
            code = (
                "TOOL_OPERATION_OUTCOME_UNKNOWN"
                if effect == "unknown"
                else ("TOOL_INVALID_ARGUMENTS" if exc.reason in {"plugin_missing", "plugin_conflict"} else "TOOL_RUNTIME_ERROR")
            )
            return ToolHandlerOutcome(
                PLUGIN_UPDATE_TOOL, False, message,
                error_code=code, effect_outcome=effect, next_action=next_action,
                result_envelope={
                    PLUGIN_UPDATE_TOOL: report,
                    "error_details": {"exception_type": type(exc).__name__, "reported_cause": exc.reason, "stage": "update"},
                },
            )
        except Exception as exc:  # noqa: BLE001 进入安装存储后意外异常保留未知，不自动执行第二次
            report["commit_state"] = "unknown"
            details = {"exception_type": type(exc).__name__, "stage": "update"}
            if isinstance(exc, OSError) and exc.errno is not None:
                details["errno"] = exc.errno
            return ToolHandlerOutcome(
                PLUGIN_UPDATE_TOOL, False, f"插件更新结果尚未确认（{type(exc).__name__}）。",
                error_code="TOOL_OPERATION_OUTCOME_UNKNOWN", effect_outcome="unknown",
                next_action="请先查询原更新请求与插件目录状态，确认后再决定下一步。",
                result_envelope={PLUGIN_UPDATE_TOOL: report, "error_details": details},
            )
        report.update(outcome=result.outcome, commit_state=result.commit_state,
                      receipt=asdict(result.receipt) if result.receipt else None,
                      settings_restored=result.settings_restored, settings_reason=result.settings_reason,
                      revision=result.installation.revision)
        message = {"updated": ("插件已更新到新版本，当前停用；私有配置已保留，可直接 enable。" if result.settings_restored
                               else "插件已更新到新版本，当前停用；" + ("新版本配置结构变化，原配置未保留，请先 configure 再 enable。"
                                                                if result.settings_reason == "incompatible" else "可直接 enable。")),
                   "unchanged": "新包与当前安装相同，没有变化。",
                   "replayed": "同一更新请求已提交过，复读原结果。"}[result.outcome]
        if imported is not None:
            report["import_receipt"] = imported.receipt
        return ToolHandlerOutcome(PLUGIN_UPDATE_TOOL, True, message, result_envelope={PLUGIN_UPDATE_TOOL: report})
