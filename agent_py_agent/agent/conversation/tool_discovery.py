# LLM: 加载名是线程展示事实，不是权限；只读正式搜索信封或宿主资产库存并原子并入线程，不从正文反推或写Agent全局状态。
# 模块用途: 压缩后恢复同线程工具表，并从当前授权快照提供不改原生定义的参数速查。
from collections.abc import Callable, Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass, replace

from ..settings.reasoning_effort import run_thread_id
from ..tooling.tool_search_state import (
    MAX_SESSION_DISCOVERED_TOOLS,
    ordered_carried_loaded_tool_names,
    ordered_loop_loaded_tool_names,
    ordered_tool_names,
)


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


# LLM: 只读宿主配置开关，不看正文；缺配置按关闭处理。打开后发现的新工具只进线程发现史，不在本缓存段改原生工具表。
# 函数用途: 判断本次发现是否钉住原生工具表（agent_config.yaml 的 tool_discovery_cache_pin_enabled）。
def discovery_cache_pinned(agent: object) -> bool:
    return getattr(getattr(agent, "config", None), "tool_discovery_cache_pin_enabled", False) is True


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


# LLM: 仅消费正式搜索信封和宿主schema_reload事实；盲调补表的持久写仍在原结果IR归档之后，失败语义不变。
# 函数用途: 在原post-archive边界持久记录搜索或自动补表，不让辅助写入提前阻断工具结果。
def persist_discovered_tools(agent: object, params: object, record: dict[str, object]) -> None:
    names = ordered_carried_loaded_tool_names([record])
    reload = record.get("schema_reload")
    if isinstance(reload, dict) and (reload.get("schema_auto_activated_for_next_turn") is True
                                     or reload.get("schema_inline_only") is True):
        schema = reload.get("loaded_micro_schema")
        if isinstance(schema, dict) and schema.get("name") == record.get("tool"):
            names = ordered_tool_names([*names, schema["name"]])
    record_session_discovered_tools(agent, names, params=params, native=not discovery_cache_pinned(agent))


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
# 函数用途: 前台回合预载写回线程，并返回钉住时本轮须暂不进原生工具表的名字（未钉住或未写入线程时为空）。
def persist_turn_preloaded_tools(agent: object, params: object, names: Iterable[str]) -> frozenset[str]:
    from ..runtime_context import current_subagent_run_id

    attrs = getattr(params, "task_attributes", None) or {}
    scope = str(getattr(params, "context_scope", "default") or "").strip().lower()
    if scope in {"task_local", "isolated", "control_plane"} or attrs.get("agent_thread_id") or current_subagent_run_id(agent):
        return frozenset()
    fresh = set(names) - thread_loaded_tools(agent, params)
    if not fresh:
        return frozenset()
    pinned = discovery_cache_pinned(agent)
    recorded = record_session_discovered_tools(agent, sorted(fresh), params=params, native=not pinned)
    return frozenset(fresh) if pinned and recorded else frozenset()


# LLM: 仅从正式原生消息抽取assistant/tool_use名；普通正文、用户块与工具结果不成为使用信号，无副作用。
# 函数用途: 在CAS锁外冻结近期实际使用顺序，避免锁内扫描原始消息。
def recent_used_tool_names_from_messages(messages: Iterable[object]) -> tuple[str, ...]:
    from .native_history import iter_provider_history_messages_from_rows

    recent = []
    for message in iter_provider_history_messages_from_rows(messages):
        content = message.get("content")
        if message.get("role") == "assistant" and isinstance(content, list):
            recent.extend(block.get("name") for block in content if block.get("type") == "tool_use")
    return refresh_discovery_recency((), recent)


# LLM: 只在 Compact 提交前于锁外冻结；超出量按提交前工具表计量，权重与上下文计量同一 schema 估算，不含授权。
#   同步保留冻结时的原始请求大小、恢复目标与校准事实，供锁内按演变后的原始增量直接前向核验是否装入目标。
# 类用途: 携带一次 Compact 提交的容量事实，让锁内选择在投影超出恢复目标时按 schema 体积收缩已发现工具。
@dataclass(frozen=True)
class CompactToolBudget:
    over_target_tokens: int
    tool_schema_tokens: Mapping[str, int]
    baseline_loaded_tool_names: tuple[str, ...]
    retained_used_tool_names: frozenset[str] = frozenset()
    baseline_raw_tokens: int | None = None
    target_tokens: int = 0
    calibration: object | None = None


# LLM: CAS内纯计算；默认容量沿唯一32项常量，显式小限额和基线后重搜保护不变；pins须已发现，不扩权。
#   保护集合=pins、基线后重搜与锁外冻结的保留窗口/本回合在用名（须在发现史内），先于数量截断、再于体积收缩生效。
#   budget 为 None 或提交后投影装得下恢复目标时结果与按数量选择逐项相同；超出时只删未钉住、保留窗口未用的项，
#   且先拒不受保护的基线外重入名，仍超出才动基线。
# 函数用途: 压缩时保持会话内已发现工具的wire顺序，按明确限额或容量超出才收缩。
def active_tools_for_compact(
    thread: object, *, recent_used_tool_names: tuple[str, ...] = (),
    baseline_discovery_revisions: dict[str, int] | None = None,
    max_active_discovered: int = MAX_SESSION_DISCOVERED_TOOLS,
    budget: CompactToolBudget | None = None,
    retained_used_tool_names: frozenset[str] = frozenset(),
) -> tuple[str, ...]:
    from ..tooling.tool_search_state import (
        fit_active_loaded_tool_names,
        resolve_active_loaded_tool_names,
    )

    loaded = normalized_loaded_tools(getattr(thread, "loaded_tool_names", ()))
    metadata = dict(getattr(thread, "metadata", {}) or {})
    history = normalized_loaded_tools([*metadata.get("discovered_tool_history", ()), *loaded])
    revisions = discovery_revisions(thread)
    fresh = () if baseline_discovery_revisions is None else tuple(
        name for name in history if revisions.get(name, 0) > baseline_discovery_revisions.get(name, 0))
    pins = tuple(name for name in normalized_loaded_tools([
        *normalized_loaded_tools(metadata.get("pinned_tool_names", ())), *fresh,
    ]) if name in history)
    used = frozenset(retained_used_tool_names) | (frozenset() if budget is None else budget.retained_used_tool_names)
    protected = (*pins, *(name for name in history if name in used and name not in pins))
    selected = resolve_active_loaded_tool_names([*loaded, *history], recent_used_tool_names=recent_used_tool_names,
                                                pinned_tool_names=protected, max_active_discovered=max_active_discovered)
    if budget is None:
        return selected
    weights, baseline = budget.tool_schema_tokens, set(budget.baseline_loaded_tool_names)
    # 计量用的是提交前工具表；按数量选择新并入或移出的名字先折算进提交后投影。
    added_raw = sum(weights.get(name, 0) for name in selected if name not in baseline)
    removed_raw = sum(weights.get(name, 0) for name in baseline if name not in selected)
    if (type(budget.baseline_raw_tokens) is int and budget.baseline_raw_tokens >= 0
            and type(budget.target_tokens) is int and budget.target_tokens > 0):
        from .compact_calibration import calibrated_raw_tokens_fit_budget

        evolving_raw = max(0, budget.baseline_raw_tokens + added_raw - removed_raw)
        target = budget.target_tokens
        calibration = budget.calibration
        if calibrated_raw_tokens_fit_budget(evolving_raw, target_tokens=target, calibration=calibration):
            return selected
        return fit_active_loaded_tool_names(
            selected, discovered_names=[*loaded, *history], recent_used_tool_names=recent_used_tool_names,
            protected_tool_names={*pins, *used}, tool_schema_tokens=weights,
            over_target_tokens=0,
            baseline_loaded_tool_names=budget.baseline_loaded_tool_names,
            raw_tokens=evolving_raw,
            fits_raw_tokens=lambda raw: calibrated_raw_tokens_fit_budget(
                raw, target_tokens=target, calibration=calibration,
            ),
        )
    over = budget.over_target_tokens + added_raw - removed_raw
    if over <= 0:
        return selected
    return fit_active_loaded_tool_names(
        selected, discovered_names=[*loaded, *history], recent_used_tool_names=recent_used_tool_names,
        protected_tool_names={*pins, *used}, tool_schema_tokens=weights,
        over_target_tokens=over, baseline_loaded_tool_names=budget.baseline_loaded_tool_names,
    )


# LLM: 调用方在CAS前调用；锁外冻结消息使用序列和发现版本，返回的selector锁内只读最新线程，无I/O。
#   传入 agent 与提交后投影时，仅当投影超出恢复目标或按数量选择会并入新名，才在锁外按当前注册表估算 schema 权重。
#   带校准事实时，同步冻结预选前的原始请求估算、恢复目标与校准参数，供锁内逐点前向评估而不在非单调区间误判。
# 函数用途: 给普通和live Compact共用并发基线及容量事实，不把锁外准备散落到提交函数。
def compact_tool_selector(
    thread: object, messages: Iterable[object], *, agent: object = None, projected_tokens: int | None = None,
    target_tokens: int = 0, retained_used_tool_names: Iterable[str] = (),
    calibration: object | None = None, raw_projected_tokens: int | None = None,
) -> Callable[[object], tuple[str, ...]]:
    from functools import partial

    recent = recent_used_tool_names_from_messages(messages)
    revisions = discovery_revisions(thread)
    # 使用证据在锁外冻结一次，无论是否建预算都随 selector 进 CAS，与锁内最新 pins/重搜合并后先于数量截断保护。
    used = frozenset(ordered_tool_names(list(retained_used_tool_names)))
    budget = None
    if agent is not None and type(projected_tokens) is int and type(target_tokens) is int and target_tokens > 0:
        loaded = normalized_loaded_tools(getattr(thread, "loaded_tool_names", ()))
        selected = active_tools_for_compact(thread, recent_used_tool_names=recent, baseline_discovery_revisions=revisions,
                                            retained_used_tool_names=used)
        metadata = dict(getattr(thread, "metadata", {}) or {})
        names = normalized_loaded_tools([*loaded, *metadata.get("discovered_tool_history", ())])
        if names and (projected_tokens > target_tokens or not set(selected) <= set(loaded)):
            from .compact_calibration import raw_over_target_tokens

            over_target = raw_over_target_tokens(
                projected_tokens=projected_tokens, target_tokens=target_tokens,
                calibration=calibration, raw_projected_tokens=raw_projected_tokens,
            )
            baseline_raw = (
                raw_projected_tokens if (type(raw_projected_tokens) is int and raw_projected_tokens >= 0)
                else (projected_tokens if calibration is None and projected_tokens >= 0 else None)
            )
            budget = CompactToolBudget(
                over_target,
                tool_schema_tokens(agent, names),
                loaded,
                used,
                baseline_raw_tokens=baseline_raw,
                target_tokens=target_tokens,
                calibration=calibration,
            )
    return partial(active_tools_for_compact, recent_used_tool_names=recent, baseline_discovery_revisions=revisions,
                   budget=budget, retained_used_tool_names=used)


# LLM: 锁外只读预演：与提交时同一个 selector、同一份 schema 权重（compact_tool_selector 冻结的预算），不写线程。
#   没有预算（投影装得下且不并入新名）时为 0；净值不小于 0，重入名只会被拒、不会让接受门比今天更严。
# 函数用途: 返回一次 Compact 提交的有序工具选择从提交前工具表净去掉的 schema 权重，供接受门与容量诊断扣除。
def compact_tool_trim_tokens(thread: object, selector: Callable[[object], tuple[str, ...]]) -> int:
    budget = getattr(selector, "keywords", {}).get("budget")
    if not isinstance(budget, CompactToolBudget):
        return 0
    selected, baseline = frozenset(selector(thread)), frozenset(budget.baseline_loaded_tool_names)
    weights = budget.tool_schema_tokens
    removed = sum(weights.get(name, 0) for name in baseline if name not in selected)
    added = sum(weights.get(name, 0) for name in selected if name not in baseline)
    return max(0, removed - added)


# LLM: 与上下文计量同一口径（tool_model_specs_to_anthropic_tools + estimate_tokens）逐个估算；只读当前注册表快照，
#   未注册或不可见的名字没有权重（容量收缩不会删它），不授予或撤销任何工具权限。
# 函数用途: 返回各工具原生 schema 的 token 估算，供 Compact 提交时按体积收缩已发现工具。
def tool_schema_tokens(agent: object, names: Iterable[str]) -> dict[str, int]:
    from ..backends.tool_schema import tool_model_specs_to_anthropic_tools
    from ..memory_archive import estimate_tokens

    factory = getattr(getattr(agent, "tools", None), "runtime_snapshot", None)
    snapshot = factory() if callable(factory) else None
    runtime = getattr(snapshot, "runtime", None)
    if not callable(runtime):
        return {}
    weights = {}
    for name in ordered_tool_names(list(names)):
        found = runtime(name)
        spec = getattr(found, "model_spec", None)
        if spec is not None:
            weights[name] = estimate_tokens(tool_model_specs_to_anthropic_tools([spec]))
    return weights


# LLM: 只读结构化归档记录的工具名（与活动回合缓存分叉同一读法），不看正文；无副作用。
# 函数用途: 列出当前活动回合已调用过的工具名，供 Compact 容量收缩把它们当保留窗口在用而不删。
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


# LLM: 仅在Compact CAS边界收缩；保留基线后新发现的成员及完整新近性历史，不能凭空新增工具。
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
    return {"metadata": metadata, "loaded_tool_names": normalized_loaded_tools([*selected, *concurrent])}
