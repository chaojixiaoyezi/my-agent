# LLM: 只从目标Owner规范资产存储读取固定脚本，绝不跨Owner回退或从请求载荷直接取代码执行。
# 模块用途: 为插件宿主v2生产组合提供注册资产核验与受限资产执行端口。
from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from copy import deepcopy

from ..assets.descriptor import execution_definition_ref
from ..assets.script_store import ScriptStore
from ..path_access_policy import HostSandboxPaths
from ..tooling.sandbox import SandboxUnavailable
from ..workflows.datasource_runtime import bind_script_execution_record
from ..workflows.script_runner import ScriptRunner
from .errors import HostAPIError
from .execution_policy import AssetGrant


# LLM: 修订号优先读取描述符元数据中的正整数revision，其次读取纯数字version，缺省为1。
# 函数用途: 归一化已注册资产的整数修订号。
def _asset_revision(metadata: object, version: object) -> int:
    if isinstance(metadata, dict) and type(metadata.get("revision")) is int and metadata["revision"] >= 1:
        return metadata["revision"]
    if isinstance(version, str) and version.isdigit() and int(version) >= 1:
        return int(version)
    return 1


# LLM: 仅读取目标Owner私有ScriptStore（禁用全局extra_roots），返回独立副本；授权与执行只消费这一份。
# 函数用途: 取得当前Owner已注册脚本的一份私有执行记录。
def _script_record(home, script_id: str) -> dict:
    try:
        record = ScriptStore(home, extra_roots=()).get_script(script_id)
    except (ValueError, KeyError, OSError) as exc:
        raise HostAPIError("ASSET_NOT_FOUND", 404) from exc
    if record is None:
        raise HostAPIError("ASSET_NOT_FOUND", 404)
    return deepcopy(record)


# LLM: 仅读取目标Owner私有ScriptStore（禁用全局extra_roots），同时返回授权AssetGrant与完整执行配置摘要。
# 函数用途: 读取当前Owner已注册脚本的AssetGrant与执行完整性指纹。
def _script_fingerprint(
    home, script_id: str, allowed_assets: tuple[AssetGrant, ...] = ()
) -> tuple[AssetGrant, str]:
    return _record_fingerprint(script_id, _script_record(home, script_id), allowed_assets)


# LLM: 授权与完整执行定义摘要都由同一份记录计算；旧代码摘要与修订授权兼容判定不变。
# 函数用途: 从一份脚本记录派生AssetGrant与执行完整性指纹。
def _record_fingerprint(
    script_id: str, record: dict, allowed_assets: tuple[AssetGrant, ...] = ()
) -> tuple[AssetGrant, str]:
    rev = _asset_revision(record.get("metadata"), record.get("version"))
    code_digest = hashlib.sha256(str(record["code"]).encode("utf-8")).hexdigest()
    record_digest = execution_definition_ref(record, kind='script')
    candidate = AssetGrant("script", script_id, rev, record_digest)
    legacy = AssetGrant("script", script_id, rev, code_digest)
    grant = next((item for item in allowed_assets if item.kind == 'script' and item.asset_id == script_id
        and getattr(item, 'execution_definition_ref', '') == record_digest), None)
    if grant is None:
        grant = candidate if candidate in allowed_assets else legacy if legacy in allowed_assets else candidate
        if 'execution_definition_ref' in AssetGrant.__dataclass_fields__ and grant not in allowed_assets:
            from dataclasses import replace
            grant = replace(grant, execution_definition_ref=record_digest)
    return grant, record_digest


# LLM: 仅读取目标Owner私有ScriptStore（禁用全局extra_roots），摘要由真实磁盘代码或规范记录计算。
# 函数用途: 读取并构造当前Owner已注册脚本的AssetGrant。
def _script_grant(home, script_id: str, allowed_assets: tuple[AssetGrant, ...] = ()) -> AssetGrant:
    return _script_fingerprint(home, script_id, allowed_assets)[0]


# LLM: 复制一份私有执行记录，派生指纹须与准入时的AssetGrant(及冻结引用)完全相同；只在原runner调用期间绑定。
#   准入后被编辑的活记录不能替换被调用正文；原逐步fence与workflow/旧授权兼容判定保持不变。
# 函数用途: 把已准入的同一份脚本定义钉到一次原runner调用。
@contextmanager
def _pinned_script(home, script_id: str, allowed_assets, grant: AssetGrant, reference: str | None = None):
    record = _script_record(home, script_id)
    current, digest = _record_fingerprint(script_id, record, allowed_assets)
    if current != grant or (reference is not None and digest != reference):
        raise HostAPIError("ASSET_CHANGED", 409)
    with bind_script_execution_record(home, script_id, None, record):
        yield


# LLM: 按精确动作分派到目标Owner规范资产存储，不接受路径或通配符。
# 函数用途: 为ExecutionDomain读取当前注册资产的AssetGrant。
def registered_asset(context, payload: dict) -> AssetGrant:
    action = context.call.action
    home = context.owner_home.home_dir
    allowed = context.execution_policy.allowed_assets
    if action == "execute.script":
        return _script_grant(home, payload["script_id"], allowed)
    raise HostAPIError("ACTION_NOT_AVAILABLE", 403)


# LLM: 优先读取授权budgets中的max_duration_seconds，兼容max_wall_time_ms，限制在[0.1, 3600]秒。
# 函数用途: 计算单次受限资产执行的授权总时长上限。
def _budget_timeout_seconds(context) -> float:
    budgets = getattr(getattr(context.source, "execution_policy", None), "budgets", None) or {}
    if "max_duration_seconds" in budgets:
        raw_seconds = float(budgets["max_duration_seconds"])
    elif "max_wall_time_ms" in budgets:
        raw_seconds = float(budgets["max_wall_time_ms"]) / 1000.0
    else:
        raw_seconds = 30.0
    return max(0.1, min(3600.0, raw_seconds))


# LLM: 调用方必须显式传可信宿主来源快照；使用AssetStepFence并强制禁网、读写根与时长预算。
# 函数用途: 带宿主来源保护执行目标Owner已获批的固定脚本。
def execute_registered_asset(
    context,
    plan,
    fence,
    *,
    host_credential_env_names: frozenset[str],
    host_path_protection: HostSandboxPaths,
) -> tuple[bool, str]:
    fence.check()
    payload = json.loads(plan.payload_json)
    home = context.owner_home.home_dir
    policy = context.execution_policy
    # 准入时的原AssetGrant是执行身份；之后的活记录只能被核对，不能另选正文。
    admitted = getattr(plan, "asset", None) or getattr(fence, "asset", None)
    if type(admitted) is not AssetGrant:
        raise HostAPIError("ASSET_DENIED", 403)
    max_timeout = _budget_timeout_seconds(context)
    runner = ScriptRunner(
        home, extra_write_roots=policy.write_roots, public_read_roots=policy.read_roots, restrict_to_roots=True,
        read_scope_mode='exact',
        owner_scope_root=home, agent_home_root=context.owner_home.root,
        host_credential_env_names=host_credential_env_names, host_path_protection=host_path_protection,
    )
    if plan.action != "execute.script":
        raise HostAPIError("ACTION_NOT_AVAILABLE", 403)
    with _pinned_script(home, payload["script_id"], policy.allowed_assets, admitted):
        try:
            result = runner.run_script(
                payload["script_id"],
                inputs=payload.get("inputs") or {},
                timeout_seconds=max_timeout,
                network_access=False,
            )
        except SandboxUnavailable as exc:
            fence.check()
            raise HostAPIError("HOST_NOT_READY", 503, "not_started") from exc
        except (ValueError, KeyError, OSError, RuntimeError):
            fence.check()
            return False, "SCRIPT_EXECUTION_FAILED"
    fence.check()
    return bool(result.ok), "" if result.ok else (result.error_code or "SCRIPT_EXECUTION_FAILED")
