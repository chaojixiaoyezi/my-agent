"""读取 owner 工具策略并生成当前工作片的权限配置。"""

from __future__ import annotations

from dataclasses import replace
from json import JSONDecodeError
from pathlib import Path

from ..common import step_looks
from ..common.json_io import _read_raw_file_bytes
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


# 类用途: 文件内容坏了（断电后空的或半截），不是有人写了不认识的设置。只有本机管理员自己的入口据此换成最严的一份。
class DamagedToolPolicyError(ApprovalModeError):
    pass


# LLM: home 由宿主解析；缺字段保留为继承，未知 schema/模式和坏 JSON 均拒绝，不能按默认值掩盖坏账。
#   once_per_step 只给看一眼的读用；拿着锁读了要改回去的入口必须直接读。
# 函数用途: 读取本用户原有工具策略，保留其他字段，不创建文件。
def read_owner_tool_policy(home: object, *, once_per_step: bool = False) -> dict:
    path = Path(home.owner_tool_policy_json)
    try:
        data = decode_json_document(step_looks.StepFile(path, _read_raw_file_bytes).read_bytes() if once_per_step
                                    else path.read_bytes())
    except FileNotFoundError:
        data = default_tool_policy_payload()
    except (JSONDecodeError, UnicodeDecodeError):
        raise DamagedToolPolicyError("工具审批配置无法读取，未放宽权限。") from None
    except OSError:
        raise ApprovalModeError("工具审批配置无法读取，未放宽权限。") from None
    if not isinstance(data, dict):
        raise DamagedToolPolicyError("工具审批配置无法读取，未放宽权限。")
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
    return _apply_permission_mode(config, read_owner_tool_policy(home, once_per_step=True), inherited=inherited)


def host_tool_config(config: object, home: object, tool: str, action: str):
    """从同一份已校验的权限文件取本片的模式与显式禁用；只能进一步收窄原注册表。"""
    data = read_owner_tool_policy(home)
    disabled = data.get("disabled_tools", [])
    if not isinstance(disabled, list) or any(not isinstance(value, str) for value in disabled):
        raise ApprovalModeError("工具禁用列表格式无效，未执行。请核对本用户的工具策略。")
    if any(value.strip() == tool or value.strip() == f"{tool}:{action}" for value in disabled):
        raise ApprovalModeError("定时执行目标工具已停用，本轮未执行。请核对本用户的工具策略。")
    return _apply_permission_mode(config, data, inherited=False)


def _apply_permission_mode(config, data, *, inherited):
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
