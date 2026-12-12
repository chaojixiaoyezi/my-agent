# LLM: 派工schema顶层仅batch_summary和items，每项独立持有goal及可选媒体字段；model只允许公开引用，不接端点或凭据；
#   effort 的八档枚举直接取唯一换算表，由宿主按模型声明降档，不能携带任何供应商原始字段。
# 模块用途: 声明派工和权限工具的结构字段，模型与档位字段可选且不扩大 owner 边界。
"""Native tool_use input-schema fragments for orchestration tools.

这些是 native tool_use 的精确 JSON Schema 片段（消除弱推导导致的 TOOL_INVALID_ARGUMENTS），
不是渲染进 prompt 的模型可读元数据，所以与 ``tool_spec_data.py`` 分开放置：后者受 compact
行数守卫约束，schema 片段不应挤占 prompt 元数据的行预算。只声明类型明确、execute 路径会按该
类型解析的参数（list/bool/object/int 等）；开放世界标量沿用上游 string 兜底。
"""

from __future__ import annotations

from typing import Any

from ...backends.reasoning_control import REASONING_LEVELS

_CREATE_ITEM_PARAMETER_SCHEMA: dict[str, Any] = {
    "goal": {"type": "string", "minLength": 1},
    "persistent_goal": {"type": "string", "minLength": 1, "maxLength": 4000},
    # 计划绑定紧跟 goal 展示给模型；它仍是可选字段，但承接已有 Todo 时应优先被看到并填写。
    "covers": {"type": "array", "items": {"type": "string"}},
    "description": {"type": "string", "maxLength": 240},
    "role": {"type": "string"},
    "agent_name": {"type": "string"},
    "model": {"type": ["string", "null"]},
    # 智能程度档位；枚举与 backends/reasoning_control.REASONING_LEVELS 一致，省略则继承当前会话的档位。
    "effort": {"type": "string", "enum": list(REASONING_LEVELS)},
    "tool_preset": {"type": "string", "enum": ["coding", "read_only", "none"]},
    "allowed_tools": {"type": "array", "items": {"type": "string"}},
    "allowed_skills": {"type": "array", "items": {"type": "string"}},
    "plan": {"type": "array", "items": {"type": "string"}},
    "input_refs": {"type": "array", "items": {"type": "string"}},
    "output_files": {"type": "array", "items": {"type": "string"}},
    "artifact_refs": {"type": "array", "items": {"type": "string"}},
    "replacement_for_run_ids": {"type": "array", "items": {"type": "string"}},
    "review_requirement_id": {"type": "string", "minLength": 1, "maxLength": 128},
    "long_running": {"type": "boolean"},
    "service_window_seconds": {"type": "integer", "minimum": 1},
    "delegation_constraints": {
        "type": "object",
        "properties": {
            "schema_version": {
                "type": "string",
                "description": "约束协议版本，默认当前版。",
            },
            "actor_runtime": {
                "type": "string",
                "enum": ["native", "external_instruction_only"],
                "description": "native 受宿主管理，external_instruction_only 仅生成外部协作指令。",
            },
            "max_cumulative_children": {
                "type": "integer",
                "minimum": 0,
                "description": "累计下级上限，0 禁止派工。",
            },
            "allow_descendants": {
                "type": "boolean",
                "description": "能否继续派工。",
            },
            "max_descendant_depth": {"type": "integer", "minimum": 0, "description": "剩余代数，每代减一，0 禁止再派。"},
            "exact_write_set": {
                "type": "array",
                "items": {"type": "string"},
                "description": "限定可写文件或目录。",
            },
            "allowed_read_inputs": {
                "type": "array",
                "items": {"type": "string"},
                "description": "限定可读文件或目录。",
            },
            "allowed_output_dirs": {
                "type": "array",
                "items": {"type": "string"},
                "description": "限定交付目录。",
            },
            "permitted_tools": {"type": "array", "items": {"type": "string"},
                                "description": "精确清单，覆盖 allowed_tools 的默认补齐。补权走 capability_request，审批不能绕过父级限制。"},
            "prohibited_actions": {
                "type": "array",
                "items": {"type": "string"},
                "description": "追加禁用动作或工具。",
            },
        },
        "additionalProperties": False,
    },
}
# capability 开关 subagent_input_media_enabled 打开时才进入 schema：media_ref 是 64 位十六进制内容哈希，宿主解析端再校验格式。
_CREATE_INPUT_MEDIA_ITEM_SCHEMA: dict[str, Any] = {
    "input_media_refs": {"type": "array", "items": {"type": "string"}},
}


# LLM: 顶层只返回batch_summary与items；input_media开关仅控制item内input_media_refs，无顶层派工字段或默认值广播。
# 函数用途: 生成规范批量派工参数，每项自带goal，可选媒体只挂当前item。
def create_parameter_schema(*, input_media: bool = False) -> dict[str, Any]:
    item_schema = {**_CREATE_ITEM_PARAMETER_SCHEMA, **(_CREATE_INPUT_MEDIA_ITEM_SCHEMA if input_media else {})}
    return {
        "batch_summary": {"type": "string"},
        "items": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": item_schema,
                "required": ["goal"],
                "additionalProperties": False,
            },
        },
    }


_CREATE_PARAMETER_SCHEMA: dict[str, Any] = create_parameter_schema()
_RESOLVE_CAPABILITY_PARAMETER_SCHEMA: dict[str, Any] = {
    "run_id": {"type": "string"},
    "decision": {"type": "string", "enum": ["grant", "deny"]},
    "reason": {"type": "string"},
    "request_id": {"type": "string"},
    "write_roots": {"type": "array", "items": {"type": "string"}},
    "tools": {"type": "array", "items": {"type": "string"}},
}
