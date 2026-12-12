# LLM: 授权仅存原激活记录，本模块不创建第二套权限账。
# 模块用途: 保留宿主授权校验的原导出，绑定普通私有安装的受限确认。
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache

from ..plugin_host.schemas import canonical_json, strict_json
from ..plugin_manifest_host_v9 import host_capabilities
from .host_grant_validation import (
    execution_schema,
    expiry_timestamp,
    normalize_activation_grant,
    selection_schema,
    validate_host_grant,
    validate_installation_grant,
    validate_selection,
)

__all__ = [
    "default_selection", "execution_schema", "expiry_timestamp", "host_capabilities", "host_grant_selection",
    "normalize_activation_grant", "prepare_host_confirmation", "selection_schema", "validate_host_grant",
    "validate_installation_grant", "validate_selection",
]


# LLM: 仅一次受信管理请求的暂态承运，不保存审批结果，不跨线程沿用，也不授予管理资格。
# 函数用途: 返回进程内上下文槽供原启用确认器读取显式范围。
@lru_cache(maxsize=1)
def _selection_slot() -> ContextVar:
    return ContextVar("plugin_host_selection", default=None)


# LLM: 选择必须在原管理员鉴权之后使用；finally清理保证下一次请求不能继承别人的选择。
# 函数用途: 在原管理命令执行期间承运一份闭合的API授权选择。
@contextmanager
def host_grant_selection(value):
    selected = validate_selection(value) if value is not None else None
    token = _selection_slot().set(canonical_json(selected) if selected is not None else None)
    try:
        yield
    finally:
        _selection_slot().reset(token)


# LLM: 默认只供完整确认预览，不隐式通过确认；跨用户名单、工具和资产都为空。
# 函数用途: 为未显式选范围的v9创建最小权限预览。
def default_selection(capabilities: tuple[str, ...]) -> dict:
    return {"approved_capabilities": list(capabilities), "target_user_ids": [], "manageable_user_ids": [],
            "creatable_user_ids": [], "threads": {"created_by_installation": True, "explicit_ids": []},
            "tasks": {"created_by_installation": True, "explicit_ids": []},
            "quota_ceiling": {"max_active_agents": 1, "max_subagents": 0, "max_depth": 0, "max_disk_mb": 64},
            "execution": {"tool_names": [], "asset_refs": [], "network": False, "max_concurrent_requests": 1,
                          "max_tokens_per_request": 4096, "max_duration_seconds": 60, "max_tool_calls": 0},
            "expires_at": None}


# LLM: 原确认流程可供普通私有安装使用，但必须restricted、无治理与代用户能力；返回值仍不是批准票据。
# 函数用途: 将v9有限范围附到原OS权限确认，让原确认码覆盖原操作及全部API范围。
def prepare_host_confirmation(context, entry, plan, os_grant: dict) -> dict:
    from ..user_space.owner_resolver import OwnerIdentity

    ordinary = context.owner.identity != OwnerIdentity.local_main()
    if os_grant["mode"] != "restricted":
        raise ValueError("v9只允许受限启用")
    if ordinary and (context.owner.identity.owner_kind != "user" or entry.installation_scope != "private"):
        raise ValueError("普通用户只能受限启用自己的私有插件")
    carried = _selection_slot().get()
    chosen = context.arguments.get("host_api_selection")
    if chosen is None:
        chosen = strict_json(carried.encode()) if carried is not None else default_selection(entry.manifest.host_api)
    selection = validate_selection(chosen)
    if ordinary and ({"users.manage", "act_as_user"} & set(selection["approved_capabilities"])
                     or any(selection[key] for key in ("target_user_ids", "manageable_user_ids", "creatable_user_ids"))):
        raise ValueError("普通用户私有插件不得申请跨用户或账号治理权限")
    if not set(selection["approved_capabilities"]) <= set(entry.manifest.host_api):
        raise ValueError("批准能力不得超过清单申请")
    grant = validate_host_grant({**selection, "schema": "plugin_host_grant.v1",
        "grant_revision": plan.installation_revision + 1, "installation_ref": entry.installation_ref,
        "package_sha256": entry.package_sha256, "activation_id": os_grant["activation_id"]})
    return {**os_grant, "host_api_grant": grant}
