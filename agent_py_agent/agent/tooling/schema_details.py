# LLM: 只读按需详情引擎：所有查询与游标续读必须重新通过当前授权 ToolRuntimeSnapshot，
#   绝不回查全局注册表或热改原生工具表；页内记录只作结构化文档，运行时校验始终以规范 input_schema 为准。
# 模块用途: 提供规范详情来源冻结、JSON Pointer 结构化展开、版本绑定分页与源码摘要复核。
from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..common import hot_json
from ..contracts.tool_input_schema import EXCLUSIVE_ARGUMENT_GROUPS_KEY
from .input_schema import clone_json_value
from .models import BaseTool, ToolModelSpec, ToolRuntime, ToolRuntimeSnapshot

DETAIL_POLICY_VERSION = "103k-detail-v1"

_CONSTRAINT_KEYS = (
    "const",
    "enum",
    "default",
    "nullable",
    "format",
    "pattern",
    "minLength",
    "maxLength",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "multipleOf",
    "minItems",
    "maxItems",
    "minProperties",
    "maxProperties",
    "readOnly",
    "writeOnly",
    "deprecated",
    "examples",
    "contentEncoding",
    "contentMediaType",
)


class SchemaDetailError(ValueError):
    """Typed error for schema detail resolution, authorization, and cursor validation."""

    def __init__(
        self,
        error_code: str,
        message: str,
        *,
        stale: bool = False,
        next_read: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = str(error_code or "TOOL_INVALID_ARGUMENTS").strip()
        self.message = str(message or "").strip()
        self.stale = bool(stale)
        self.next_read = dict(next_read) if isinstance(next_read, dict) else None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_name": "tool_schema_detail",
            "schema_version": 1,
            "inline_only": True,
            "ok": False,
            "error": self.message,
            "error_code": self.error_code,
            "effect_outcome": "not_started",
        }
        if self.stale:
            payload["stale"] = True
        if self.next_read is not None:
            payload["next_read"] = clone_json_value(self.next_read)
        return payload


def _compute_detail_source_hash(
    *,
    policy_version: str,
    tool_name: str,
    action: str | None,
    canonical_schema_hash: str,
    ready_actions: tuple[str, ...],
    schema: dict[str, Any],
    conditional_constraints: dict[str, Any],
) -> str:
    payload = {
        "policy_version": str(policy_version or DETAIL_POLICY_VERSION),
        "tool_name": str(tool_name or ""),
        "action": action,
        "canonical_schema_hash": str(canonical_schema_hash or ""),
        "ready_actions": list(ready_actions),
        "schema": schema,
        "conditional_constraints": conditional_constraints,
    }
    encoded = hot_json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        compact=True,
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class CanonicalSchemaDetailSource:
    """Frozen canonical schema source for read-only progressive disclosure."""

    tool_name: str
    schema: dict[str, Any]
    canonical_schema_hash: str
    action: str | None = None
    conditional_constraints: dict[str, Any] = field(default_factory=dict)
    ready_actions: tuple[str, ...] = ()
    policy_version: str = DETAIL_POLICY_VERSION
    detail_source_hash: str = ""

    def __post_init__(self) -> None:
        name = str(self.tool_name or "").strip()
        if not name:
            raise ValueError("CanonicalSchemaDetailSource requires tool_name")
        if not isinstance(self.schema, dict):
            raise ValueError("CanonicalSchemaDetailSource.schema must be a dict")
        schema_copy = clone_json_value(self.schema)
        if isinstance(self.conditional_constraints, Mapping):
            cond_copy = clone_json_value(dict(self.conditional_constraints))
        elif isinstance(self.conditional_constraints, Sequence) and not isinstance(
            self.conditional_constraints, (str, bytes, bytearray)
        ):
            cond_copy = {"rules": clone_json_value(list(self.conditional_constraints))}
        else:
            cond_copy = {}
        act = str(self.action).strip() if self.action is not None else None
        if act == "":
            act = None
        ready = tuple(str(item).strip() for item in (self.ready_actions or ()) if str(item).strip())
        policy = str(self.policy_version or DETAIL_POLICY_VERSION).strip() or DETAIL_POLICY_VERSION
        canonical_hash = str(self.canonical_schema_hash or "").strip()
        if not canonical_hash:
            raise ValueError("CanonicalSchemaDetailSource requires canonical_schema_hash")
        supplied = str(self.detail_source_hash or "").strip()
        computed = _compute_detail_source_hash(
            policy_version=policy,
            tool_name=name,
            action=act,
            canonical_schema_hash=canonical_hash,
            ready_actions=ready,
            schema=schema_copy,
            conditional_constraints=cond_copy,
        )
        object.__setattr__(self, "tool_name", name)
        object.__setattr__(self, "action", act)
        object.__setattr__(self, "schema", schema_copy)
        object.__setattr__(self, "conditional_constraints", cond_copy)
        object.__setattr__(self, "canonical_schema_hash", canonical_hash)
        object.__setattr__(self, "ready_actions", ready)
        object.__setattr__(self, "policy_version", policy)
        object.__setattr__(self, "detail_source_hash", supplied or computed)


@dataclass(frozen=True)
class SchemaDetailPage:
    """One version-bound page of structural schema documentation."""

    tool_name: str
    action: str | None
    canonical_schema_hash: str
    pointer: str
    records: tuple[dict[str, Any], ...]
    complete: bool
    next_cursor: str | None
    detail_source_hash: str
    offset: int = 0
    total_records: int = 0
    oversized: bool = False
    budget_exhausted: bool = False
    conditional_constraints: dict[str, Any] = field(default_factory=dict)
    policy_version: str = DETAIL_POLICY_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_name": "tool_schema_detail",
            "schema_version": 1,
            "inline_only": True,
            "documentation_only": True,
            "is_standalone_schema": False,
            "tool_name": self.tool_name,
            "action": self.action,
            "canonical_schema_hash": self.canonical_schema_hash,
            "detail_source_hash": self.detail_source_hash,
            "pointer": self.pointer,
            "offset": self.offset,
            "total_records": self.total_records,
            "records": [clone_json_value(item) for item in self.records],
            "conditional_constraints": clone_json_value(self.conditional_constraints),
            "complete": self.complete,
            "next_cursor": self.next_cursor,
            "oversized": self.oversized,
            "budget_exhausted": self.budget_exhausted,
            "policy_version": self.policy_version,
        }


def _declared_schema_actions(spec: ToolModelSpec) -> tuple[str, ...]:
    props = spec.input_schema.get("properties")
    action_prop = props.get("action") if isinstance(props, dict) else None
    if not isinstance(action_prop, dict):
        return ()
    if isinstance(action_prop.get("const"), str) and action_prop["const"].strip():
        return (action_prop["const"].strip(),)
    raw_enum = action_prop.get("enum")
    if not isinstance(raw_enum, list):
        return ()
    return tuple(str(item).strip() for item in raw_enum if isinstance(item, str) and str(item).strip())


def _branch_action_set(branch: object) -> set[str] | None:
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
        vals = {str(v).strip() for v in raw_enum if isinstance(v, str) and str(v).strip()}
        return vals or set()
    return None


def _prune_action_schema(schema: dict[str, Any], action: str) -> dict[str, Any]:
    from .schema_presentation import prune_unreachable_defs

    updated = clone_json_value(schema)
    props = updated.get("properties")
    if isinstance(props, dict) and isinstance(props.get("action"), dict):
        act_prop = props["action"]
        if isinstance(act_prop.get("enum"), list):
            act_prop["enum"] = [v for v in act_prop["enum"] if v == action]
        elif isinstance(act_prop.get("const"), str) and act_prop["const"] != action:
            act_prop["const"] = action
    for combinator in ("oneOf", "anyOf"):
        branches = updated.get(combinator)
        if not isinstance(branches, list):
            continue
        kept_branches: list[Any] = []
        for branch in branches:
            branch_acts = _branch_action_set(branch)
            if branch_acts is not None:
                if action not in branch_acts:
                    continue
                if isinstance(branch, dict):
                    b_props = branch.get("properties")
                    b_act = b_props.get("action") if isinstance(b_props, dict) else None
                    if isinstance(b_act, dict) and isinstance(b_act.get("enum"), list):
                        b_act["enum"] = [v for v in b_act["enum"] if v == action]
            kept_branches.append(branch)
        if kept_branches:
            updated[combinator] = kept_branches
        else:
            updated.pop(combinator, None)
    return prune_unreachable_defs(updated)


def _extract_conditional_constraints(schema: dict[str, Any]) -> dict[str, Any]:
    constraints: dict[str, Any] = {}
    groups = schema.get(EXCLUSIVE_ARGUMENT_GROUPS_KEY)
    if isinstance(groups, list) and groups:
        constraints["exclusive_argument_groups"] = clone_json_value(groups)
    root_req = schema.get("required")
    if isinstance(root_req, list) and root_req:
        constraints["root_required"] = list(root_req)
    branch_rules: list[dict[str, Any]] = []
    for combinator in ("oneOf", "anyOf", "allOf"):
        branches = schema.get(combinator)
        if not isinstance(branches, list):
            continue
        for idx, branch in enumerate(branches):
            if not isinstance(branch, dict):
                continue
            rule: dict[str, Any] = {"combinator": combinator, "index": idx}
            if isinstance(branch.get("required"), list):
                rule["required"] = list(branch["required"])
            acts = _branch_action_set(branch)
            if acts is not None:
                rule["actions"] = sorted(acts)
            for nested_comb in ("oneOf", "anyOf", "allOf"):
                nested = branch.get(nested_comb)
                if isinstance(nested, list):
                    rule[nested_comb] = [
                        {"required": list(item["required"])}
                        if isinstance(item, dict) and isinstance(item.get("required"), list)
                        else clone_json_value(item)
                        for item in nested
                    ]
            if len(rule) > 2:
                branch_rules.append(rule)
    if branch_rules:
        constraints["branch_rules"] = branch_rules
    return constraints


def _detail_source_from_spec(
    spec: ToolModelSpec,
    *,
    action: str | None = None,
) -> CanonicalSchemaDetailSource:
    spec.assert_schema_hash()
    ready_actions = _declared_schema_actions(spec)
    clean_action: str | None = None
    if action is not None:
        clean_action = str(action or "").strip()
        if not clean_action:
            raise SchemaDetailError("TOOL_ACTION_NOT_PERMITTED", "action must be a non-empty string")
        if not ready_actions or clean_action not in ready_actions:
            raise SchemaDetailError(
                "TOOL_ACTION_NOT_PERMITTED",
                f"action {clean_action!r} is not available for tool {spec.name!r}",
            )
        scoped_schema = _prune_action_schema(spec.input_schema, clean_action)
    else:
        scoped_schema = clone_json_value(spec.input_schema)
    conditional = _extract_conditional_constraints(scoped_schema)
    return CanonicalSchemaDetailSource(
        tool_name=spec.name,
        action=clean_action,
        schema=scoped_schema,
        conditional_constraints=conditional,
        canonical_schema_hash=spec.schema_hash,
        ready_actions=ready_actions,
        policy_version=DETAIL_POLICY_VERSION,
    )


def schema_detail_source(
    tool: object,
    *,
    action: str | None = None,
) -> CanonicalSchemaDetailSource:
    """Return a frozen CanonicalSchemaDetailSource for one tool or model spec."""
    if isinstance(tool, ToolModelSpec):
        return _detail_source_from_spec(tool, action=action)
    if isinstance(tool, ToolRuntime):
        if not tool.availability.available:
            raise SchemaDetailError(
                tool.availability.error_code or "TOOL_UNAVAILABLE",
                tool.availability.reason or f"tool {tool.model_spec.name!r} is unavailable",
            )
        if not tool.exposure.model_visible:
            raise SchemaDetailError("TOOL_NOT_FOUND", f"tool {tool.model_spec.name!r} is not model-visible")
        tool.model_spec.assert_schema_hash()
        handler = tool.handler
        if handler is not None:
            overridden = getattr(type(handler), "schema_detail_source", BaseTool.schema_detail_source) is not BaseTool.schema_detail_source
            if overridden:
                custom = handler.schema_detail_source(action=action)
                if custom is None:
                    raise SchemaDetailError(
                        "TOOL_ACTION_NOT_PERMITTED" if action is not None else "TOOL_NOT_FOUND",
                        f"detail source unavailable for tool {tool.model_spec.name!r}",
                    )
                if not isinstance(custom, CanonicalSchemaDetailSource):
                    raise TypeError("BaseTool.schema_detail_source must return CanonicalSchemaDetailSource | None")
                return custom
        return _detail_source_from_spec(tool.model_spec, action=action)
    hook = getattr(type(tool), "schema_detail_source", None)
    if callable(hook) and hook is not BaseTool.schema_detail_source:
        custom = hook(tool, action=action)
        if custom is None:
            name = getattr(getattr(tool, "model_spec", None), "name", "<tool>")
            raise SchemaDetailError(
                "TOOL_ACTION_NOT_PERMITTED" if action is not None else "TOOL_NOT_FOUND",
                f"detail source unavailable for tool {name!r}",
            )
        if not isinstance(custom, CanonicalSchemaDetailSource):
            raise TypeError("BaseTool.schema_detail_source must return CanonicalSchemaDetailSource | None")
        return custom
    spec = getattr(tool, "model_spec", None)
    if not isinstance(spec, ToolModelSpec):
        raise TypeError("tool must expose a ToolModelSpec")
    return _detail_source_from_spec(spec, action=action)


def snapshot_schema_detail_source(
    snapshot: ToolRuntimeSnapshot,
    tool_name: str,
    *,
    action: str | None = None,
) -> CanonicalSchemaDetailSource | None:
    """Resolve a frozen CanonicalSchemaDetailSource solely from the authorized snapshot."""
    key = str(tool_name or "").strip()
    if not key:
        return None
    if snapshot.allowed_tools is not None and key not in snapshot.allowed_tools:
        return None
    runtime = snapshot.runtime(key)
    if runtime is None or not runtime.availability.available or not runtime.exposure.model_visible:
        return None
    declared_actions = _declared_schema_actions(runtime.model_spec)
    clean_action: str | None = None
    if action is not None:
        clean_action = str(action or "").strip()
        if not clean_action or not declared_actions or clean_action not in declared_actions:
            return None
    handler = runtime.handler
    if handler is not None:
        overridden = getattr(type(handler), "schema_detail_source", BaseTool.schema_detail_source) is not BaseTool.schema_detail_source
        if overridden:
            source = handler.schema_detail_source(action=clean_action)
            if source is None:
                return None
            if not isinstance(source, CanonicalSchemaDetailSource):
                raise TypeError("BaseTool.schema_detail_source must return CanonicalSchemaDetailSource | None")
            if source.tool_name != runtime.model_spec.name or source.action != clean_action:
                return None
            if source.canonical_schema_hash != runtime.model_spec.schema_hash:
                # Allow snapshot-time action narrowing only when handler.model_spec itself
                # is intact and runtime.model_spec is a strict action-narrowed subset.
                handler_spec = getattr(handler, "model_spec", None)
                if not isinstance(handler_spec, ToolModelSpec):
                    return None
                handler_spec.assert_schema_hash()
                if source.canonical_schema_hash != handler_spec.schema_hash:
                    return None
                handler_actions = _declared_schema_actions(handler_spec)
                if not declared_actions or not set(declared_actions).issubset(set(handler_actions)):
                    return None
                return CanonicalSchemaDetailSource(
                    tool_name=source.tool_name,
                    action=source.action,
                    schema=source.schema,
                    conditional_constraints=source.conditional_constraints,
                    canonical_schema_hash=runtime.model_spec.schema_hash,
                    ready_actions=declared_actions,
                    policy_version=source.policy_version,
                )
            if declared_actions and source.ready_actions != declared_actions:
                return CanonicalSchemaDetailSource(
                    tool_name=source.tool_name,
                    action=source.action,
                    schema=source.schema,
                    conditional_constraints=source.conditional_constraints,
                    canonical_schema_hash=source.canonical_schema_hash,
                    ready_actions=declared_actions,
                    policy_version=source.policy_version,
                )
            return source
    return _detail_source_from_spec(runtime.model_spec, action=clean_action)


def _normalize_pointer(pointer: str) -> list[str]:
    if not isinstance(pointer, str):
        raise SchemaDetailError("TOOL_INVALID_ARGUMENTS", "pointer must be a string")
    if pointer == "":
        return []
    if not pointer.startswith("/"):
        raise SchemaDetailError("TOOL_INVALID_ARGUMENTS", f"JSON pointer must start with '/': {pointer}")
    tokens: list[str] = []
    for raw in pointer[1:].split("/"):
        if "~" in raw:
            idx = 0
            decoded: list[str] = []
            while idx < len(raw):
                if raw[idx] == "~":
                    if idx + 1 >= len(raw) or raw[idx + 1] not in ("0", "1"):
                        raise SchemaDetailError("TOOL_INVALID_ARGUMENTS", f"invalid JSON pointer escape in: {pointer}")
                    decoded.append("~" if raw[idx + 1] == "0" else "/")
                    idx += 2
                else:
                    decoded.append(raw[idx])
                    idx += 1
            tokens.append("".join(decoded))
        else:
            tokens.append(raw)
    return tokens


def _escape_pointer_token(token: str) -> str:
    return str(token).replace("~", "~0").replace("/", "~1")


def _append_pointer(base: str, tokens: Sequence[str]) -> str:
    if not tokens:
        return base
    suffix = "/".join(_escape_pointer_token(token) for token in tokens)
    return f"{base}/{suffix}" if base else f"/{suffix}"


def _resolve_local_ref_node(root_schema: dict[str, Any], raw_ref: str) -> dict[str, Any] | None:
    if not isinstance(raw_ref, str) or not raw_ref.startswith("#/"):
        return None
    parts = _normalize_pointer(raw_ref[1:])
    current: Any = root_schema
    for part in parts:
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list):
            try:
                index = int(part)
            except ValueError:
                return None
            if index < 0 or index >= len(current):
                return None
            current = current[index]
        else:
            return None
    return current if isinstance(current, dict) else None


def _deref_node(
    node: dict[str, Any],
    root_schema: dict[str, Any],
    active_refs: frozenset[str],
) -> tuple[dict[str, Any], frozenset[str], str | None, bool]:
    """Resolve local $ref chains on a node with cycle detection.

    Returns (merged_node, next_active_refs, ref_name, is_recursive_cycle).
    """
    current = node
    seen = active_refs
    first_ref: str | None = None
    for _ in range(33):
        raw_ref = current.get("$ref")
        if not isinstance(raw_ref, str):
            return current, seen, first_ref, False
        if first_ref is None:
            first_ref = raw_ref
        if raw_ref in seen:
            return current, seen, raw_ref, True
        target = _resolve_local_ref_node(root_schema, raw_ref)
        if target is None:
            return current, seen, raw_ref, False
        seen = seen | {raw_ref}
        overlay = {k: v for k, v in current.items() if k != "$ref"}
        current = {**target, **overlay}
    return current, seen, first_ref, True


def _resolve_pointer_target(
    root_schema: dict[str, Any],
    pointer: str,
) -> tuple[dict[str, Any], frozenset[str]]:
    tokens = _normalize_pointer(pointer)
    current: Any = root_schema
    active_refs: frozenset[str] = frozenset()
    for token in tokens:
        if isinstance(current, dict):
            current, active_refs, _ref, is_cycle = _deref_node(current, root_schema, active_refs)
            if is_cycle:
                raise SchemaDetailError("TOOL_INVALID_ARGUMENTS", f"JSON pointer traverses recursive cycle: {pointer}")
            if token not in current:
                raise SchemaDetailError("TOOL_INVALID_ARGUMENTS", f"JSON pointer not found: {pointer}")
            current = current[token]
        elif isinstance(current, list):
            try:
                idx = int(token)
            except ValueError:
                raise SchemaDetailError("TOOL_INVALID_ARGUMENTS", f"JSON pointer array index invalid: {pointer}") from None
            if idx < 0 or idx >= len(current):
                raise SchemaDetailError("TOOL_INVALID_ARGUMENTS", f"JSON pointer index out of range: {pointer}")
            current = current[idx]
        else:
            raise SchemaDetailError("TOOL_INVALID_ARGUMENTS", f"JSON pointer cannot traverse scalar at: {pointer}")
    if not isinstance(current, dict):
        raise SchemaDetailError("TOOL_INVALID_ARGUMENTS", f"JSON pointer target must be a schema object: {pointer}")
    return current, active_refs


def _extract_detail_records(
    root_schema: dict[str, Any],
    start_pointer: str,
    conditional_constraints: dict[str, Any],
) -> tuple[dict[str, Any], ...]:
    start_node, start_refs = _resolve_pointer_target(root_schema, start_pointer)
    records: list[dict[str, Any]] = []

    def walk(node: dict[str, Any], pointer: str, active_refs: frozenset[str], is_entry: bool) -> None:
        resolved, next_refs, ref_name, is_cycle = _deref_node(node, root_schema, active_refs)
        constraints: dict[str, Any] = {}
        for key in _CONSTRAINT_KEYS:
            if key in resolved:
                constraints[key] = clone_json_value(resolved[key])
        if EXCLUSIVE_ARGUMENT_GROUPS_KEY in resolved:
            constraints[EXCLUSIVE_ARGUMENT_GROUPS_KEY] = clone_json_value(resolved[EXCLUSIVE_ARGUMENT_GROUPS_KEY])
        add_props = resolved.get("additionalProperties")
        if isinstance(add_props, bool):
            constraints["additionalProperties"] = add_props

        child_specs: list[tuple[str, dict[str, Any]]] = []
        if not is_cycle:
            props = resolved.get("properties")
            if isinstance(props, dict):
                for prop_name, prop_schema in props.items():
                    if isinstance(prop_schema, dict):
                        child_specs.append((_append_pointer(pointer, ("properties", str(prop_name))), prop_schema))
            items = resolved.get("items")
            if isinstance(items, dict):
                child_specs.append((_append_pointer(pointer, ("items",)), items))
            if isinstance(add_props, dict):
                child_specs.append((_append_pointer(pointer, ("additionalProperties",)), add_props))
            for comb in ("oneOf", "anyOf", "allOf"):
                branches = resolved.get(comb)
                if isinstance(branches, list):
                    for idx, branch in enumerate(branches):
                        if isinstance(branch, dict):
                            child_specs.append((_append_pointer(pointer, (comb, str(idx))), branch))

        record: dict[str, Any] = {
            "pointer": pointer,
            "kind": _node_kind(resolved, ref_name),
        }
        if "type" in resolved:
            record["type"] = clone_json_value(resolved["type"])
        if "title" in resolved:
            record["title"] = str(resolved["title"])
        if "description" in resolved:
            record["description"] = str(resolved["description"])
        if isinstance(resolved.get("required"), list):
            record["required"] = list(resolved["required"])
        if constraints:
            record["constraints"] = constraints
        if ref_name is not None:
            record["ref"] = ref_name
        if is_entry and conditional_constraints:
            record["conditional_constraints"] = clone_json_value(conditional_constraints)
        child_pointers = [child_ptr for child_ptr, _ in child_specs]
        record["child_pointers"] = child_pointers
        if is_cycle:
            record["omitted"] = True
            record["omission_reason"] = "recursive_ref"
            record["recursive_ref"] = ref_name
        elif child_pointers:
            record["omitted"] = True
            record["omission_reason"] = "deferred_to_child_pointer"
        else:
            record["omitted"] = False
        records.append(record)
        for child_ptr, child_schema in child_specs:
            walk(child_schema, child_ptr, next_refs, False)

    walk(start_node, start_pointer, start_refs, True)
    return tuple(records)


def _node_kind(node: dict[str, Any], ref_name: str | None) -> str:
    raw_type = node.get("type")
    if isinstance(raw_type, str) and raw_type:
        return raw_type
    if isinstance(raw_type, list) and raw_type:
        return "|".join(str(item) for item in raw_type)
    for comb in ("oneOf", "anyOf", "allOf"):
        if isinstance(node.get(comb), list):
            return "union"
    if ref_name is not None:
        return "ref"
    if "properties" in node:
        return "object"
    if "items" in node:
        return "array"
    return "schema"


def _encode_cursor(
    *,
    tool_name: str,
    action: str | None,
    pointer: str,
    offset: int,
    canonical_schema_hash: str,
    detail_source_hash: str,
) -> str:
    payload = {
        "v": 1,
        "tool_name": tool_name,
        "action": action,
        "pointer": pointer,
        "offset": offset,
        "canonical_schema_hash": canonical_schema_hash,
        "detail_source_hash": detail_source_hash,
    }
    raw = hot_json.dumps(payload, ensure_ascii=False, sort_keys=True, compact=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_cursor(cursor: str) -> dict[str, Any]:
    if not isinstance(cursor, str) or not cursor.strip():
        raise SchemaDetailError("INVALID_CURSOR", "cursor must be a non-empty string")
    try:
        decoded = base64.urlsafe_b64decode(cursor.encode("ascii"))
        value = json.loads(decoded.decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise SchemaDetailError("INVALID_CURSOR", "malformed schema detail cursor") from exc
    expected_keys = {
        "v",
        "tool_name",
        "action",
        "pointer",
        "offset",
        "canonical_schema_hash",
        "detail_source_hash",
    }
    if not isinstance(value, dict) or set(value) != expected_keys:
        raise SchemaDetailError("INVALID_CURSOR", "invalid schema detail cursor fields")
    if (
        value["v"] != 1
        or not isinstance(value["tool_name"], str)
        or not value["tool_name"].strip()
        or (value["action"] is not None and not isinstance(value["action"], str))
        or not isinstance(value["pointer"], str)
        or type(value["offset"]) is not int
        or value["offset"] < 0
        or not isinstance(value["canonical_schema_hash"], str)
        or not isinstance(value["detail_source_hash"], str)
    ):
        raise SchemaDetailError("INVALID_CURSOR", "invalid schema detail cursor payload")
    return value


def schema_detail(
    snapshot: ToolRuntimeSnapshot,
    *,
    tool_name: str,
    action: str | None = None,
    pointer: str = "",
    cursor: str | None = None,
    max_tokens: int,
    estimate_tokens: Callable[[object], int],
) -> SchemaDetailPage:
    """Retrieve one bounded, authorized, version-bound documentation page for a tool schema."""
    if not isinstance(snapshot, ToolRuntimeSnapshot):
        raise TypeError("snapshot must be a ToolRuntimeSnapshot")
    if not isinstance(tool_name, str) or not tool_name.strip():
        raise SchemaDetailError("TOOL_INVALID_ARGUMENTS", "tool_name must be a non-empty string")
    if type(max_tokens) is not int or max_tokens < 0:
        raise ValueError("max_tokens must be a non-negative integer")
    if not callable(estimate_tokens):
        raise TypeError("estimate_tokens must be callable")
    clean_tool = tool_name.strip()
    clean_action: str | None = None
    if action is not None:
        if not isinstance(action, str) or not action.strip():
            raise SchemaDetailError("TOOL_INVALID_ARGUMENTS", "action must be a non-empty string when provided")
        clean_action = action.strip()
    _normalize_pointer(pointer)

    # Check authorization and snapshot availability before inspecting any cursor.
    if snapshot.allowed_tools is not None and clean_tool not in snapshot.allowed_tools:
        raise SchemaDetailError("TOOL_NOT_FOUND", f"tool {clean_tool!r} is not permitted in this snapshot")
    unavailable = {name: (code, reason) for name, code, reason in snapshot.unavailable_tools}
    if clean_tool in unavailable:
        code, reason = unavailable[clean_tool]
        raise SchemaDetailError(code or "TOOL_UNAVAILABLE", reason or f"tool {clean_tool!r} is unavailable")
    runtime = snapshot.runtime(clean_tool)
    if runtime is None or not runtime.exposure.model_visible:
        raise SchemaDetailError("TOOL_NOT_FOUND", f"tool {clean_tool!r} is not present in this snapshot")
    if not runtime.availability.available:
        raise SchemaDetailError(
            runtime.availability.error_code or "TOOL_UNAVAILABLE",
            runtime.availability.reason or f"tool {clean_tool!r} is unavailable",
        )
    declared_actions = _declared_schema_actions(runtime.model_spec)
    if clean_action is not None and (not declared_actions or clean_action not in declared_actions):
        raise SchemaDetailError(
            "TOOL_ACTION_NOT_PERMITTED",
            f"action {clean_action!r} is not permitted for tool {clean_tool!r}",
        )

    source = snapshot.schema_detail_source(clean_tool, action=clean_action)
    if source is None:
        raise SchemaDetailError(
            "TOOL_ACTION_NOT_PERMITTED" if clean_action is not None else "TOOL_NOT_FOUND",
            f"detail source unavailable for {clean_tool!r}",
        )
    if (
        source.tool_name != runtime.model_spec.name
        or source.action != clean_action
        or source.canonical_schema_hash != runtime.model_spec.schema_hash
    ):
        raise SchemaDetailError(
            "CURSOR_SOURCE_CHANGED",
            f"detail source identity mismatch for {clean_tool!r}",
            stale=True,
        )

    offset = 0
    if cursor is not None:
        parsed_cursor = _decode_cursor(cursor)
        if (
            parsed_cursor["tool_name"] != clean_tool
            or parsed_cursor["action"] != clean_action
            or parsed_cursor["pointer"] != pointer
        ):
            raise SchemaDetailError(
                "INVALID_CURSOR",
                "cursor does not match requested tool_name/action/pointer",
            )
        if (
            parsed_cursor["canonical_schema_hash"] != source.canonical_schema_hash
            or parsed_cursor["detail_source_hash"] != source.detail_source_hash
        ):
            fresh_req: dict[str, Any] = {"tool_name": clean_tool}
            if clean_action is not None:
                fresh_req["action"] = clean_action
            if pointer:
                fresh_req["pointer"] = pointer
            raise SchemaDetailError(
                "CURSOR_SOURCE_CHANGED",
                "schema detail source changed since cursor was issued; restart from page 1",
                stale=True,
                next_read={"schema_request": fresh_req},
            )
        offset = parsed_cursor["offset"]

    all_records = _extract_detail_records(source.schema, pointer, source.conditional_constraints)
    total_records = len(all_records)
    if offset >= total_records:
        raise SchemaDetailError("INVALID_CURSOR", "cursor offset out of range")

    if max_tokens == 0:
        return SchemaDetailPage(
            tool_name=source.tool_name,
            action=source.action,
            canonical_schema_hash=source.canonical_schema_hash,
            pointer=pointer,
            records=(),
            complete=False,
            next_cursor=None,
            detail_source_hash=source.detail_source_hash,
            offset=offset,
            total_records=total_records,
            oversized=False,
            budget_exhausted=True,
            conditional_constraints=source.conditional_constraints,
            policy_version=source.policy_version,
        )

    def _build_page(count: int, *, oversized: bool = False) -> SchemaDetailPage:
        end = offset + count
        is_complete = end >= total_records
        next_cur = (
            None
            if is_complete
            else _encode_cursor(
                tool_name=source.tool_name,
                action=source.action,
                pointer=pointer,
                offset=end,
                canonical_schema_hash=source.canonical_schema_hash,
                detail_source_hash=source.detail_source_hash,
            )
        )
        return SchemaDetailPage(
            tool_name=source.tool_name,
            action=source.action,
            canonical_schema_hash=source.canonical_schema_hash,
            pointer=pointer,
            records=all_records[offset:end],
            complete=is_complete,
            next_cursor=next_cur,
            detail_source_hash=source.detail_source_hash,
            offset=offset,
            total_records=total_records,
            oversized=oversized,
            budget_exhausted=False,
            conditional_constraints=source.conditional_constraints,
            policy_version=source.policy_version,
        )

    first_candidate = _build_page(1)
    if int(estimate_tokens(first_candidate.to_dict())) > max_tokens:
        # Complete atomic node exceeds caller inline budget: do not slice strings;
        # emit the intact atomic node marked oversized so the existing artifact
        # externalizer route handles delivery.
        return _build_page(1, oversized=True)

    remaining = total_records - offset
    low, high, best = 1, remaining, first_candidate
    while low <= high:
        mid = (low + high) // 2
        candidate = _build_page(mid)
        if int(estimate_tokens(candidate.to_dict())) <= max_tokens:
            best = candidate
            low = mid + 1
        else:
            high = mid - 1
    return best


def reconstruct_schema_detail_pages(
    pages: Sequence[SchemaDetailPage],
    *,
    expected_detail_source_hash: str,
) -> dict[str, Any]:
    """Reassemble a multi-page documentation sequence after verifying complete digest & continuity."""
    if not pages:
        raise SchemaDetailError("TOOL_INVALID_ARGUMENTS", "cannot reconstruct empty page sequence")
    first = pages[0]
    if first.detail_source_hash != expected_detail_source_hash:
        raise SchemaDetailError(
            "CURSOR_SOURCE_CHANGED",
            "page detail_source_hash does not match expected source digest",
            stale=True,
        )
    expected_offset = 0
    all_records: list[dict[str, Any]] = []
    for idx, page in enumerate(pages):
        if (
            page.tool_name != first.tool_name
            or page.action != first.action
            or page.pointer != first.pointer
            or page.canonical_schema_hash != first.canonical_schema_hash
            or page.detail_source_hash != expected_detail_source_hash
            or page.total_records != first.total_records
        ):
            raise SchemaDetailError(
                "CURSOR_SOURCE_CHANGED",
                "inconsistent page metadata or source hash across sequence",
                stale=True,
            )
        if page.offset != expected_offset:
            raise SchemaDetailError("INVALID_CURSOR", "non-contiguous page offset during reconstruction")
        is_last = idx == len(pages) - 1
        if not is_last and (page.complete or page.next_cursor is None):
            raise SchemaDetailError("INVALID_CURSOR", "intermediate page prematurely marked complete")
        all_records.extend(clone_json_value(rec) for rec in page.records)
        expected_offset += len(page.records)
    last = pages[-1]
    if not last.complete or last.next_cursor is not None or expected_offset != first.total_records:
        raise SchemaDetailError("INVALID_CURSOR", "page sequence is incomplete and cannot be treated as full")
    return {
        "tool_name": first.tool_name,
        "action": first.action,
        "pointer": first.pointer,
        "canonical_schema_hash": first.canonical_schema_hash,
        "detail_source_hash": first.detail_source_hash,
        "conditional_constraints": clone_json_value(first.conditional_constraints),
        "records": all_records,
        "complete": True,
        "verified_source_digest": True,
    }


__all__ = [
    "CanonicalSchemaDetailSource",
    "DETAIL_POLICY_VERSION",
    "SchemaDetailError",
    "SchemaDetailPage",
    "reconstruct_schema_detail_pages",
    "schema_detail",
    "schema_detail_source",
    "snapshot_schema_detail_source",
]
