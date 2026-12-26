from __future__ import annotations

"""Validate and canonicalize the sole model-visible tool input schema.

This module accepts only the finite JSON Schema subset enforced by the runtime.
It contains no legacy tool-contract compilation or parameter-completion logic.
"""

import json
import math
import re
from copy import deepcopy
from itertools import islice
from typing import Any

from ..contracts.tool_input_schema import (
    EXCLUSIVE_ARGUMENT_GROUPS_KEY,
    MISPLACED_FIELD_HINTS_KEY,
    ToolInputCoercion,
    ToolInputIssue,
    ToolInputNormalization,
    ToolInputValidation,
    normalize_tool_input,
    validate_tool_input,
)

_SCHEMA_KEYS = frozenset(
    {
        "$comment",
        "$defs",
        "$id",
        "$ref",
        "$schema",
        "additionalProperties",
        "allOf",
        "anyOf",
        "const",
        "contentEncoding",
        "contentMediaType",
        "default",
        "definitions",
        "deprecated",
        "description",
        "enum",
        "examples",
        "exclusiveMaximum",
        "exclusiveMinimum",
        "format",
        "items",
        "maximum",
        "maxItems",
        "maxLength",
        "maxProperties",
        "minimum",
        "minItems",
        "minLength",
        "minProperties",
        "multipleOf",
        "nullable",
        "oneOf",
        "pattern",
        "properties",
        "readOnly",
        "required",
        "title",
        "type",
        "writeOnly",
    }
)
_JSON_SCHEMA_TYPES = frozenset(
    {"array", "boolean", "integer", "null", "number", "object", "string"}
)


def enum_preview(values: object) -> tuple[list[str], bool]:
    """展示截短的选项时仍允许查完整定义。先限制原串，避免为预览编码整个长串。"""
    if not (isinstance(values, list) and 0 < len(values) <= 12
            and all(value is None or isinstance(value, (str, int, float, bool)) for value in values)):
        return [], False
    words = [json.dumps(value[:64] if isinstance(value, str) else value, ensure_ascii=False) for value in values]
    shown = [word[:64] for word in words]
    return shown, shown == words


def can_inline_number(value: object) -> bool:
    return (type(value) is int and value.bit_length() <= 256) or (type(value) is float and math.isfinite(value))


def validation_issue_preview(issues):
    """只展示前四项，判断纠错信息是否完整时也用同一范围。"""
    return tuple(islice(issues, 4))


def has_field_corrections(issues: tuple[ToolInputIssue, ...]) -> bool:
    shown = validation_issue_preview(issues)
    return len(shown) == len(issues) and all(_has_field_correction(issue) for issue in shown)


def _has_field_correction(issue: ToolInputIssue) -> bool:
    """只认校验器给出的字段事实，未指明目标的额外字段仍需核对定义。"""
    facts = issue.details or {}
    if facts.get("validation_hint") or facts.get("moved_hint"):
        return True
    if issue.path == "$":
        return False
    if issue.keyword == "required":
        return facts.get("expected_type") in _JSON_SCHEMA_TYPES
    if issue.keyword == "additionalProperties":
        return bool(facts.get("suggested_path") and facts.get("expected_type"))
    if issue.keyword == "enum":
        return enum_preview(issue.expected)[1]
    if "actual_length" in facts or issue.keyword in {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf"}:
        return can_inline_number(issue.expected)
    return issue.keyword == "type"


class _NeedsDeepcopy(Exception):
    """Internal signal: the value holds a type that only copy.deepcopy reproduces."""


# LLM: On python3.14t, copy.deepcopy tests ``type(x) in copy._atomic_types`` on every call and on every
#   recursive call per element. That name is a module-level mutable set, and with the GIL disabled a membership
#   test on a mutable set holds the set's per-object lock, so concurrent tool calls serialize on one lock (128-thread
#   throughput drops to about 0.1 of 16-thread throughput). This copier touches no shared mutable object. It handles
#   exact builtin JSON-shaped types and returns what copy.deepcopy returns: dict and list are rebuilt and memoized by
#   id, so shared sub-objects and cycles keep their shape; a tuple is returned as is when no element changed and is
#   rebuilt and memoized otherwise; str, int, float, bool and None are reused. Any other type anywhere in the value,
#   including subclasses of these types and non-scalar dict keys, sends the whole value to copy.deepcopy. The input
#   is only read, and no user code runs before that fallback. Each nested container costs one Python frame here and
#   two in copy.deepcopy, so at the default recursion limit a value nested about 500 to 1000 containers deep now copies
#   where copy.deepcopy raised RecursionError; tool input validation still stops it at _MAX_SCHEMA_DEPTH
#   (contracts/tool_input_schema.py) with a maxDepth issue.
def clone_json_value(value: Any) -> Any:
    """Deep-copy a JSON-shaped value with copy.deepcopy semantics and no shared lock."""

    kind = type(value)
    if kind is str or kind is int or kind is float or kind is bool or value is None:
        return value
    if kind is dict or kind is list or kind is tuple:
        try:
            return _clone_json(value, {})
        except _NeedsDeepcopy:
            pass
    return deepcopy(value)


def _clone_json(value: Any, memo: dict[int, Any]) -> Any:
    kind = type(value)
    if kind is str or kind is int or kind is float or kind is bool or value is None:
        return value
    copied = memo.get(id(value))
    if copied is not None:
        return copied
    if kind is dict:
        copied = {}
        memo[id(value)] = copied
        for key, item in value.items():
            key_kind = type(key)
            if not (key_kind is str or key_kind is int or key_kind is float or key_kind is bool or key is None):
                raise _NeedsDeepcopy
            copied[key] = _clone_json(item, memo)
        return copied
    if kind is list:
        copied = []
        memo[id(value)] = copied
        for item in value:
            copied.append(_clone_json(item, memo))
        return copied
    if kind is tuple:
        items = [_clone_json(item, memo) for item in value]
        # As in copy.deepcopy: an element may have reached this tuple again through a mutable container.
        copied = memo.get(id(value))
        if copied is not None:
            return copied
        for original, item in zip(value, items):
            if original is not item:
                copied = tuple(items)
                memo[id(value)] = copied
                return copied
        return value
    raise _NeedsDeepcopy


def canonicalize_tool_input_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Return an isolated, validated object schema for provider and runtime use."""

    if not isinstance(schema, dict):
        raise ValueError("tool input_schema must be an object")
    canonical = clone_json_value(schema)
    _validate_schema_node(canonical, path="$", depth=0)
    _validate_local_references(canonical)
    raw_type = canonical.get("type")
    if raw_type is None:
        canonical["type"] = "object"
    elif raw_type != "object":
        raise ValueError("tool input_schema top-level type must be object")
    properties = canonical.get("properties")
    if properties is None:
        canonical["properties"] = {}
    elif not isinstance(properties, dict):
        raise ValueError("tool input_schema.properties must be an object")
    required = canonical.get("required")
    if required is not None and not isinstance(required, list):
        raise ValueError("tool input_schema.required must be an array")
    return canonical


__all__ = [
    "ToolInputCoercion",
    "ToolInputIssue",
    "ToolInputNormalization",
    "ToolInputValidation",
    "canonicalize_tool_input_schema",
    "normalize_tool_input",
    "validate_tool_input",
]


def _validate_schema_node(schema: Any, *, path: str, depth: int) -> None:
    if not isinstance(schema, dict):
        raise ValueError(f"{path} must be a schema object")
    if depth > 32:
        raise ValueError(f"{path} schema nesting is too deep")
    unsupported = sorted(
        str(key)
        for key in schema
        if key not in _SCHEMA_KEYS and not str(key).startswith("x-")
    )
    if unsupported:
        raise ValueError(f"{path} has unsupported schema rules: {', '.join(unsupported)}")
    raw_ref = schema.get("$ref")
    if raw_ref is not None and (
        not isinstance(raw_ref, str) or not raw_ref.startswith("#/")
    ):
        raise ValueError(f"{path}.$ref must be a local schema reference")
    raw_type = schema.get("type")
    if raw_type is not None and not (
        isinstance(raw_type, str)
        or (
            isinstance(raw_type, list)
            and raw_type
            and all(isinstance(item, str) for item in raw_type)
        )
    ):
        raise ValueError(f"{path}.type must be a string or non-empty string array")
    declared_types = [raw_type] if isinstance(raw_type, str) else list(raw_type or ())
    invalid_types = sorted(item for item in declared_types if item not in _JSON_SCHEMA_TYPES)
    if invalid_types:
        raise ValueError(f"{path}.type has unknown JSON types: {', '.join(invalid_types)}")
    _validate_constraint_shapes(schema, path)
    _validate_exclusive_argument_groups(schema, path)
    _validate_misplaced_field_hints(schema, path)
    _validate_schema_mapping(schema.get("properties"), f"{path}.properties", depth)
    _validate_schema_mapping(schema.get("$defs"), f"{path}.$defs", depth)
    _validate_schema_mapping(schema.get("definitions"), f"{path}.definitions", depth)
    for keyword in ("items", "additionalProperties"):
        child = schema.get(keyword)
        if isinstance(child, dict):
            _validate_schema_node(child, path=f"{path}.{keyword}", depth=depth + 1)
        elif child is not None and not (
            keyword == "additionalProperties" and isinstance(child, bool)
        ):
            raise ValueError(f"{path}.{keyword} must be a schema object")
    for keyword in ("allOf", "anyOf", "oneOf"):
        branches = schema.get(keyword)
        if branches is None:
            continue
        if not isinstance(branches, list) or not branches:
            raise ValueError(f"{path}.{keyword} must be a non-empty schema array")
        for index, branch in enumerate(branches):
            _validate_schema_node(
                branch,
                path=f"{path}.{keyword}[{index}]",
                depth=depth + 1,
            )
    required = schema.get("required")
    if required is not None and (
        not isinstance(required, list)
        or not all(isinstance(item, str) and item for item in required)
    ):
        raise ValueError(f"{path}.required must contain non-empty field names")


# LLM: 指路表只挂在封闭对象上、只列未声明的字段名（已声明字段不会被判为未声明，列了就是写错）；文字有界。
# 函数用途: 校验字段指路表是 {未声明字段名: 非空短文字}。
def _validate_misplaced_field_hints(schema: dict[str, Any], path: str) -> None:
    hints = schema.get(MISPLACED_FIELD_HINTS_KEY)
    if hints is None:
        return
    key_path = f"{path}.{MISPLACED_FIELD_HINTS_KEY}"
    if not isinstance(hints, dict) or not hints or schema.get("additionalProperties") is not False:
        raise ValueError(f"{key_path} must be a non-empty object on a closed object")
    properties = schema.get("properties")
    declared = set(properties) if isinstance(properties, dict) else set()
    for name, text in hints.items():
        if not isinstance(name, str) or not name or name in declared:
            raise ValueError(f"{key_path} must name undeclared fields only")
        if not isinstance(text, str) or not text.strip() or len(text) > 400:
            raise ValueError(f"{key_path}.{name} must be non-empty text of at most 400 characters")


# LLM: 自定义互斥声明必须在快照构造时绑定到同层公开 properties；运行期只消费已验证结构，不能容忍拼错字段后形成假保护。
# 函数用途: 校验互斥参数组由至少两个、不重复且已声明的字段名组成。
def _validate_exclusive_argument_groups(schema: dict[str, Any], path: str) -> None:
    groups = schema.get(EXCLUSIVE_ARGUMENT_GROUPS_KEY)
    if groups is None:
        return
    if not isinstance(groups, list) or not groups:
        raise ValueError(f"{path}.{EXCLUSIVE_ARGUMENT_GROUPS_KEY} must be a non-empty array")
    properties = schema.get("properties")
    property_names = set(properties) if isinstance(properties, dict) else set()
    for index, group in enumerate(groups):
        group_path = f"{path}.{EXCLUSIVE_ARGUMENT_GROUPS_KEY}[{index}]"
        if not isinstance(group, list) or len(group) < 2:
            raise ValueError(f"{group_path} must contain at least two field names")
        if not all(isinstance(name, str) and name for name in group):
            raise ValueError(f"{group_path} must contain non-empty field names")
        if len(set(group)) != len(group):
            raise ValueError(f"{group_path} must not repeat field names")
        missing = [name for name in group if name not in property_names]
        if missing:
            raise ValueError(
                f"{group_path} names undeclared properties: {', '.join(missing)}"
            )


def _validate_schema_mapping(value: Any, path: str, depth: int) -> None:
    if value is None:
        return
    if not isinstance(value, dict):
        raise ValueError(f"{path} must be an object")
    for name, child in value.items():
        _validate_schema_node(child, path=f"{path}.{name}", depth=depth + 1)


def _validate_local_references(root_schema: dict[str, Any]) -> None:
    pending: list[tuple[str, dict[str, Any], int]] = [("$", root_schema, 0)]
    while pending:
        path, schema, depth = pending.pop()
        if depth > 32:
            raise ValueError(f"{path} schema nesting is too deep")
        if "$ref" in schema:
            _validate_local_reference_chain(schema, root_schema, path)
        for child_path, child in _schema_children(schema, path):
            pending.append((child_path, child, depth + 1))


def _validate_local_reference_chain(
    schema: dict[str, Any],
    root_schema: dict[str, Any],
    path: str,
) -> None:
    current = schema
    seen: set[str] = set()
    for _ in range(33):
        raw_ref = current.get("$ref")
        if not isinstance(raw_ref, str):
            return
        if raw_ref in seen:
            raise ValueError(f"{path}.$ref forms an alias cycle")
        seen.add(raw_ref)
        target = _local_reference_target(root_schema, raw_ref)
        if target is None:
            raise ValueError(f"{path}.$ref targets a missing or non-schema node")
        current = target
    raise ValueError(f"{path}.$ref chain is too deep")


def _schema_children(
    schema: dict[str, Any],
    path: str,
) -> list[tuple[str, dict[str, Any]]]:
    children: list[tuple[str, dict[str, Any]]] = []
    for keyword in ("properties", "$defs", "definitions"):
        mapping = schema.get(keyword)
        if isinstance(mapping, dict):
            children.extend(
                (f"{path}.{keyword}.{name}", child)
                for name, child in mapping.items()
                if isinstance(child, dict)
            )
    for keyword in ("items", "additionalProperties"):
        child = schema.get(keyword)
        if isinstance(child, dict):
            children.append((f"{path}.{keyword}", child))
    for keyword in ("allOf", "anyOf", "oneOf"):
        branches = schema.get(keyword)
        if isinstance(branches, list):
            children.extend(
                (f"{path}.{keyword}[{index}]", child)
                for index, child in enumerate(branches)
                if isinstance(child, dict)
            )
    return children


def _local_reference_target(
    root_schema: dict[str, Any],
    raw_ref: str,
) -> dict[str, Any] | None:
    if not raw_ref.startswith("#/"):
        return None
    current: Any = root_schema
    for raw_part in raw_ref[2:].split("/"):
        part = raw_part.replace("~1", "/").replace("~0", "~")
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current if isinstance(current, dict) else None


def _validate_constraint_shapes(schema: dict[str, Any], path: str) -> None:
    enum = schema.get("enum")
    if enum is not None and (not isinstance(enum, list) or not enum):
        raise ValueError(f"{path}.enum must be a non-empty array")
    pattern = schema.get("pattern")
    if pattern is not None and not isinstance(pattern, str):
        raise ValueError(f"{path}.pattern must be a string")
    if isinstance(pattern, str):
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ValueError(f"{path}.pattern must be a valid regular expression") from exc
    nullable = schema.get("nullable")
    if nullable is not None and not isinstance(nullable, bool):
        raise ValueError(f"{path}.nullable must be boolean")
    for keyword in (
        "maxItems",
        "maxLength",
        "maxProperties",
        "minItems",
        "minLength",
        "minProperties",
    ):
        value = schema.get(keyword)
        if value is not None and (
            not isinstance(value, int) or isinstance(value, bool) or value < 0
        ):
            raise ValueError(f"{path}.{keyword} must be a non-negative integer")
    for keyword in (
        "exclusiveMaximum",
        "exclusiveMinimum",
        "maximum",
        "minimum",
        "multipleOf",
    ):
        value = schema.get(keyword)
        if value is not None and (
            not isinstance(value, (int, float)) or isinstance(value, bool)
        ):
            raise ValueError(f"{path}.{keyword} must be numeric")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"{path}.{keyword} must be finite")
    multiple = schema.get("multipleOf")
    if (
        isinstance(multiple, (int, float))
        and not isinstance(multiple, bool)
        and multiple <= 0
    ):
        raise ValueError(f"{path}.multipleOf must be greater than zero")


__all__ = ["canonicalize_tool_input_schema"]
