# LLM: 展示 Schema 仅作模型传输投影；规范 input_schema 与 schema_hash 始终是唯一运行时校验权威。
#   绝对禁止就地修改共享字典或弱化校验断言；不可达定义裁剪只清理经完整本地引用闭包证实不可达的条目，
#   遇到转义指针、递归引用保持无损，遇到外部或非常规引用安全回退到完整副本。
# 模块用途: 提供 ToolModelSpec 紧凑展示元数据绑定、统一模型输入投影与无损本地引用裁剪。
from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from typing import Any

from ..common.fast_dataclass import fast_replace
from ..contracts.tool_input_schema import EXCLUSIVE_ARGUMENT_GROUPS_KEY
from .input_schema import canonicalize_tool_input_schema, clone_json_value
from .models import ToolModelSpec, tool_schema_hash


def _unescape_pointer_token(token: str) -> str:
    """Decode one RFC 6901 JSON Pointer reference token."""
    if "~" in token:
        # Validate escape sequences: only ~0 and ~1 are valid RFC 6901 escapes.
        idx = 0
        out: list[str] = []
        length = len(token)
        while idx < length:
            ch = token[idx]
            if ch == "~":
                if idx + 1 >= length:
                    raise ValueError(f"invalid JSON pointer escape in token: {token}")
                nxt = token[idx + 1]
                if nxt == "0":
                    out.append("~")
                elif nxt == "1":
                    out.append("/")
                else:
                    raise ValueError(f"invalid JSON pointer escape in token: {token}")
                idx += 2
            else:
                out.append(ch)
                idx += 1
        return "".join(out)
    return token


def _resolve_root_def_ref(schema: dict[str, Any], raw_ref: Any) -> tuple[str, str] | None:
    """Resolve a plain local JSON Pointer '#/$defs/<Name>' or '#/definitions/<Name>' ref.

    Returns (defs_root_key, def_name) when the reference resolves cleanly inside
    root $defs/definitions (including RFC 6901 ~0/~1 escaped names); returns None
    for sub-pointers, external, invalid, or non-root-def refs so callers fall back
    conservatively without dropping defs.
    """
    if not isinstance(raw_ref, str):
        return None
    if not (raw_ref.startswith("#/$defs/") or raw_ref.startswith("#/definitions/")):
        return None
    parts = raw_ref[2:].split("/")
    if len(parts) != 2:
        return None
    root_key = parts[0]
    defs_map = schema.get(root_key)
    if not isinstance(defs_map, dict):
        return None
    try:
        def_name = _unescape_pointer_token(parts[1])
    except ValueError:
        return None
    if not def_name or def_name not in defs_map:
        return None
    return root_key, def_name


def _collect_def_refs(node: Any, root_schema: dict[str, Any], *, skip_root_defs: bool = False) -> list[tuple[str, str]] | None:
    """Collect all root $defs/definitions references under node, or None on unsupported ref."""
    refs: list[tuple[str, str]] = []
    stack: list[tuple[Any, bool, bool]] = [(node, skip_root_defs, True)]
    while stack:
        current, skip_defs, is_doc_root = stack.pop()
        if isinstance(current, dict):
            if not is_doc_root and "$id" in current:
                return None
            if "$dynamicRef" in current or "$recursiveRef" in current:
                return None
            if "$ref" in current:
                resolved = _resolve_root_def_ref(root_schema, current["$ref"])
                if resolved is None:
                    return None
                refs.append(resolved)
            for key, value in current.items():
                if skip_defs and key in ("$defs", "definitions"):
                    continue
                stack.append((value, False, False))
        elif isinstance(current, list):
            for item in current:
                stack.append((item, False, False))
    return refs


def prune_unreachable_defs(schema: dict[str, Any]) -> dict[str, Any]:
    """Prune only provably unreachable $defs/definitions from a detached copy.

    Supports RFC 6901 escaped pointer names (~0, ~1), nested sub-pointers into
    $defs/definitions, and cyclic/recursive references. If any reference is
    external, unresolvable, or dynamic, returns a detached copy with defs intact.
    """
    if not isinstance(schema, dict):
        return schema
    out = clone_json_value(schema)
    has_defs = isinstance(out.get("$defs"), dict) or isinstance(out.get("definitions"), dict)
    if not has_defs:
        return out
    for root_key in ("$defs", "definitions"):
        raw_defs = out.get(root_key)
        if raw_defs is not None and not isinstance(raw_defs, dict):
            return out

    root_refs = _collect_def_refs(out, out, skip_root_defs=True)
    if root_refs is None:
        return out

    def_edges: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for root_key in ("$defs", "definitions"):
        defs_map = out.get(root_key)
        if not isinstance(defs_map, dict):
            continue
        for name, sub_schema in defs_map.items():
            edges = _collect_def_refs(sub_schema, out, skip_root_defs=False)
            if edges is None:
                return out
            def_edges[(root_key, name)] = edges

    reachable: set[tuple[str, str]] = set()
    queue = deque(root_refs)
    while queue:
        pair = queue.popleft()
        if pair in reachable:
            continue
        reachable.add(pair)
        for dep in def_edges.get(pair, ()):
            if dep not in reachable:
                queue.append(dep)

    for root_key in ("$defs", "definitions"):
        defs_map = out.get(root_key)
        if not isinstance(defs_map, dict):
            continue
        pruned_defs = {name: value for name, value in defs_map.items() if (root_key, name) in reachable}
        if pruned_defs:
            out[root_key] = pruned_defs
        else:
            out.pop(root_key, None)
    return out


def strip_host_schema_extensions(value: Any) -> None:
    """Remove host-only runtime extensions (such as exclusive argument groups) from a detached copy."""
    pending = [value]
    while pending:
        current = pending.pop()
        if isinstance(current, dict):
            current.pop(EXCLUSIVE_ARGUMENT_GROUPS_KEY, None)
            pending.extend(current.values())
        elif isinstance(current, list):
            pending.extend(current)


def attach_schema_presentation(
    spec: ToolModelSpec,
    *,
    presentation_schema: Mapping[str, object],
) -> ToolModelSpec:
    """Return a new ToolModelSpec with detached compact presentation metadata.

    Canonical ``input_schema`` and ``schema_hash`` remain untouched and
    authoritative for validation. Does not mutate ``spec`` or caller dicts.
    """
    if not isinstance(spec, ToolModelSpec):
        raise TypeError("spec must be a ToolModelSpec")
    if not isinstance(presentation_schema, Mapping):
        raise ValueError(f"presentation_schema must be a mapping: {spec.name}")
    spec.assert_schema_hash()
    detached = canonicalize_tool_input_schema(dict(presentation_schema))
    return fast_replace(spec, presentation_input_schema=detached)


def model_input_schema(
    spec: ToolModelSpec,
    *,
    catalog_mode: str = "full",
    presentation_supported: bool = False,
) -> dict[str, object]:
    """Select and project the provider-safe wire schema for one ToolModelSpec.

    Compact presentation is selected solely when ``catalog_mode == 'compact'``,
    ``presentation_supported is True`` (explicitly established by the shared
    provider adapter), and ``spec.presentation_input_schema is not None``.
    Other modes or unsupported/strict dialects receive the canonical schema.
    """
    spec.assert_schema_hash()
    mode = str(catalog_mode or "full").strip().lower()
    if (
        mode == "compact"
        and presentation_supported is True
        and spec.presentation_input_schema is not None
    ):
        selected = clone_json_value(spec.presentation_input_schema)
    else:
        selected = clone_json_value(spec.input_schema)
    strip_host_schema_extensions(selected)
    return prune_unreachable_defs(selected)


def presentation_schema_hash(schema: Mapping[str, object]) -> str:
    """Return deterministic SHA-256 identity of a serialized presentation or wire schema."""
    return tool_schema_hash(dict(schema))


__all__ = [
    "attach_schema_presentation",
    "model_input_schema",
    "presentation_schema_hash",
    "prune_unreachable_defs",
    "strip_host_schema_extensions",
]
