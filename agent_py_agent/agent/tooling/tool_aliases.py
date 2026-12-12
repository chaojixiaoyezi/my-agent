"""工具改名只提供迁移指引，不转换调用或授权。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models import ToolModelSpec, ToolRuntimeSnapshot

# 旧名对应新工具名和动作。仅改名时动作为 None。
RENAMED_TOOLS: dict[str, tuple[str, str | None]] = {}


@dataclass(frozen=True, slots=True)
class ToolRedirect:
    requested: str
    spec: ToolModelSpec
    action: str | None
    parameters: tuple[str, ...]
    required: tuple[str, ...]

    @property
    def message(self) -> str:
        suffix = f"（action={self.action}）" if self.action is not None else ""
        return f"{self.requested} 已并入 {self.spec.name}{suffix}"

    @property
    def next_action(self) -> str:
        # 只展示授权定义中的参数名，不回显旧调用的键或值。
        instruction = f"请改用 {self.spec.name}"
        if self.action is not None:
            instruction += f"，指定 action={self.action}"
        if self.required:
            instruction += f"，必填参数为 {'、'.join(self.required[:32])}"
        remaining = [key for key in self.parameters[:32] if key not in self.required]
        if remaining:
            instruction += f"。按新定义填写 {'、'.join(remaining)}"
        return instruction + (" 等。" if len(self.parameters) > 32 else "。")


def branch_action_set(branch: object) -> set[str] | None:
    if not isinstance(branch, dict):
        return None
    props = branch.get("properties")
    act_prop = props.get("action") if isinstance(props, dict) else None
    if not isinstance(act_prop, dict):
        return None
    if isinstance(act_prop.get("const"), str) and act_prop["const"].strip():
        return {act_prop["const"].strip()}
    raw_enum = act_prop.get("enum")
    if isinstance(raw_enum, list):
        return {v.strip() for v in raw_enum if isinstance(v, str) and v.strip()}
    return None


def resolve_tool_redirect(snapshot: ToolRuntimeSnapshot, name: str) -> ToolRedirect | None:
    """只读本轮已收窄的公开定义。受限或缺失的动作不得经旧名找回。"""
    alias = RENAMED_TOOLS.get(name)
    if alias is None or name in snapshot.available_tool_names:
        return None
    target, action = alias
    if snapshot.allowed_tools is not None and target not in snapshot.allowed_tools:
        return None
    runtime = snapshot.runtime(target)
    if runtime is None or not runtime.exposure.model_visible or not runtime.availability.available:
        return None
    schema = runtime.model_spec.input_schema
    fields = dict.fromkeys(schema["properties"])
    required = dict.fromkeys(schema.get("required", ()))
    if action is not None:
        actions = branch_action_set(schema)
        if actions is not None and action not in actions:
            return None
        # 合并工具可把动作和参数放在各自的封闭分支，不能把另一动作的参数带入指引。
        for key in ("oneOf", "anyOf"):
            branches = [(branch, choices) for branch in schema.get(key, ())
                        if (choices := branch_action_set(branch)) is not None]
            if not branches:
                continue
            matches = [branch for branch, choices in branches if action in choices]
            if not matches:
                return None
            # 顶层可能汇总所有动作的属性，封闭分支只接受自身声明的字段。
            if all(branch.get("additionalProperties") is False for branch in matches):
                fields.clear()
            for branch in matches:
                fields.update(dict.fromkeys(branch["properties"]))
            if len(matches) == 1:
                required.update(dict.fromkeys(matches[0].get("required", ())))
        if "action" not in fields:
            return None
        del fields["action"]
        required.pop("action", None)
    return ToolRedirect(name, runtime.model_spec, action, tuple(fields), tuple(required))


def retired_datasource_guidance(name: str, arguments: object) -> str:
    """旧入口不能代为执行脚本，也不能把旧参数或凭据带到新调用。"""
    if name == "datasources":
        return "数据源工具已停用，本次未执行。请用固定脚本（scripts）读写专属目录，定时检查用监控（schedule）的 pre_script。"
    if not isinstance(arguments, dict):
        return ""
    if name == "scripts" and (arguments.get("action") in ("update_sources", "record_candidate")
                              or "data_sources" in arguments or "override_data_sources" in arguments):
        return "固定脚本（scripts）已停用数据源设置，本次未执行。请用 save 保存代码，run 时用 inputs 传参数、credentials 指定卡片凭据。"
    if name == "admin_controls" and arguments.get("asset_kind") == "datasource":
        return "数据源资产已停用，本次未执行。请用固定脚本（scripts）保存处理逻辑，分发时选 asset_kind=script。"
    return ""
