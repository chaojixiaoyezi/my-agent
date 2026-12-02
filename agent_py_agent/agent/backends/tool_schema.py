# LLM: 进程缓存只复用内容hash对应的provider投影；每次先验canonical完整性，返回值不共享可变引用。
# 模块用途: 有界缓存宿主扩展剥离结果，按调用生成隔离的模型工具Schema。
from __future__ import annotations

"""LLM: provider 适配只渲染 run 快照里的 canonical ToolModelSpec。

模块用途: 把统一工具输入结构包装成 Anthropic/OpenAI 原生工具定义，保持模型与运行时一致。
"""

import threading
from typing import TYPE_CHECKING, Any

from ..contracts.tool_input_schema import EXCLUSIVE_ARGUMENT_GROUPS_KEY
from ..tooling.input_schema import clone_json_value
from ..tooling.schema_presentation import presentation_schema_hash, prune_unreachable_defs

if TYPE_CHECKING:
    from ..tooling.models import ToolModelSpec

_STRIPPED_SCHEMA_CACHE: dict[Any, dict[str, Any]] = {}
_STRIPPED_SCHEMA_CACHE_LOCK = threading.Lock()
_STRIPPED_SCHEMA_CACHE_MAX_ENTRIES = 1024


# LLM: 递归提取剥离宿主扩展后的字典键顺序指纹；同内容不同键序不能共用同一缓存槽，否则破坏工具参数顺序确定性。
# 函数用途: 计算工具输入 Schema 的各级字典键顺序签名，与内容 hash 一起作为缓存键。
def _schema_key_order(value: Any) -> Any:
    if isinstance(value, dict):
        return tuple(
            (key, _schema_key_order(child))
            for key, child in value.items()
            if key != EXCLUSIVE_ARGUMENT_GROUPS_KEY
        )
    if isinstance(value, list):
        return tuple(_schema_key_order(item) for item in value)
    return None


# LLM: 仅依据真实后端适配器或协议快照是否原生支持开放式对象展示声明判定；绝不从模型名猜测，未知/严格方言一律退回 False。
# 函数用途: 判断当前出站后端方言与模式是否支持紧凑展示 Schema。
def backend_supports_schema_presentation(
    backend: object,
    *,
    protocol_snapshot: object = None,
) -> bool:
    """Return True only when the active backend dialect safely supports compact open schemas."""

    for surface in (protocol_snapshot, backend):
        if surface is None:
            continue
        if bool(getattr(surface, "strict_tool_schemas", False)):
            return False
        if bool(getattr(surface, "tool_schema_strict_only", False)):
            return False
        mode_hint = str(getattr(surface, "tool_schema_mode", "") or "").strip().lower()
        if mode_hint == "strict":
            return False
    if protocol_snapshot is not None:
        snap_flag = getattr(protocol_snapshot, "supports_schema_presentation", None)
        if isinstance(snap_flag, bool):
            return snap_flag
    if backend is None:
        return False
    backend_flag = getattr(backend, "supports_schema_presentation", None)
    if isinstance(backend_flag, bool):
        return backend_flag
    from .anthropic import AnthropicCompatibleBackend
    from .base import EchoBackend
    from .openai_chat import OpenAICompatibleBackend

    return isinstance(backend, (AnthropicCompatibleBackend, OpenAICompatibleBackend, EchoBackend))


# LLM: 先assert再查(模式, hash, 键序)LRU缓存；miss还须核副本hash与键序，防校验后并发篡改污染旧槽，返回再深拷贝。
# 函数用途: 复用宿主扩展剥离结果并保持原始属性键顺序，每次返回可独立修改且不污染canonical或进程缓存。
def tool_model_spec_to_input_schema(
    spec: ToolModelSpec,
    *,
    catalog_mode: str = "full",
    presentation_supported: bool = False,
) -> dict[str, Any]:
    """Return the provider-safe snapshotted schema after verifying its canonical hash."""

    spec.assert_schema_hash()
    mode = str(catalog_mode or "full").strip().lower()
    use_presentation = (
        mode == "compact"
        and presentation_supported is True
        and spec.presentation_input_schema is not None
    )
    selected_schema = spec.presentation_input_schema if use_presentation else spec.input_schema
    assert selected_schema is not None
    selected_hash = presentation_schema_hash(selected_schema) if use_presentation else spec.schema_hash
    key_order = _schema_key_order(selected_schema)
    cache_key = ("compact_pres" if use_presentation else "canonical", selected_hash, key_order)
    with _STRIPPED_SCHEMA_CACHE_LOCK:
        cached = _STRIPPED_SCHEMA_CACHE.pop(cache_key, None)
        if cached is not None:
            _STRIPPED_SCHEMA_CACHE[cache_key] = cached
        else:
            cached = clone_json_value(selected_schema)
            from ..tooling.models import tool_schema_hash

            recomputed_hash = presentation_schema_hash(cached) if use_presentation else tool_schema_hash(cached)
            if recomputed_hash != selected_hash or _schema_key_order(cached) != key_order:
                raise ValueError(f"tool input_schema mutated during provider snapshot: {spec.name}")
            _strip_host_schema_extensions(cached)
            cached = _prune_unreachable_defs(cached)
            while len(_STRIPPED_SCHEMA_CACHE) >= _STRIPPED_SCHEMA_CACHE_MAX_ENTRIES:
                _STRIPPED_SCHEMA_CACHE.pop(next(iter(_STRIPPED_SCHEMA_CACHE)))
            _STRIPPED_SCHEMA_CACHE[cache_key] = cached
    return clone_json_value(cached)


# LLM: 复用 tooling.schema_presentation 的无损本地引用闭包裁剪；保留此符号供历史单测与直调方兼容使用。
# 函数用途: 裁剪 provider 工具输入 Schema 中不可达的根级 $defs/definitions；非常规或外部引用原样退回。
def _prune_unreachable_defs(schema: dict[str, Any]) -> dict[str, Any]:
    return prune_unreachable_defs(schema)


# LLM: 用显式栈遍历整棵 schema 以支持嵌套对象声明；仅移除当前宿主拥有的互斥扩展，其它 x-* annotation 保持原行为。
#   只改 provider 副本（调用方已深拷贝），canonical schema 与其 hash 不受影响。
# 函数用途: 从 provider 副本中删除所有层级的运行时专用互斥参数组声明。
def _strip_host_schema_extensions(value: Any) -> None:
    pending = [value]
    while pending:
        pending.extend(_stripped_schema_children(pending.pop()))


# LLM: 单层处理：字典先删宿主扩展键再返回子值，列表返回元素，其它返回空；供 _strip_host_schema_extensions 逐层展开。
# 函数用途: 删掉一个 schema 节点上的宿主扩展，并返回它的下一层子节点。
def _stripped_schema_children(value: Any) -> list[Any]:
    if isinstance(value, dict):
        value.pop(EXCLUSIVE_ARGUMENT_GROUPS_KEY, None)
        return list(value.values())
    return list(value) if isinstance(value, list) else []


def tool_model_spec_to_anthropic_tool(
    spec: ToolModelSpec,
    *,
    catalog_mode: str = "full",
    presentation_supported: bool = False,
) -> dict[str, Any]:
    """Render one provider definition without deriving or weakening its schema."""

    return {
        "name": spec.name,
        "description": str(spec.description or "").strip() or f"Tool {spec.name}",
        "input_schema": tool_model_spec_to_input_schema(
            spec,
            catalog_mode=catalog_mode,
            presentation_supported=presentation_supported,
        ),
    }


def tool_model_specs_to_anthropic_tools(
    specs: list[ToolModelSpec],
    *,
    catalog_mode: str = "full",
    presentation_supported: bool = False,
) -> list[dict[str, Any]]:
    """Render the ordered, duplicate-free model surface fixed by the run snapshot."""

    tools: list[dict[str, Any]] = []
    seen: set[str] = set()
    for spec in specs:
        if spec.name in seen:
            raise ValueError(f"duplicate tool in provider surface: {spec.name}")
        seen.add(spec.name)
        tools.append(
            tool_model_spec_to_anthropic_tool(
                spec,
                catalog_mode=catalog_mode,
                presentation_supported=presentation_supported,
            )
        )
    return tools


__all__ = [
    "backend_supports_schema_presentation",
    "tool_model_spec_to_anthropic_tool",
    "tool_model_spec_to_input_schema",
    "tool_model_specs_to_anthropic_tools",
]
