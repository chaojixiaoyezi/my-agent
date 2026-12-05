# LLM: 加载名是线程展示事实，不是权限；只读正式搜索信封或宿主资产库存并原子并入线程，不从正文反推或写Agent全局状态。
# 模块用途: 压缩后恢复同线程工具表，并从当前授权快照提供不改原生定义的参数速查。
from __future__ import annotations

from collections.abc import Callable, Iterable
from copy import deepcopy
from dataclasses import dataclass, field, replace
from threading import Lock
from typing import TYPE_CHECKING

from ..settings.reasoning_effort import run_thread_id
from ..tooling.tool_search_state import (
    MAX_SESSION_DISCOVERED_TOOLS,
    ordered_carried_loaded_tool_names,
    ordered_loop_loaded_tool_names,
    ordered_tool_names,
)

if TYPE_CHECKING:
    from .compact_guard import CompactRecoveryFacts
    from .compact_headroom import CompactSurfaceCAS, HeadroomDecision

# 线程 metadata 键：缓存钉住期已发现、尚未进入原生工具表的名字（只在下一受控发现边界并入）。
PENDING_DISCOVERED_TOOLS_KEY = "pending_discovered_tools"
_DISCOVERY_EXPOSURE_EPOCH_KEY = "discovery_exposure_epoch"


# LLM: 只读当前可用、可见且在allowed_tools内的ToolRuntimeSnapshot；不读全局handler或catalog_specs兜底。
#   名称保序去重，max_tools限制成功条目；只复制required/类型/枚举，不携描述或热改原生schema。
# 函数用途: 为尾部速查生成已授权工具的精简参数表，未知来源不返回定义。
def build_discovered_tool_micro_schemas(
    tools_registry: object, tool_names: tuple[str, ...] | list[str], *, max_tools: int = 12,
) -> list[dict[str, object]]:
    from ..tooling.models import ToolRuntimeSnapshot

    if type(max_tools) is not int or max_tools < 0:
        raise ValueError("max_tools must be a non-negative integer")
    snapshot = tools_registry
    if not isinstance(snapshot, ToolRuntimeSnapshot):
        factory = getattr(tools_registry, "runtime_snapshot", None)
        snapshot = factory() if callable(factory) else None
    if not isinstance(snapshot, ToolRuntimeSnapshot) or not max_tools:
        return []
    rows = []
    for name in ordered_tool_names(tool_names):
        if snapshot.allowed_tools is not None and name not in snapshot.allowed_tools:
            continue
        runtime = snapshot.runtime(name)
        if runtime is None or not runtime.availability.available or not runtime.exposure.model_visible:
            continue
        schema = runtime.model_spec.input_schema
        rows.append({"name": name, "required": list(schema.get("required", ())), "properties": {
            key: _micro_property_summary(value) for key, value in schema.get("properties", {}).items()
        }})
        if len(rows) >= max_tools:
            break
    return rows


# LLM: 摘要不是校验器；联合类型/数组/引用保留结构，递归有界；大枚举明确标省略，不伪造枚举子集。
# 函数用途: 丢弃长描述和示例，仅小型枚举完整显示，完整参数始终以原生定义为准。
def _micro_property_summary(value: object, depth: int = 0) -> object:
    if not isinstance(value, dict) or depth >= 3:
        return "schema"
    if isinstance(value.get("enum"), list):
        values = value["enum"]
        if len(values) > 8 or any(isinstance(item, (dict, list)) or (isinstance(item, str) and len(item) > 64) for item in values):
            return {"type": value.get("type", "enum"), "enum_count": len(values), "enum_omitted": True}
        return {"enum": deepcopy(values)}
    for key in ("anyOf", "oneOf", "allOf"):
        if isinstance(value.get(key), list):
            parts = [_micro_property_summary(item, depth + 1) for item in value[key]]
            return "|".join(parts) if key != "allOf" and all(isinstance(item, str) for item in parts) else {key: parts}
    kind = value.get("type")
    if isinstance(kind, list):
        return "|".join(str(item) for item in kind)
    if kind == "array":
        item = _micro_property_summary(value.get("items"), depth + 1)
        return f"array<{item}>" if isinstance(item, str) else {"type": "array", "items": item}
    return kind if isinstance(kind, str) else {"$ref": value["$ref"]} if "$ref" in value else "schema"


# 后台回合首次渲染的展示名次序（已排序的本轮后台预载名）在 live_archive_state 中的键；只是展示事实，不授予权限。
BACKGROUND_PRESENTATION_ORDER_KEY = "background_presentation_order"


def discovery_cache_pinned(agent: object, params: object) -> bool:
    """钉住须同时满足配置、当前授权详情和实际供应商脱表证据。"""
    from ..agent_core.native_tool_protocol import native_schema_presentation

    return native_schema_presentation(agent, params).pin_inline


# LLM: 新序列保留首次发现顺序，旧集合使用统一稳定兜底；损坏字段不变成新工具，授权仍由当前快照过滤。
# 函数用途: 归一线程的有序工具名，不执行工具。
def normalized_loaded_tools(value: object) -> tuple[str, ...]:
    return ordered_tool_names(value)


# LLM: 兼容旧set读口；真实顺序只从同一线程的正式字段读取，不改变授权。
# 函数用途: 为旧调用方返回本线程已加载工具名集合。
def thread_loaded_tools(agent: object, params: object) -> set[str]:
    return set(ordered_thread_loaded_tools(agent, params))


# LLM: 与路由身份共用子线程优先级；无线程或尚未创建时不借用其它线程、归档或Agent集合。
# 函数用途: 为新回合读取本线程的首次发现顺序。
def ordered_thread_loaded_tools(agent: object, params: object) -> tuple[str, ...]:
    thread_id = run_thread_id(params)
    store = getattr(agent, "conversation_store", None)
    if not thread_id or store is None:
        return ()
    thread = store.threads.load(thread_id)
    return normalized_loaded_tools(getattr(thread, "loaded_tool_names", ()))


def _turn1_matched_asset_tools(
    agent: object,
    params: object,
    *,
    authorized: tuple[str, ...],
    rows: list[dict],
    monitors: list[dict],
) -> tuple[str, ...]:
    """根据 Turn-1 结构化信号筛选值得首轮预挂的 workflows / scripts 入口。"""
    from ..capability.method_carry import prompt_method_ids
    from ..capability.turn_recommendations import (
        _alias_pattern,
        _english_stopwords,
        build_recommendation_index,
    )

    active_assets = [
        row for row in rows
        if row.get("kind") in {"script", "workflow"}
        and row.get("enabled") is True
        and (row.get("metadata") or {}).get("hidden") is not True
    ]
    available_tools = {
        ("workflows" if row.get("kind") == "workflow" else "scripts") for row in active_assets
    } & set(authorized)
    if not available_tools:
        return ()

    matched: set[str] = set()
    attrs = getattr(params, "task_attributes", None)
    if isinstance(attrs, dict):
        if attrs.get("workflow_id") or attrs.get("workflow_ids"):
            matched.add("workflows")
        if attrs.get("script_id") or attrs.get("script_ids"):
            matched.add("scripts")
        work_kind = str(attrs.get("work_kind") or attrs.get("asset_kind") or "").strip().casefold()
        if "workflow" in work_kind:
            matched.add("workflows")
        if "script" in work_kind:
            matched.add("scripts")

    skill_rows_by_id: dict[str, dict] = {}
    workflow_ids: set[str] = set()
    script_ids: set[str] = set()
    for row in rows:
        kind = row.get("kind")
        row_id = str(row.get("id") or "").strip()
        if kind == "workflow" and row_id:
            workflow_ids.add(row_id)
        elif kind == "script" and row_id:
            script_ids.add(row_id)
        elif kind == "skill":
            meta = row.get("metadata") or {}
            for key in (meta.get("stable_id"), row_id, row.get("name")):
                clean = str(key or "").strip()
                if clean:
                    skill_rows_by_id[clean] = row

    def add_skill_bindings(skill_row: dict) -> None:
        refs = skill_row.get("refs") or {}
        meta = skill_row.get("metadata") or {}
        if (isinstance(refs, dict) and refs.get("workflows")) or meta.get("workflow_ids"):
            matched.add("workflows")
        if (isinstance(refs, dict) and refs.get("scripts")) or meta.get("script_ids"):
            matched.add("scripts")

    method_ids = (
        *prompt_method_ids(agent),
        *(getattr(params, "in_use_method_ids", None) or ()),
        *(getattr(params, "selected_skill_ids", None) or ()),
        *(getattr(params, "required_skill_ids", None) or ()),
    )
    for raw_id in method_ids:
        clean = str(raw_id or "").strip()
        if not clean:
            continue
        if clean.startswith("workflow:") or clean in workflow_ids:
            matched.add("workflows")
        elif clean.startswith("script:") or clean in script_ids:
            matched.add("scripts")
        else:
            skill_row = skill_rows_by_id.get(clean.removeprefix("skill:"))
            if skill_row is not None:
                add_skill_bindings(skill_row)

    prompt = str(getattr(params, "user_prompt", "") or getattr(params, "root_user_prompt", "") or "")
    attachments = tuple(getattr(params, "attachments", None) or ())
    ocr_texts = tuple(getattr(params, "ocr_texts", None) or ())
    if prompt or attachments or ocr_texts:
        recs = build_recommendation_index(rows, monitors=monitors).match(
            prompt, attachments=attachments, ocr_texts=ocr_texts
        )
        for item in recs:
            kind = item.get("kind")
            if kind == "workflow":
                matched.add("workflows")
            elif kind == "script":
                matched.add("scripts")
            elif kind == "skill":
                for ref in item.get("bound_methods") or ():
                    ref_str = str(ref or "")
                    if ref_str.startswith("workflow:"):
                        matched.add("workflows")
                    elif ref_str.startswith("script:"):
                        matched.add("scripts")
                skill_row = skill_rows_by_id.get(str(item.get("id") or "").strip())
                if skill_row is not None:
                    add_skill_bindings(skill_row)

    if prompt:
        folded = prompt[:65536].casefold()
        for tool_name in available_tools:
            if _alias_pattern(tool_name).search(folded):
                matched.add(tool_name)
        for row in active_assets:
            tool_name = "workflows" if row.get("kind") == "workflow" else "scripts"
            if tool_name in matched or tool_name not in available_tools:
                continue
            for candidate in (row.get("id"), row.get("name")):
                text = str(candidate or "").casefold().strip()
                if text and text not in _english_stopwords and _alias_pattern(text).search(folded):
                    matched.add(tool_name)
                    break

    return tuple(name for name in authorized if name in (matched & available_tools))


# LLM: 仅主线程非隔离范围在首轮按结构化信号预挂命中资产入口，并原子锁定已评估标记以保持会话前缀稳定；
#   不回收已有线程持久化 pinned_tool_names，不伪造搜索或授予执行权。
# 函数用途: Turn 1 按结构化信号将命中的 scripts/workflows 挂到本线程，已有引脚与评估后轮次保持稳定。
def mount_thread_asset_tools(agent: object, params: object, *, runtime_snapshot: object) -> tuple[str, ...]:
    from ..capability.turn_recommendations import authorized_asset_tools, inventory_for_agent
    from ..runtime_context import current_subagent_run_id

    attrs = getattr(params, "task_attributes", None) or {}
    scope = str(getattr(params, "context_scope", "default") or "").strip().lower()
    if scope in {"task_local", "isolated", "control_plane"} or attrs.get("agent_thread_id") or current_subagent_run_id(agent):
        return ()
    thread_id = run_thread_id(params)
    store = getattr(agent, "conversation_store", None)
    if not thread_id or store is None:
        return ()
    existing = store.threads.load(thread_id)
    if existing is None:
        return ()
    if existing.metadata.get("asset_mount_evaluated") is True:
        return normalized_loaded_tools(existing.loaded_tool_names)

    allowed = getattr(params, "allowed_tools", None)
    authorized = authorized_asset_tools(runtime_snapshot, allowed)
    rows, monitors, _home = inventory_for_agent(agent, runtime_snapshot=runtime_snapshot, allowed_tools=allowed)
    matched_names = _turn1_matched_asset_tools(
        agent, params, authorized=authorized, rows=rows, monitors=monitors
    ) if authorized and rows else ()

    # LLM: 锁内仅合并最新线程的已结构化名称并写入 asset_mount_evaluated=True，保留并发发现顺序与已有 pin。
    # 函数用途: 原子发布同一线程的 Turn-1 资产挂载裁决。
    def merge(thread):
        if thread.metadata.get("asset_mount_evaluated") is True:
            return thread
        loaded = normalized_loaded_tools([*thread.loaded_tool_names, *matched_names])
        metadata = dict(thread.metadata)
        metadata["asset_mount_evaluated"] = True
        history = normalized_loaded_tools([*metadata.get("discovered_tool_history", ()), *thread.loaded_tool_names, *matched_names])
        pins = normalized_loaded_tools([*metadata.get("pinned_tool_names", ()), *matched_names])
        if history:
            metadata["discovered_tool_history"] = list(history)
        if pins:
            metadata["pinned_tool_names"] = list(pins)
        if matched_names:
            _advance_discovery_exposure_epoch(metadata)
        added = tuple(name for name in matched_names if name not in thread.loaded_tool_names)
        if added:
            revisions = discovery_revisions(thread)
            metadata["discovered_tool_revisions"] = {**revisions, **dict.fromkeys(added, max(revisions.values(), default=0) + 1)}
        return replace(thread, loaded_tool_names=loaded, metadata=metadata) if (
            loaded != thread.loaded_tool_names or metadata != thread.metadata) else thread

    try:
        current = store.threads.update_atomic(thread_id, merge)
    except FileNotFoundError:
        return ()
    return normalized_loaded_tools(current.loaded_tool_names)


# LLM: 每个循环仅在首次渲染时取本线程顺序；只写原展示状态，名称仍由loaded set及当前授权快照过滤。
#   后台回合的本轮展示名排在最前：它们不写回线程，若排在线程已持久名之后，某个名字被前台写进线程就会改变后台工具表次序。
# 函数用途: 防止跨回合重建的旧集合把持久发现顺序重新按字母排列。
def seed_loop_discovery_order(agent: object, params: object) -> None:
    state = getattr(params, "live_archive_state", None)
    if not isinstance(state, dict):
        state = {}
        params.live_archive_state = state
    if "loaded_tool_order" not in state:
        current = getattr(params, "loaded_tool_names", ())
        # Compact 的有序 surface 已表达当前顺序；旧快照只为无序集合补序。
        current_order = (ordered_tool_names(current) if isinstance(current, (list, tuple))
                         else ordered_loop_loaded_tool_names(params))
        leading = ordered_tool_names(state.get(BACKGROUND_PRESENTATION_ORDER_KEY, ()))
        state["loaded_tool_order"] = list(ordered_tool_names([
            *leading, *ordered_thread_loaded_tools(agent, params), *current_order,
        ]))


# LLM: 只清洗结构化名称；已有名字重现时移到尾部，成员不丢失，不改调用方输入或执行权限。
# 函数用途: 按最后出现顺序刷新发现新近性，供下一次Compact挑选活跃集。
def refresh_discovery_recency(existing_history: Iterable[object], newly_active: Iterable[object]) -> tuple[str, ...]:
    existing = normalized_loaded_tools(list(existing_history))
    # 同一批内重复调用也以末次出现为准。
    names = tuple(reversed(normalized_loaded_tools(list(newly_active)[::-1])))
    return (*tuple(name for name in existing if name not in names), *names)


# LLM: 版本只来自本线程宿主metadata；坏版本忽略，旧线程为空，不从文字或时间推断，不改变授权。
# 函数用途: 读取可跨Compact基线比较的逐工具发现版本，识别尾项重搜等顺序不变的事件。
def discovery_revisions(thread: object) -> dict[str, int]:
    metadata = getattr(thread, "metadata", None)
    raw = metadata.get("discovered_tool_revisions") if isinstance(metadata, dict) else None
    if not isinstance(raw, dict):
        return {}
    return {name: version for name, version in raw.items()
            if isinstance(name, str) and name and name == name.strip() and type(version) is int and version > 0}


def _advance_discovery_exposure_epoch(metadata: dict) -> None:
    epoch = metadata.get(_DISCOVERY_EXPOSURE_EPOCH_KEY)
    metadata[_DISCOVERY_EXPOSURE_EPOCH_KEY] = 1 + (epoch if type(epoch) is int and epoch >= 0 else 0)


def inline_search_names(record: dict[str, object]) -> tuple[str, ...]:
    """只有执行器实际交给模型的内联定义才能固定原生表。"""
    if record.get("tool") != "tool_search":
        return ()
    envelope = record.get("tool_result_envelope")
    search = envelope.get("tool_search") if isinstance(envelope, dict) else None
    if not isinstance(search, dict) or search.get("schema_delivery") != "inline":
        return ()
    return normalized_loaded_tools(search.get("loaded_tool_names", ()))


# LLM: 仅消费正式搜索信封和宿主schema_reload事实；盲调补表的持久写仍在原结果IR归档之后，失败语义不变。
# 函数用途: 在原post-archive边界持久记录搜索或自动补表，不让辅助写入提前阻断工具结果。
def persist_discovered_tools(agent: object, params: object, record: dict[str, object]) -> None:
    names = ordered_carried_loaded_tool_names([record])
    inline = list(inline_search_names(record))
    reload = record.get("schema_reload")
    if isinstance(reload, dict) and (reload.get("schema_auto_activated_for_next_turn") is True
                                     or reload.get("schema_inline_only") is True):
        schema = reload.get("loaded_micro_schema")
        if isinstance(schema, dict) and schema.get("name") == record.get("tool"):
            names = ordered_tool_names([*names, schema["name"]])
            if reload.get("schema_inline_only") is True:
                inline.append(schema["name"])
    inline_names = frozenset(inline)
    record_session_discovered_tools(agent, (name for name in names if name not in inline_names), params=params)
    record_session_discovered_tools(agent, inline, params=params, native=False)


# LLM: 调用方已用当前快照裁决展示资格；此入口仅记录名称，不授权或执行，不伪造一次tool_search调用。
#   返回是否已写入本线程；无名称、无线程身份或线程不存在时为 False，其它存储失败仍显式传播。
# 函数用途: 将搜索或宿主自动补表的名称原子并入当前线程，刷新同一份新近性与版本。
def record_session_discovered_tools(agent: object, tool_names: Iterable[str], *, params: object,
                                   native: bool = True) -> bool:
    names = ordered_tool_names(list(tool_names))
    thread_id = run_thread_id(params)
    store = getattr(agent, "conversation_store", None)
    if not names or not thread_id or store is None:
        return False

    # LLM: 回调读 update_atomic 提供的最新线程，拷贝 metadata 后合并，不热改传入对象。
    # 函数用途: 原子保留wire追加顺序并刷新发现新近性和版本，不覆盖其它线程字段。
    def merge(thread):
        # native=False（缓存钉住）只记发现史与版本，原生工具表等 Compact 边界再由 active_tools_for_compact 并入。
        loaded = normalized_loaded_tools((*thread.loaded_tool_names, *(names if native else ())))
        metadata = dict(thread.metadata)
        history = normalized_loaded_tools(metadata.get("discovered_tool_history", ()))
        complete = normalized_loaded_tools([*history, *thread.loaded_tool_names])
        metadata["discovered_tool_history"] = list(refresh_discovery_recency(complete, names))
        revisions = discovery_revisions(thread)
        version = max(revisions.values(), default=0) + 1
        metadata["discovered_tool_revisions"] = {**revisions, **dict.fromkeys(names, version)}
        _advance_discovery_exposure_epoch(metadata)
        # 钉住时新名记为待并入（发现边界事实）；已进原生表的名字不再待并入。
        pending = tuple(name for name in normalized_loaded_tools([
            *metadata.get(PENDING_DISCOVERED_TOOLS_KEY, ()), *(() if native else names)]) if name not in loaded)
        if pending:
            metadata[PENDING_DISCOVERED_TOOLS_KEY] = list(pending)
        else:
            metadata.pop(PENDING_DISCOVERED_TOOLS_KEY, None)
        return replace(thread, loaded_tool_names=loaded, metadata=metadata) if (
            loaded != thread.loaded_tool_names or metadata != thread.metadata) else thread

    try:
        store.threads.update_atomic(thread_id, merge)
    except FileNotFoundError:
        # 尚未创建或已经移除的线程不补造；其它存储失败仍显式传播。
        return False
    return True


# LLM: 名称已由本轮快照与 allowed 裁决；只追加线程原生表尚未持有的新名以稳定后续工具表，隔离/局部/控制面、子线程与子代理不写。
#   工具发现缓存钉住时与 tool_search 同一合同：新名只记入发现史与版本，本缓存段原生工具表不变，下次 Compact 由
#   active_tools_for_compact 按新版本并入；这些名字仍可按名调用，授权不变。
#   warm_segment=True（本线程本缓存段已有供应商可复用的历史前缀）时，即便未钉住也同样只记待并入：回合边界的软预载
#   改动原生工具表会让整段历史前缀缓存作废；未钉住时模型需要这些工具仍可经 tool_search 当轮加载，授权不变。
# 函数用途: 前台回合预载写回线程，并返回本轮须暂不进原生工具表的名字（未钉住且冷段、或未写入线程时为空）。
def persist_turn_preloaded_tools(agent: object, params: object, names: Iterable[str], *,
                                 warm_segment: bool = False) -> frozenset[str]:
    from ..runtime_context import current_subagent_run_id

    attrs = getattr(params, "task_attributes", None) or {}
    scope = str(getattr(params, "context_scope", "default") or "").strip().lower()
    if scope in {"task_local", "isolated", "control_plane"} or attrs.get("agent_thread_id") or current_subagent_run_id(agent):
        return frozenset()
    fresh = set(names) - thread_loaded_tools(agent, params)
    if not fresh:
        return frozenset()
    hold = warm_segment or discovery_cache_pinned(agent, params)
    recorded = record_session_discovered_tools(agent, sorted(fresh), params=params, native=not hold)
    return frozenset(fresh) if hold and recorded else frozenset()


# LLM: 仅从正式原生消息抽取assistant/tool_use名；普通正文、用户块与工具结果不成为使用信号，无副作用。
# 函数用途: 在CAS锁外冻结近期实际使用顺序，避免锁内扫描原始消息。
def recent_used_tool_names_from_messages(messages: Iterable[object]) -> tuple[str, ...]:
    from .native_history import iter_provider_history_messages_from_rows

    return refresh_discovery_recency((), list(_provider_tool_use_names(iter_provider_history_messages_from_rows(messages))))


def _provider_tool_use_names(messages: Iterable[object]) -> Iterable[str]:
    """从保留的原生助手回执读真正的工具引用，忽略用户或外部输出里的同名字段。"""
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if (isinstance(block, dict) and block.get("type") == "tool_use"
                    and isinstance(name := block.get("name"), str)):
                yield name


# LLM: CAS内纯计算（#208 决策 3）：已暴露、仍在发现史内的有序工具表原样保留（内容与顺序都不变），不论是否超过32项、
#   是否装得下恢复目标；Compact 不对已暴露表做数量截断或体积删减。只有真正待并入的发现（缓存钉住期记录的待并入名、
#   未暴露的显式 pins）在这一受控发现边界按同一数量规则并入：容量=上限减已暴露数，pins 必入，其余按近期使用与发现
#   新近性择优，超出容量的待并入名不并入（仍留发现史可重搜）。权限撤销由渲染时的授权快照过滤，不在这里推断。
#   admissible_pending 为锁外冻结、已随准入计量的待并入名；给定时锁内只并入其中仍待并入的名字，摘要期间并发记录的
#   新待并入名留到下一边界，提交的工具表不超出准入实际计量过的那张。
# 函数用途: 计算 Compact 提交后的工具表：已暴露表不变，只按剩余容量追加真正待并入的发现。
def active_tools_for_compact(
    thread: object, *, recent_used_tool_names: tuple[str, ...] = (),
    max_active_discovered: int = MAX_SESSION_DISCOVERED_TOOLS,
    retained_used_tool_names: frozenset[str] = frozenset(),
    admissible_pending: frozenset[str] | None = None,
) -> tuple[str, ...]:
    from ..tooling.tool_search_state import resolve_active_loaded_tool_names

    exposed, history, pins, pending = _pending_compact_tools(thread)
    if admissible_pending is not None:
        pins = tuple(name for name in pins if name in admissible_pending)
        pending = tuple(name for name in pending if name in admissible_pending)
    shown = frozenset(exposed)
    if not pending:
        return exposed
    used = frozenset(retained_used_tool_names)
    merged = frozenset(resolve_active_loaded_tool_names(
        pending, recent_used_tool_names=recent_used_tool_names,
        pinned_tool_names=(*pins, *(name for name in pending if name in used and name not in pins)),
        max_active_discovered=max(0, max_active_discovered - len(exposed)),
    ))
    return (*exposed, *(name for name in history if name in merged and name not in shown))


# LLM: 纯读取，不写状态：已暴露表、完整发现史、未暴露的显式 pins，以及真正待并入的名字（pins 在前，其余按发现史的
#   新近性顺序）。Compact 选择、锁外冻结待并入集合与 CAS 内剩余待并入名共用这一口径。
#   升级兼容：旧版钉住期发现只写发现史与版本、不写待并入键。只有 Compact 会把名字移出原生表，所以从未提交过 Compact
#   的线程（代次 0）里，发现史中未暴露的名字只能是待并入发现，按待并入读出；首次提交后代次 ≥1，剩余的由 CAS 写进待并入键，
#   这一翻译只发生一次。代次 ≥1 的旧状态无法区分待并入与此前 Compact 的有意移出，不翻译，避免每次 Compact 重新引入历史名。
# 函数用途: 读出线程在 Compact 边界的已暴露表与待并入发现，供选择、冻结与 CAS 同源。
def _pending_compact_tools(
    thread: object,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    exposed = normalized_loaded_tools(getattr(thread, "loaded_tool_names", ()))
    metadata = dict(getattr(thread, "metadata", {}) or {})
    history = normalized_loaded_tools([*metadata.get("discovered_tool_history", ()), *exposed])
    known, shown = frozenset(history), frozenset(exposed)
    pins = tuple(name for name in normalized_loaded_tools(metadata.get("pinned_tool_names", ()))
                 if name in known and name not in shown)
    never_compacted = getattr(thread, "compact_generation", 0) == 0
    marked = frozenset(normalized_loaded_tools(metadata.get(PENDING_DISCOVERED_TOOLS_KEY, ())))
    pending = normalized_loaded_tools([
        *pins, *(name for name in history if name not in shown and (never_compacted or name in marked))])
    return exposed, history, pins, pending


# LLM: 调用方在CAS前调用；锁外冻结消息使用序列与当时的待并入名，返回的selector锁内只读最新线程，但只并入冻结时
#   已待并入、随准入计量过的名字（摘要期间并发记录的待并入名留到下一边界），无I/O、不估算 schema 体积。
# 函数用途: 给普通和live Compact共用保留窗口在用名，不把锁外准备散落到提交函数。
def compact_tool_selector(
    thread: object, messages: Iterable[object], *, retained_used_tool_names: Iterable[str] = (),
) -> Callable[[object], tuple[str, ...]]:
    from functools import partial

    recent = recent_used_tool_names_from_messages(messages)
    # 使用证据在锁外冻结一次，随 selector 进 CAS，与锁内最新 pins 合并后先于数量截断保护。
    used = frozenset(ordered_tool_names(list(retained_used_tool_names)))
    admissible = frozenset(_pending_compact_tools(thread)[3])
    return partial(active_tools_for_compact, recent_used_tool_names=recent, retained_used_tool_names=used,
                   admissible_pending=admissible)


# LLM: 准入保留提交前原表时 CAS 用它：锁内只返回冻结原表里仍在发现史中的名字，不按数量或体积改表；并发新发现
#   仍由 compact_discovered_tools 按原规则追加。纯计算、无 I/O，不授予或撤销权限。
# 函数用途: 生成“提交前工具表原样保留”的 selector 结果，供准入选中原表时的 CAS 使用。
def unchanged_compact_tools(thread: object, *, baseline: tuple[str, ...]) -> tuple[str, ...]:
    metadata = dict(getattr(thread, "metadata", {}) or {})
    history = frozenset(normalized_loaded_tools([
        *metadata.get("discovered_tool_history", ()), *(getattr(thread, "loaded_tool_names", ()) or ()),
    ]))
    return tuple(name for name in normalized_loaded_tools(list(baseline)) if name in history)


# LLM: 准入结论随候选进 CAS：kept_loaded_tool_names 非 None 表示保留提交前原表（selector 换成 unchanged_compact_tools），
#   None 表示采用按数量选择（selector 锁内重算同一张表）。tokens 是所选工具表下实际最终请求的校准计量。
# 类用途: 携带一次 Compact 最终请求准入选中的工具表、计量与对应投影。
@dataclass(frozen=True)
class CompactToolAdmission:
    tokens: int
    loaded_tool_names: tuple[str, ...]
    kept_loaded_tool_names: tuple[str, ...] | None = None
    projection: object | None = None
    admitted_surface: CompactSurfaceCAS | None = None
    headroom: HeadroomDecision | None = None
    admission_thread: object | None = None


# LLM: 四条 Compact 轨（transcript、active-turn、live、native）唯一的最终请求准入裁决；不估算、不读线程、不写状态。
#   measure 由调用方按“实际要发送的有序完整请求 + 发送同一校准”计量给定工具表，返回 (tokens, projection)；无法把该表
#   计入完整请求时返回 None，此时只认已计量的原表。顺序：选择表与原表中先达到恢复目标者；都未达到时取最小者（同值取
#   选择表），是否低于发送上限、能否提交由调用方原有接受门判定，越线即在 CAS 前拒收、不推进代次。不按体积再删工具。
# 函数用途: 在发现边界的按数量选择与提交前原表之间，按最终完整请求计量选出唯一可提交的工具表。
def admit_compact_tool_table(
    selected: tuple[str, ...], baseline: tuple[str, ...], *, baseline_tokens: int,
    baseline_projection: object | None, target_tokens: int,
    measure: Callable[[tuple[str, ...]], tuple[int, object | None] | None],
) -> CompactToolAdmission:
    kept = CompactToolAdmission(baseline_tokens, baseline, None if selected == baseline else baseline,
                                baseline_projection)
    if selected == baseline:
        return kept
    measured = measure(selected)
    if measured is None:
        return kept
    tokens, projection = measured
    chosen = CompactToolAdmission(tokens, selected, None, projection)
    if tokens <= target_tokens or (baseline_tokens > target_tokens and tokens <= baseline_tokens):
        return chosen
    return kept


def compact_generation_superseded():
    from .compact_guard import CompactSurfaceSupersededError

    return CompactSurfaceSupersededError(
        "COMPACT_GENERATION_CHANGED：压缩准备期间线程已提交新一代（generation changed），本候选未提交。"
        "继续前请读取当前线程检查点和覆盖范围。",
        code="COMPACT_GENERATION_CHANGED",
    )


def compact_admission_thread(store, source_thread):
    """摘要来源代次仍冻结，准入只从同代最新线程读取实际工具展示。"""
    latest = store.threads.require(source_thread.thread_id)
    if latest.compact_generation != source_thread.compact_generation:
        raise compact_generation_superseded()
    return latest


def admit_effective_compact_tools(
    agent, thread, *, baseline_tokens: int, baseline_projection, target_tokens: int, ceiling: int,
    selected: Callable[[], tuple[str, ...]], protected: Callable[[], Iterable[str]],
    measure: Callable[[tuple[str, ...]], tuple[int, object | None] | None],
    authority_params=None,
) -> CompactToolAdmission:
    """成功时只绑定适配器确证的有序表。未知表面沿原数量选择及其原验收门。"""
    from .compact_headroom import (
        CompactSurfaceCAS,
        MeasuredTable,
        admit_compact_headroom,
        exposure_revision,
    )

    baseline = normalized_loaded_tools(getattr(thread, "loaded_tool_names", ()))
    wire = getattr(baseline_projection, "wire_view", None)
    params = getattr(baseline_projection, "wire_params", None)
    scope_key = getattr(baseline_projection, "wire_scope_key", "")
    if wire is not None and params is not None and scope_key:
        def cold_order() -> tuple[str, ...]:
            return _rediscoverable_cold_order(agent, params, thread, wire, protected())

        def probe(names: tuple[str, ...]) -> MeasuredTable | None:
            measured = measure(names)
            if measured is None:
                return None
            tokens, projection = measured
            current = getattr(projection, "wire_view", None)
            if (current is None or not projection.wire_scope_key
                    or not _wire_tools_removed_in_order(
                    wire, current, set(baseline) - set(names))
                    or getattr(projection.wire_params, "tool_runtime_snapshot", None)
                    is not getattr(params, "tool_runtime_snapshot", None)):
                return None
            return MeasuredTable(names, projection.projected_tokens, tokens, current.tools_digest, projection)

        decision = admit_compact_headroom(
            MeasuredTable(baseline, baseline_projection.projected_tokens, baseline_tokens, wire.tools_digest,
                          baseline_projection),
            recovery_target=target_tokens, ceiling=ceiling,
            cold_order=cold_order,
            measure=probe,
        )
        if decision.status != "unverified":
            winner = decision.chosen
            surface = CompactSurfaceCAS(
                thread.compact_generation, baseline, winner.names, exposure_revision(thread),
                winner.material.wire_scope_key, winner.wire_digest,
                _current_surface_check(agent, authority_params if authority_params is not None else params),
            )
            return CompactToolAdmission(
                winner.calibrated_tokens, winner.names, None, winner.material, admitted_surface=surface,
                headroom=replace(decision, baseline_scope_key=scope_key), admission_thread=thread,
            )
    admission = admit_compact_tool_table(selected(), baseline, baseline_tokens=baseline_tokens,
                                         baseline_projection=baseline_projection, target_tokens=target_tokens, measure=measure)
    return replace(admission, admission_thread=thread)


@dataclass(eq=False)
class _CompactSendPermit:
    used: bool = False
    lock: Lock = field(default_factory=Lock, repr=False)
    attempt: _CompactPhysicalAttempt | None = field(default=None, repr=False)
    retry_ready: bool = False
    completed: bool = False

    def current_call_id(self):
        with self.lock:
            return self.attempt.call_id if self.attempt is not None else ""

    def consume_once(self, attempt=None) -> bool:
        with self.lock:
            if self.used:
                return False
            self.used = True
            self.attempt = attempt
            return True


@dataclass(frozen=True)
class CommittedCompactProof:
    surface: CompactSurfaceCAS
    checkpoint: tuple[str, int, str, str] | None
    authorized: Callable[[object], bool] | None
    source_input_digest: str = ""
    payload_digest: str = ""
    # 原件与合法候选共享一次发送资格，候选被拒或探针超时均不消费。
    permit: _CompactSendPermit = field(default_factory=_CompactSendPermit, repr=False, compare=False)
    recovery_facts: CompactRecoveryFacts | None = field(default=None, repr=False, compare=False)

    def __deepcopy__(self, memo):
        # 原生 IR 恢复也会复制 live state；所有副本始终共用一次发送资格。
        return self


@dataclass(frozen=True, eq=False)
class _CompactPhysicalAttempt:
    """一份已采用请求的只读发送凭据。源件、其它执行或已返回的旧 worker 均不能替换它。"""
    proof: CommittedCompactProof
    params: object
    host: object
    identity: tuple
    call_id: str
    payload_digest: str
    number: int

    def finish(self, *, retry: bool) -> None:
        permit = self.proof.permit
        with permit.lock:
            if permit.attempt is self:
                permit.retry_ready = retry
                if not retry:
                    permit.attempt = None


def _checkpoint_identity(thread) -> tuple:
    from .compact_headroom import exposure_revision

    return thread.thread_id, thread.compact_generation, thread.compact_checkpoint_id, exposure_revision(thread)


def committed_compact_proof(params) -> CommittedCompactProof | None:
    state = getattr(params, "live_archive_state", None)
    return state.get("_admitted_compact_surface") if isinstance(state, dict) else None


def _compact_authority_change(proof, params, thread):
    if proof.authorized is not None and not proof.authorized(params):
        return "AUTHORIZATION_CHANGED", "已提交来源或工具授权已变化"
    if proof.surface.still_current is not None and not proof.surface.still_current():
        return "SURFACE_CHANGED", "模型协议、展示配置或能力证明已失效"
    if proof.checkpoint is not None:
        current = _checkpoint_identity(thread) if thread is not None else ()
        if current[:3] != proof.checkpoint[:3]:
            return "CHECKPOINT_CHANGED", "线程的检查点或代次已变化"
        if current != proof.checkpoint:
            return "EXPOSURE_CHANGED", "线程的工具曝光版本已变化"
    return None


def committed_compact_thread_current(params, thread) -> bool:
    proof = committed_compact_proof(params)
    return proof is None or (not proof.permit.used and not _compact_authority_change(proof, params, thread))


def require_committed_compact_thread(params, thread) -> None:
    proof = committed_compact_proof(params)
    if proof is not None:
        if proof.permit.used:
            raise _changed_compact_wire("该首次发送资格已消费")
        if change := _compact_authority_change(proof, params, thread):
            raise _changed_compact_wire(change[1])


def _compact_authority(params):
    permissions = _permission_check(params)
    context = params.compact_context
    history = params.conversation_history_seed
    order = ordered_loop_loaded_tool_names(params)
    identity = (params.run_id, params.request_id, params.attempt_id)

    def matches(other):
        return (permissions(other) and other.compact_context is context and other.conversation_history_seed is history
                and (other.run_id, other.request_id, other.attempt_id) == identity
                and ordered_loop_loaded_tool_names(other) == order)

    return lambda other: matches(params) and (other is params or matches(other))


def bind_committed_compact_surface(params, surface: CompactSurfaceCAS | None, *, thread=None, projection=None,
                                   recovery_facts=None) -> None:
    """获胜后把一次性的表面凭据带到真正发请求的边界。"""
    state = getattr(params, "live_archive_state", None)
    if surface is not None and isinstance(state, dict):
        state["_admitted_compact_surface"] = CommittedCompactProof(
            surface, _checkpoint_identity(thread) if thread is not None else None,
            _compact_authority(params) if thread is not None else None,
            _payload_digest((projection.provider_prompt, projection.messages)) if projection is not None else "",
            recovery_facts=recovery_facts)


def _payload_digest(payload) -> str:
    import hashlib

    from ..common import hot_json

    return hashlib.sha256(hot_json.dumps(payload, ensure_ascii=False, compact=True).encode()).hexdigest()


def _changed_compact_wire(reason):
    from .compact_guard import ConversationCompactError

    return ConversationCompactError(
        f"COMPACT_REQUEST_PROJECTION_CHANGED：{reason}。"
        "本次请求尚未发出，请按当前检查点和授权重建请求，勿重放此前工具。",
        code="COMPACT_REQUEST_PROJECTION_CHANGED",
    )


def _compact_send_error(previous, code, reason):
    if previous is None:
        return _changed_compact_wire(reason)
    from .compact_guard import ConversationCompactError

    code = "COMPACT_RETRY_" + code
    error = ConversationCompactError(
        f"{code}：{reason}。前一次已尝试调用供应商，结果待核实，本次重传未发出。"
        "请先核实前次调用回执，再按当前检查点与授权重建请求。",
        code=code, recovery_facts=previous.proof.recovery_facts,
    )
    error.details = {"previous_call_id": previous.call_id, "logical_call_id": previous.identity[0],
                     "previous_attempted": True, "previous_physical_attempts": previous.number,
                     "side_effect_state": "unknown", "next_request_sent": False}
    error.provider_retry_eligible = False
    error.retryable = False
    return error


def require_compact_binding(params, expected):
    proof = committed_compact_proof(params)
    if expected is not None and proof is not expected:
        permit = expected.permit
        with permit.lock:
            previous = permit.attempt
        if previous is not None and previous.proof is expected and previous.params is params:
            previous.finish(retry=False)
        raise _compact_send_error(previous, "IDENTITY_CHANGED", "已准备的物理请求丢失或替换了绑定凭据")
    return proof


def verify_committed_compact_projection(agent, params, projection, *, consume=False, identity=(), call_id="", host=None,
                                        expected_proof=None, previous_call_id=""):
    """首发消费共享资格，重试逐次核验实际 wire。读线程、构造摘要和供应商 I/O 均在短锁外。"""
    from ..agent_core.tool_request_projection import native_compact_scope_key

    proof = require_compact_binding(params, expected_proof)
    if proof is None:
        return None
    permit = proof.permit
    with permit.lock:
        previous = permit.attempt
        if permit.used:
            if previous is None:
                raise _changed_compact_wire("该首次发送资格已消费")
            if (previous.proof is not proof or previous.params is not params or previous.host is not host
                    or previous.identity != identity or not call_id):
                raise _compact_send_error(previous, "IDENTITY_CHANGED", "当前执行、候选或逻辑调用与首发身份不同")
            if not permit.retry_ready or previous.call_id != previous_call_id or previous.call_id == call_id:
                raise _compact_send_error(previous, "ATTEMPT_CONFLICT", "前次调用尚未释放、物理编号已用或已有更新的调用")

    wire, surface = projection.wire_view, proof.surface
    latest = agent.conversation_store.threads.load(proof.checkpoint[0]) if proof.checkpoint else None
    change = _compact_authority_change(proof, params, latest)
    digest = ""
    if change is None:
        if wire is None or wire.tools_digest != surface.chosen_wire_digest:
            change = "SURFACE_CHANGED", "实际适配器未能复现已冻结的工具表"
        elif native_compact_scope_key(agent, params, projection) != surface.scope_key:
            change = "SCOPE_CHANGED", "实际模型请求与冻结的作用域不同"
        elif proof.source_input_digest and _payload_digest((projection.provider_prompt, projection.messages)) != proof.source_input_digest:
            change = "PAYLOAD_CHANGED", "原请求的提示或压缩后历史已变化"
        else:
            expected = previous.payload_digest if previous else proof.payload_digest
            if expected or consume:
                digest = _payload_digest(wire.payload)
                if expected and digest != expected:
                    change = "PAYLOAD_CHANGED", "实际业务载荷与首发冻结摘要不同"
    if change:
        if previous is not None:
            previous.finish(retry=False)
        raise _compact_send_error(previous, *change)
    if not consume:
        return None

    if not call_id or not identity or not identity[0]:
        raise _compact_send_error(previous, "IDENTITY_CHANGED", "物理调用或逻辑调用缺少账本身份")
    attempt = _CompactPhysicalAttempt(proof, params, host, identity, call_id, digest, previous.number + 1 if previous else 1)
    if previous is None:
        if not permit.consume_once(attempt):
            raise _changed_compact_wire("另一物理调用已消费该首次发送资格")
    else:
        with permit.lock:
            if permit.attempt is not previous or not permit.retry_ready:
                raise _compact_send_error(previous, "ATTEMPT_CONFLICT", "另一物理调用已取得或结束本次重试")
            permit.attempt = attempt
            permit.retry_ready = False
    return attempt


def finish_compact_response(params, call_id, *, retry):
    """只有对应物理调用的响应能开放断流重试，或释放本轮材料给后续正常工具轮。"""
    proof = committed_compact_proof(params)
    if proof is not None:
        permit = proof.permit
        with permit.lock:
            attempt = permit.attempt
            if attempt is not None and attempt.params is params and attempt.call_id == call_id:
                permit.retry_ready = retry
                if not retry:
                    permit.attempt = None
                    permit.completed = True
                    if committed_compact_proof(params) is proof:
                        params.live_archive_state.pop("_admitted_compact_surface")


def retire_compact_retry(params):
    """宿主结束这次恢复或收到取消时撤销重试资格，保留已消费标记以拒绝迟到的副本。"""
    proof = committed_compact_proof(params)
    if proof is not None:
        with proof.permit.lock:
            attempt = proof.permit.attempt
            if attempt is not None and attempt.params is params:
                proof.permit.attempt = None
                proof.permit.retry_ready = False


def rebind_committed_compact_projection(agent, params, projection, *, presentation) -> None:
    """调用方已在原模型下核验过原件；仅在目标隔离副本上签发本次实际 wire 的凭据。"""
    from ..agent_core.tool_request_projection import native_compact_scope_key

    proof = committed_compact_proof(params)
    if proof is None:
        return
    key = native_compact_scope_key(agent, params, projection)
    if not key or proof.checkpoint is None or proof.authorized is None:
        raise _changed_compact_wire("目标缺少可验证的 native wire 或原检查点")
    if proof.permit.used or not proof.authorized(params):
        raise _changed_compact_wire("原发送资格或工具授权已失效")
    latest = agent.conversation_store.threads.require(proof.checkpoint[0])
    if _checkpoint_identity(latest) != proof.checkpoint:
        raise _changed_compact_wire("候选准备期间原检查点或工具曝光版本已变化")
    current = _current_surface_check(agent, params, presentation=presentation)
    if not current():
        raise _changed_compact_wire("目标工具表的呈现证据在计量期间已失效")
    surface = replace(proof.surface, scope_key=key, chosen_wire_digest=projection.wire_view.tools_digest,
                      still_current=current)
    params.live_archive_state["_admitted_compact_surface"] = replace(
        proof, surface=surface, source_input_digest="", payload_digest=_payload_digest(projection.wire_view.payload))


def _rediscoverable_cold_order(agent, params, thread, wire, protected: Iterable[str]) -> tuple[str, ...]:
    from ..tooling.registry_auth import snapshot_search_can_load

    snapshot = getattr(params, "tool_runtime_snapshot", None)
    allowed = getattr(params, "allowed_tools", None)
    allowed_names = None if allowed is None else frozenset(allowed)
    visible = getattr(getattr(agent, "tools", None), "model_visible_specs", None)
    choice = wire.payload.get("tool_choice")
    if not callable(visible) or snapshot is None or not snapshot_search_can_load(snapshot):
        return ()
    if "tool_search" not in wire.tool_names or choice not in (None, "auto", {"type": "auto"}):
        return ()
    baseline = normalized_loaded_tools(thread.loaded_tool_names)
    excluded = {spec.name for spec in visible(allowed_tools=allowed, loaded_tool_names=(),
                                              runtime_snapshot=snapshot)}
    metadata = getattr(thread, "metadata", None) or {}
    state = getattr(params, "live_archive_state", None) or {}
    excluded.update(normalized_loaded_tools(metadata.get("pinned_tool_names", ())))
    excluded.update(normalized_loaded_tools(state.get(BACKGROUND_PRESENTATION_ORDER_KEY, ())))
    excluded.update(getattr(snapshot, "preloaded_tool_names", ()) or ())
    excluded.update(getattr(snapshot, "surface_eager_names", ()) or ())
    excluded.update(_provider_tool_use_names(getattr(params, "provider_history_messages", None) or ()))

    from ..backends.tool_ir import AssistantTurn

    for turn in getattr(params, "tool_ir_history", None) or ():
        if isinstance(turn, AssistantTurn):
            excluded.update(call.tool_name for call in turn.tool_calls)
    excluded.update(turn_held_tool_names(getattr(params, "archive_tool_calls", None) or ()))
    excluded.update(protected)
    actually_present = frozenset(wire.tool_names)
    rediscoverable = {
        name for name in baseline if name in actually_present and name not in excluded
        and (allowed_names is None or name in allowed_names)
        and (snapshot.allowed_tools is None or name in snapshot.allowed_tools)
        and (runtime := snapshot.runtime(name)) is not None
        and runtime.availability.available and runtime.exposure.model_visible
    }
    history = normalized_loaded_tools(metadata.get("discovered_tool_history", ()))
    seen = frozenset(history)
    # 缺新近性记录的旧条目按原展示次序打平。
    return (*(name for name in baseline if name in rediscoverable and name not in seen),
            *(name for name in history if name in rediscoverable))


def _permission_check(params) -> Callable[[object], bool]:
    """当前授权快照、撤销代次、归档边界在跨模型时仍来自同一宿主。"""
    import time

    snapshot = getattr(params, "tool_runtime_snapshot", None)
    source = getattr(params, "_capability_update_source", None)
    epoch = getattr(params, "_capability_update_epoch", None)
    expiry = getattr(params, "_capability_next_expiry", None)
    archive = getattr(params, "archive_tool_calls", None)
    count = len(archive) if archive is not None else 0
    scope = getattr(params, "context_scope", None)
    allowed = getattr(params, "allowed_tools", None)
    authority = None if allowed is None else tuple(allowed)

    def matches(other):
        allowed = getattr(other, "allowed_tools", None)
        return (getattr(other, "tool_runtime_snapshot", None) is snapshot
                and getattr(other, "context_scope", None) == scope
                and getattr(other, "archive_tool_calls", None) is archive
                and (archive is None or len(archive) == count)
                and (None if allowed is None else tuple(allowed)) == authority
                and getattr(other, "_capability_update_source", None) is source
                and getattr(other, "_capability_update_epoch", None) == epoch
                and (source is None or (not source.closed and source.current()[0] == epoch))
                and (not expiry or time.time() < expiry))
    return matches


def _current_surface_check(agent, params, *, presentation=None) -> Callable[[], bool]:
    """仅比较已冻结的依赖、授权和展示证据，锁内复核不刷新权限或发探针。"""
    from ..agent_core.native_tool_protocol import (
        effective_native_schema_settings,
        native_schema_presentation,
    )

    config, backend = getattr(agent, "config", None), getattr(agent, "backend", None)
    protocol = getattr(params, "tool_protocol_snapshot", None)
    settings = effective_native_schema_settings(agent, params)
    if presentation is None:
        presentation = native_schema_presentation(agent, params)
    authorized = _permission_check(params)

    def current() -> bool:
        return (getattr(agent, "config", None) is config and getattr(agent, "backend", None) is backend
                and getattr(params, "tool_protocol_snapshot", None) is protocol and authorized(params)
                and effective_native_schema_settings(agent, params) == settings
                and native_schema_presentation(agent, params) == presentation)
    return current


def _wire_tools_removed_in_order(baseline, candidate, removed: set[str]) -> bool:
    from ..common import hot_json

    def wire_bytes(value):
        return hot_json.dumps(value, ensure_ascii=False, compact=True)

    expected = tuple(name for name in baseline.tool_names if name not in removed)
    if candidate.tool_names != expected or not baseline.tools:
        return False
    fixed_before = {key: value for key, value in baseline.payload.items() if key != "tools"}
    fixed_after = {key: value for key, value in candidate.payload.items() if key != "tools"}
    if wire_bytes(fixed_before) != wire_bytes(fixed_after):
        return False
    survivors = [tool for name, tool in zip(baseline.tool_names, baseline.tools, strict=True) if name not in removed]
    next_tools = list(candidate.tools)
    baseline_tail = baseline.tools[-1]
    if baseline.tool_names[-1] in removed and "cache_control" in baseline_tail:
        # 唯一的 Anthropic 尾断点可移动到新的表尾，其他描述符与新表尾正文逐字节比较。
        if (not survivors or not next_tools or baseline_tail["cache_control"] != {"type": "ephemeral"}
                or next_tools[-1].get("cache_control") != baseline_tail["cache_control"]
                or any("cache_control" in tool for tool in baseline.tools[:-1])
                or any("cache_control" in tool for tool in next_tools[:-1])):
            return False
        next_tools[-1] = {key: value for key, value in next_tools[-1].items() if key != "cache_control"}
    return wire_bytes(survivors) == wire_bytes(next_tools)


# LLM: 只读结构化归档记录的工具名（与活动回合缓存分叉同一读法），不看正文；无副作用。
# 函数用途: 列出当前活动回合已调用过的工具名，供 Compact 并入待并入发现时把它们当保留窗口在用名优先。
def archived_tool_names(records: Iterable[object]) -> tuple[str, ...]:
    return ordered_tool_names([str(record.get("tool_name") or record.get("tool") or "").strip()
                               for record in records if isinstance(record, dict)])


# LLM: 仅 Compact CAS 获胜后调用的纯计算：提交表与提交前基线同名同序（本次提交没改线程工具表）时返回 None，调用方
#   不动运行中参数以保住缓存前缀。否则提交表按其顺序在前（运行表里没有的名字须在本轮快照授权内），其后接运行表里
#   提交表没有、但本回合仍合法持有的名字（基线外的本回合独有项、本回合归档调用过或本回合新发现的名字），各自相对
#   顺序不变、无重复；与下一回合按线程表播种的顺序一致。删除不撤销授权，被删名仍可 tool_search 找回。
# 函数用途: 计算运行中回合在一次 Compact 提交后应采用的有序工具表；无须变化时返回 None。
def committed_loop_tool_order(
    params: object, *, baseline: Iterable[str], committed: Iterable[str],
) -> tuple[str, ...] | None:
    before, after = normalized_loaded_tools(list(baseline)), normalized_loaded_tools(list(committed))
    if before == after:
        return None
    current = ordered_loop_loaded_tool_names(params)
    snapshot = getattr(params, "tool_runtime_snapshot", None)
    allowed = frozenset(spec.name for spec in (getattr(snapshot, "specs", None) or ()))
    held = frozenset(turn_held_tool_names(getattr(params, "archive_tool_calls", None) or ()))
    present, prior = frozenset(current), frozenset(before)
    lead = tuple(name for name in after if name in present or name in allowed)
    chosen = frozenset(lead)
    order = (*lead, *(name for name in current if name not in chosen and (name not in prior or name in held)))
    return None if order == current else order


# LLM: 仅 Compact CAS 获胜后调用；顺序规则见 committed_loop_tool_order，无须变化时返回 None 且不写任何状态。只写本回合
#   共享 state 已有的 loaded_tool_order（缺时下一次渲染按已提交线程表播种出同一顺序），返回与原 loaded_tool_names 同类型的
#   新容器，由调用方按冻结参数的既有写法装回；不就地改调用方共享的集合/列表，不改快照、allowed_tools 与授权。
# 函数用途: 给 native 轮内与请求前恢复两条采用路径共用：算出运行中回合跟随提交后工具表所需的新加载名容器。
def adopt_committed_loop_tool_names(
    params: object, *, baseline: Iterable[str], committed: Iterable[str],
) -> set[str] | list[str] | None:
    loaded = getattr(params, "loaded_tool_names", None)
    if not isinstance(loaded, (set, list)):
        return None
    order = committed_loop_tool_order(params, baseline=baseline, committed=committed)
    if order is None:
        return None
    state = getattr(params, "live_archive_state", None)
    if isinstance(state, dict) and "loaded_tool_order" in state:
        state["loaded_tool_order"] = order
    return type(loaded)(order)


# LLM: 只读结构化归档：本回合调用过的工具名，加上本回合经 tool_search/凭据/能力包信封加载、尚未调用的名字；不看正文、
#   无副作用。Compact 提交选择的保护、接受门前的预演与运行中回合的采用共用这一口径，三处对“本回合持有”判断一致。
# 函数用途: 列出本回合合法持有的工具名，避免 Compact 删掉刚搜到、搜索结果仍在上下文里的工具。
def turn_held_tool_names(records: Iterable[object]) -> tuple[str, ...]:
    rows = [record for record in records if isinstance(record, dict)]
    return ordered_tool_names([*archived_tool_names(rows), *ordered_carried_loaded_tool_names(rows)])


# LLM: 仅在Compact CAS边界提交：已暴露表不变，只追加准入计量过的待并入名；保留基线后并发进入原生表的成员及完整
#   新近性历史，不能凭空新增工具。
# 函数用途: 计算压缩提交后的线程 metadata 与活跃 loaded_tool_names 字段更新。
def compact_discovered_tools(
    thread: object,
    active_loaded_tool_names: tuple[str, ...] | None,
    *, baseline_loaded_tool_names: tuple[str, ...] | None = None,
) -> dict[str, object]:
    if active_loaded_tool_names is None:
        return {}
    metadata = dict(getattr(thread, "metadata", {}) or {})
    loaded = getattr(thread, "loaded_tool_names", ()) or ()
    history = normalized_loaded_tools([*metadata.get("discovered_tool_history", ()), *loaded])
    selected = normalized_loaded_tools(active_loaded_tool_names)
    if not set(selected) <= set(history):
        raise ValueError("active selection must not invent discovered tools")
    metadata["discovered_tool_history"] = list(history)
    baseline = set(loaded if baseline_loaded_tool_names is None else baseline_loaded_tool_names)
    concurrent = tuple(name for name in loaded if name not in baseline)
    committed = normalized_loaded_tools([*selected, *concurrent])
    # 已并入原生表的待并入名在同一 CAS 内清除；未并入（容量已满、准入保留原表或摘要期间才记录）的仍待下一边界。
    #   代次 0 的旧版待并入发现在这里一次性写进待并入键（见 _pending_compact_tools）；pins 另有字段，不重复记。
    _exposed, _history, pins, waiting = _pending_compact_tools(thread)
    pending = tuple(name for name in waiting if name not in committed and name not in pins)
    # CAS 调用方按 metadata.update 合并本结果，删键不会落盘；已有的待并入键全部并入后写成空表，从未有过就不新增。
    if pending or PENDING_DISCOVERED_TOOLS_KEY in metadata:
        metadata[PENDING_DISCOVERED_TOOLS_KEY] = list(pending)
    if committed != loaded or metadata.get(_DISCOVERY_EXPOSURE_EPOCH_KEY) is None:
        _advance_discovery_exposure_epoch(metadata)
    return {"metadata": metadata, "loaded_tool_names": committed}
