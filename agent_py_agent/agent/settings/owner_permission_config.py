"""读取 owner 工具策略并生成当前工作片的权限配置。"""

from __future__ import annotations

from dataclasses import replace
from json import JSONDecodeError
from pathlib import Path

from ..common.value_parsing import decode_json_document
from ..contracts.owner_access import is_permission_admin

APPROVAL_MODES = {
    "ask": "默认确认（自己家目录内工作，敏感操作询问）",
    "auto": "自主工作（自己家目录内自动执行，主/子代理不逐次询问）",
    "full-access": "Full Access（仅本机管理员；可访问家目录外，不逐次询问）",
}


# LLM: 只暴露固定错误文案，不能让坏配置回退为 auto 或将私有策略正文带入公开回执。
# 类用途: 表示审批配置无效或不可读；调用者应安全拒绝操作。
class ApprovalModeError(ValueError):
    pass


# LLM: home 由宿主解析；缺字段保留为继承，未知 schema/模式和坏 JSON 均拒绝，不能按默认值掩盖坏账。
# 函数用途: 读取本用户原有工具策略，保留其他字段，不创建文件。
def read_owner_tool_policy(home: object) -> dict:
    path = Path(home.owner_tool_policy_json)
    try:
        payload = decode_json_document(path.read_bytes())
    except FileNotFoundError:
        payload = {}
    except (OSError, JSONDecodeError, UnicodeDecodeError):
        raise ApprovalModeError("工具审批配置无法读取，未放宽权限。") from None
    if not isinstance(payload, dict):
        raise ApprovalModeError("工具审批配置无法读取，未放宽权限。")
    data = payload if path.exists() else default_tool_policy_payload()
    mode = data.get("permission_mode", "ask")
    if data.get("schema_version") != "tool-policy.v1" or not isinstance(mode, str) or mode not in APPROVAL_MODES:
        raise ApprovalModeError("工具审批配置无效，未放宽权限。")
    if mode == "full-access" and not is_permission_admin(home):
        raise ApprovalModeError("Full Access 仅本机管理员可用。")
    return data


# LLM: 禁用表和可选 permission_mode 同属唯一 owner 工具策略；无选择时保持部署行为，模式只能由用户控制入口设置。
# 函数用途: 返回新用户的默认工具策略，不赋予全权限或自动取消本人确认。
def default_tool_policy_payload() -> dict[str, object]:
    return {
        "schema_version": "tool-policy.v1",
        "disabled_tools": [],
    }


# LLM: 权限变更在新工作片边界冻结；子代理无条件保持家目录墙，旧部署尚无用户选择时不改原配置。
# 函数用途: 把已确认模式映射到原 access_mode/path_access_mode，不创建第二套路径权限规则。
def permission_config(config: object, home: object, *, inherited: bool = False):
    if not hasattr(home, "owner_tool_policy_json"):
        return config
    data = read_owner_tool_policy(home)
    mode = data.get("permission_mode", "ask")
    if "permission_mode" not in data and not inherited:
        return config
    access = "full-access" if mode == "full-access" and not inherited else "workspace-write"
    if getattr(config, "access_mode", "") == "restricted":
        access = "restricted"
    path_mode = "full" if access == "full-access" else "normal"
    if config.access_mode == access and config.path_access_mode == path_mode:
        return config
    return replace(config, access_mode=access, path_access_mode=path_mode)
