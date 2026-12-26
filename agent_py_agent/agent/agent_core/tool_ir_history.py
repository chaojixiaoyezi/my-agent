
# LLM: typed IR是唯一历史；有界投影LRU冻结全部真实字段并保prior引用身份，不消费guidance；applied前置且调用/推理不拆对。
# 模块用途: 保存工具与模型历史；回合桩仅用于模型视图及同源出站指纹，canonical保持原件。
from __future__ import annotations

"""原生 tool_use 协议下的 IR 历史维护（Step 2 接线层）。

这一层把工具循环运行时已经产出的「调用 payload + 执行结果」翻译进 Step 1 的结构化
IR（``AssistantTurn`` / ``ToolResult`` / ``UserTurn`` / ``CompactionSummary``），追加到
``params.tool_ir_history`` 上，再由 ``AnthropicMessageAdapter`` 翻成厂商原生
``messages``。它与现有 ``tool_context: list[str]``
文本链路**共存**（灰度双轨）——只有 ``native_tool_use_active(agent)`` 为真时才写 IR，
text 协议路径一字不动。

历史项序列（与 ``message_adapter.HistoryItem`` 对齐）：

    AssistantTurn(text=该轮模型文本, tool_calls=[ToolCall, ...])
    ToolResult, ToolResult, ...        # 紧随其后、与上面调用一一配对的回执
    UserTurn(text=运行中补充输入, input_ids=原插话身份)  # 留在到达时的准确时间位置
    CompactionSummary(text=续接摘要)    # thread/live 摘要最多一条；carried handoff 独立保留

实现要点：
- 每个工具调用先 ``_ensure_assistant_turn`` 拿到/新建「本轮」的 AssistantTurn，把
  ``ToolCall.from_payload`` 追加进它的 ``tool_calls``；再把对应 ``ToolResult`` 追加到
  历史尾。assistant 文本取该轮 ``ModelResponse.text``（首个调用时落定）。
- 「同一轮」用 ``tool_rounds`` 标定：同轮的多个工具调用共享一条 AssistantTurn（对齐
  Anthropic「一条 assistant 消息里多个 tool_use」）。轮号变化即新开一条 AssistantTurn。
- ``ToolResult`` 是 ``frozen`` 不可变值；工具对按计划中的调用位置、回执位置和原调用身份
  整对摘除。旧裸 ID 接口只选择窗口内唯一的完整对。
- ``UserTurn`` 不属于工具结果窗口，工具 compact 不得删除；需要缩短时由上层 active-turn/thread
  compact 处理。
- ``RuntimeFactsTurn`` 是宿主状态快照，不是真实用户输入；完整摘要覆盖的旧工具前缀回收时，可一并
  删除其中旧快照，但每个来源最新一份和保留工具尾部的快照不动。普通无摘要整理不能删除快照。
- ``CompactionSummary`` 不属于第二条 compact 路线；thread/live summary 是同一 IR 历史里旧工具
  往返的 replacement item，每次压缩原位替换；带稳定 schema marker 的 carried handoff 是另一条
  当前 turn 交接事实，不能被 replacement 连带删除。

为什么 content 用「结构化结果的精简文本」而不是原始 ``output`` 全文：tool_result 的
``content`` 仍是字符串，必须既保留模型可读的结果，又不把几十 KB 正文塞回 messages。
这里复用与 text 链路同源的 ``render_tool_result_for_live_prompt``（外置时只留摘要+恢复
锚点，内联时保留有界正文），保证 IR 与文本两轨的「给模型看到的结果」口径一致。
"""

import hashlib
import json
import math
import sys
import threading
from collections import Counter, OrderedDict
from collections.abc import Sequence
from copy import deepcopy
from dataclasses import dataclass, field, fields, is_dataclass
from operator import attrgetter
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from ..backends.cache_diagnostics import _CHAIN_BLOCK_SIZE_COUNT, _strict_json_cache_key
from ..backends.message_adapter import (
    AnthropicMessageAdapter,
    _as_tool_results,
    _assistant_message,
    is_applied_compact_summary,
)
from ..backends.response_completion import has_reasoning_content, without_tool_blocks
from ..backends.tool_ir import (
    AssistantTurn,
    CompactionSummary,
    RuntimeFactsTurn,
    UserTurn,
)
from ..common.fast_dataclass import fast_frozen, fast_replace, slot_setter
from ..common.hot_json import DetachedRows, json_value_type, read_only_json
from ..common.mapping_types import is_structured_mapping
from ..conversation.compact_remote import provider_compaction_content
from ..conversation.compact_summary_view import AppliedCompactContext
from ..conversation.history_seed import seed_provider_history_messages, seed_text_messages
from ..prompting_parts.cache_layout import CacheStructuredPrompt, prompt_cache_layout
from ..prompting_parts.runtime_injection import (
    is_runtime_injection_source,
    runtime_injection_clear_text,
)
from ..tooling.runtime_contracts import (
    AppliedToolApproval,
    ToolCall,
    ToolContentBlock,
    ToolOperation,
    ToolResult,
    ToolResultRef,
)
from .model.context_estimate_cache import ContextEstimateMemo, estimate_memo_for
from .runtime.conversation_state import conversation_runtime_state_section

if TYPE_CHECKING:
    from ._runtime_params import ToolLoopExecuteParams
    from .runtime.loop_models import RuntimeLoopParams

_PROJECTION_LOCK = threading.Lock()
# 工具IR历史消息投影进程内LRU缓存的最大条目数
_MAX_PROJECTION_CACHE_ENTRIES = 64
# 工具IR历史消息投影进程内LRU缓存的总字节预算上限
_MAX_PROJECTION_CACHE_BYTES = 2 * 1024 * 1024
# 单条工具IR历史消息投影允许进入缓存的最大字节数
_MAX_SINGLE_PROJECTION_BYTES = 256 * 1024
_PROJECTION_CACHE: OrderedDict[tuple, Any] = OrderedDict()
_PROJECTION_CACHE_SIZES: dict[tuple, int] = {}
# 工具IR历史消息投影进程内LRU缓存当前已占用的总字节数
_PROJECTION_CACHE_BYTES = 0
_PROJECTION_TLS = threading.local()
_PRIOR_MAPPING_TAG = object()


# LLM: 借用prior占位类型与普通消息字典/元组严格区分，避免缓存解码误判真实消息内容。
# 类用途: 标记缓存投影中借用外部prior_messages的下标槽位。
class _BorrowedPriorSlot(int):
    pass


@fast_frozen
@dataclass(frozen=True, slots=True)
class _ProjectionEntry:
    key: tuple
    prior_key_digest: int
    prior_ids: tuple[int, ...]
    prior_snapshots: tuple[Any, ...]
    ir_snapshots: tuple[Any, ...]
    ir_key_digests: tuple[int, ...]
    ext_ir_keys: dict[int, tuple]
    item_end_offsets: tuple[int, ...]
    canonical_messages: tuple[Any, ...]
    send_messages: tuple[Any, ...]
    tool_use_ids: frozenset[str]
    result_ids: frozenset[str]
    unmatched_use_ids: frozenset[str]
    dropped_result_ids: frozenset[str]
    entry_bytes: int = field(init=False)

    def __post_init__(self):
        _set_entry_bytes(self, _projection_entry_bytes(self.key, self))


_set_entry_bytes = slot_setter(_ProjectionEntry, "entry_bytes")


def _same_strict_value(a: object, b: object) -> bool:
    ta = type(a)
    if ta is not type(b):
        return False
    if a is b and ta not in (dict, list, tuple):
        return True
    if a is None or ta in (str, int, bool):
        return a == b
    if ta is float:
        if math.isnan(a):
            return math.isnan(b)
        return a == b and math.copysign(1.0, a) == math.copysign(1.0, b)
    if ta is dict:
        if len(a) != len(b):
            return False
        it_b = iter(b)
        for ka in a:
            kb = next(it_b)
            if type(ka) is not str or type(kb) is not str or ka != kb:
                return False
            if not _same_strict_value(a[ka], b[kb]):
                return False
        return True
    if ta in (list, tuple):
        if len(a) != len(b):
            return False
        for va, vb in zip(a, b):
            if not _same_strict_value(va, vb):
                return False
        return True
    return False


def _clone_prior_value(value: object, *, _depth: int = 0) -> object:
    if _depth > 64:
        return value
    tv = json_value_type(value)
    if tv is dict:
        return {k: _clone_prior_value(v, _depth=_depth + 1) for k, v in value.items()}
    if tv is list:
        return [_clone_prior_value(v, _depth=_depth + 1) for v in value]
    if tv is tuple:
        return tuple(_clone_prior_value(v, _depth=_depth + 1) for v in value)
    if is_structured_mapping(value):
        return (
            _PRIOR_MAPPING_TAG,
            tuple((_clone_prior_value(k, _depth=_depth + 1), _clone_prior_value(v, _depth=_depth + 1)) for k, v in value.items()),
        )
    return value


def _same_prior_value(live: object, snap: object) -> bool:
    tl = json_value_type(live)
    if type(snap) is tuple and len(snap) == 2 and snap[0] is _PRIOR_MAPPING_TAG:
        if tl is dict or not is_structured_mapping(live):
            return False
        pairs = snap[1]
        if len(live) != len(pairs):
            return False
        for (ka, va), (kb, vb) in zip(live.items(), pairs):
            if not _same_prior_value(ka, kb) or not _same_prior_value(va, vb):
                return False
        return True
    if tl is dict:
        if json_value_type(snap) is not dict or len(live) != len(snap):
            return False
        it_s = iter(snap)
        for ka in live:
            kb = next(it_s)
            if type(ka) is not type(kb) or ka != kb or not _same_prior_value(live[ka], snap[kb]):
                return False
        return True
    if tl in (list, tuple):
        if json_value_type(snap) is not tl or len(live) != len(snap):
            return False
        for va, vb in zip(live, snap):
            if not _same_prior_value(va, vb):
                return False
        return True
    return _same_strict_value(live, snap)


def _same_prior_list(prior_list: list, entry: _ProjectionEntry) -> bool:
    if len(prior_list) != len(entry.prior_ids):
        return False
    for item, pid, snap in zip(prior_list, entry.prior_ids, entry.prior_snapshots):
        if id(item) != pid or not _same_prior_value(item, snap):
            return False
    return True


def _same_tool_operation(a: ToolOperation | None, b: ToolOperation | None) -> bool:
    if a is None or b is None:
        return a is b
    if type(a) is not ToolOperation or type(b) is not ToolOperation:
        return False
    return (
        a.operation_id == b.operation_id
        and a.idempotency_key == b.idempotency_key
        and a.args_hash == b.args_hash
        and a.status == b.status
        and a.handler_executed is b.handler_executed
        and a.effect_outcome == b.effect_outcome
        and a.effect_source_ref == b.effect_source_ref
        and a.attempt_count == b.attempt_count
        and a.result_ref == b.result_ref
        and a.created_at == b.created_at
        and a.updated_at == b.updated_at
        and a.replayed is b.replayed
    )


def _same_tool_call(a: object, b: object) -> bool:
    if type(a) is not ToolCall or type(b) is not ToolCall:
        return False
    return (
        a.call_id == b.call_id
        and a.tool_name == b.tool_name
        and a.source_protocol == b.source_protocol
        and a.schema_hash == b.schema_hash
        and a.run_id == b.run_id
        and a.turn_id == b.turn_id
        and a.attempt_id == b.attempt_id
        and a.required_action_id == b.required_action_id
        and a.operation_id == b.operation_id
        and a.idempotency_key == b.idempotency_key
        and _same_strict_value(a.arguments, b.arguments)
        and _same_strict_value(a.input_migration, b.input_migration)
    )


def _same_tool_result(a: object, b: object) -> bool:
    if type(a) is not ToolResult or type(b) is not ToolResult:
        return False
    if not (
        a.call_id == b.call_id
        and a.tool_name == b.tool_name
        and a.status == b.status
        and a.error_code == b.error_code
        and a.error_category == b.error_category
        and a.retryable is b.retryable
        and a.recommended_action == b.recommended_action
        and a.recovery_hint == b.recovery_hint
        and a.handler_executed is b.handler_executed
        and a.failure_stage == b.failure_stage
        and a.duration_ms == b.duration_ms
        and a.effect_outcome == b.effect_outcome
        and a.effect_source_ref == b.effect_source_ref
        and a.output_trust == b.output_trust
        and a.output_redaction == b.output_redaction
        and a.applied_approval == b.applied_approval
        and _same_tool_operation(a.operation, b.operation)
        and len(a.refs) == len(b.refs)
        and len(a.content_blocks) == len(b.content_blocks)
    ):
        return False
    for ra, rb in zip(a.refs, b.refs):
        if type(ra) is not ToolResultRef or type(rb) is not ToolResultRef or ra != rb:
            return False
    for ba, bb in zip(a.content_blocks, b.content_blocks):
        if (
            type(ba) is not ToolContentBlock
            or type(bb) is not ToolContentBlock
            or ba.type != bb.type
            or ba.text != bb.text
            or ba.ref != bb.ref
            or ba.mime_type != bb.mime_type
            or not _same_strict_value(ba.data, bb.data)
        ):
            return False
    return _same_strict_value(a.metadata, b.metadata)


def _is_fast_ir_snapshot_type(item: object) -> bool:
    cls = type(item)
    if cls in (AssistantTurn, _MarkedAssistantTurn, ToolResult, UserTurn, RuntimeFactsTurn, CompactionSummary):
        return True
    return cls in (list, tuple) and bool(item) and all(type(x) is ToolResult for x in item)


def _same_ir_item(item: object, snap: object, expected_key: tuple | None) -> bool:
    cls = type(item)
    if cls is not type(snap):
        return False
    if cls is AssistantTurn or cls is _MarkedAssistantTurn:
        if cls is _MarkedAssistantTurn and item._tool_round != snap._tool_round:
            return False
        if item.text != snap.text or len(item.tool_calls) != len(snap.tool_calls):
            return False
        for ca, cb in zip(item.tool_calls, snap.tool_calls):
            if not _same_tool_call(ca, cb):
                return False
        return _same_strict_value(item.content_blocks, snap.content_blocks)
    if cls is ToolResult:
        return _same_tool_result(item, snap)
    if cls is UserTurn:
        return item.text == snap.text and item.input_ids == snap.input_ids and _same_strict_value(item.media, snap.media)
    if cls is RuntimeFactsTurn:
        return item.text == snap.text and item.source == snap.source and _same_strict_value(item.media, snap.media)
    if cls is CompactionSummary:
        return (
            item.text == snap.text
            and item.source == snap.source
            and item.provider_compaction == snap.provider_compaction
        )
    if cls in (list, tuple) and snap and all(type(x) is ToolResult for x in snap):
        return len(item) == len(snap) and all(_same_tool_result(a, b) for a, b in zip(item, snap))
    return expected_key is not None and _freeze_projection_value(item) == expected_key


def _same_ir_seq(items: Sequence[Any], snaps: Sequence[Any], ext_keys: dict[int, tuple], start_idx: int = 0) -> bool:
    if len(items) != len(snaps):
        return False
    for offset, (item, snap) in enumerate(zip(items, snaps)):
        if not _same_ir_item(item, snap, ext_keys.get(start_idx + offset)):
            return False
    return True


def _is_isolatable_ir_value(value: object, *, _depth: int = 0) -> bool:
    if _depth > 64:
        return False
    tv = type(value)
    if value is None or tv in (bool, int, float, str):
        return True
    if tv is dict:
        return all(
            _is_isolatable_ir_value(k, _depth=_depth + 1) and _is_isolatable_ir_value(v, _depth=_depth + 1)
            for k, v in value.items()
        )
    if tv in (list, tuple):
        return all(_is_isolatable_ir_value(v, _depth=_depth + 1) for v in value)
    if is_dataclass(value) and not isinstance(value, type):
        if type(tv).__hash__ is None:
            return False
        readers = _PROJECTION_FIELD_READERS.get(id(tv))
        if readers is None:
            return False
        return all(_is_isolatable_ir_value(read(value), _depth=_depth + 1) for _, read in readers)
    return False


def _collect_prior_tool_ids(prior_list: Sequence[dict[str, Any]]) -> tuple[set[str], set[str]]:
    use_ids: set[str] = set()
    res_ids: set[str] = set()
    for message in prior_list:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "tool_use":
                cid = str(block.get("id", "") or "")
                if cid:
                    use_ids.add(cid)
            elif kind == "tool_result":
                cid = str(block.get("tool_use_id", "") or "")
                if cid:
                    res_ids.add(cid)
    return use_ids, res_ids


def _collect_ir_tool_ids(items: Sequence[Any]) -> tuple[set[str], set[str]]:
    use_ids: set[str] = set()
    res_ids: set[str] = set()
    for item in items:
        if isinstance(item, AssistantTurn):
            for call in item.tool_calls:
                if isinstance(call, ToolCall) and call.call_id:
                    use_ids.add(call.call_id)
            continue
        if isinstance(item, ToolResult):
            if item.call_id:
                res_ids.add(item.call_id)
            continue
        results = _as_tool_results(item)
        if results is not None:
            for result in results:
                if result.call_id:
                    res_ids.add(result.call_id)
    return use_ids, res_ids


def _swept_base_message_count(
    items: Sequence[Any],
    prior_list: Sequence[dict[str, Any]],
    all_use_ids: frozenset[str],
    unmatched_use_ids: frozenset[str],
) -> int:
    count = 0
    for item in items:
        if is_applied_compact_summary(item) and (item.provider_compaction or str(item.text or "").strip()):
            count += 1
    for message in prior_list:
        content = message.get("content")
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        if not blocks:
            count += 1
        else:
            kept = [
                b for b in blocks
                if not (b.get("type") == "tool_result" and str(b.get("tool_use_id", "") or "") not in all_use_ids)
            ]
            if kept:
                count += 1
        if message.get("role") == "assistant" and blocks:
            if any(
                b.get("type") == "tool_use" and str(b.get("id", "") or "") in unmatched_use_ids
                for b in blocks
            ):
                count += 1
    return count


def _compute_item_end_offsets(
    items: Sequence[Any],
    start_offset: int,
    all_use_ids: frozenset[str],
    unmatched_use_ids: frozenset[str],
    expected_end_offset: int,
) -> tuple[int, ...]:
    if not items:
        return ()
    offsets: list[int] = []
    offset = start_offset
    pending_matched = False
    n = len(items)
    for idx, item in enumerate(items):
        if is_applied_compact_summary(item):
            offsets.append(-1)
            continue
        results = _as_tool_results(item)
        if results is not None:
            if any(r.call_id in all_use_ids for r in results):
                pending_matched = True
            if idx + 1 < n and _as_tool_results(items[idx + 1]) is not None:
                offsets.append(-1)
            else:
                if pending_matched:
                    offset += 1
                pending_matched = False
                offsets.append(offset)
            continue
        if isinstance(item, CompactionSummary):
            if item.provider_compaction or str(item.text or "").strip():
                offset += 1
            offsets.append(offset)
        elif isinstance(item, (RuntimeFactsTurn, UserTurn)):
            if str(item.text or "").strip() or item.media:
                offset += 1
            offsets.append(offset)
        elif isinstance(item, AssistantTurn):
            if _assistant_message(item) is not None:
                offset += 1
                if any(isinstance(c, ToolCall) and c.call_id in unmatched_use_ids for c in item.tool_calls):
                    offset += 1
            offsets.append(offset)
        else:
            offsets.append(offset)
    if offset != expected_end_offset:
        return (*((-1,) * (n - 1)), expected_end_offset)
    return tuple(offsets)


# LLM: 冻结实际dataclass字段而非过时伪字段；包含UserTurn媒体及canonical结果所有渲染来源，未知值或累计超单条预算不缓存。
#   MappingProxyType按Mapping读取且保键序，标量沿严格JSON键保bool/数值类型、NaN及负零；递归有界。
# 函数用途: 将IR、历史和嵌套参数转成严格结构键，不序列化、不消费状态或复制prior。
def _freeze_projection_value(value: object, *, _depth: int = 0, _budget: list[int] | None = None) -> tuple | None:
    if _depth > 64:
        return None
    budget = [_MAX_SINGLE_PROJECTION_BYTES] if _budget is None else _budget
    if value is None or type(value) in (bool, int, float, str):
        return _strict_json_cache_key(value, _budget=budget)
    budget[0] -= sys.getsizeof(value)
    if budget[0] < 0:
        return None
    if is_dataclass(value) and not isinstance(value, type):
        cls = type(value)
        readers = _PROJECTION_FIELD_READERS.get(id(cls))
        if readers is None:
            values = [(item.name, getattr(value, item.name)) for item in fields(value)]
        else:
            values = [(name, read(value)) for name, read in readers]
        if isinstance(value, AssistantTurn):
            values.append(("round_index", getattr(value, "round_index", getattr(value, "_tool_round", None))))
        frozen = _freeze_projection_value(dict(values), _depth=_depth + 1, _budget=budget)
        return None if frozen is None else (cls.__module__, cls.__qualname__, frozen)
    if is_structured_mapping(value):
        pairs = []
        for key, item in value.items():
            ck = _freeze_projection_value(key, _depth=_depth + 1, _budget=budget)
            cv = _freeze_projection_value(item, _depth=_depth + 1, _budget=budget)
            if ck is None or cv is None:
                return None
            pairs.append((ck, cv))
        return ("map", tuple(pairs))
    if isinstance(value, (list, tuple)):
        items = []
        for item in value:
            ci = _freeze_projection_value(item, _depth=_depth + 1, _budget=budget)
            if ci is None:
                return None
            items.append(ci)
        return ("seq", tuple(items))
    return None


# LLM: 值键捕获原位改写；额外prior对象身份只守copy_prior=False借用合同，不能以身份代替值核对。
# 函数用途: 同时核对真实IR、旧消息内容和借用引用，不能冻结时回到原投影而不猜相同。
def _projection_cache_key(history: list, prior_list: list) -> tuple | None:
    frozen = _freeze_projection_value((history, prior_list))
    return None if frozen is None else (frozen, tuple(id(item) for item in prior_list))


# LLM: 锁外估算投影键与派生消息的保留字节，供单条上限和总字节LRU双重淘汰使用。
# 函数用途: 计量缓存键与消息树的内存占用，避免长文本历史驻留进程缓存。
def _projection_entry_bytes(key: object, messages: object) -> int:
    total, seen, pending = 0, set(), [key, messages]
    while pending:
        item = pending.pop()
        obj_id = id(item)
        if obj_id in seen:
            continue
        seen.add(obj_id)
        total += sys.getsizeof(item)
        if isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, (list, tuple, set, frozenset)):
            pending.extend(item)
        elif isinstance(item, _ProjectionEntry):
            pending.extend((
                item.key,
                item.prior_snapshots,
                item.ir_snapshots,
                item.ir_key_digests,
                item.ext_ir_keys,
                item.item_end_offsets,
                item.canonical_messages,
                item.send_messages,
                item.tool_use_ids,
                item.result_ids,
                item.unmatched_use_ids,
                item.dropped_result_ids,
            ))
        elif is_dataclass(item) and not isinstance(item, type):
            readers = _PROJECTION_FIELD_READERS.get(id(type(item)))
            if readers is not None:
                pending.extend(read(item) for _, read in readers)
    return total


# LLM: 锁内写入或原地升级单条投影缓存并按64项与2MiB双预算淘汰旧项，不触碰外部状态。
# 函数用途: 原子登记一条已验证的投影缓存（尾部扩展时替换原前缀项）并在超预算时按FIFO淘汰。
def _store_projection_cache_entry(entry: _ProjectionEntry, *, replace_key: tuple | None = None) -> None:
    global _PROJECTION_CACHE_BYTES
    key, entry_bytes = entry.key, entry.entry_bytes
    with _PROJECTION_LOCK:
        if not _PROJECTION_CACHE:
            _PROJECTION_CACHE_SIZES.clear()
            _PROJECTION_CACHE_BYTES = 0
        if replace_key is not None and replace_key != key and replace_key in _PROJECTION_CACHE:
            _PROJECTION_CACHE.pop(replace_key, None)
            _PROJECTION_CACHE_BYTES = max(0, _PROJECTION_CACHE_BYTES - _PROJECTION_CACHE_SIZES.pop(replace_key, 0))
        prev_bytes = _PROJECTION_CACHE_SIZES.pop(key, 0) if _PROJECTION_CACHE.pop(key, None) is not None else 0
        _PROJECTION_CACHE_BYTES = max(0, _PROJECTION_CACHE_BYTES - prev_bytes)
        _PROJECTION_CACHE[key] = entry
        _PROJECTION_CACHE_SIZES[key] = entry_bytes
        _PROJECTION_CACHE_BYTES += entry_bytes
        while _PROJECTION_CACHE and (
            len(_PROJECTION_CACHE) > _MAX_PROJECTION_CACHE_ENTRIES
            or _PROJECTION_CACHE_BYTES > _MAX_PROJECTION_CACHE_BYTES
        ):
            old_key, _ = _PROJECTION_CACHE.popitem(last=False)
            _PROJECTION_CACHE_BYTES = max(0, _PROJECTION_CACHE_BYTES - _PROJECTION_CACHE_SIZES.pop(old_key, 0))


def _common_ir_prefix_len(history: list, entry: _ProjectionEntry) -> int:
    limit = min(len(history), len(entry.ir_snapshots))
    idx = 0
    snaps = entry.ir_snapshots
    ext_keys = entry.ext_ir_keys
    for item in history:
        if idx >= limit or not _same_ir_item(item, snaps[idx], ext_keys.get(idx)):
            break
        idx += 1
    return idx


def _find_best_prefix_entry(
    history: list, prior_list: list, memo_entry: _ProjectionEntry | None,
) -> tuple[_ProjectionEntry | None, int]:
    if memo_entry is not None and _same_prior_list(prior_list, memo_entry):
        common = _common_ir_prefix_len(history, memo_entry)
        if common == len(history) == len(memo_entry.ir_snapshots):
            return memo_entry, common
        if common > 0 or (prior_list and not memo_entry.ir_snapshots):
            return memo_entry, common

    with _PROJECTION_LOCK:
        candidates = list(_PROJECTION_CACHE.values())
    best_entry: _ProjectionEntry | None = None
    best_common = -1
    for candidate in reversed(candidates):
        if not isinstance(candidate, _ProjectionEntry):
            continue
        if len(candidate.prior_ids) != len(prior_list):
            continue
        if prior_list and id(prior_list[0]) != candidate.prior_ids[0]:
            continue
        if history and candidate.ir_snapshots:
            if not _same_ir_item(history[0], candidate.ir_snapshots[0], candidate.ext_ir_keys.get(0)):
                continue
        if not _same_prior_list(prior_list, candidate):
            continue
        common = _common_ir_prefix_len(history, candidate)
        if common == len(history) == len(candidate.ir_snapshots):
            with _PROJECTION_LOCK:
                if candidate.key in _PROJECTION_CACHE:
                    _PROJECTION_CACHE.move_to_end(candidate.key)
            return candidate, common
        if (common > 0 or (prior_list and not candidate.ir_snapshots)) and common > best_common:
            best_entry = candidate
            best_common = common
            if common == len(candidate.ir_snapshots):
                break
    return best_entry, max(0, best_common)


def _build_full_projection_entry(
    history: list, prior_list: list,
) -> tuple[_ProjectionEntry | None, list[Any], bool]:
    from ..backends import message_adapter

    # 700 的 512/1024 条历史单条未超限、合计却超限；整条目冻结成功才复制。
    budget = [_MAX_SINGLE_PROJECTION_BYTES]
    prior_digests: list[int] = []
    for item in prior_list:
        if not isinstance(item, dict) or (pk := _freeze_projection_value(item, _budget=budget)) is None:
            return None, message_adapter.project_native_history_messages(history, prior_list, copy_prior=False), False
        prior_digests.append(hash(pk))
    ir_digests_list: list[int] = []
    ext_ir_keys: dict[int, tuple] = {}
    for idx, item in enumerate(history):
        if not _is_isolatable_ir_value(item) or (ik := _freeze_projection_value(item, _budget=budget)) is None:
            return None, message_adapter.project_native_history_messages(history, prior_list, copy_prior=False), False
        ir_digests_list.append(hash(ik))
        if not _is_fast_ir_snapshot_type(item):
            ext_ir_keys[idx] = ik

    prior_key_digest = hash(tuple(prior_digests))
    prior_ids = tuple(id(item) for item in prior_list)
    prior_snapshots = tuple(read_only_json(_clone_prior_value(item)) for item in prior_list)
    ir_key_digests = tuple(ir_digests_list)
    full_key = (prior_key_digest, ir_key_digests, prior_ids)
    _PROJECTION_TLS.observed_key = full_key

    snapshot = deepcopy(history) if history else []
    if not _same_ir_seq(snapshot, history, ext_ir_keys):
        _PROJECTION_TLS.observed_key = None
        return None, message_adapter.project_native_history_messages(history, prior_list, copy_prior=False), False

    messages = message_adapter.project_native_history_messages(snapshot, prior_list, copy_prior=False)
    prior_unchanged = all(
        id(item) == pid and _same_prior_value(item, psnap)
        for item, pid, psnap in zip(prior_list, prior_ids, prior_snapshots)
    )
    ir_unchanged = _same_ir_seq(history, snapshot, ext_ir_keys)
    _PROJECTION_TLS.post_key = full_key if (prior_unchanged and ir_unchanged) else None
    if _PROJECTION_TLS.post_key != full_key:
        return None, messages, False

    prior_index_by_id = {id(item): index for index, item in enumerate(prior_list)}
    if any(id(item) not in prior_index_by_id and _strict_json_cache_key(item) is None for item in messages):
        return None, messages, False

    canonical_messages = tuple(
        _BorrowedPriorSlot(prior_index_by_id[id(item)]) if id(item) in prior_index_by_id else read_only_json(item)
        for item in messages
    )
    prior_use, prior_res = _collect_prior_tool_ids(prior_list)
    ir_use, ir_res = _collect_ir_tool_ids(snapshot)
    all_use = frozenset(prior_use | ir_use)
    all_res = frozenset(prior_res | ir_res)
    unmatched_use = all_use - all_res
    dropped_res = all_res - all_use
    base_count = _swept_base_message_count(snapshot, prior_list, all_use, unmatched_use)
    offsets = _compute_item_end_offsets(snapshot, base_count, all_use, unmatched_use, len(canonical_messages))
    entry = _ProjectionEntry(
        key=full_key,
        prior_key_digest=prior_key_digest,
        prior_ids=prior_ids,
        prior_snapshots=prior_snapshots,
        ir_snapshots=tuple(snapshot),
        ir_key_digests=ir_key_digests,
        ext_ir_keys=read_only_json(ext_ir_keys),
        item_end_offsets=offsets,
        canonical_messages=canonical_messages,
        send_messages=(),
        tool_use_ids=all_use,
        result_ids=all_res,
        unmatched_use_ids=unmatched_use,
        dropped_result_ids=dropped_res,
    )
    return entry, list(canonical_messages), True


def _extend_projection_entry(
    base_entry: _ProjectionEntry, split_idx: int, history: list, prior_list: list,
) -> tuple[_ProjectionEntry | None, list[Any], bool]:
    from ..backends import message_adapter

    if split_idx == len(history):
        split_idx -= 1
    if split_idx <= 0:
        return _build_full_projection_entry(history, prior_list)
    if any(is_applied_compact_summary(item) for item in history[split_idx:]) or any(
        is_applied_compact_summary(item) for item in base_entry.ir_snapshots[split_idx:]
    ):
        return _build_full_projection_entry(history, prior_list)
    if _as_tool_results(history[split_idx]) is not None:
        while split_idx > 0 and _as_tool_results(history[split_idx - 1]) is not None:
            split_idx -= 1
        if split_idx > 0 and isinstance(history[split_idx - 1], AssistantTurn):
            split_idx -= 1
    while split_idx > 0 and split_idx < len(base_entry.ir_snapshots) and base_entry.item_end_offsets[split_idx - 1] < 0:
        split_idx -= 1
    if split_idx <= 0:
        return _build_full_projection_entry(history, prior_list)

    budget = [_MAX_SINGLE_PROJECTION_BYTES]
    if split_idx == len(base_entry.ir_snapshots):
        # 完整追加会保留原投影；替换尾部时不能把已换下的旧片段也计进去。
        budget[0] -= base_entry.entry_bytes
        msg_offset = len(base_entry.canonical_messages)
        prefix_use_ids = base_entry.tool_use_ids
        prefix_res_ids = base_entry.result_ids
        prefix_unmatched_use = base_entry.unmatched_use_ids
        prefix_dropped_res = base_entry.dropped_result_ids
    else:
        msg_offset = base_entry.item_end_offsets[split_idx - 1]
        removed_use, removed_res = _collect_ir_tool_ids(base_entry.ir_snapshots[split_idx:])
        if removed_use or removed_res:
            return _build_full_projection_entry(history, prior_list)
        prefix_use_ids = base_entry.tool_use_ids
        prefix_res_ids = base_entry.result_ids
        prefix_unmatched_use = base_entry.unmatched_use_ids
        prefix_dropped_res = base_entry.dropped_result_ids

    tail = history[split_idx:]
    tail_digests_list: list[int] = []
    tail_ext_keys: dict[int, tuple] = {}
    for offset, item in enumerate(tail):
        if not _is_isolatable_ir_value(item) or (tk := _freeze_projection_value(item, _budget=budget)) is None:
            return None, message_adapter.project_native_history_messages(history, prior_list, copy_prior=False), False
        tail_digests_list.append(hash(tk))
        if not _is_fast_ir_snapshot_type(item):
            tail_ext_keys[split_idx + offset] = tk
    pre_tail_digests = tuple(tail_digests_list)

    tail_snapshot = deepcopy(tail)
    if not _same_ir_seq(tail_snapshot, tail, tail_ext_keys, start_idx=split_idx):
        return None, message_adapter.project_native_history_messages(history, prior_list, copy_prior=False), False

    tail_use, tail_res = _collect_ir_tool_ids(tail_snapshot)
    if (
        (tail_res & prefix_unmatched_use)
        or (tail_use & prefix_dropped_res)
        or ((tail_res - tail_use) & prefix_use_ids)
        or ((tail_use - tail_res) & prefix_res_ids)
    ):
        return _build_full_projection_entry(history, prior_list)

    new_ir_digests = base_entry.ir_key_digests[:split_idx] + pre_tail_digests
    new_ext_keys = (
        {k: v for k, v in base_entry.ext_ir_keys.items() if k < split_idx}
        if base_entry.ext_ir_keys
        else {}
    )
    if tail_ext_keys:
        new_ext_keys.update(tail_ext_keys)
    full_key = (base_entry.prior_key_digest, new_ir_digests, base_entry.prior_ids)
    _PROJECTION_TLS.observed_key = full_key

    tail_messages = message_adapter.project_native_history_messages(tail_snapshot, (), copy_prior=False)
    prior_unchanged = _same_prior_list(prior_list, base_entry)
    tail_unchanged = _same_ir_seq(tail, tail_snapshot, tail_ext_keys, start_idx=split_idx)
    _PROJECTION_TLS.post_key = full_key if (prior_unchanged and tail_unchanged) else None
    if _PROJECTION_TLS.post_key != full_key or any(_strict_json_cache_key(msg) is None for msg in tail_messages):
        combined = [
            *(prior_list[int(m)] if isinstance(m, _BorrowedPriorSlot) else m for m in base_entry.canonical_messages[:msg_offset]),
            *tail_messages,
        ]
        return None, combined, False

    tail_canonical = tuple(map(read_only_json, tail_messages))
    new_ir_snapshots = base_entry.ir_snapshots[:split_idx] + tuple(tail_snapshot)
    new_canonical = base_entry.canonical_messages[:msg_offset] + tail_canonical
    new_use_ids = prefix_use_ids | frozenset(tail_use)
    new_res_ids = prefix_res_ids | frozenset(tail_res)
    new_unmatched_use = prefix_unmatched_use | frozenset(tail_use - tail_res)
    new_dropped_res = prefix_dropped_res | frozenset(tail_res - tail_use)
    tail_offsets = _compute_item_end_offsets(tail_snapshot, msg_offset, new_use_ids, new_unmatched_use, len(new_canonical))
    new_offsets = base_entry.item_end_offsets[:split_idx] + tail_offsets
    entry = _ProjectionEntry(
        key=full_key,
        prior_key_digest=base_entry.prior_key_digest,
        prior_ids=base_entry.prior_ids,
        prior_snapshots=base_entry.prior_snapshots,
        ir_snapshots=new_ir_snapshots,
        ir_key_digests=new_ir_digests,
        ext_ir_keys=read_only_json(new_ext_keys),
        item_end_offsets=new_offsets,
        canonical_messages=new_canonical,
        send_messages=base_entry.send_messages[:msg_offset],
        tool_use_ids=new_use_ids,
        result_ids=new_res_ids,
        unmatched_use_ids=new_unmatched_use,
        dropped_result_ids=new_dropped_res,
    )
    return entry, list(new_canonical), True


def _outbound_projection(entry: _ProjectionEntry, prior_list: list) -> tuple[_ProjectionEntry, list]:
    from ..backends import message_adapter

    # 首次发送保留独立可写的新增消息。跨轮只传递完整的只读节点，绝不保留已交给调用方的副本。
    outbound = list(entry.send_messages)
    if len(outbound) == len(entry.canonical_messages):
        return entry, outbound
    ready = list(entry.send_messages)
    for item in entry.canonical_messages[len(ready):]:
        if isinstance(item, _BorrowedPriorSlot):
            # 特殊映射可借给只读消费者，不能把它或其子节点留作共享出站消息。
            raw = prior_list[item]
            outbound.append(message_adapter.deepcopy(raw))
            if _strict_json_cache_key(raw) is not None:
                ready.append(entry.prior_snapshots[item])
            else:
                ready.append(item)
        else:
            ready.append(item)
            outbound.append(message_adapter.deepcopy(item))
    return fast_replace(entry, send_messages=tuple(ready)), outbound


def _resolve_projection_entry(
    history: list, prior_list: list, *, memo: ContextEstimateMemo | None = None, copy_prior: bool = False,
) -> tuple[_ProjectionEntry | None, list[Any], bool]:
    memo_entry = memo.ir_projection() if memo is not None else None
    base_entry, common = _find_best_prefix_entry(history, prior_list, memo_entry)
    if base_entry is not None and common == len(history) == len(base_entry.ir_snapshots):
        entry = base_entry
    else:
        try:
            if base_entry is not None:
                entry, messages, _ = _extend_projection_entry(base_entry, common, history, prior_list)
            else:
                entry, messages, _ = _build_full_projection_entry(history, prior_list)
        finally:
            _PROJECTION_TLS.observed_key = None
            _PROJECTION_TLS.post_key = None
        if entry is None:
            return None, messages, False

    if copy_prior:
        entry, messages = _outbound_projection(entry, prior_list)
    else:
        messages = list(entry.canonical_messages)

    if entry.entry_bytes <= _MAX_SINGLE_PROJECTION_BYTES:
        if entry is not base_entry:
            replace_key = base_entry.key if base_entry is not None else None
            _store_projection_cache_entry(entry, replace_key=replace_key)
        if memo is not None and memo_entry is not entry:
            memo.remember_ir_projection(entry)
    return entry, messages, True


# LLM: 仅LRU操作持锁，冻结/投影/复制在锁外；历史前缀未变时只冻结和投影新增尾部，按64项与2MiB双预算淘汰。
# 函数用途: 复用未变化前缀的消息投影；并发改写（含内层ABA）、超大项或不可安全隔离结果不进入缓存也不滞留TLS。
def _cached_native_projection(history: list, prior_list: list) -> tuple[list[Any], bool]:
    _, messages, cacheable = _resolve_projection_entry(history, prior_list)
    return messages, cacheable


def native_tool_ir_history(params: object) -> list[Any]:
    """返回 params 上的 IR 历史 list（缺失时建空 list 并挂回）。"""
    history = getattr(params, "tool_ir_history", None)
    if not isinstance(history, list):
        history = []
        try:
            params.tool_ir_history = history  # type: ignore[attr-defined]
        except (AttributeError, TypeError):
            return history
    return history


@fast_frozen
@dataclass(frozen=True, slots=True)
class RetirementEntry:
    call_position: int
    result_position: int
    identity: tuple[str, str, str, str]


@fast_frozen
@dataclass(frozen=True, slots=True)
class RetirementPlan:
    entries: tuple[RetirementEntry, ...]
    non_retirable: tuple[tuple[str, str, str, str], ...]


def _call_identity(call: ToolCall) -> tuple[str, str, str, str]:
    return call.run_id, call.attempt_id, call.turn_id, call.call_id


def _tool_results_at(item: object) -> Sequence[ToolResult]:
    if isinstance(item, ToolResult):
        return (item,)
    if isinstance(item, (list, tuple)) and all(isinstance(result, ToolResult) for result in item):
        return item
    return ()


def _scan_tool_pairs(history: list[Any]) -> tuple[RetirementPlan, list[ToolResult], bool]:
    groups: list[tuple[int, AssistantTurn, list[tuple[int, ToolResult]]]] = []
    identities: Counter[tuple[str, str, str, str]] = Counter()
    call_counts: Counter[str] = Counter()
    result_counts: Counter[str] = Counter()
    withheld: dict[tuple[str, str, str, str], None] = {}
    for position, item in enumerate(history):
        if isinstance(item, AssistantTurn):
            groups.append((position, item, []))
            for call in item.tool_calls:
                if isinstance(call, ToolCall):
                    identities[_call_identity(call)] += 1
                    call_counts[call.call_id] += 1
            continue
        for result in _tool_results_at(item):
            result_counts[result.call_id] += 1
            if groups:
                groups[-1][2].append((position, result))
            else:
                withheld[("", "", "", result.call_id)] = None

    entries: list[RetirementEntry] = []
    resolved: list[ToolResult] = []
    duplicate_source = False
    for position, turn, results in groups:
        calls = {call.call_id: call for call in turn.tool_calls if isinstance(call, ToolCall)}
        result_ids = {result.call_id for _, result in results}
        checks = [_call_identity(call) for call in turn.tool_calls if isinstance(call, ToolCall)]
        duplicate_identity = any(identities[identity] > 1 for identity in checks)
        if duplicate_identity:
            duplicate_source |= any(identities[_call_identity(calls[call_id])] > 1
                                     for call_id in result_ids.intersection(calls))
        if len(result_ids) != len(results):
            duplicate_source |= any(count > 1 and call_id in calls
                for call_id, count in Counter(result.call_id for _, result in results).items())
        complete = (
            len(calls) == len(turn.tool_calls) == len(results) == len(result_ids)
            and not duplicate_identity
            and all(result.call_id in calls and result.tool_name == calls[result.call_id].tool_name
                    for _, result in results)
        )
        if not complete:
            withheld.update(dict.fromkeys(checks))
            for _, result in results:
                if result.call_id not in calls:
                    withheld[("", "", "", result.call_id)] = None
            continue
        for result_position, result in results:
            entries.append(RetirementEntry(position, result_position, _call_identity(calls[result.call_id])))
            resolved.append(result)

    # 空的前三段只标注不能单用裸 ID；不同四元身份的完整对仍可按位置回收。
    for counts in (call_counts, result_counts):
        for call_id, count in counts.items():
            if count > 1:
                withheld[("", "", "", call_id)] = None
    return RetirementPlan(tuple(entries), tuple(withheld)), resolved, duplicate_source


def tool_pair_retirement_plan(history: list[Any]) -> RetirementPlan:
    """按回执位置排列完整工具对，并报告不可证明的身份。"""
    plan, _, _ = _scan_tool_pairs(history)
    return plan


def _native_tool_sources(history: list[Any]):
    plan, results, duplicate_source = _scan_tool_pairs(history)
    if duplicate_source:
        from ..conversation.compact_guard import ConversationCompactError

        raise ConversationCompactError("原生工具结果来源重复，不能推断降级对象", code="COMPACT_TOOL_COVERAGE_UNKNOWN")
    return zip(plan.entries, results)


def native_tool_result_sources(history: list[Any]) -> list[tuple[tuple[str, str, str, str], ToolResult]]:
    """从原顺序配对的调用中读取回执的四元来源。"""
    return [(entry.identity, result) for entry, result in _native_tool_sources(history)]


# LLM: 插话身份及媒体由原 guidance packet 传入并与正文一起留在 IR；此处不读取图片或更改授权。
# 函数用途: 把运行中用户补充输入追加到当前 turn 的原生消息历史，不在这里按正文去重。
def record_user_turn_ir(params: object, text: str, *, input_ids: tuple[str, ...] = (), media: tuple = ()) -> None:
    """把运行中用户补充输入永久插入当前 turn 的原生消息历史。"""
    content = str(text or "")
    if not content.strip():
        return
    native_tool_ir_history(params).append(UserTurn(content, input_ids=tuple(input_ids), media=tuple(media)))


# LLM: A dynamic prompt suffix becomes an append-only typed history item before provider
# submission. Compare only the latest surviving item of the same host source: A→B→A must append
# A again. IR is the sole baseline, so cancellation/Compact rollback cannot leave a stale seen set.
# 函数用途: 同来源状态有变化才追加，未变化留在原历史位置；不修改或去重真实用户输入。
def record_runtime_facts_turn_ir(params: object, text: str, *, source: str = "", clear_empty: bool = False) -> bool:
    if clear_empty and not is_runtime_injection_source(source):
        raise ValueError("only a runtime injection source may be withdrawn")
    content = str(text or "")
    if not content.strip() and not (clear_empty and content == ""):
        return False
    history = native_tool_ir_history(params)
    previous = None
    for item in reversed(history):
        if isinstance(item, RuntimeFactsTurn) and item.source == source:
            previous = item
            break
    return _append_runtime_fact_from_previous(history, content, source=source,
                                             clear_empty=clear_empty, previous=previous)


def _append_runtime_fact_from_previous(
    history: list[Any], text: str, *, source: str, clear_empty: bool,
    previous: RuntimeFactsTurn | None,
) -> bool:
    """只消费这份当前历史的最近同源项；不扫描、不改旧项、不建立跨请求状态。"""
    if clear_empty and not is_runtime_injection_source(source):
        raise ValueError("only a runtime injection source may be withdrawn")
    content = str(text or "")
    if clear_empty and content == "":
        if previous is None:
            return False
        content = runtime_injection_clear_text(source)
    if not content.strip() or (previous is not None and previous.text == content):
        return False
    history.append(RuntimeFactsTurn(content, source=source))
    return True


# LLM: 预检与发送共用只读视图；只替换回合局部结果桩，canonical IR及最终持久化仍读原件。
# 函数用途: 在模型历史副本应用临时桩和变化状态，不改原IR、用户输入、摘要或工具调用配对。
def project_native_prompt_history(
    params: object, prompt: str, *, conversation_state: str | None = None,
) -> tuple[str, list[Any]]:
    stubs = getattr(params, "compact_degradation_stubs", None) or {}
    history = list(getattr(params, "tool_ir_history", None) or [])
    if stubs:
        overrides: dict[int, dict[str, ToolResult]] = {}
        for entry, _ in _native_tool_sources(history):
            if entry.identity in stubs:
                overrides.setdefault(entry.result_position, {})[entry.identity[-1]] = stubs[entry.identity]
        for position, replacements in overrides.items():
            item = history[position]
            if isinstance(item, list):
                history[position] = [replacements.get(result.call_id, result) for result in item]
            elif isinstance(item, tuple):
                history[position] = tuple(replacements.get(result.call_id, result) for result in item)
            else:
                history[position] = replacements[item.call_id]
    layout = prompt_cache_layout(prompt)
    if layout is None:
        return prompt, history
    sections = layout.volatile_sections or (("prompt.volatile", layout.volatile_suffix),)
    remaining = {source for source, _ in sections} | {"conversation.runtime"}
    latest = {}
    # 此索引只属于本次投影和当前存活的 IR，取消/重载/Compact 不会留下影子 seen-set。
    for item in reversed(history):
        if isinstance(item, RuntimeFactsTurn):
            source = item.source
            if source in remaining:
                latest[source] = item
                remaining.remove(source)
                if not remaining:
                    break
    for source, text in sections:
        if _append_runtime_fact_from_previous(history, text, source=source,
                clear_empty=is_runtime_injection_source(source), previous=latest.get(source)):
            latest[source] = history[-1]
    source = "conversation.runtime"
    if _append_runtime_fact_from_previous(history,
            conversation_runtime_state_section(params) if conversation_state is None else conversation_state,
            source=source, clear_empty=False, previous=latest.get(source)):
        latest[source] = history[-1]
    # 逐组件摘要随稳定前缀一起带到发送面：丢掉它会让原生轮次的 request_surface 退回 v2（components_not_provided）。
    provider_prompt = CacheStructuredPrompt(
        layout.stable_prefix,
        stable_user_prefix=layout.stable_user_prefix,
        canonical_user_turn=layout.canonical_user_turn,
        stable_components=layout.stable_components,
    )
    return provider_prompt, history


# LLM: 只在临时副本应用主调用的待发指引，不能推进原回合已转发集合。
# 函数用途: 让 live 摘要和主请求预算按相同的来源、顺序投影运行时指引。
def project_native_guidance(history: object, tool_context: object, forwarded_guidance: object) -> list[Any]:
    from .tool_ir_guidance import unforwarded_runtime_guidance

    projected = SimpleNamespace(tool_ir_history=list(history or ()))
    guidance = unforwarded_runtime_guidance(list(tool_context or ()), set(forwarded_guidance or ()))
    if guidance:
        record_runtime_facts_turn_ir(projected, "\n\n".join(guidance), source="runtime.guidance")
    return projected.tool_ir_history


def _projection_segments(history: list, prior_list: list) -> list[list]:
    # 沿用出站前缀检查点的粒度，只在完整工具轮之间切分。每段可独立投影、命中和淘汰，
    # 不持有其它段。摘要前移、跨段补桩或剔除孤儿都会改变前缀，必须交给完整适配器。
    start = 0
    segments = []
    for pos in range(_CHAIN_BLOCK_SIZE_COUNT, len(history)):
        if (pos - start >= _CHAIN_BLOCK_SIZE_COUNT and isinstance(history[pos], AssistantTurn)
                and _as_tool_results(history[pos - 1]) is not None):
            segments.append(history[start:pos])
            start = pos
    if not segments:
        return [history]
    if any(is_applied_compact_summary(item) for item in history[len(segments[0]):]):
        return [history]
    if any(not isinstance(row, dict) for row in prior_list):
        return [history]
    segments.append(history[start:])
    for index, segment in enumerate(segments):
        uses, results = _collect_ir_tool_ids(segment)
        if index == 0 and prior_list:
            prior_uses, prior_results = _collect_prior_tool_ids(prior_list)
            uses.update(prior_uses)
            results.update(prior_results)
        if uses != results:
            return [history]
    return segments


def project_native_provider_messages(
    history: object, *, prior_messages: object = (),
    tool_context: object = (), forwarded_guidance: object = (), copy_prior: bool = True,
    memo: ContextEstimateMemo | None = None,
) -> list[dict[str, Any]]:
    """只读计量仅借用当前调用方的 prior。出站复用只读消息，改写按本次取出的单条隔离。"""
    from ..backends import message_adapter

    prior_list = list(prior_messages or ())
    projected = project_native_guidance(history, tool_context, forwarded_guidance)
    result = DetachedRows() if copy_prior else []
    segments = _projection_segments(projected, prior_list)
    for index, segment in enumerate(segments):
        prior = prior_list if index == 0 else []
        _, messages, cacheable = _resolve_projection_entry(
            segment, prior, memo=memo if index == len(segments) - 1 else None, copy_prior=copy_prior,
        )
        if not cacheable:
            if copy_prior:
                result.extend(message_adapter.deepcopy(item) for item in messages)
            else:
                prior_ids = {id(item) for item in prior}
                result.extend(item if id(item) in prior_ids else read_only_json(item) for item in messages)
        elif not prior:
            result.extend(messages)
        else:
            for item in messages:
                if isinstance(item, _BorrowedPriorSlot):
                    item = message_adapter.deepcopy(prior[item]) if copy_prior else prior[item]
                result.append(item)
    return result


# LLM: 开轮与 live 候选统一 generation 标题，检查点仍存原始 summary；不写状态或发请求。
# 函数用途: 构造跨回合逐字一致的摘要项，兼容服务端密文及纯文本路径。
def applied_compact_summary_item(text: str, generation: int, provider_compaction: str = "") -> CompactionSummary:
    return CompactionSummary(
        f"# Earlier Conversation Summary (generation {generation})\n{text}",
        source="applied_compact", provider_compaction=provider_compaction,
    )


# LLM: 逻辑回合身份要覆盖"实际出站内容"：native 下 tool_context/IR 变化不反映在渲染 prompt 上，
#   只认 prompt 指纹会把内容真变化的重跑误并进旧回合。这里对与真实出站同源的纯投影结果做规范化
#   指纹（只读：显式借用prior，不消费seen、不写IR或修改投影）。同一请求的断流重试里，未转发指引先经
#   tool_context、再经 IR 投影，两次输出一致，因此身份稳定。判定或投影失败时返回空串，身份退化为
#   prompt 指纹，绝不中断模型主链。改动时同步核对 call_runtime.logical_model_call_id 与
#   tool_model_generation._native_provider_messages 的出站口径；临时降级先按同一投影应用，不能哈希原IR冒充出站。
# 函数用途: 对实际降级模型视图计算native消息指纹及逻辑调用身份，原IR不改；不可判定仍返回空串。
def provider_messages_fingerprint(params: object) -> str:
    from .native_tool_protocol import native_tool_use_active

    try:
        if not native_tool_use_active(params):
            return ""
        state = getattr(params, "live_archive_state", None)
        seen = state.get("_forwarded_runtime_guidance") if isinstance(state, dict) else None
        _, history = project_native_prompt_history(params, "")
        messages = project_native_provider_messages(
            history,
            prior_messages=getattr(params, "provider_history_messages", None),
            tool_context=getattr(params, "tool_context", None),
            forwarded_guidance=seen if isinstance(seen, set) else (),
            copy_prior=False,
            memo=estimate_memo_for(params),
        )
        encoded = json.dumps(messages, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        return ""
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


# LLM: compact 摘要与真实 UserTurn 类型分开；每次安装只替换 thread/live summary，
# writer-owned摘要标记applied_compact；carried handoff原位保留，重跑不得重复恢复摘要前缀。
# 函数用途: 在最近工具尾部之前安装唯一一条当前 turn 压缩摘要，并保留运行交接摘要。
def replace_compaction_summary_ir(params: object, text: str, *, provider_compaction: str = "") -> bool:
    content = str(text or "").strip()
    if not content:
        return False
    history = native_tool_ir_history(params)
    replacement = CompactionSummary(content, source="applied_compact", provider_compaction=provider_compaction)
    rebuilt: list[Any] = []
    installed = False
    for item in history:
        if isinstance(item, CompactionSummary) and not _is_carried_tool_handoff_summary(item):
            if not installed:
                rebuilt.append(replacement)
                installed = True
            continue
        rebuilt.append(item)
    history[:] = rebuilt
    if installed:
        return True
    insert_at = next(
        (
            index
            for index, item in enumerate(history)
            if isinstance(item, (AssistantTurn, ToolResult))
        ),
        len(history),
    )
    history.insert(insert_at, replacement)
    return True


# LLM: Multiple projections still share CompactionSummary for compatibility. The stable schema
# marker, not natural-language content, separates a carried active-turn handoff from replaceable
# thread/live summaries until the IR gains a dedicated typed variant.
# 函数用途: 识别 compact 续跑带入的工具交接摘要，避免第二次压缩把它当旧 thread summary 删除。
def _is_carried_tool_handoff_summary(item: CompactionSummary) -> bool:
    return str(item.text or "").startswith("[active-turn-tool-handoff]")


# LLM: 开轮时要把后端清洗后的有序 content blocks 与可见 text 一起落到同一 AssistantTurn，避免下一工具轮丢失 reasoning 签名。
# 函数用途: 为当前模型轮建立 assistant 历史，并保存后续原生请求需要续接的内部内容块。
def open_assistant_turn_ir(
    params: object,
    *,
    tool_rounds: int,
    response_text: str,
    response_content_blocks: list[dict[str, Any]] | None = None,
) -> None:
    """为「这一轮」开一条 AssistantTurn 并落定其可见文本（每轮调用一次）。

    在本轮第一个工具结果落历史前调用，保证 assistant 文本来自该轮真实
    ``ModelResponse.text``。同一轮内多个工具调用随后由 ``record_tool_call_ir`` 追加进
    这条 turn 的 ``tool_calls``。
    """
    _ensure_assistant_turn(
        native_tool_ir_history(params),
        tool_rounds,
        response_text,
        response_content_blocks,
    )


# LLM: 只在继续生成且本轮零工具执行时调用；追加独立 AssistantTurn，不能按未变的工具轮号合并。
# 函数用途: 保存继续生成前的正文和原生思考，滤掉未执行工具；不产生公开答复或工具执行事实。
def record_unexecuted_response_ir(
    params: object, *, response_text: str, response_content_blocks: list[dict[str, Any]],
) -> None:
    blocks = deepcopy(without_tool_blocks(response_content_blocks))
    if response_text or has_reasoning_content(blocks):
        native_tool_ir_history(params).append(AssistantTurn(text=response_text, content_blocks=blocks))


# 本轮已经产生、等最终答复一起交付的有序前段（原响应引用，只活在本次 run；不占用超时探针槽）。
DELIVERY_SEGMENTS_KEY = "_output_limit_resume_segments"
# 已经写完、却被后到的消息赶上的那一稿；消息真正进入本轮时才转成上面的前段。
ANSWER_BEFORE_INPUT_KEY = "_answer_before_input"


# LLM: 与长度续写共用同一份有序前段和同一个交付出口；助手轮排在后到消息之前，模型接着只需答后一句。
#   消息没有进入本轮时不调用本函数，那一稿随下一次组装作废。副作用：写原生历史与交付前段，各一次。
# 函数用途: 后到消息进入本轮时，把已经写完的答复留作本轮交付的前一段。
def keep_answer_before_input(params: ToolLoopExecuteParams) -> bool:
    state = params.live_archive_state
    row = state.pop(ANSWER_BEFORE_INPUT_KEY, None)
    if row is None:
        return False
    state.setdefault(DELIVERY_SEGMENTS_KEY, []).append(row)
    response = row["response"]
    record_unexecuted_response_ir(
        params, response_text=response.text, response_content_blocks=list(response.assistant_content_blocks or []),
    )
    return True


def record_tool_call_ir(
    params: object,
    *,
    tool_rounds: int,
    call: ToolCall,
    result: ToolResult,
) -> None:
    """Append one canonical call/result pair to native history."""

    if call.call_id != result.call_id or call.tool_name != result.tool_name:
        raise ValueError("canonical tool call/result pair mismatch")
    history = native_tool_ir_history(params)
    turn = _ensure_assistant_turn(history, tool_rounds, "")
    turn.tool_calls.append(call)
    history.append(result)
    _remember_pending_observation_screenshot(params, result)


# 宿主附加的观察截图引用在运行状态里的键：下一次出站投影注入一次后消费；不进 IR、不进 transcript。
OBSERVATION_SCREENSHOT_PENDING_KEY = "_pending_observation_screenshot"


# LLM: 观察截图引用只挂在宿主 metadata（tool_call_archive_record 落盘后写入）；这里只把它登记到本回合运行状态，
#   由下一次出站投影注入并消费。新观察覆盖旧值（每次只给最新一张），不解析正文、不改 IR。
# 函数用途: 把工具结果携带的观察截图引用登记为"下一次模型请求待注入"。
def _remember_pending_observation_screenshot(params: object, result: ToolResult) -> None:
    metadata = getattr(result, "metadata", None)
    ref = metadata.get("observation_screenshot") if isinstance(metadata, dict) else None
    state = getattr(params, "live_archive_state", None)
    if isinstance(ref, dict) and str(ref.get("sha256") or "") and isinstance(state, dict):
        state[OBSERVATION_SCREENSHOT_PENDING_KEY] = dict(ref)


# LLM: 成对回收不改变原始账本；完整摘要存在时才能删除已无工具的 assistant 轮及连续退休前缀内的旧
# RuntimeFactsTurn。各来源最新快照、真实 UserTurn 和保留工具尾部必须保持；探针与事务回滚复用此规则。
# 函数用途: 摘除已覆盖的工具往返、旧思考与过期状态快照，避免长任务压缩后仍被旧状态塞满。
def drop_tool_call_pairs(
    params: object,
    call_ids: set[str],
    *,
    drop_completed_tool_turns: bool = False,
) -> int:
    """只接受窗口内唯一的旧式裸 ID，返回实际摘除的回执数。"""
    if not call_ids:
        return 0
    history = native_tool_ir_history(params)
    plan = tool_pair_retirement_plan(history)
    selected_ids = call_ids - {identity[-1] for identity in plan.non_retirable if not any(identity[:3])}
    return _drop_planned_tool_pairs(history, [
        entry for entry in plan.entries if entry.identity[-1] in selected_ids
    ], drop_completed_tool_turns=drop_completed_tool_turns)


def _drop_planned_tool_pairs(
    history: list[Any],
    positions: Sequence[RetirementEntry],
    *,
    drop_completed_tool_turns: bool = False,
) -> int:
    """应用当前原始窗口的已验证计划，预算试探可在重置原历史后重用。"""
    if not positions:
        return 0
    calls_by_position: dict[int, set[str]] = {}
    results_by_position: dict[int, set[str]] = {}
    for entry in positions:
        call_id = entry.identity[-1]
        calls_by_position.setdefault(entry.call_position, set()).add(call_id)
        results_by_position.setdefault(entry.result_position, set()).add(call_id)

    retired_facts = (
        summarized_runtime_fact_indexes(history, {
            position for position, ids in calls_by_position.items()
            if len(ids) == len(history[position].tool_calls)
        } | {
            position for position, ids in results_by_position.items()
            if len(ids) == len(_tool_results_at(history[position]))
        })
        if drop_completed_tool_turns
        else set()
    )
    rebuilt = [
        _rewritten_history_item(
            item,
            calls_by_position.get(index),
            results_by_position.get(index),
            drop_completed_tool_turns=drop_completed_tool_turns,
        )
        for index, item in enumerate(history)
        if index not in retired_facts
    ]
    history[:] = [
        item
        for item in rebuilt
        if item is not None and not _is_empty_assistant_turn(item)
    ]
    return len(positions)


_NON_SUPERSEDED_RUNTIME_FACT_SOURCES = frozenset({
    "host.lifecycle_wake",
    "host.session_task",
    "input_media_manifest",
    "compact_tool_source",
    "model_selection_restored_tools",
    "runtime.guidance",
})


# LLM: 位置集合必须来自调用方已证明覆盖的完整工具组；具名点时快照仅在其后存在更新同源快照、且不作为任意保留工具调用生效期治理快照时退休；
#   非替代类宿主事件/指引/媒体事件及匿名旧记录跨过保留屏障时一律保守保留。
# 函数用途: 为运行中及联合恢复共用运行时事实退休规则，防止早期保留工具锁死后续数百轮具名快照同时守住增量义务与媒体原事件。
def summarized_runtime_fact_indexes(history: list[Any], retired_positions: set[int]) -> set[int]:
    contiguous_retired_through = -1
    contiguous_open = True
    last_retired_through = -1
    latest_by_source: dict[str, int] = {}
    unprotected_by_source: dict[str, int] = {}
    protected: set[int] = set()

    for index, item in enumerate(history):
        if isinstance(item, RuntimeFactsTurn):
            latest_by_source[item.source] = index
            unprotected_by_source[item.source] = index
            continue
        has_results = bool(_tool_results_at(item))
        if not has_results and not (isinstance(item, AssistantTurn) and item.tool_calls):
            continue
        if index in retired_positions:
            if has_results:
                if contiguous_open:
                    contiguous_retired_through = index
                last_retired_through = index
        else:
            contiguous_open = False
            protected.update(unprotected_by_source.values())
            unprotected_by_source.clear()

    return {
        index for index, item in enumerate(history)
        if isinstance(item, RuntimeFactsTurn)
        and not item.media
        and index != latest_by_source[item.source]
        and item.source not in _NON_SUPERSEDED_RUNTIME_FACT_SOURCES
        and index not in protected
        and (
            index <= contiguous_retired_through
            or (bool(item.source) and index <= last_retired_through)
        )
    }


# LLM: This is a structural IR rewrite; prose never decides whether a turn is covered or removable.
# 函数用途: 重写一条原生历史记录，并按调用方的摘要覆盖事实决定是否整轮删除旧 assistant 内容。
def _rewritten_history_item(
    item: Any,
    call_ids: set[str] | None,
    result_ids: set[str] | None,
    *,
    drop_completed_tool_turns: bool = False,
) -> Any:
    """摘除命中的工具对；完整替代摘要存在时也可删除其所属旧 assistant 轮。"""
    if result_ids:
        if isinstance(item, ToolResult):
            return None
        kept = [result for result in item if result.call_id not in result_ids]
        return (tuple(kept) if isinstance(item, tuple) else kept) if kept else None
    if call_ids:
        rewritten = _assistant_turn_without(item, call_ids)
        if drop_completed_tool_turns and not rewritten.tool_calls:
            return None
        return rewritten
    return item


# LLM: 同轮归并只允许补齐先到的真实响应字段；不得用后续工具结果覆盖已经保存的 assistant 块。
# 函数用途: 找到当前轮的 AssistantTurn，必要时新建，或为防御性空 turn 补齐正文和内容块。
def _ensure_assistant_turn(
    history: list[Any],
    tool_rounds: int,
    response_text: str,
    response_content_blocks: list[dict[str, Any]] | None = None,
) -> AssistantTurn:
    """拿到「本轮」的 AssistantTurn；轮号未变且尾项就是它则复用，否则新开一条。

    复用判据是「历史尾部最后一个 AssistantTurn 的轮号 == 当前轮号」。同一轮里第二个
    工具调用追加时，中间已经插了上一调用的 ToolResult，所以这里按「最近的 turn 标记」
    判断，而非「尾项必须是 turn」。
    """
    marker = _last_turn_marker(history)
    if marker is not None and marker[0] == tool_rounds:
        turn = marker[1]
        # 文本以「先到的非空值」为准：open_assistant_turn_ir 通常先带文本开 turn，
        # 后续 record 以空文本复用时不覆盖；反之若 turn 先被空文本补开，这里回填。
        if not turn.text and response_text:
            object.__setattr__(turn, "text", str(response_text))
        if not turn.content_blocks and response_content_blocks:
            object.__setattr__(turn, "content_blocks", deepcopy(response_content_blocks))
        return turn
    turn = _MarkedAssistantTurn(
        text=str(response_text or ""),
        content_blocks=deepcopy(response_content_blocks or []),
        _tool_round=tool_rounds,
    )
    history.append(turn)
    return turn


def _last_turn_marker(history: list[Any]) -> tuple[int, AssistantTurn] | None:
    for item in reversed(history):
        if isinstance(item, _MarkedAssistantTurn):
            return item._tool_round, item
        if isinstance(item, AssistantTurn):
            # 普通 AssistantTurn（无轮号标记）不参与同轮归并，保守新开一条。
            return None
    return None


# LLM: 工具摘除使thinking签名失效；保原安全text/source，工具仍从剩余canonical calls重建，联测Compact与阶段回放。
# 函数用途: 删除指定工具调用及失效推理，同时保留正文的消息边界和来源。
def _assistant_turn_without(turn: AssistantTurn, call_ids: set[str]) -> AssistantTurn:
    kept = [call for call in turn.tool_calls if call.call_id not in call_ids]
    if len(kept) == len(turn.tool_calls):
        return turn
    from ..backends.assistant_messages import text_only_blocks

    safe_blocks = text_only_blocks(turn.content_blocks)
    if isinstance(turn, _MarkedAssistantTurn):
        return _MarkedAssistantTurn(
            text=turn.text,
            tool_calls=kept,
            content_blocks=safe_blocks,
            _tool_round=turn._tool_round,
        )
    return AssistantTurn(text=turn.text, tool_calls=kept, content_blocks=safe_blocks)


# LLM: thinking-only assistant turn 仍是有效协议历史，不能因没有可见文字或工具调用被 compact 当空项删除。
# 函数用途: 判断 AssistantTurn 是否真的没有正文、调用和可回放内容。
def _is_empty_assistant_turn(item: Any) -> bool:
    return (
        isinstance(item, AssistantTurn)
        and not item.text
        and not item.tool_calls
        and not item.content_blocks
    )


# LLM: 该运行时子类必须完整承载 AssistantTurn 的所有协议字段；新增字段时同步构造器和 compact 重写路径。
# 类用途: 在 AssistantTurn 上附加当前工具轮编号，供同一轮多个调用归并。
class _MarkedAssistantTurn(AssistantTurn):
    """带轮号标记的 AssistantTurn，仅供本模块按 tool_rounds 归并同轮调用。

    ``AssistantTurn`` 是 frozen dataclass；这里用普通子类承载一个非冻结的轮号属性，
    适配器只读 ``text`` / ``tool_calls``，对它一视同仁，不感知这个标记。
    """

    __slots__ = ("_tool_round",)

    def __init__(
        self,
        *,
        text: str = "",
        tool_calls: list[ToolCall] | None = None,
        content_blocks: list[dict[str, Any]] | None = None,
        _tool_round: int = 0,
    ) -> None:
        AssistantTurn.__init__(
            self,
            text=str(text or ""),
            tool_calls=list(tool_calls or []),
            content_blocks=list(content_blocks or []),
        )
        _set_tool_round(self, int(_tool_round))

    if "__slots__" in AssistantTurn.__dict__:
        # 基类采用数据类槽位后，默认复制只保存基类字段。沿用原字典/槽位状态，保留子类轮号。
        __getstate__ = object.__getstate__

        def __setstate__(self, state: tuple[dict[str, Any] | None, dict[str, Any]]) -> None:
            instance_fields, slot_fields = state
            turn_fields = {**(instance_fields or {}), **slot_fields}
            tool_round = turn_fields.pop("_tool_round")
            AssistantTurn.__init__(self, **turn_fields)
            _set_tool_round(self, tool_round)


_set_tool_round = slot_setter(_MarkedAssistantTurn, "_tool_round")

# 原生 IR 类由模块持有，按身份绑定字段读取器；扩展类可不支持哈希。
_PROJECTION_FIELD_READERS = {
    id(cls): tuple((item.name, attrgetter(item.name)) for item in fields(cls))
    for cls in (
        AssistantTurn, _MarkedAssistantTurn, CompactionSummary, RuntimeFactsTurn, UserTurn,
        ToolCall, ToolResult, ToolContentBlock, ToolResultRef, ToolOperation, AppliedToolApproval,
    )
}


__all__ = [
    "drop_tool_call_pairs",
    "native_tool_ir_history",
    "open_assistant_turn_ir",
    "record_runtime_facts_turn_ir",
    "project_native_prompt_history",
    "provider_messages_fingerprint",
    "replace_compaction_summary_ir",
    "record_tool_call_ir",
    "record_unexecuted_response_ir",
]


# LLM: The transient view must be typed; an arbitrary caller object cannot silently enable
# source hiding or replace a provider-visible summary.
# 函数用途: 校验本片显式Compact载体，缺失时沿原线程路径，不猜测视图。
def _applied_compact_context(value: object):
    if value is None:
        return None
    if not isinstance(value, AppliedCompactContext):
        raise TypeError("Compact 应用上下文类型无效")
    return value


# LLM: 视图带服务端压缩记录时取它的密文（compact_remote.provider_compaction_content），摘要项据此发压缩项而不是占位文本。
# 函数用途: 从本次适用视图取服务端压缩项密文，没有返回空串。
def _view_provider_compaction(view: object) -> str:
    return provider_compaction_content(getattr(view, "provider_compaction", None))


# LLM: Explicit applied Compact context selects the initial prefix summary. After a native Compact,
# the new current-turn IR summary owns that view, so callers may omit only this synthetic prefix.
# A read-only seed source is replayed here once (the native preparation boundary); the result is a
# concrete list exactly like the concrete seed path, so capture/projector contracts stay unchanged.
# The legacy text fallback serves only concrete seeds without canonical messages; a source seed is
# read once, because its native and text views come from the same rows.
# 函数用途: 生成原生历史，按本次视图选择或省略前置摘要，同时保留原消息与媒体块；只读来源在此解析。
def _native_provider_history_messages(
    params: RuntimeLoopParams | ToolLoopExecuteParams,
    *,
    include_compact_summary: bool = True,
) -> list[dict[str, object]]:
    seed = params.conversation_history_seed
    if seed is None:
        return []
    prefix_items: list[object] = []
    context = _applied_compact_context(getattr(params, "compact_context", None))
    summary = str(context.view.summary if context is not None else getattr(seed, "compact_summary", "") or "").strip()
    generation = max(0, int(context.view.generation if context is not None else getattr(seed, "compact_generation", 0) or 0))
    if summary and include_compact_summary:
        prefix_items.append(
            CompactionSummary(
                f"# Earlier Conversation Summary (generation {generation})\n{summary}",
                provider_compaction=_view_provider_compaction(context.view) if context is not None else "",
            )
        )
    adapter = AnthropicMessageAdapter()
    prefix = adapter.to_provider_messages(prefix_items) if prefix_items else []
    # 只读来源只在这里按原 native 规则一次性重放；具体种子沿原深拷贝隔离。
    canonical = seed_provider_history_messages(seed)
    # 只读来源的 native 与 text 同源：native 为空时 text 也为空，不再为旧文本回退二次读行。
    if canonical or getattr(seed, "source", None) is not None:
        return [*prefix, *canonical]
    legacy: list[object] = []
    for item in seed_text_messages(seed):
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            continue
        role = str(item[0] or "").strip().lower()
        content = str(item[1] or "")
        if role == "user" and content:
            legacy.append(UserTurn(_native_user_task_text(content)))
        elif role == "assistant" and content:
            legacy.append(AssistantTurn(text=content))
    return [*prefix, *adapter.to_provider_messages(legacy)]


# LLM: Historical and current ordinary user turns use one deterministic provider representation;
# do not mix recalled memory, workspace clocks, or tool recommendations into this cache identity.
# 函数用途: 给普通用户消息加固定任务标题，使下一轮重建出的历史与上一轮缓存前缀完全一致。
def _native_user_task_text(value: object) -> str:
    return f"# User Task\n{str(value or '')}"
