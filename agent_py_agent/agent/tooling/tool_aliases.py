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
        elif self.action is not None:
            instruction += "。请按该动作的定义填写参数"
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
        # 平面定义的顶层通常是多个动作的并集，只保留必填项和该动作明确声明的提示。
        hints = dict(runtime.model_spec.hints.action_parameters).get(action, ())
        fields = dict.fromkeys(k for k in fields if k in required or k in hints or k == "action")
        for key in ("oneOf", "anyOf"):
            branches = [(branch, choices) for branch in schema.get(key, ())
                        if (choices := branch_action_set(branch)) is not None]
            if not branches:
                continue
            matches = [branch for branch, choices in branches if action in choices]
            if not matches:
                return None
            # 同一动作有多个合法形状时只提示共同字段。
            common = set.intersection(*(set(branch["properties"]) for branch in matches))
            if any(branch.get("additionalProperties") is False for branch in matches):
                fields = dict.fromkeys(k for k in fields if k in common)
            fields.update(dict.fromkeys(k for k in matches[0]["properties"] if k in common))
            required.update(dict.fromkeys(k for k in matches[0].get("required", ())
                                          if all(k in b.get("required", ()) for b in matches)))
        if "action" not in fields:
            return None
        del fields["action"]
        required = {k: None for k in required if k in fields}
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


def retired_workflow_input(name: str, arguments: object) -> bool:
    """只认已退役的结构化动作和参数，脚本输入及用户正文保持原样。"""
    if not isinstance(arguments, dict):
        return False
    if name == 'schedule':
        target = arguments.get('execution_target')
        return ('workflow_id' in arguments or isinstance(target, dict) and target.get('kind') == 'workflow')
    if name in ('asset_delivery', 'admin_controls'):
        return arguments.get('asset_kind') == 'workflow'
    if name == 'audit_group_invoke_asset':
        return arguments.get('asset_type') == 'workflow'
    if name in ('business_activity', 'business_execution', 'business_space'):
        action = arguments.get('action')
        params = arguments.get('params')
        filters = params.get('filter') if isinstance(params, dict) else None
        return ((isinstance(action, str) and action.startswith(('workflows.', 'workflow_runs.')))
                or isinstance(filters, dict) and 'workflow_run_id' in filters)
    return False
