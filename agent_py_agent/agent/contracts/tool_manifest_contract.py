# LLM: 本模块只投影原工具快照；条件晋升和效果边界都取原策略，不复制判断逻辑或生成新权限。
# 模块用途: 为工具目录与归档提供可诊断的模型 schema、执行策略和任务绑定声明。
from __future__ import annotations

"""Machine-readable projection of one immutable ``ToolRuntimeSnapshot``.

The manifest is a view, never a second tool definition.  Model schema,
runtime policy, availability and execution all originate from the exact same
run snapshot passed to this module.
"""

from typing import Any

from .error_taxonomy import ErrorContract, error_contract, tool_failure_taxonomy
from .tool_runtime_snapshot import ToolRuntimeSnapshot


# LLM: manifest 只能投影同一 run 的 ToolRuntimeSnapshot；禁止接收 dict/spec 并猜测已删除字段。
# 函数用途: 将不可变工具运行快照转成目录、归档和诊断共用的机器清单。
def tool_manifest_payload(snapshot: object, *, include_failure_catalog: bool = True) -> dict[str, object]:
    if not isinstance(snapshot, ToolRuntimeSnapshot):
        raise TypeError("tool manifest requires ToolRuntimeSnapshot")
    # snapshot.runtimes 已经是本 run 的 owner、allowlist 与 availability 交集。
    # manifest 只能投影这份事实；再次拿 user/group 去匹配 agent role 会让远程
    # TUI 的真实工具清单错误变成空集，而 provider 仍收到同一快照中的 Schema。
    visible_runtimes = tuple(
        runtime for runtime in snapshot.runtimes if runtime.exposure.model_visible
    )
    visible = [runtime.model_spec.name for runtime in visible_runtimes]
    executable = [
        runtime.model_spec.name
        for runtime in visible_runtimes
        if runtime.availability.available
        and runtime.model_spec.name in snapshot.available_tool_names
    ]
    permission_mode = _permission_mode(snapshot.owner_type)
    return {
        "schema_name": "tool_runtime_manifest",
        "schema_version": 3,
        "run_id": snapshot.run_id,
        "snapshot_hash": snapshot.snapshot_hash,
        "owner_type": snapshot.owner_type,
        "permission_scope": permission_mode,
        "allowed_tools": (
            sorted(snapshot.allowed_tools) if snapshot.allowed_tools is not None else None
        ),
        "visible_tools": visible,
        "executable_tools": executable,
        "unavailable_tools": [
            {"name": name, "error_code": code, "reason": reason}
            for name, code, reason in snapshot.unavailable_tools
        ],
        **(manifest_failure_fields(*manifest_failure_catalog()) if include_failure_catalog else {}),
        "tools": [
            _runtime_item(
                runtime,
                permission_mode=permission_mode,
                executable=runtime.model_spec.name in executable,
            )
            for runtime in visible_runtimes
        ],
    }


# LLM: 只投影当前快照内真实模型声明，不能把用途或示例当作执行授权。
# 函数用途: 展示工具参数、用途、可用性与原审批策略。
def _runtime_item(
    runtime: object,
    *,
    permission_mode: str,
    executable: bool,
) -> dict[str, object]:
    spec = runtime.model_spec
    spec.assert_schema_hash()
    policy = runtime.runtime_policy
    return {
        "name": spec.name,
        "category": spec.hints.category,
        "description": spec.description,
        "schema_hash": spec.schema_hash,
        "input_schema": spec.input_schema,
        "input_fields": _input_field_items(spec.input_schema),
        "model_hints": {
            "use_cases": list(spec.hints.use_cases),
            "avoid_when": list(spec.hints.avoid_when),
            "keywords": list(spec.hints.keywords),
            "examples": list(spec.hints.examples[:2]),
        },
        "runtime_policy": _runtime_policy_item(policy),
        "availability": {
            "available": runtime.availability.available,
            "error_code": runtime.availability.error_code,
            "reason": runtime.availability.reason,
        },
        "exposure": {
            "model_visible": runtime.exposure.model_visible,
        },
        "visible_in_context": True,
        "executable_in_context": executable,
        "permission_scope": permission_mode,
    }


def _input_field_items(input_schema: dict[str, object]) -> list[dict[str, object]]:
    properties = input_schema.get("properties")
    properties = properties if isinstance(properties, dict) else {}
    required = input_schema.get("required")
    required_names = (
        {str(item) for item in required if str(item).strip()}
        if isinstance(required, list)
        else set()
    )
    return [
        {
            "name": str(name),
            "required": str(name) in required_names,
            "description": (str(value.get("description") or "") if isinstance(value, dict) else ""),
        }
        for name, value in properties.items()
    ]


# LLM: manifest 只能展开 canonical ToolRuntimePolicy，effect/sandbox/条件晋升变体不得在此重新推断。
# 函数用途: 把一个工具的运行时策略投影成可诊断、可归档的机器清单。
def _runtime_policy_item(policy: object) -> dict[str, object]:
    resolver = policy.effect_resolver
    return {
        "effect_resolver": {
            "default_effect": resolver.default_effect,
            "strategy": resolver.strategy,
            "command_parameter": resolver.command_parameter,
            "parameter_overrides": [
                {
                    "field": field_name,
                    "values": [{"value": value, "effect": effect} for value, effect in variants],
                }
                for field_name, variants in resolver.by_parameter
            ],
            "combination_overrides": [
                {
                    "conditions": [
                        {"field": field_name, "value": value}
                        for field_name, value in conditions
                    ],
                    "effect": effect,
                }
                for conditions, effect in resolver.by_parameter_combinations
            ],
        },
        "approval_policy": {
            "mode": policy.approval_policy.mode,
            "always_effects": list(policy.approval_policy.always_effects),
            **({"require_human_when": [
                {"field": condition.field, "operator": condition.operator, "value": condition.value}
                for condition in policy.approval_policy.require_human_when
            ]} if policy.approval_policy.require_human_when else {}),
            "owner_grant_parameters": [
                {"field": name, "values": list(values)}
                for name, values in policy.approval_policy.owner_grant_parameters
            ],
        },
        "sandbox_policy": {
            "mode": policy.sandbox_policy.mode,
            "contained_by_parameter": [
                {"field": field_name, "values": list(values)}
                for field_name, values in policy.sandbox_policy.contained_by_parameter
            ],
        },
        "idempotency_policy": {"scope": policy.idempotency_policy.scope},
        "timeout_policy": {"seconds": policy.timeout_policy.seconds},
        "concurrency_policy": {"mode": policy.concurrency_policy.mode},
        "resource_scopes": {
            "mode": policy.resource_scopes.mode,
            "parameter_names": list(policy.resource_scopes.parameter_names),
            "static_scopes": list(policy.resource_scopes.static_scopes),
        },
        "output_policy": {
            "refs": list(policy.output_policy.refs),
            "trust": policy.output_policy.trust,
            "redaction": policy.output_policy.redaction,
        },
        "availability_policy": {"mode": policy.availability_policy.mode},
        "input_policy": _input_policy_item(policy.input_policy),
        "promotes_task": policy.promotes_task,
        "promotes_task_when": [
            {"field": condition.field, "operator": condition.operator, "value": condition.value}
            for condition in policy.promotes_task_when
        ],
    }


def _input_policy_item(input_policy: object) -> dict[str, object]:
    return {
        "internal_parameters": list(input_policy.internal_parameters),
        "safe_default_parameters": [
            str(name) for name, _value in input_policy.safe_parameter_defaults
        ],
        "trusted_parameter_bindings": [
            {
                "name": str(name),
                "source_refs": list(binding.source_refs),
                "when_fields": [str(field) for field, _value in binding.when],
                "authority": binding.authority,
            }
            for name, binding in input_policy.trusted_parameter_bindings
        ],
        "local_file_url_parameters": list(input_policy.local_file_url_parameters),
    }


def _permission_mode(owner_type: str) -> str:
    return "same_as_root_agent" if owner_type == "main_agent" else "owner_scoped"


def manifest_failure_catalog() -> tuple[tuple[str, ...], tuple[ErrorContract, ...]]:
    """保留排序后的代码及其冻结合同，目录和投影共用同一次读取。"""
    codes = tuple(tool_failure_taxonomy())
    return codes, tuple(map(error_contract, codes))


def manifest_failure_fields(codes: tuple[str, ...], contracts: tuple[ErrorContract, ...]) -> dict[str, object]:
    return {"failure_taxonomy": list(codes), "failure_contracts": _failure_contracts(codes, contracts)}


def _failure_contracts(codes: tuple[str, ...], contracts: tuple[ErrorContract, ...]) -> list[dict[str, Any]]:
    return [
        {
            "code": code,
            "category": contract.category,
            "retryable": contract.retryable,
            "recommended_action": contract.recommended_action,
            "recovery_hint": contract.recovery_hint,
        }
        for code, contract in zip(codes, contracts, strict=True)
    ]


__all__ = ["manifest_failure_catalog", "manifest_failure_fields", "tool_manifest_payload"]
