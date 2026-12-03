from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..common import hot_json
from ..memory_archive.tokens import estimate_tokens
from ..tooling.schema_detail import (
    resolve_json_pointer,
    schema_detail_hint,
    schema_detail_source_available,
)
from .tool_schema import tool_model_spec_to_anthropic_tool

if TYPE_CHECKING:
    from ..tooling.models import ToolModelSpec, ToolRuntimeSnapshot

_COMBINATIONS = frozenset(("allOf", "anyOf", "oneOf", "if", "then", "else", "not"))
_UNRESOLVED = frozenset(("$id", "$anchor", "$dynamicAnchor", "$dynamicRef", "$recursiveRef", "$recursiveAnchor"))
_TOP_LEVEL_CONSTRAINTS = frozenset(("type", "nullable", "enum", "const", "required"))
_TYPES = frozenset(("array", "boolean", "integer", "null", "number", "object", "string"))


@dataclass(frozen=True, slots=True)
class NativeSchemaPresentation:
    schema_dialect: str = ""
    strict: bool = False
    shallow: bool = False
    pin_inline: bool = False
    page_bytes: int = 0


def render_presented_tool(
    spec: ToolModelSpec, *, mode: str, dialect: str, strict: bool, detail_available: bool,
    detail_source: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """从完整的同源 schema 构造展示值，规范规格与执行校验保持同一对象。"""
    full = tool_model_spec_to_anthropic_tool(spec)
    if mode != "compact" or dialect not in {"messages", "chat"} or strict or not detail_available:
        return full
    schema = full["input_schema"]
    try:
        _verify_references(schema, schema, set(), set())
        shallow = _shallow_root(schema)
    except (KeyError, ValueError, RecursionError):
        return full
    if shallow == schema:
        return full
    candidate = {**full, "description": full["description"] + schema_detail_hint(spec.name),
                 "input_schema": shallow}
    if estimate_tokens(candidate) >= estimate_tokens(full) or (detail_source is not None and not detail_source()):
        return full
    return candidate


def render_inline_discovered_tool(
    spec: ToolModelSpec, *, presentation: NativeSchemaPresentation,
    snapshot: ToolRuntimeSnapshot, count: int = 1,
) -> dict | None:
    def can_read_detail() -> bool:
        return schema_detail_source_available(snapshot, spec.name, page_bytes=presentation.page_bytes)

    rendered = render_presented_tool(spec, mode="compact", dialect=presentation.schema_dialect,
                                     strict=presentation.strict, detail_available=True, detail_source=can_read_detail)
    row = {**rendered, "schema_hash": spec.schema_hash}
    if len(hot_json.dumps(row, ensure_ascii=False, compact=True).encode("utf-8")) <= presentation.page_bytes // count:
        return row
    if not can_read_detail():
        return None
    # 无法放进同一回执时，交给与已发送原生浅表相同的只读详情入口。
    return {"name": spec.name, "description": schema_detail_hint(spec.name).strip(),
            "schema_hash": spec.schema_hash, "schema_request": {"name": spec.name, "pointer": ""}}



def _ref_target(root: dict, node: dict) -> Any:
    reference = node["$ref"]
    if not isinstance(reference, str) or not reference.startswith("#/") or "%" in reference:
        raise ValueError("unsupported local schema reference")
    return resolve_json_pointer(root, reference[1:])


def _schema_children(node: dict):
    for keyword in ("properties", "patternProperties", "$defs", "definitions", "dependentSchemas"):
        children = node.get(keyword)
        if isinstance(children, dict):
            yield from children.values()
    for keyword in ("allOf", "anyOf", "oneOf", "prefixItems"):
        children = node.get(keyword)
        if isinstance(children, list):
            yield from children
    for keyword in ("additionalProperties", "unevaluatedProperties", "items", "unevaluatedItems", "contains",
                    "propertyNames", "not", "if", "then", "else"):
        child = node.get(keyword)
        if isinstance(child, list):
            yield from child
        elif isinstance(child, (dict, bool)):
            yield child


def _verify_references(node: Any, root: dict, active: set[int], verified: set[int], *,
                       require_acyclic: bool = False) -> None:
    if type(node) is bool or id(node) in verified:
        return
    if not isinstance(node, dict) or node.keys() & _UNRESOLVED:
        raise ValueError("unresolved schema shape")
    if id(node) in active:
        # 已有显式顶层类型的内部递归留在完整详情；依赖递归证明顶层类型时退回完整定义。
        if require_acyclic:
            raise ValueError("recursive reference cannot establish the field presentation")
        return
    active.add(id(node))
    if "$ref" in node:
        _verify_references(_ref_target(root, node), root, active, verified, require_acyclic=require_acyclic)
    for child in _schema_children(node):
        _verify_references(child, root, active, verified, require_acyclic=require_acyclic)
    active.remove(id(node))
    verified.add(id(node))


def _shallow_root(root: dict) -> dict:
    if root.get("type", "object") != "object" or root.keys() & {"$ref", "patternProperties", "dependentSchemas", "discriminator"}:
        raise ValueError("root is not a simple object")
    fields = root.get("properties")
    acyclic_refs: set[int] = set()
    branches = _single_union(root)
    static_union = not fields and branches is not None and root.get("additionalProperties") is not False
    if static_union:
        shallow_fields = _closed_union_fields(branches, root, acyclic_refs)
    elif isinstance(fields, dict):
        shallow_fields = {key: _shallow_field(field, root, acyclic_refs) for key, field in fields.items()}
        if root.keys() & _COMBINATIONS:
            if root.get("additionalProperties") is not False:
                raise ValueError("open object with combinations")
            _validate_direct_combinations(root, shallow_fields)
    else:
        raise ValueError("no known root fields")
    shallow = {key: shallow_fields if key == "properties" else deepcopy(value)
               for key, value in root.items() if key in _TOP_LEVEL_CONSTRAINTS or key == "properties"
               or (key == "additionalProperties" and value is False)}
    if static_union:
        shallow.update(properties=shallow_fields, additionalProperties=False)
    return shallow


def _validate_direct_combinations(node: dict, fields: dict) -> None:
    pending = [node]
    while pending:
        node = pending.pop()
        for keyword in node.keys() & _COMBINATIONS:
            children = node[keyword] if isinstance(node[keyword], list) else [node[keyword]]
            for child in children:
                if type(child) is bool:
                    continue
                if not isinstance(child, dict) or child.keys() & {"$ref", "patternProperties", "discriminator"}:
                    raise ValueError("unproven combined root shape")
                for key, constraint in (child.get("properties") or {}).items():
                    declared = fields.get(key)
                    if not isinstance(declared, dict) or not isinstance(constraint, dict):
                        raise ValueError("root constraints refer to an unproven field")
                    if ((constraint.keys() & {"const", "enum"} and not declared.keys() & {"const", "enum"})
                            or ("type" in constraint and "type" not in declared)):
                        raise ValueError("root field has additional type or discriminator evidence")
                pending.append(child)


def _single_union(node: dict) -> list | None:
    combinations = node.keys() & _COMBINATIONS
    if combinations not in ({"oneOf"}, {"anyOf"}):
        return None
    branches = node[next(iter(combinations))]
    return branches if isinstance(branches, list) and branches else None


def _closed_union_fields(branches: list, root: dict, acyclic_refs: set[int]) -> dict:
    fields: dict[str, list] = {}
    for branch in branches:
        if (not isinstance(branch, dict) or branch.get("type", "object") != "object"
                or branch.get("additionalProperties") is not False
                or not isinstance(branch.get("properties"), dict)
                or branch.keys() & (_COMBINATIONS | {"patternProperties", "$ref", "dependentSchemas"})):
            raise ValueError("union branch admits unproven fields")
        for key, field in branch["properties"].items():
            fields.setdefault(key, []).append(_shallow_field(field, root, acyclic_refs))
    return {key: _merge_field_options(options) for key, options in fields.items()}


def _shallow_field(node: Any, root: dict, acyclic_refs: set[int]) -> dict:
    if node is True:
        return {}
    if not isinstance(node, dict):
        raise ValueError("unsupported top-level argument shape")
    if "$ref" in node:
        if node.keys() - {"$ref", "title", "description", "$comment"}:
            raise ValueError("reference with sibling constraints")
        target = _ref_target(root, node)
        _verify_references(target, root, set(), acyclic_refs, require_acyclic=True)
        return _shallow_field(target, root, acyclic_refs)
    if node.keys() & _COMBINATIONS and not (node.get("type") == "object"
            and isinstance(node.get("properties"), dict) and node.get("additionalProperties") is False):
        branches = _single_union(node)
        if (branches is None or node.keys() & _TOP_LEVEL_CONSTRAINTS
                or any(isinstance(branch, dict) and branch.get("properties")
                       and branch.get("additionalProperties") is not False for branch in branches)):
            raise ValueError("unproven argument composition")
        return _merge_field_options([_shallow_field(branch, root, acyclic_refs) for branch in branches])
    result = {key: deepcopy(value) for key, value in node.items()
              if key in {"type", "nullable", "enum", "const"}}
    if "type" in result:
        types = result["type"] if isinstance(result["type"], list) else [result["type"]]
        if not types or any(not isinstance(value, str) or value not in _TYPES for value in types):
            raise ValueError("unproven argument type")
        if "array" in types:
            result["items"] = {}
    return result


def _merge_field_options(options: list[dict]) -> dict:
    if len(options) == 1:
        return options[0]
    result = {}
    if all("type" in option for option in options):
        types = list(dict.fromkeys(kind for option in options
                                  for kind in ([option["type"]] if isinstance(option["type"], str) else option["type"])))
        result["type"] = types[0] if len(types) == 1 else types
        if "array" in types:
            result["items"] = {}
    if any(option.get("nullable") is True for option in options):
        result["nullable"] = True
    if all("enum" in option or "const" in option for option in options):
        values = {}
        for option in options:
            for value in option.get("enum", [option.get("const")]):
                key = hot_json.dumps(value, ensure_ascii=False, sort_keys=True, compact=True)
                values.setdefault(key, value)
        result["enum"] = list(values.values())
    return result
