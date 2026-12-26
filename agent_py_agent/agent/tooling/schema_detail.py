from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import sys
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..common import hot_json
from ..common.bounded_byte_cache import ShardedByteBudgetCache
from ..common.capacity_profile import derived_cache_budget_bytes
from .models import ToolHandlerOutcome, ToolRuntimeSnapshot
from .registry_auth import action_ceilings, allowed_tool_set, snapshot_search_can_load

if TYPE_CHECKING:
    from ..backends.native_schema_presentation import NativeSchemaPresentation

_DETAIL_ENCODING = "json-utf8-fragment"
# 一页至少要容纳详情回执与可续读的位置标记。
_DETAIL_MIN_PAGE_BYTES = 1024
# 单个工具定义的详情索引与编码片段共用这个字节上限。
_DETAIL_INDEX_MAX_ENTRY_BYTES = 32 * 1024 * 1024
_DETAIL_SOURCE_CACHE = ShardedByteBudgetCache(
    "tool_schema_detail", max_entries=1024, max_bytes=lambda: derived_cache_budget_bytes(
        0.002, floor_bytes=8 * 1024 * 1024, ceiling_bytes=128 * 1024 * 1024),
    max_entry_bytes=_DETAIL_INDEX_MAX_ENTRY_BYTES,
)
_INVALID_ESCAPE = re.compile(r"~(?![01])")
_ARRAY_INDEX = re.compile(r"0|[1-9][0-9]{0,18}", re.ASCII)
_CURSOR_TEXT = re.compile(r"[A-Za-z0-9_-]+", re.ASCII)
_SCOPE: ContextVar[tuple[ToolRuntimeSnapshot, NativeSchemaPresentation] | None] = ContextVar(
    "native_tool_presentation", default=None,
)


def schema_detail_hint(name: str) -> str:
    request = hot_json.dumps({"schema_request": {"name": name, "pointer": ""}}, ensure_ascii=False, compact=True)
    return f" 嵌套约束请用 tool_search({request})，pointer 可指向具体字段。"


def schema_detail_page_budget(config: object) -> int:
    preview = getattr(config, "tool_output_preview_chars", 0)
    externalize = getattr(config, "tool_output_externalize_min_chars", 0)
    if type(preview) is not int or type(externalize) is not int or externalize <= 0:
        return 0
    budget = min(preview, externalize - 1)
    return budget if budget >= _DETAIL_MIN_PAGE_BYTES else 0


def schema_detail_can_read(snapshot: ToolRuntimeSnapshot, allowed_tools: list[str] | None = None) -> bool:
    grants = allowed_tool_set(allowed_tools)
    if grants is not None:
        if "tool_search" not in grants or "search" not in action_ceilings(list(grants)).get("tool_search", {"search"}):
            return False
    if not snapshot_search_can_load(snapshot):
        return False
    search = snapshot.runtime("tool_search")
    return "schema_request" in search.model_spec.input_schema.get("properties", {})


@contextmanager
def schema_presentation_scope(snapshot: ToolRuntimeSnapshot | None,
                              presentation: NativeSchemaPresentation) -> Iterator[None]:
    token = _SCOPE.set((snapshot, presentation) if snapshot is not None else None)
    try:
        yield
    finally:
        _SCOPE.reset(token)


def scoped_schema_presentation(snapshot: ToolRuntimeSnapshot) -> NativeSchemaPresentation | None:
    active = _SCOPE.get()
    return active[1] if active is not None and active[0] is snapshot else None


def current_schema_page_bytes(snapshot: ToolRuntimeSnapshot) -> int:
    """建议和实际查询共享发送时的预算。非模型入口使用发现工具所属宿主的当前预算。"""
    presentation = scoped_schema_presentation(snapshot)
    if presentation is not None:
        return presentation.page_bytes
    search = snapshot.runtime("tool_search")
    return getattr(search.handler, "schema_page_bytes", 0) if search is not None else 0


def can_suggest_schema_detail(snapshot: ToolRuntimeSnapshot, name: str) -> bool:
    if not schema_detail_can_read(snapshot):
        return False
    page_bytes = current_schema_page_bytes(snapshot)
    return page_bytes >= _DETAIL_MIN_PAGE_BYTES and schema_detail_source_available(snapshot, name, page_bytes=page_bytes)


def _pointer_parts(pointer: str) -> tuple[str, ...]:
    if not pointer:
        return ()
    if not pointer.startswith("/") or _INVALID_ESCAPE.search(pointer):
        raise ValueError("invalid JSON Pointer")
    return tuple(part.replace("~1", "/").replace("~0", "~") for part in pointer[1:].split("/"))


def resolve_json_pointer(value: Any, pointer: str) -> Any:
    for part in _pointer_parts(pointer):
        if isinstance(value, dict):
            value = value[part]
        elif isinstance(value, list) and _ARRAY_INDEX.fullmatch(part) and int(part) < len(value):
            value = value[int(part)]
        else:
            raise KeyError(part)
    return value


@dataclass(frozen=True, slots=True)
class _SchemaNode:
    start: int
    end: int
    children: dict[str, _SchemaNode] | tuple[_SchemaNode, ...] | None = None

    def select(self, parts: tuple[str, ...]) -> _SchemaNode:
        current = self
        for part in parts:
            children = current.children
            if isinstance(children, dict):
                current = children[part]
            elif isinstance(children, tuple) and _ARRAY_INDEX.fullmatch(part) and int(part) < len(children):
                current = children[int(part)]
            else:
                raise KeyError(part)
        return current


@dataclass(frozen=True, slots=True)
class _FrozenSchemaSource:
    snapshot: weakref.ReferenceType[ToolRuntimeSnapshot]
    schema_hash: str
    scope_id: str
    source_id: str
    data: bytes
    root: _SchemaNode


def _encode(value: Any) -> bytes:
    return hot_json.dumps(value, ensure_ascii=False, compact=True).encode("utf-8")


def _index_schema(value: Any, sink: bytearray) -> tuple[_SchemaNode, int]:
    """同一遍生成公开 JSON 和子树范围，下页直接切片 UTF-8 字节。"""
    start = len(sink)
    children: dict[str, _SchemaNode] | tuple[_SchemaNode, ...] | None = None
    weight = 112
    if isinstance(value, dict):
        sink.extend(b"{")
        children = {}
        for key, child in value.items():
            if children:
                sink.extend(b",")
            sink.extend(_encode(key))
            sink.extend(b":")
            children[key], child_weight = _index_schema(child, sink)
            weight += child_weight + sys.getsizeof(key)
            _require_index_budget(weight, sink)
        sink.extend(b"}")
    elif isinstance(value, list):
        sink.extend(b"[")
        nodes = []
        for child in value:
            if nodes:
                sink.extend(b",")
            node, child_weight = _index_schema(child, sink)
            nodes.append(node)
            weight += child_weight
            _require_index_budget(weight, sink)
        children = tuple(nodes)
        sink.extend(b"]")
    else:
        if isinstance(value, str) and len(value) > _DETAIL_INDEX_MAX_ENTRY_BYTES - start:
            raise OverflowError("schema detail string exceeds the bounded in-memory entry")
        sink.extend(_encode(value))
    weight += sys.getsizeof(children)
    _require_index_budget(weight, sink)
    return _SchemaNode(start, len(sink), children), weight


def _require_index_budget(weight: int, sink: bytearray) -> None:
    if weight + len(sink) > _DETAIL_INDEX_MAX_ENTRY_BYTES:
        raise OverflowError("schema detail index exceeds the bounded in-memory entry")


def _source_for(snapshot: ToolRuntimeSnapshot, name: str) -> _FrozenSchemaSource | None:
    key = f"{id(snapshot)}:{name}"
    cached = _DETAIL_SOURCE_CACHE.get(key)
    if cached is not None and cached.snapshot() is snapshot:
        return cached
    runtime = snapshot.runtime(name)
    if runtime is None or not runtime.availability.available or not runtime.exposure.model_visible:
        return None
    from ..backends.tool_schema import tool_model_spec_to_input_schema

    spec = runtime.model_spec
    sink = bytearray()
    root, weight = _index_schema(tool_model_spec_to_input_schema(spec), sink)
    data = bytes(sink)
    source = _FrozenSchemaSource(weakref.ref(snapshot), spec.schema_hash, snapshot.schema_detail_scope_id,
                                 "sha256:" + hashlib.sha256(data).hexdigest(), data, root)
    if not _DETAIL_SOURCE_CACHE.put(key, source, len(data) + weight):
        raise OverflowError("schema detail index exceeds the current cache budget")
    return source


def schema_detail_source_available(snapshot: ToolRuntimeSnapshot, name: str, *, page_bytes: int) -> bool:
    """调用者已验证发现入口；这里只证明目标根可以实际交付。"""
    try:
        source = _source_for(snapshot, name)
    except (OverflowError, RecursionError, UnicodeError):
        return False
    return bool(source is not None and _render_page(source, source.root,
                                                     name, "", 0, page_bytes).ok)


def _cursor_encode(source: _FrozenSchemaSource, name: str, pointer: str, offset: int) -> str:
    # 紧凑票据仅绑定位置，不能代替读取权限。各输入摘要与本次真实请求重新比对。
    material = _encode((1, source.scope_id, source.schema_hash, source.source_id, _target_id(name, pointer), offset))
    checksum = hashlib.sha256(material).digest()[:12]
    return base64.urlsafe_b64encode(checksum + material).decode("ascii").rstrip("=")


def _target_id(name: str, pointer: str) -> str:
    return hashlib.sha256(_encode((name, pointer))).hexdigest()


def _cursor_offset(cursor: str, source: _FrozenSchemaSource, name: str, pointer: str) -> int:
    if not _CURSOR_TEXT.fullmatch(cursor):
        raise ValueError("invalid base64url")
    packed = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
    checksum, material = packed[:12], packed[12:]
    if checksum != hashlib.sha256(material).digest()[:12]:
        raise ValueError("invalid cursor checksum")
    version, old_scope, old_hash, old_source, target, offset = json.loads(material)
    if (type(version) is not int or version != 1 or target != _target_id(name, pointer)
            or type(offset) is not int or offset < 1):
        raise ValueError("invalid schema detail cursor fields")
    if (old_scope, old_hash, old_source) != (source.scope_id, source.schema_hash, source.source_id):
        raise LookupError("schema detail source changed")
    return offset


def _detail_error(code: str, reason: str, next_action: str = "省略 cursor，从当前授权范围重新读取 schema_request。") -> ToolHandlerOutcome:
    return ToolHandlerOutcome("tool_search", False,
                              hot_json.dumps({"error": reason, "effect_outcome": "not_started",
                                              "next_action": next_action}, ensure_ascii=False, compact=True),
                              error_code=code, effect_outcome="not_started", next_action=next_action)


# LLM: 只回显已验证存在的前缀和公开 schema 自己的键名，不回显不存在的那一段；键名有界。
# 函数用途: 指针走不通时说清停在哪一层、这一层实际有哪些键，让模型按真实结构重选，而不是继续猜字段名。
def _pointer_miss(root: _SchemaNode, parts: tuple[str, ...]) -> ToolHandlerOutcome:
    node, reached = root, 0
    for part in parts:
        children = node.children
        if isinstance(children, dict) and part in children:
            node = children[part]
        elif isinstance(children, tuple) and _ARRAY_INDEX.fullmatch(part) and int(part) < len(children):
            node = children[int(part)]
        else:
            break
        reached += 1
    prefix = "".join("/" + part.replace("~", "~0").replace("/", "~1") for part in parts[:reached])
    children = node.children
    if isinstance(children, dict) and children:
        names = [name[:64] for name in list(children)[:24]]
        level = "这一层的键: " + ", ".join(names) + ("…" if len(children) > 24 else "")
    elif isinstance(children, tuple) and children:
        level = f"这一层是数组，下标 0 到 {len(children) - 1}"
    else:
        level = "这一层是取值，没有下级"
    where = f'"{prefix[:512]}"' if prefix else "根"
    return _detail_error("TOOL_INVALID_ARGUMENTS", f"schema_request.pointer 只能走到 {where}，下一段在公开 schema 里不存在；{level}。",
                         '从这一层的键里选一个接在 pointer 后面（对象的字段在 "properties" 下，数组元素在 "items" 下），'
                         '按 RFC 6901 转义；这里没有的字段就是工具不接受的字段。')


def read_schema_detail(snapshot: ToolRuntimeSnapshot, request: object, *, page_bytes: int) -> ToolHandlerOutcome:
    """按当前调用的授权读取公开 schema；游标不得复用已撤销或变化的快照。"""
    if not isinstance(request, dict) or request.keys() - {"name", "pointer", "cursor"}:
        return _detail_error("TOOL_INVALID_ARGUMENTS", "schema_request 只接受 name、pointer、cursor。",
                             '例如 {"schema_request":{"name":"已授权工具","pointer":""}}。')
    name = request.get("name")
    if not isinstance(name, str) or not name or name != name.strip() or len(name) > 256:
        return _detail_error("TOOL_INVALID_ARGUMENTS", "schema_request.name 须为精确的非空工具名。",
                             '例如 {"schema_request":{"name":"已授权工具"}}。')
    if not schema_detail_can_read(snapshot):
        return _detail_error("TOOL_UNAVAILABLE", "当前授权的发现工具无法读取 schema_request。",
                             '使用当前原生工具表，或请主代理授予 tool_search 的 search 动作。')
    if name not in snapshot.available_tool_names or (snapshot.allowed_tools is not None and name not in snapshot.allowed_tools):
        if snapshot.tool_unavailable_in_scope(name):
            return _detail_error("TOOL_UNAVAILABLE", "目标工具在当前范围不可用。",
                                 '用 tool_search({"action":"catalog"}) 检查当前工具可用性。')
        return _detail_error("TOOL_NOT_IN_RUNTIME_SNAPSHOT", "当前授权快照缺少目标工具。",
                             '用 tool_search({"action":"catalog"}) 查询当前授权工具。')
    try:
        source = _source_for(snapshot, name)
    except (OverflowError, RecursionError, UnicodeError):
        return _detail_error("TOOL_UNAVAILABLE", "此定义超出当前只读分页可交付范围。",
                             '使用 tool_search 的 names 参数加载同一授权定义。')
    if source is None:
        return _detail_error("TOOL_NOT_MODEL_VISIBLE", "目标工具对本次调用不可见。",
                             '用 tool_search({"action":"catalog"}) 查询当前可见工具。')
    pointer = request.get("pointer", "")
    if not isinstance(pointer, str) or len(pointer) > 1024:
        return _detail_error("TOOL_INVALID_ARGUMENTS", "schema_request.pointer 须为至多 1024 字符的 JSON Pointer。",
                             '用空字符串读取根，或用 /properties/字段名 选择单项。')
    try:
        pointer.encode("utf-8")
    except UnicodeError:
        return _detail_error("TOOL_INVALID_ARGUMENTS", "schema_request.pointer 必须是有效 UTF-8。")
    cursor = request.get("cursor")
    offset = 0
    if "cursor" in request:
        if not isinstance(cursor, str) or not 1 <= len(cursor) <= 1024:
            return _detail_error("INVALID_CURSOR", "schema_request.cursor 须为上页返回的非空 next_cursor。")
        try:
            offset = _cursor_offset(cursor, source, name, pointer)
        except LookupError:
            return _detail_error("CURSOR_SOURCE_CHANGED", "当前授权快照或有序公开 schema 已变化。")
        except (UnicodeError, ValueError, TypeError, binascii.Error):
            return _detail_error("INVALID_CURSOR", "schema_request.cursor 无效，或其目标 name/pointer 不匹配。")
    try:
        node = source.root.select(_pointer_parts(pointer))
    except ValueError:
        return _detail_error("TOOL_INVALID_ARGUMENTS", "schema_request.pointer 不指向当前授权的公开 schema。",
                             '以空指针读取根，复制公开字段后按 RFC 6901 转义。')
    except KeyError:
        return _pointer_miss(source.root, _pointer_parts(pointer))
    total = node.end - node.start
    if offset >= total or source.data[node.start + offset] & 0xC0 == 0x80:
        return _detail_error("INVALID_CURSOR", "schema_request.cursor 不在有效的 UTF-8 字符边界。")
    return _render_page(source, node, name, pointer, offset, page_bytes)


def _render_page(source: _FrozenSchemaSource, node: _SchemaNode,
                 name: str, pointer: str, offset: int, page_bytes: int) -> ToolHandlerOutcome:
    total = node.end - node.start
    start = node.start + offset
    detail = {"name": name, "pointer": pointer, "schema_hash": source.schema_hash, "source_id": source.source_id,
              "encoding": _DETAIL_ENCODING, "start_byte": offset, "end_byte": total, "total_bytes": total,
              "fragment": "", "next_cursor": "", "effect_outcome": "not_started"}
    body = {"tool_schema_detail": detail}
    if page_bytes < _DETAIL_MIN_PAGE_BYTES:
        return _detail_error("TOOL_UNAVAILABLE", "当前展示预算不足以返回一页定义。",
                             '使用 tool_search 的 names 参数加载同一授权定义。')
    upper = min(total - offset, page_bytes)
    # 先试末页，省去无需要游标时的固定开销。大页按外层 JSON 转义后的字节长度推进。
    if upper == total - offset:
        detail["fragment"] = source.data[start:node.end].decode("utf-8")
        if len(_encode(body)) <= page_bytes:
            return _page_outcome(body)
    cursor = _cursor_encode(source, name, pointer, max(offset + 1, total - 1))
    detail.update(fragment="", next_cursor=cursor)
    available = page_bytes - len(_encode(body))
    raw = source.data[start:start + min(max(available, 0), total - offset - 1)]
    parts = []
    end = offset
    for char in raw.decode("utf-8", errors="ignore"):
        width = len(char.encode("utf-8"))
        if char in '\b\f\n\r\t"\\':
            quoted = 2
        elif ord(char) < 32:
            quoted = 6
        else:
            quoted = width
        if quoted > available:
            break
        available -= quoted
        end += width
        parts.append(char)
    if end == offset:
        return _detail_error("TOOL_UNAVAILABLE", "当前展示预算无法容纳可续读的一页。",
                             '缩短 schema_request.pointer，或用 names 参数加载同一授权定义。')
    detail.update(end_byte=end, fragment="".join(parts), next_cursor=_cursor_encode(source, name, pointer, end))
    return _page_outcome(body)


def _page_outcome(body: dict) -> ToolHandlerOutcome:
    text = hot_json.dumps(body, ensure_ascii=False, compact=True)
    return ToolHandlerOutcome("tool_search", True, text, result_envelope=body)
