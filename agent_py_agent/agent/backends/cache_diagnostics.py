# LLM: 此模块仅计算出站请求的不可逆摘要；不修改请求，不记录正文/密钥，不声称能观察服务端 KV 缓存。
#   0.3 起改用链式摘要：第 i 条的摘要把第 i−1 条的链值也算进去，所以任意位置被改写都会改变它之后所有检查点的链值；
#   固定间隔检查点按 index 对齐；长度变化缺少同范围末点时明确不可比，不能把未核实的末块说成纯追加。
#   有界进程内LRU仅复用严格结构键对应的行摘要与链步，不改变wire顺序，也不持久化缓存键或正文。
# 模块用途: 区分请求前缀变化并复用未改消息的摘要；相同前缀不等于服务端必命中。
from __future__ import annotations

import hashlib
import json
import math
import sys
import threading
from collections import OrderedDict, deque
from collections.abc import Sequence

from ..common import hot_json

_CACHE_LOCK = threading.Lock()
# 缓存诊断单条消息摘要进程内LRU缓存的最大条目数
_MAX_ROW_CACHE_ENTRIES = 4096
# 缓存诊断单条消息摘要进程内LRU缓存的总字节预算上限
_MAX_ROW_CACHE_BYTES = 4 * 1024 * 1024
# 单条消息结构允许进入缓存诊断行摘要缓存的最大字节数
_MAX_SINGLE_ROW_CACHE_BYTES = 256 * 1024
# 缓存诊断链式步进摘要进程内LRU缓存的最大条目数
_MAX_CHAIN_CACHE_ENTRIES = 8192
_ROW_DIGEST_CACHE: OrderedDict[tuple, tuple[str, int]] = OrderedDict()
# 缓存诊断单条消息摘要进程内LRU缓存当前已占用的总字节数
_ROW_CACHE_BYTES = 0
_CHAIN_STEP_CACHE: OrderedDict[tuple[str, str], str] = OrderedDict()
class _DigestThreadState(threading.local):
    """每线程的摘要观测状态；类属性给出线程首次访问时的初值。"""

    track_key = False
    observed_key = None
    batch = None


_DIGEST_TLS = _DigestThreadState()

# 链式摘要每个检查点之间的消息条数：块越小，定位越准，但保存的检查点越多。
_CHAIN_BLOCK_SIZE_COUNT = 32
# 最多保存多少个检查点（含最后的链值）。512 条盲区来自旧实现“只散列前 512 条消息”，
# 现在按 32 条一块、最多 128 块覆盖 4096 条消息；再长的线程只保留最后 128 块，并在 partial 上说明。
_CHAIN_CHECKPOINT_LIMIT_COUNT = 128
# 覆盖上限（条）= 128 × 32；超过后检查点只保留尾部窗口，定位范围有限（链值仍包含前面所有消息）。
_CHAIN_COVERAGE_LIMIT_COUNT = _CHAIN_BLOCK_SIZE_COUNT * _CHAIN_CHECKPOINT_LIMIT_COUNT
# 会切换服务端缓存分区的选项名（DeepSeek 实测：思考开关与推理强度各自一份缓存，换一个就整段不命中）。
_PARTITION_OPTION_KEYS = {"thinking": "thinking_changed", "reasoning_effort": "reasoning_effort_changed",
                          "reasoning": "reasoning_effort_changed"}
# 单条选项摘要发生变化时用的通用原因码；分区选项走上面的专用码。
_OPTIONS_CHANGED_CODE = "options_changed"
# 工具名算法独立版本化，避免把旧Chat空名摘要的升级误报为工具替换。
_TOOL_NAMES_SCHEMA = "tool_names.v2"

# LLM: 原因码是持久化白名单的单一来源，工具身份变化与全量定义变化分别报出；model_metrics沿本入口同步累计投影。
#   新增/改名必须同步
#   诊断比较与投影，避免两处名单漂移；旧历史码也收下，否则旧记录的原因会被静默丢掉。
# 函数用途: 返回本模块对外报出的全部原因码，供持久化白名单同步（避免两处名单漂移）。
def change_codes() -> tuple[str, ...]:
    # 含 0.0/0.1/0.2 就已报出的历史码（history_prefix_changed / history_shortened / history_appended）：
    #   它们仍可能出现在旧记录里，白名单必须收下，否则累计计数会静默丢掉这些原因。
    #   RF-W5：system_component:<名称> 按固定组件名登记，累计计数与单次诊断共用同一白名单。
    return tuple(sorted({*("endpoint_changed", "model_changed", "system_changed", "tools_changed", "tools_names_changed", _OPTIONS_CHANGED_CODE,
                           "history_prefix_changed", "history_shortened", "history_appended"),
                         *_PARTITION_OPTION_KEYS.values(),
                         *(f"system_component:{name}" for name in SYSTEM_COMPONENT_NAMES)}))


# 函数用途: 返回累计计数允许的键：全部原因码加上逐组件可比分母（S1-6 V2-W10）。
def change_count_codes() -> tuple[str, ...]:
    return (*change_codes(), COMPONENT_COMPARABLE_CALLS_CODE)


# RF-W5：稳定前缀可报告的组件名（固定白名单，最多 8 项）；名字之外不记录任何正文。
#   方法索引由路由器与 Skill 索引合并渲染，计入 dynamic.skill_index，不单列。
SYSTEM_COMPONENT_NAMES = ("system_prompt", "owner_scope", "dynamic.prompt_files", "dynamic.persona",
                          "dynamic.skill_index", "tool_catalog")
# S1-6（V2-W10）：请求面 schema 到公开版本名的固定映射；未知 schema 一律记 unknown。
_SURFACE_VERSIONS = {"request_surface.v1": "v1", "request_surface.v2": "v2", "request_surface.v3": "v3"}
# S1-6（V2-W10）：逐组件摘要不可比的原因码（固定白名单，不带正文）。text_protocol_prompt：本次 prompt 是纯字符串
#   （render_prepared_prompt 的非原生分支）；components_not_provided：调用方没给组件摘要；baseline_unavailable：
#   没有同线程同用途的上一份请求面；baseline_not_v3：上一份请求面不是 v3；not_recorded：旧记录没有这项事实。
COMPONENTS_UNAVAILABLE_REASONS = ("text_protocol_prompt", "components_not_provided", "baseline_unavailable",
                                  "baseline_not_v3", "not_recorded")
# 只有这两个原因由请求面自己记下（调用方给出或缺省）；其余由两份请求面比较时判定。
_SURFACE_UNAVAILABLE_REASONS = ("text_protocol_prompt", "components_not_provided")
# S1-6（V2-W10）：累计计数里的可比分母。单组件变化率 = system_component:<名称> ÷ 本计数（两边都是 v3 的调用次数）。
COMPONENT_COMPARABLE_CALLS_CODE = "system_components_comparable_calls"


# LLM: 缓存miss及不支持的结构仍走原始JSON/SHA256；仅在行缓存跟踪期核对序列化前后与JSON载荷一致，拦截内层ABA改写。
# 函数用途: 为请求片段计算未缓存的原始摘要，供行缓存及其它诊断字段共用。
def _digest(value: object) -> str:
    track = bool(getattr(_DIGEST_TLS, "track_key", False))
    pre = _strict_json_cache_key(value) if track else None
    serialized = hot_json.dumps(value, ensure_ascii=False, compact=True)
    if track:
        post = _strict_json_cache_key(value) if pre is not None else None
        try:
            rendered = _strict_json_cache_key(json.loads(serialized)) if pre is not None and pre == post else None
        except Exception:
            rendered = None
        _DIGEST_TLS.observed_key = pre if pre is not None and pre == post == rendered else None
    return hashlib.sha256(serialized.encode()).hexdigest()


# LLM: 只接受精确内置类型和 hot_json 等价容器；保键序、标量类型和零的符号，累计超单行预算、递归超64层或未知类型立即中止不缓存。
# 函数用途: 读取当前嵌套值生成结构键，捕获原位改写而不序列化或按对象身份猜相同。
def _strict_json_cache_key(value: object, *, _depth: int = 0, _budget: list[int] | None = None) -> tuple | None:
    if _depth > 64:
        return None
    budget = [_MAX_SINGLE_ROW_CACHE_BYTES] if _budget is None else _budget
    budget[0] -= sys.getsizeof(value)
    if budget[0] < 0:
        return None
    if value is None:
        return ("none",)
    if type(value) in (bool, int, str):
        return (type(value).__name__, value)
    if type(value) is float:
        return ("nan",) if math.isnan(value) else ("float", math.copysign(1.0, value), value)
    kind = hot_json.json_value_type(value)
    if kind is dict:
        pairs = []
        for key, item in value.items():
            if type(key) is not str:
                return None
            ck = _strict_json_cache_key(key, _depth=_depth + 1, _budget=budget)
            cv = _strict_json_cache_key(item, _depth=_depth + 1, _budget=budget)
            if ck is None or cv is None:
                return None
            pairs.append((ck, cv))
        return ("dict", tuple(pairs))
    if kind in (list, tuple):
        items = []
        for item in value:
            ci = _strict_json_cache_key(item, _depth=_depth + 1, _budget=budget)
            if ci is None:
                return None
            items.append(ci)
        return ("list", tuple(items))
    return None


# LLM: 仅在miss、锁外估算所保留键的内存；共享标量重复计入是保守上界，不保存第二份序列化正文。
# 函数用途: 估算行键及摘要的占用，供单行和总字节LRU双重限额使用。
def _row_cache_size(key: tuple, digest: str) -> int:
    size, pending = sys.getsizeof(digest), [key]
    while pending:
        item = pending.pop()
        size += sys.getsizeof(item)
        if isinstance(item, tuple):
            pending.extend(item)
    return size


def _store_row_digest_unlocked(key: tuple, digest: str, size: int) -> None:
    global _ROW_CACHE_BYTES
    if not _ROW_DIGEST_CACHE:
        _ROW_CACHE_BYTES = 0
    previous = _ROW_DIGEST_CACHE.pop(key, None)
    if previous is not None:
        _ROW_CACHE_BYTES = max(0, _ROW_CACHE_BYTES - previous[1])
    _ROW_DIGEST_CACHE[key] = (digest, size)
    _ROW_CACHE_BYTES += size
    while _ROW_DIGEST_CACHE and (
        len(_ROW_DIGEST_CACHE) > _MAX_ROW_CACHE_ENTRIES or _ROW_CACHE_BYTES > _MAX_ROW_CACHE_BYTES
    ):
        _ROW_CACHE_BYTES = max(0, _ROW_CACHE_BYTES - _ROW_DIGEST_CACHE.popitem(last=False)[1][1])


def _store_chain_step_unlocked(key: tuple[str, str], chain: str) -> None:
    _CHAIN_STEP_CACHE[key] = chain
    _CHAIN_STEP_CACHE.move_to_end(key)
    while len(_CHAIN_STEP_CACHE) > _MAX_CHAIN_CACHE_ENTRIES:
        _CHAIN_STEP_CACHE.popitem(last=False)


# LLM: 只在锁内更新LRU和字节账；并发重复计算可替换同键，但不能重复计费或遗留超限缓存。
# 函数用途: 保存一条可缓存摘要，按最久未使用顺序同时满足条数和字节上限。
def _remember_row_digest(key: tuple, digest: str, size: int) -> None:
    with _CACHE_LOCK:
        _store_row_digest_unlocked(key, digest, size)


class _RequestDigestBatch:
    """单次请求局部摘要与不变前缀链状态：整次扫描至多批量读一次、有新项时批量写一次。"""

    def __init__(self, pre_keys: list[tuple[object, tuple | None]]) -> None:
        self._pre_keys = pre_keys
        self._cursor = 0
        self.row_hits: dict[tuple, str] = {}
        self.chain_hits: dict[tuple[str, str], str] = {}
        self.pending_rows: list[tuple[tuple, str, int]] = []
        self.pending_chains: list[tuple[tuple[str, str], str]] = []

    def key_for(self, message: object) -> tuple | None:
        if self._cursor < len(self._pre_keys):
            expected, cached_key = self._pre_keys[self._cursor]
            self._cursor += 1
            if expected is message:
                return cached_key
        return _strict_json_cache_key(message)


# LLM: 结构冻结、JSON、SHA256和大小估算均在锁外；仅当序列化载荷与前后结构键一致才入LRU，finally清理TLS防止驻留。
# 函数用途: 为未变化的消息复用摘要，并发原位改写（含内层ABA）或超大行不污染缓存也不滞留TLS。
def _row_digest(message: object) -> str:
    batch: _RequestDigestBatch | None = _DIGEST_TLS.batch
    key = batch.key_for(message) if batch is not None else _strict_json_cache_key(message)
    if key is not None:
        if batch is not None:
            hit = batch.row_hits.get(key)
            if hit is not None:
                return hit
        else:
            with _CACHE_LOCK:
                cached = _ROW_DIGEST_CACHE.get(key)
                if cached is not None:
                    _ROW_DIGEST_CACHE.move_to_end(key)
                    return cached[0]
    _DIGEST_TLS.track_key = key is not None
    _DIGEST_TLS.observed_key = None
    try:
        digest = _digest(message)
        if (
            key is not None
            and getattr(_DIGEST_TLS, "observed_key", None) == key
            and _strict_json_cache_key(message) == key
        ):
            size = _row_cache_size(key, digest)
            if size <= _MAX_SINGLE_ROW_CACHE_BYTES:
                if batch is not None:
                    batch.row_hits[key] = digest
                    batch.pending_rows.append((key, digest, size))
                else:
                    _remember_row_digest(key, digest, size)
        return digest
    finally:
        _DIGEST_TLS.track_key = False
        _DIGEST_TLS.observed_key = None


# LLM: 链步在请求内走局部状态与已命中的不变前缀，不逐条消息争抢全局LRU锁；中间变更仍改变其后全部检查点。
# 函数用途: 复用未变化前缀的链步，保留原“上一链值+NUL+行摘要”字节算法。
def _chain_step_digest(previous_chain: str, row_digest: str) -> str:
    """行结构只核对一次；运输链和正文链共享已计算的严格行摘要。"""
    key = (previous_chain, row_digest)
    batch: _RequestDigestBatch | None = _DIGEST_TLS.batch
    if batch is not None:
        hit = batch.chain_hits.get(key)
        if hit is not None:
            return hit
        chain = hashlib.sha256(f"{previous_chain}\0{row_digest}".encode()).hexdigest()
        batch.chain_hits[key] = chain
        batch.pending_chains.append((key, chain))
        return chain
    with _CACHE_LOCK:
        cached = _CHAIN_STEP_CACHE.get(key)
        if cached is not None:
            _CHAIN_STEP_CACHE.move_to_end(key)
            return cached
    chain = hashlib.sha256(f"{previous_chain}\0{row_digest}".encode()).hexdigest()
    with _CACHE_LOCK:
        _store_chain_step_unlocked(key, chain)
    return chain


def _message_checkpoints(
    rows: list,
    *,
    include_content: bool,
    extra_positions: Sequence[int] = (),
) -> tuple[list[dict], list[dict]]:
    """单遍读取消息，按请求批量预取行摘要与不变前缀链步，逐行局部推进链值。"""
    seed = _digest("request_surface.v2.seed")
    pre_keys: list[tuple[object, tuple | None]] = []
    row_plan: list[tuple[object, tuple | None, object, tuple | None]] = []
    for row in rows:
        wire_key = _strict_json_cache_key(row)
        pre_keys.append((row, wire_key))
        if include_content:
            content_row = _without_message_cache_control(row)
            if content_row is row:
                content_key = wire_key
            else:
                content_key = _strict_json_cache_key(content_row)
                pre_keys.append((content_row, content_key))
        else:
            content_row, content_key = row, wire_key
        row_plan.append((row, wire_key, content_row, content_key))

    batch = _RequestDigestBatch(pre_keys)
    if row_plan:
        with _CACHE_LOCK:
            for _, key in pre_keys:
                if key is not None and key not in batch.row_hits:
                    cached = _ROW_DIGEST_CACHE.get(key)
                    if cached is not None:
                        _ROW_DIGEST_CACHE.move_to_end(key)
                        batch.row_hits[key] = cached[0]
            pref_chain = pref_content_chain = seed
            wire_alive = True
            content_alive = include_content
            for row, wire_key, content_row, content_key in row_plan:
                prev_pref_chain = pref_chain
                wire_digest = batch.row_hits.get(wire_key) if wire_key is not None else None
                if wire_alive and wire_digest is not None:
                    step_key = (pref_chain, wire_digest)
                    next_chain = _CHAIN_STEP_CACHE.get(step_key)
                    if next_chain is not None:
                        _CHAIN_STEP_CACHE.move_to_end(step_key)
                        batch.chain_hits[step_key] = next_chain
                        pref_chain = next_chain
                    else:
                        wire_alive = False
                else:
                    wire_alive = False
                if content_alive:
                    content_digest = (
                        wire_digest
                        if content_row is row
                        else (batch.row_hits.get(content_key) if content_key is not None else None)
                    )
                    if wire_alive and pref_content_chain == prev_pref_chain and content_digest == wire_digest:
                        pref_content_chain = pref_chain
                    elif content_digest is not None:
                        c_step_key = (pref_content_chain, content_digest)
                        next_c_chain = _CHAIN_STEP_CACHE.get(c_step_key)
                        if next_c_chain is not None:
                            _CHAIN_STEP_CACHE.move_to_end(c_step_key)
                            batch.chain_hits[c_step_key] = next_c_chain
                            pref_content_chain = next_c_chain
                        else:
                            content_alive = False
                    else:
                        content_alive = False
                if not wire_alive and not content_alive:
                    break

    chain = content_chain = seed
    checkpoints: deque[dict] = deque(maxlen=_CHAIN_CHECKPOINT_LIMIT_COUNT)
    content_checkpoints: deque[dict] = deque(maxlen=_CHAIN_CHECKPOINT_LIMIT_COUNT)
    extra_set = {p for p in (extra_positions or ()) if type(p) is int and 1 <= p <= len(rows)}
    previous_batch = _DIGEST_TLS.batch
    _DIGEST_TLS.batch = batch
    try:
        for position, (row, _wire_key, content_row, _content_key) in enumerate(row_plan, start=1):
            row_digest = _row_digest(row)
            previous_chain = chain
            chain = _chain_step_digest(chain, row_digest)
            if include_content:
                content_digest = row_digest if content_row is row else _row_digest(content_row)
                content_chain = (
                    chain
                    if content_chain == previous_chain and content_digest == row_digest
                    else _chain_step_digest(content_chain, content_digest)
                )
            if position % _CHAIN_BLOCK_SIZE_COUNT == 0 or position in extra_set or position == len(rows):
                checkpoints.append({"index": position, "chain": chain})
                if include_content:
                    content_checkpoints.append({"index": position, "chain": content_chain})
        if batch.pending_rows or batch.pending_chains:
            with _CACHE_LOCK:
                for key, digest, size in batch.pending_rows:
                    _store_row_digest_unlocked(key, digest, size)
                for step_key, step_chain in batch.pending_chains:
                    _store_chain_step_unlocked(step_key, step_chain)
        return list(checkpoints), list(content_checkpoints)
    finally:
        _DIGEST_TLS.batch = previous_batch


# LLM: OpenAI Responses 会在外层包一层 type=="namespace" 容器，内层才是真实工具列表；
#   解包只读取已知结构，不修改原载荷，普通平铺/Chat/custom 工具保持原样。
# 函数用途: 展开 namespace 工具包装，返回用于计数和名字摘要的有效工具定义列表。
def _iter_effective_tools(tools: object) -> list[dict]:
    if not isinstance(tools, list):
        return []
    effective: list[dict] = []
    for item in tools:
        if not isinstance(item, dict):
            continue
        nested = item.get("tools")
        if item.get("type") == "namespace" and isinstance(nested, list) and nested:
            effective.extend(tool for tool in nested if isinstance(tool, dict))
        else:
            effective.append(item)
    return effective


# LLM: 协议名字提取按顶层name、Chat function.name、custom.name优先；内置工具缺name时以type标记，仅参与不可逆摘要。
# 函数用途: 取得不同供应商工具定义中的真实身份，不解析描述或参数正文。
def _extract_tool_name(tool: object) -> str:
    if not isinstance(tool, dict):
        return ""
    if tool.get("name"):
        return str(tool["name"])
    for key in ("function", "custom"):
        nested = tool.get(key)
        if isinstance(nested, dict) and nested.get("name"):
            return str(nested["name"])
    kind = tool.get("type")
    return f"type:{kind}" if isinstance(kind, str) and kind else ""


# LLM: 只保存固定数量的检查点摘要和组件摘要，链值仍扫描全部消息；工具名兼容三种协议并单独版本化。
#   比较层还会在末块缺证据时置 partial，不能把它读成“整段历史都稳定”；旧 partial 同样保守表示证明不完整。
#   另存工具名清单的摘要与个数：与全量 tools 摘要互补（名字集合变了还是同一集合内容变了），
#   且 run 第一次调用也能留下自己的基线，供事后定位“第一次调用后收窄”。
#   previous_response_id 是每轮都换的增量链锚点（传输事实，不是采样选项），不进 options，否则每次增量续接都误报 options_changed。
# 函数用途: 在真正 HTTP 请求处提取诊断事实，兼容 chat/messages/responses 三种字段形态。
def request_surface(
    payload: dict,
    endpoint: str,
    *,
    extra_checkpoint_positions: Sequence[int] = (),
    system_components: Sequence[tuple[str, str]] = (),
    components_unavailable_reason: str = "",
) -> dict[str, object]:
    messages = payload.get("messages", payload.get("input", []))
    rows = messages if isinstance(messages, list) else [messages]
    system = payload.get("system", payload.get("instructions", []))
    if not system:
        system = [row for row in rows if isinstance(row, dict) and row.get("role") in {"system", "developer"}]
    options = {key: value for key, value in payload.items()
               if key not in {"model", "messages", "input", "system", "instructions", "tools", "stream", "previous_response_id"}}
    # 运输与去运输标记的内容诊断共享逐行摘要；工具正文中的同名业务字段仍原样散列。
    checkpoints, content_checkpoints = _message_checkpoints(
        rows,
        include_content=True,
        extra_positions=extra_checkpoint_positions,
    )
    tools = payload.get("tools", [])
    tool_names = [_extract_tool_name(tool) for tool in _iter_effective_tools(tools)]
    components = _system_component_digests(system_components)
    if components:
        # RF-W5 request_surface.v3：在 v2 全部字段之上加逐组件摘要与去 cache_control 的 system 正文摘要（只有摘要）。
        return {**_request_surface_v2(payload, endpoint, system, options, checkpoints, content_checkpoints,
                                      rows, tools, tool_names),
                "schema": "request_surface.v3", "system_components": components,
                "system_text_digest": _digest(_without_cache_control_blocks(system))}
    surface = _request_surface_v2(payload, endpoint, system, options, checkpoints, content_checkpoints, rows, tools,
                                  tool_names)
    # S1-6（V2-W10）：没有组件摘要时只记一个白名单原因码，比较时据此说明为何逐组件不可比；不改变请求字节。
    surface["components_unavailable_reason"] = (components_unavailable_reason
                                                if components_unavailable_reason in _SURFACE_UNAVAILABLE_REASONS
                                                else "components_not_provided")
    return surface


# 函数用途: 组装 request_surface.v2 字段（原样保留，供 v3 复用）。
def _request_surface_v2(payload, endpoint, system, options, checkpoints, content_checkpoints, rows, tools,
                        tool_names) -> dict[str, object]:
    return {"schema": "request_surface.v2", "endpoint": _digest(endpoint), "model": _digest(payload.get("model")),
            "system": _digest(system), "tools": _digest(tools), "options": _digest(options),
            "tool_count": len(tool_names), "tool_names_digest": _digest(tool_names), "tool_names_schema": _TOOL_NAMES_SCHEMA,
            # 分区选项单独留摘要：只有这几个键会切换服务端缓存分区，混在 options 里看不出是换了分区。
            "partition_options": {key: _digest(options.get(key)) for key in sorted(_PARTITION_OPTION_KEYS) if key in options},
            "chain_checkpoints": checkpoints, "message_count": len(rows),
            "content_chain_schema": "message_cache_control_excluded.v1",
            "content_chain_checkpoints": content_checkpoints,
            "partial": len(rows) > _CHAIN_COVERAGE_LIMIT_COUNT}


# 函数用途: 只保留白名单组件名与 16 位十六进制摘要，最多 8 项；其它输入一律丢弃。
def _system_component_digests(components) -> dict[str, str]:
    allowed = set(SYSTEM_COMPONENT_NAMES)
    result: dict[str, str] = {}
    for item in components or ():
        if not (isinstance(item, (tuple, list)) and len(item) == 2):
            continue
        name, digest = item
        if (name in allowed and isinstance(digest, str) and len(digest) == 16
                and not set(digest) - set("0123456789abcdef") and len(result) < 8):
            result[name] = digest
    return result


# 函数用途: 复制 system 块并去掉运输层 cache_control 标记，让"只挪了缓存断点"与正文变化分开。
def _without_cache_control_blocks(system):
    if isinstance(system, list):
        return [_without_cache_control_blocks(item) for item in system]
    if isinstance(system, dict):
        return {key: _without_cache_control_blocks(value) for key, value in system.items() if key != "cache_control"}
    return system


def _without_message_cache_control(row):
    """仅复制携带运输缓存标记的消息块，正文内同名字段属于业务数据，原样保留。"""
    if not isinstance(row, dict) or not isinstance(row.get("content"), list):
        return row
    blocks = row["content"]
    if not any(isinstance(block, dict) and "cache_control" in block for block in blocks):
        return row
    return {**row, "content": [{key: value for key, value in block.items() if key != "cache_control"}
                               if isinstance(block, dict) else block for block in blocks]}


# LLM: 检查点只能证明“该检查点及之前”的链值整体未变。窗口滚动会裁掉最前面的检查点，所以比较必须按
#   检查点自己的 index 对齐，不能按列表位置 zip（否则 4096→4097 的只追加会被误报成块 32 的改写）。
#   共享前缀只能报到“第一个不同检查点之前的那个相同检查点”为止：检查点不同只能定位到块，
#   不能证明块内更早的消息也相同，报多了就是虚报。
# 函数用途: 返回 (第一个链值不同的共同检查点序号, 它之前最后一个相同检查点的序号)。
def _divergence_point(previous: list, current: list) -> tuple[int | None, int]:
    old = {row.get("index"): row.get("chain") for row in previous
           if isinstance(row, dict) and isinstance(row.get("index"), int)}
    new = {row.get("index"): row.get("chain") for row in current
           if isinstance(row, dict) and isinstance(row.get("index"), int)}
    shared = 0
    for index in sorted(old.keys() & new.keys()):
        if old[index] != new[index]:
            return index, shared
        shared = index
    return None, shared


# LLM: 同 schema 也不保证长度变化后的末块可比；只有共同检查点已证明整段较短历史相同，才能报纯追加/截短。
#   已观察到的不同链值仍可证明改写；否则保留已证明前缀并返回不可比，不重算正文、不扩大快照。
# 函数用途: 返回历史原因、变化检查点、已证明前缀与可比标志，避免漏比末块却断言纯追加。
def _history_changes(previous: dict, current: dict) -> tuple[list[str], int | None, int, bool]:
    divergent, shared = _divergence_point(previous.get("chain_checkpoints") or [],
                                          current.get("chain_checkpoints") or [])
    if divergent is not None:
        return ["history_prefix_changed"], divergent, shared, True
    if shared < min(previous.get("message_count", 0), current.get("message_count", 0)):
        return [], None, shared, False
    if current.get("message_count", 0) < previous.get("message_count", 0):
        return ["history_shortened"], None, shared, True
    if current.get("message_count", 0) > previous.get("message_count", 0):
        return ["history_appended"], None, shared, True
    return [], None, shared, True


# LLM: 工具名字只在同算法版本间比较；旧空名算法不可比，不能把升级误报为换工具，完整tools摘要仍独立比较。
#   变化是客户端可证实事实，不是缓存失效的因果证明；首次调用没有可比的 previous，但仍附上本次自己的
#   工具名清单摘要与个数（current_tool_*），供事后对比“第一次调用后收窄”；裁剪窗口外不伪造比较基线。
#   选项变化分成“会切换缓存分区的”与“其它”两类：thinking_changed / reasoning_effort_changed 说明整段前缀不再共享缓存，
#   其它选项仍只报 options_changed。历史变化用链式检查点定位：不同就报 history_prefix_changed 并带上第一个不同的块，
#   共享前缀只报到它之前的相同检查点（不虚报）。基线 schema 与本次不同（旧 v1 快照没有链式检查点）时历史不可比：
#   不报 history_*，用 comparable=False 说明无法比较。相同 schema 但较短末块未被共同检查点核实时也如此，
#   partial=True 表示历史证明不完整；组件/选项仍独立比较，不因历史不可比而隐去已证实的变化。
# 函数用途: 给诊断账本写简明原因码，不触发 Compact、重试或删历史。
def compare_request_surfaces(previous: dict, current: dict) -> dict[str, object]:
    # 本次调用自己的工具面基线：第一次调用也带上，事后可对比“第一次 vs 第二次”的工具名清单是否收窄。
    tool_count = current.get("tool_count")
    current_tools = {
        "current_tool_count": tool_count if type(tool_count) is int and tool_count >= 0 else 0,
        "current_tool_names_digest": str(current.get("tool_names_digest") or ""),
        "tool_names_comparable": bool(previous) and previous.get("tool_names_schema") == current.get("tool_names_schema") == _TOOL_NAMES_SCHEMA,
    }
    if not previous:
        return {"baseline_available": False, "changes": [], "server_cache_state": "unknown", **current_tools,
                **_system_component_facts({}, current)}
    # RF-W5：v3 只在 v2 之上加组件摘要，v2/v3 互相按 v2 字段可比；组件差异只在两边都是 v3 时给出。
    comparable = _surface_base_schema(previous) == _surface_base_schema(current)
    component_facts = _system_component_facts(previous, current)
    changes = [key + "_changed" for key in ("endpoint", "model", "system", "tools") if previous.get(key) != current.get(key)]
    if current_tools["tool_names_comparable"] and previous.get("tool_names_digest") != current.get("tool_names_digest"):
        changes.append("tools_names_changed")
    if comparable:
        changes.extend(_option_changes(previous, current))
        history, divergent, shared, comparable = _history_changes(previous, current)
    else:
        # 旧 v1 基线没有分区选项信息，只比较两边都有的整体 options；历史不可比，什么都不报。
        history, divergent, shared = [], None, 0
        if previous.get("options") != current.get("options"):
            changes.append(_OPTIONS_CHANGED_CODE)
    changes.extend(history)
    content_facts = {}
    if previous.get("content_chain_schema") == current.get("content_chain_schema") == "message_cache_control_excluded.v1":
        content_facts = {"content_prefix_comparable": False, "content_prefix_changed": None,
                         "content_shared_message_prefix": 0, "cache_control_only_prefix_changed": False}
        if _valid_content_checkpoints(previous) and _valid_content_checkpoints(current):
            old_content = {**previous, "chain_checkpoints": previous["content_chain_checkpoints"]}
            new_content = {**current, "chain_checkpoints": current["content_chain_checkpoints"]}
            content_changes, _, content_shared, content_comparable = _history_changes(old_content, new_content)
            content_facts = {
                "content_prefix_comparable": content_comparable,
                "content_prefix_changed": "history_prefix_changed" in content_changes if content_comparable else None,
                "content_shared_message_prefix": content_shared,
                "cache_control_only_prefix_changed": ("history_prefix_changed" in history and content_comparable
                                                       and "history_prefix_changed" not in content_changes),
            }
    return {"baseline_available": True, "comparable": comparable, "changes": changes,
            "shared_message_prefix": shared, "changed_block_index": divergent,
            "partial": bool(previous.get("partial") or current.get("partial") or not comparable),
            "server_cache_state": "unknown", **current_tools, **content_facts, **component_facts}


def _surface_base_schema(surface: dict) -> object:
    schema = surface.get("schema")
    return "request_surface.v2" if schema == "request_surface.v3" else schema


# LLM: S1-6（V2-W10）：逐次诊断一律带本次请求面版本与逐组件可比位；不可比时给白名单原因码（先看本次，再看基线），
#   只读 schema 与已记原因，不读正文。可比时才列组件差异，单组件变化率的分母就是可比调用。
# 函数用途: 两边都是 v3 时列出摘要不同（或只在一边出现）的组件名，并标出 system 变化是否只是缓存标记移动。
def _system_component_facts(previous: dict, current: dict) -> dict[str, object]:
    old, new = previous.get("system_components"), current.get("system_components")
    version = {"request_surface_version": _SURFACE_VERSIONS.get(current.get("schema"), "unknown")}
    reason = ""
    if current.get("schema") != "request_surface.v3" or not isinstance(new, dict):
        recorded = current.get("components_unavailable_reason")
        reason = recorded if recorded in _SURFACE_UNAVAILABLE_REASONS else "not_recorded"
    elif not previous:
        reason = "baseline_unavailable"
    elif previous.get("schema") != "request_surface.v3" or not isinstance(old, dict):
        reason = "baseline_not_v3"
    if reason:
        return {**version, "system_components_comparable": False, "components_unavailable_reason": reason}
    names = sorted(name for name in set(old) | set(new) if old.get(name) != new.get(name))
    return {**version, "system_components_comparable": True, "system_component_changes": names,
            "cache_control_only_system_changed": (previous.get("system") != current.get("system")
                                                  and previous.get("system_text_digest") == current.get("system_text_digest"))}


def _valid_content_checkpoints(surface: dict) -> bool:
    """缺失或破损的可选正文链不能破坏原运输诊断，也不能凭schema标签声称可比。"""
    rows, count = surface.get("content_chain_checkpoints"), surface.get("message_count")
    if type(count) is not int or count < 0 or not isinstance(rows, list) or len(rows) > _CHAIN_CHECKPOINT_LIMIT_COUNT:
        return False
    last = 0
    for row in rows:
        if (not isinstance(row, dict) or type(row.get("index")) is not int
                or not last < row["index"] <= count or not isinstance(row.get("chain"), str)
                or not _public_digest(row["chain"])):
            return False
        last = row["index"]
    return last == count


# LLM: 只按 payload 的结构化键比较，不解析正文；reasoning 与 reasoning_effort 是同一档位的两个键名，
#   用“键名集合 + 有效档位摘要”的签名比较，换写法与真换档位都只报一次（否则会重复计数）；
#   其余选项合并成 options_changed。
# 函数用途: 分出“换缓存分区”的选项变化与其它选项变化。
def _option_changes(previous: dict, current: dict) -> list[str]:
    old, new = previous.get("partition_options") or {}, current.get("partition_options") or {}
    changes = []
    if old.get("thinking") != new.get("thinking"):
        changes.append("thinking_changed")
    if _reasoning_signature(old) != _reasoning_signature(new):
        changes.append("reasoning_effort_changed")
    if previous.get("options") != current.get("options") and not changes:
        changes.append(_OPTIONS_CHANGED_CODE)
    return changes


# LLM: 签名 = 键名集合 + 有效档位摘要：reasoning=high 换成 reasoning_effort=high 是一次变化（换写法），
#   不能报两条，也不能因为 options 整体摘要不同而落进 options_changed 兜底；两个键都在时以规范键为准。
# 函数用途: 取一个请求的推理档位签名，供一次比较。
def _reasoning_signature(options: dict) -> tuple[tuple[str, ...], object]:
    keys = tuple(sorted(key for key in ("reasoning", "reasoning_effort") if key in options))
    return keys, _reasoning_digest(options)


# LLM: reasoning_effort 是规范键，reasoning 是旧别名；两个都在时以规范键为准，都缺时按“没有档位”处理。
# 函数用途: 取一个请求的推理档位摘要（归一化别名后的有效值）。
def _reasoning_digest(options: dict) -> object:
    if "reasoning_effort" in options:
        return options["reasoning_effort"]
    return options.get("reasoning")


# LLM: 公开投影只收本模块自己算出的 64 位小写十六进制摘要；其它形状按“无”处理，不猜测、不回显原文。
# 函数用途: 校验一个摘要字段是不是可安全保存的 SHA256 文本。
def _public_digest(value: object) -> str:
    text = str(value or "")
    if len(text) == 64 and all(char in "0123456789abcdef" for char in text):
        return text
    return ""


# LLM: 诊断只保留已定义原因、数字、合法摘要及工具名字可比标志，不允许正文、URL或密钥进入持久投影。
#   缺 block 键的旧记录按“没有定位信息”给 None，不猜测块号，也不让旧格式读失败；
#   comparable=False 表示版本不兼容或缺同范围末点、历史无法确定分类（旧记录缺该键按可比较读）；partial 保留证明不完整。
#   current_tool_* 是本次调用自己的工具名清单摘要与个数（不可逆摘要），第一次调用也有，供事后核对收窄。
# 函数用途: 把最近一次请求比较写成可安全保存的诊断快照，重启后仍能解释最近缓存读数。
def public_cache_diagnostic(value: object) -> dict[str, object]:
    if not isinstance(value, dict) or not isinstance(value.get("baseline_available"), bool):
        return {}
    allowed = set(change_codes())
    changes = value.get("changes")
    count = value.get("shared_message_prefix")
    block = value.get("changed_block_index")
    tool_count = value.get("current_tool_count")
    content_facts = {}
    if type(value.get("content_prefix_comparable")) is bool:
        comparable = value["content_prefix_comparable"]
        changed = (value.get("content_prefix_changed")
                   if comparable and type(value.get("content_prefix_changed")) is bool else None)
        content_facts = {
            "content_prefix_comparable": comparable,
            "content_prefix_changed": changed,
            "content_shared_message_prefix": max(0, value["content_shared_message_prefix"])
            if type(value.get("content_shared_message_prefix")) is int else 0,
            "cache_control_only_prefix_changed": (value.get("cache_control_only_prefix_changed") is True
                and comparable and changed is False and isinstance(changes, list)
                and "history_prefix_changed" in changes),
        }
    return {
        "baseline_available": value["baseline_available"],
        "comparable": value.get("comparable") is not False,
        "changes": [item for item in changes if isinstance(item, str) and item in allowed][:8] if isinstance(changes, list) else [],
        "shared_message_prefix": max(0, count) if type(count) is int else 0,
        "changed_block_index": block if type(block) is int and block > 0 else None,
        "current_tool_count": max(0, tool_count) if type(tool_count) is int else 0,
        "current_tool_names_digest": _public_digest(value.get("current_tool_names_digest")),
        "tool_names_comparable": value.get("tool_names_comparable") is True,
        "partial": value.get("partial") is True,
        "server_cache_state": "unknown",
        **content_facts,
        **_public_component_facts(value),
    }


# LLM: S1-6（V2-W10）：公开诊断保留请求面版本、逐组件可比位与命名变化（白名单组件名），仍不含正文或摘要原值。
#   旧记录缺这几项时版本给 None、可比位给 False、原因给 not_recorded，不猜测旧调用是否可比。
# 函数用途: 清洗逐次诊断的组件可比事实，供事后用可比调用作分母计算单组件变化率。
def _public_component_facts(value: dict) -> dict[str, object]:
    version = value.get("request_surface_version")
    facts: dict[str, object] = {
        "request_surface_version": version if version in {*_SURFACE_VERSIONS.values(), "unknown"} else None,
        "system_components_comparable": value.get("system_components_comparable") is True,
    }
    if facts["system_components_comparable"]:
        names = value.get("system_component_changes")
        facts["system_component_changes"] = sorted(
            {name for name in names if name in SYSTEM_COMPONENT_NAMES}) if isinstance(names, list) else []
    else:
        reason = value.get("components_unavailable_reason")
        facts["components_unavailable_reason"] = reason if reason in COMPONENTS_UNAVAILABLE_REASONS else "not_recorded"
    return facts
