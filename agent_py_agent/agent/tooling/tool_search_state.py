# LLM: 工具发现状态只从结构化搜索/凭据工具结果恢复；主、子、Gateway与Compact共用，不导入执行编排层或改变授权。
#   发现历史按首次发现顺序只增不减；Compact 默认保留32项，与会话展示容量一致，显式小上限仍有效。
# 模块用途: 找回本线程累计工具名称，并在凭据回执后展示 web_fetch，避免恢复时丢工具或工具表来回抖动。

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence

# 单会话活跃保留的已发现工具名称数量上限
MAX_SESSION_DISCOVERED_TOOLS_COUNT = 32
MAX_SESSION_DISCOVERED_TOOLS = MAX_SESSION_DISCOVERED_TOOLS_COUNT


# LLM: 新序列保留首次发现顺序；仅旧 set 输入用稳定排序兜底，不伪称能从集合恢复发现时间。
# 函数用途: 去掉无效名和重复名，得到不可变有序名称序列。
def ordered_tool_names(value: object) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple, set, frozenset)):
        return ()
    names = [item.strip() for item in value if isinstance(item, str) and item.strip()]
    return tuple(dict.fromkeys(sorted(names) if isinstance(value, (set, frozenset)) else names))


# LLM: 只读循环有序状态及原快照；已从loaded集合移除的名字不会被历史恢复，缺序列时才稳定排序旧set。
# 函数用途: 在冻结循环参数的原可变状态中读取发现顺序，旧set只作确定性兜底。
def ordered_loop_loaded_tool_names(params: object) -> tuple[str, ...]:
    current = ordered_tool_names(getattr(params, "loaded_tool_names", ()))
    state = getattr(params, "live_archive_state", {})
    order = ordered_tool_names(state.get("loaded_tool_order", ())) if isinstance(state, dict) else ()
    snapshot = getattr(params, "tool_runtime_snapshot", None)
    seed = ordered_tool_names(getattr(snapshot, "loaded_tool_names", ()))
    return tuple(name for name in ordered_tool_names([*order, *seed, *current]) if name in current)


# LLM: 带轮号记录按原顺序累计，无轮号只读精确尾项；纯展示事实不改变工具权限或写线程。
# 函数用途: 恢复去重但不排序的真实工具发现序列。
def ordered_carried_loaded_tool_names(records: list[dict[str, object]]) -> tuple[str, ...]:
    rounded = [record for record in records if _carried_tool_round(record) is not None]
    selected = rounded if rounded else records[-1:]
    return ordered_tool_names([name for record in selected for name in _ordered_carried_names(record)])


# LLM: 保留旧循环依赖的 set 读口；需要前缀顺序的新调用方使用 ordered_carried_loaded_tool_names。
# 函数用途: 兼容读取本线程累计加载名集合，不写账或改变授权。
def pending_carried_loaded_tool_names(records: list[dict[str, object]]) -> set[str]:
    return set(ordered_carried_loaded_tool_names(records))


# LLM: 轮号只取归档的结构化tool_round，不从正文或位置推导；无效值保持未知，无副作用。
# 函数用途: 统一新旧归档的工具轮读取。
def _carried_tool_round(record: dict[str, object]) -> int | None:
    try:
        value = int(record.get("tool_round"))
    except (TypeError, ValueError):
        return None
    return max(0, value)


# LLM: 只读 typed 搜索/凭据信封，保留显式加载顺序；不从正文推断工具或扩大执行能力。
# 函数用途: 从单个正式回执提取有序名字，同一信封先补凭据消费工具web_fetch再保序合并显式发现。
def _ordered_carried_names(record: dict[str, object]) -> tuple[str, ...]:
    envelope = record.get("tool_result_envelope")
    if not isinstance(envelope, dict):
        return ()
    credential = ["web_fetch"] if (
        isinstance(envelope.get("credential"), dict) or isinstance(envelope.get("credential_discovery"), dict)
    ) else []
    search = envelope.get("tool_search")
    names = search.get("loaded_tool_names") if isinstance(search, dict) else None
    package = envelope.get("capability_package_tools")
    package_names = package.get("loaded_tool_names") if isinstance(package, dict) else None
    return ordered_tool_names([*credential, *(names if isinstance(names, list) else []),
                               *(package_names if isinstance(package_names, list) else [])])


def merge_loop_loaded_tool_names(params: object, names: object) -> None:
    """按原循环的 list/set 和有序归档规则追加展示名；只接受当前冻结快照，不授予工具权限。"""
    snapshot = getattr(params, "tool_runtime_snapshot", None)
    allowed = {spec.name for spec in snapshot.specs} if snapshot is not None else set()
    discovered = tuple(name for name in ordered_tool_names(names) if name in allowed)
    existing = tuple(name for name in ordered_loop_loaded_tool_names(params) if name in allowed)
    state = getattr(params, "live_archive_state", None)
    if not isinstance(state, dict):
        state = {}
        params.live_archive_state = state
    ordered = tuple(dict.fromkeys((*existing, *discovered)))
    state["loaded_tool_order"] = ordered
    loaded = getattr(params, "loaded_tool_names", None)
    if isinstance(loaded, list):
        params.loaded_tool_names = list(ordered)
    elif isinstance(loaded, set):
        loaded.intersection_update(allowed)
        loaded.update(discovered)


# LLM: 仅显式边界调用；默认32项不意外回收普通会话的工具前缀；显式限额、pins与新近性优先级保持。
# 函数用途: 按原发现顺序保留活跃工具，只有明确更小上限或超过会话容量才收缩。
def resolve_active_loaded_tool_names(
    discovered_names: Sequence[str], *, recent_used_tool_names: Collection[str] = (),
    pinned_tool_names: Collection[str] = (), max_active_discovered: int = MAX_SESSION_DISCOVERED_TOOLS,
) -> tuple[str, ...]:
    if type(max_active_discovered) is not int or max_active_discovered < 0:
        raise ValueError("max_active_discovered must be a non-negative integer")
    history = ordered_tool_names(discovered_names)
    pins = ordered_tool_names(pinned_tool_names)
    selected = set(pins)
    for name in _retention_priority(discovered_names, recent_used_tool_names):
        if len(selected) >= max_active_discovered:
            break
        selected.add(name)
    return tuple(name for name in ordered_tool_names([*history, *pins]) if name in selected)


# LLM: 与 resolve_active_loaded_tool_names 同一口径：近期实际使用在前，其余按发现新近性；纯计算，可含重复名。
# 函数用途: 给出已发现工具从高到低的保留优先级，供按数量与按容量两种收缩共用同一顺序。
def _retention_priority(discovered_names: Sequence[str], recent_used_tool_names: Collection[str]) -> list[str]:
    history = ordered_tool_names(discovered_names)
    recency = tuple(reversed(ordered_tool_names(list(reversed(discovered_names)))))
    if isinstance(recent_used_tool_names, (set, frozenset)):
        priority = [name for name in reversed(history) if name in recent_used_tool_names]
    else:
        recent = ordered_tool_names(list(reversed(tuple(recent_used_tool_names))))
        priority = [name for name in recent if name in history]
    priority.extend(reversed(recency))
    return priority


# LLM: 仅 Compact 提交边界调用；未超出恢复目标时原样返回（同名同序），超出时按同一优先级从低到高去掉不受保护、
#   有已知schema权重的项，直到装得下或无可删项。不新增名字、不改相对顺序、不改授权，被删名仍留在发现史可重搜。
#   传入提交前基线时分两遍：先只删基线外的重入名，仍超出才动基线，已装得下的基线不为重入名让位；不传保持单遍原行为。
#   提供 raw_tokens 与纯谓词 fits_raw_tokens 时，每次扣减后按演变后的原始总量直接前向核验，支持非单调校准区间。
# 函数用途: 让 Compact 后的工具表按 schema 体积回到恢复目标以内，钉住项与保留窗口在用的工具不删。
def fit_active_loaded_tool_names(
    selected: Sequence[str], *, discovered_names: Sequence[str], recent_used_tool_names: Collection[str] = (),
    protected_tool_names: Collection[str] = (), tool_schema_tokens: Mapping[str, int], over_target_tokens: int,
    baseline_loaded_tool_names: Collection[str] | None = None,
    raw_tokens: int | None = None,
    fits_raw_tokens: Callable[[int], bool] | None = None,
) -> tuple[str, ...]:
    kept = ordered_tool_names(list(selected))
    use_calibrated = fits_raw_tokens is not None
    if use_calibrated and (type(raw_tokens) is not int or raw_tokens < 0):
        raise ValueError("raw_tokens must be a non-negative integer when fits_raw_tokens is provided")
    evolving_raw = raw_tokens if use_calibrated else 0

    def _fits() -> bool:
        return bool(fits_raw_tokens(evolving_raw)) if use_calibrated else over_target_tokens <= 0

    if _fits():
        return kept
    remaining = set(kept)
    order = tuple(reversed(tuple(dict.fromkeys(_retention_priority(discovered_names, recent_used_tool_names)))))
    baseline = None if baseline_loaded_tool_names is None else frozenset(baseline_loaded_tool_names)
    passes = (order,) if baseline is None else (tuple(name for name in order if name not in baseline),
                                                tuple(name for name in order if name in baseline))
    for names in passes:
        if _fits():
            break
        for name in names:
            if _fits():
                break
            weight = tool_schema_tokens.get(name, 0)
            if name in remaining and name not in protected_tool_names and type(weight) is int and weight > 0:
                remaining.discard(name)
                if use_calibrated:
                    evolving_raw = max(0, evolving_raw - weight)
                else:
                    over_target_tokens -= weight
    return tuple(name for name in kept if name in remaining)
