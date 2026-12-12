"""只校验宿主授权记录和激活计划的绑定，不加载交互确认流程。"""
from __future__ import annotations

from datetime import datetime, timezone

from ..common.strict_json import load_strict_json
from ..plugin_host.errors import HostAPIError
from ..plugin_host.schemas import (
    canonical_json,
    closed,
    integer,
    quota_schema,
    strict_json,
    text,
    validate_local_user_id,
    validate_object,
)
from ..plugin_manifest_host_v9 import host_capabilities


# LLM: 列表既限制长度也去重，通配符从条目schema直接拒绝。
# 函数用途: 构造有界、无重复的授权列表。
def _list_schema(item: dict, minimum: int = 0) -> dict:
    return {"type": "array", "items": item, "minItems": minimum, "maxItems": 100, "uniqueItems": True}


# LLM: 执行范围只接受固定工具/固定资产内容，网络不能开启。
# 函数用途: 生成闭合的有限执行授权结构。
def execution_schema() -> dict:
    asset = closed({"kind": {"enum": ["script", "workflow"]}, "id": text(128, 1, r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"),
                    "revision": integer(2147483647, 1), "sha256": text(64, 64, r"^[0-9a-f]{64}$")})
    return closed({"tool_names": _list_schema(text(96, 1, r"^[A-Za-z0-9_]{1,96}$")),
                   "asset_refs": _list_schema(asset), "network": {"type": "boolean", "enum": [False]},
                   "max_concurrent_requests": integer(8, 1), "max_tokens_per_request": integer(1000000, 1),
                   "max_duration_seconds": integer(86400, 1), "max_tool_calls": integer(1000)})


# 能力枚举动态取唯一 host_capabilities（含七项 business.*）；只接受显式 manifest 与用户选择交集。
# 目录新增词汇不迁移或扩充旧 grant；批准仍不免除原普通执行预算、真人票据、Owner 和目标名单复验。
# 函数用途: 返回确认预览中可选择的API授权字段。
def selection_schema() -> dict:
    ids = _list_schema(text(64, 1, r"^(\*|[a-z0-9][a-z0-9_-]{1,63})$"))
    resource = closed({"created_by_installation": {"type": "boolean"},
                       "explicit_ids": _list_schema(text(128, 1, r"^[A-Za-z0-9_.:-]+$"))})
    return closed({"approved_capabilities": _list_schema({"enum": sorted(host_capabilities())}, 1),
                   "target_user_ids": ids, "manageable_user_ids": ids, "creatable_user_ids": ids,
                   "threads": resource, "tasks": resource, "quota_ceiling": quota_schema(),
                   "execution": execution_schema(), "expires_at": {"type": ["string", "null"]}})


# LLM: UTC时间不接受无时区或偏移区；过期仍可读回历史，但不能作为有效权限。
# 函数用途: 校验可选到期时间并返回UTC秒数。
def expiry_timestamp(value) -> float | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 40 or not value.endswith(("Z", "+00:00")):
        raise HostAPIError("INVALID_SCHEMA")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo != timezone.utc:
            raise ValueError("不是UTC")
        return parsed.timestamp()
    except (ValueError, OverflowError):
        raise HostAPIError("INVALID_SCHEMA") from None


# LLM: 显式星号原样保留；其余UID仍核保留账号及严格语法，不以通配免掉目标身份检查。
# 函数用途: 校验管理员选择并生成独立副本。
def validate_selection(value) -> dict:
    result = validate_object(value, selection_schema())
    for key in ("target_user_ids", "manageable_user_ids", "creatable_user_ids"):
        for user_id in result[key]:
            if user_id != "*":
                validate_local_user_id(user_id)
    expiry_timestamp(result["expires_at"])
    return result


# LLM: 校验入口不授予权限，后续仍需验证安装和原激活。
# 函数用途: 验证完整宿主授权范围。
def validate_host_grant(value):
    digest = text(64, 64, r"^[0-9a-f]{64}$")
    schema = closed({**selection_schema()["properties"], "schema": {"enum": ["plugin_host_grant.v1"]},
                     "grant_revision": integer(2147483647, 1), "installation_ref": digest,
                     "package_sha256": digest, "activation_id": digest})
    result = validate_object(value, schema)
    validate_selection({key: result[key] for key in selection_schema()["properties"]})
    return result


# LLM: 原启用器的完整确认信封在此拆分，重复承运必须完全相同；旧无API授权记录不改字节。
# 函数用途: 规范化激活内的OS权限与宿主API权限，并核对固定计划。
def normalize_activation_grant(activation) -> None:
    permission = load_strict_json(activation.permission_json) if activation.permission_json else None
    carried = permission.pop("host_api_grant", None) if isinstance(permission, dict) else None
    encoded = activation.host_api_grant_json
    if carried is not None:
        if encoded is not None and canonical_json(strict_json(encoded.encode())) != canonical_json(carried):
            raise ValueError("重复授权不一致")
        encoded = canonical_json(carried)
        object.__setattr__(activation, "permission_json", canonical_json(permission))
    if encoded is None:
        return
    grant = validate_host_grant(strict_json(encoded.encode()))
    if (not isinstance(permission, dict) or permission.get("mode") != "restricted"
            or grant["package_sha256"] != activation.plan.package_sha256
            or grant["activation_id"] != activation.activation_id
            or any(grant[key] != permission.get(key) for key in ("installation_ref", "package_sha256", "activation_id"))):
        raise ValueError("宿主授权与固定OS权限或原计划不一致")
    object.__setattr__(activation, "host_api_grant_json", canonical_json(grant))


# LLM: 每次读安装或准备提交都从显式v9判定，不让旧包承载新授权，也不让v9借旧兼容启动。
# 函数用途: 核对授权、manifest及原安装身份，准备时额外绑定前一提交引用。
def validate_installation_grant(entry, activation=None, *, preparing: bool = False) -> dict | None:
    current = entry.activation if activation is None else activation
    encoded = getattr(current, "host_api_grant_json", None)
    if not entry.manifest.host_api_v9:
        if encoded is not None:
            raise ValueError("旧包不能携带v9授权")
        return None
    if entry.legacy_permission_json is not None:
        raise ValueError("v9不允许兼容授权")
    if current is None:
        return None
    if encoded is None:
        raise ValueError("v9缺少固定宿主授权")
    grant = validate_host_grant(strict_json(encoded.encode()))
    if (grant["package_sha256"] != entry.package_sha256
            or grant["activation_id"] != current.activation_id
            or not set(grant["approved_capabilities"]) <= set(entry.manifest.host_api)
            or (preparing and grant["installation_ref"] != entry.installation_ref)):
        raise ValueError("宿主授权与安装不一致")
    return grant
