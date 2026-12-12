# LLM: 包管理和主空间调试需要显式独立能力；旧write/execute不自动获得新权限，批准及实时范围独立核验。
# 模块用途: 校验插件宿主v2能力清单，不让新接口借旧插件或管理员安装身份提权。
from __future__ import annotations

# 旧插件清单仍可读取这些词汇；实际可调用动作只来自当前宿主目录。
_LEGACY_CAPABILITIES = frozenset({
    "business.approve", "business.configure", "business.control", "business.execute",
    "business.govern", "business.observe", "business.read",
})


# LLM: plugins.manage/workflows.debug及business七项必须独立申请批准，不由write/execute或安装者身份推导。
# 函数用途: 列出v9通用能力词汇，明确区分包管理、管理员调试与旧受限执行。
def host_capabilities() -> frozenset[str]:
    return frozenset({"read", "write", "chat.history", "chat", "threads.manage", "requests.cancel", "execute",
                      "users.read", "users.manage", "act_as_user", "interactions.read", "interactions.respond",
                      "tasks.read", "tasks.control", "goals.read", "goals.control", "memory.read", "artifacts.read",
                      "assets.read", "assets.write", "recorder.control",
                      "audit_group.read", "audit_group.invoke", "plugins.manage", "workflows.debug"}) | _LEGACY_CAPABILITIES


# LLM: list/tuple入口由调用者指定，不做字符串拆分或去重清洗。
# 函数用途: 拒绝空、重复和未知能力。
def validate_capabilities(value, *, sequence_type=tuple) -> tuple[str, ...]:
    if (not isinstance(value, sequence_type) or not value or len(value) > len(host_capabilities())
            or any(not isinstance(item, str) or item not in host_capabilities() for item in value)
            or len(set(value)) != len(value)):
        raise ValueError("v9宿主能力集合无效")
    return tuple(value)


# LLM: 直接构造也必须文件入口且禁止订阅，不因绕过JSON而放宽。
# 函数用途: 验证v9清单的版本标记和入口限制。
def validate_v9_manifest(manifest) -> None:
    if (manifest.host_api_v9 is not True or manifest.entry is None or manifest.is_content_only
            or manifest.permissions is not None or manifest.events or manifest.tool_gates):
        raise ValueError("v9只接受无事件订阅的文件入口")
    validate_capabilities(manifest.host_api)


# LLM: 闭合字段沿v6唯一目录读取，不复制旧协议的入口/工具校验。
# 函数用途: 解析显式v9声明并委托原文件入口构造。
def manifest_from_v9(cls, payload: dict):
    from .plugin_manifest import files_plugin_manifest_fields
    if (not isinstance(payload, dict) or set(payload) != set(files_plugin_manifest_fields(v8=False))
            or payload["schema_version"] != "plugin_package.v9"):
        raise ValueError("v9清单字段无效")
    validate_capabilities(payload["host_api"], sequence_type=list)
    return cls._from_v6(payload)


# LLM: 新版本只有显式标记才能输出；旧v6字节原样保留。
# 函数用途: 将共用文件入口投影定格为v9。
def serialize_manifest_v9(manifest, payload: dict) -> dict:
    validate_v9_manifest(manifest)
    return {**payload, "schema_version": "plugin_package.v9"}
