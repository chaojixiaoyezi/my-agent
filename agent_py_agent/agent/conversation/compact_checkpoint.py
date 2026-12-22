# LLM: v3候选在原owner账本追加，thread head/CAS仍是唯一提交权威；scope/base/精确覆盖与摘要一起封印，
# v1/v2仅通过原版本合同读取。局部摘要不能因在同一提交链就扩大适用范围，孤立候选不可用于隐藏来源。
# 模块用途: 保存双来源恢复点并由原线程CAS确认；读取按同次行地址逐行校验，旧摘要无需全驻留。

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Sequence
from contextlib import ExitStack, closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from time import perf_counter
from typing import TYPE_CHECKING

from ..common.cache_freshness import cache_stat_signature
from ..common.json_io import (
    _sync_parent_directory,
    append_private_jsonl_records_unlocked,
    complete_jsonl_end,
    locked_json_path,
)
from ..common.nofollow_fs import (
    create_private_file_beneath,
    open_private_lock_beneath,
    read_bytes_beneath,
    write_bytes_atomic_beneath,
    write_text_atomic_beneath,
)
from ..user_space.home_indexes import is_sqlite_busy
from .compact_evidence_segments import DEFAULT_MAX_BYTES
from .compact_scope import THREAD_COMPACT_SCOPE, CompactScope
from .compact_tool_identity import compact_tool_refs
from .message_replay import message_rows_iterator
from .models import ConversationThread, MessageLogEntry
from .store_io import (
    _ERRORS,
    _MAX_RECORD_BYTES,
    _NODE,
    CompactEvidenceIndex,
    _database,
    _invalid_immutable_index,
    _node_body,
    _raw,
    _reference,
    _relative,
    _touch_node,
    evidence_node_store,
    read_evidence,
    remember_checkpoint_policy,
    segment_identity,
    segment_policy,
    write_evidence,
)

logger = logging.getLogger(__name__)

_COLD_PAYLOAD_FIELDS = ('operation_evidence', 'provider_compaction')
# 单份检查点冷证据或供应商记录允许保存的最大字节数。
_MAX_COLD_PAYLOAD_BYTES = 64 * 1024 * 1024
# 活动检查点账本整理后最多保留的检查点数。
MAX_ACTIVE_COMPACT_CHECKPOINTS = 32
# 活动检查点条数超过此水位时触发账本整理。
_ACTIVE_CHECKPOINT_HIGH_WATER_COUNT = 64
# 活动检查点账本整理与单行写入共用的字节预算。
_ACTIVE_CHECKPOINT_BYTE_BUDGET = 2 * 1024 * 1024
# 证据索引节点原字节记忆的总字节上限（32 MiB），超出按最久未用淘汰。
COMPACT_EVIDENCE_NODE_MEMO_MAX_BYTES = 32 * 1024 * 1024
# 证据索引节点原字节记忆最多保留的节点数。
COMPACT_EVIDENCE_NODE_MEMO_MAX_NODES = 65536
# 每个记忆节点在原字节之外计入的固定开销字节（键元组与字典槽位的保守估计）。
_NODE_MEMO_OVERHEAD_BYTES = 256
# 批量查询会话内每条只读连接的 SQLite 页缓存上限（8 MiB）：同层与跨层查询复用已读 B 树页，查询结束即随连接释放。
_SESSION_PAGE_CACHE_BYTES = 8 * 1024 * 1024
# 按层批量点查段索引头与段卷记录时每条 IN 查询的参数个数（不足以首个参数补齐，语句文本固定可复用预编译）。
_PACKED_LOOKUP_BATCH_COUNT = 128

_NODE_MEMO_LOCK = threading.Lock()
_NODE_MEMO: OrderedDict[tuple, bytes] = OrderedDict()
_NODE_MEMO_TOTAL = {"bytes": 0}

if TYPE_CHECKING:
    from ..agent_core.runtime.context_compactor import RuntimeCompactPolicy
    from ..core import SimpleAgent


# LLM: 同一候选的scope/base、原消息和计量必须对齐；引用是同链读取投影，不授予任务权限。
# 类用途: 汇总摘要范围、可重放来源及近期尾部，交给原检查点写入，不要求正文tuple常驻。
@dataclass(frozen=True)
class CompactCheckpointRequest:
    thread: ConversationThread
    summary: str
    operation_evidence: dict[str, object]
    compact_rows: Sequence[MessageLogEntry]
    retained_tail: Sequence[MessageLogEntry]
    source_end_byte_offset: int
    projected_tokens_before: int
    projected_tokens_after: int
    policy: RuntimeCompactPolicy
    forced: bool
    scope: CompactScope = THREAD_COMPACT_SCOPE
    summary_base_checkpoint_id: str | None = None
    source_tool_refs: tuple[dict[str, str], ...] = ()
    retained_tool_refs: tuple[dict[str, str], ...] = ()
    # LLM: 媒体策略事实只在本次覆盖范围含媒体块时写入 checkpoint；refs 为完整 sha256，供审计与用户按内容地址重新附上。
    #   archived 计按归档引用处理的图块，summarized 计看图小请求总结过的图块；B 部分成功时两者同时非零（reason=vision_digest_partial）；
#   reason 另记 auto 下没走 B 的结构化原因。
    media_policy: str = ""
    media_fact_source: str = ""
    media_blocks_archived: int = 0
    media_blocks_summarized: int = 0
    media_policy_reason: str = ""
    media_refs: tuple[str, ...] = ()
    # 服务端压缩记录（conversation/compact_remote.provider_compaction_record）；None 表示普通文字摘要。
    provider_compaction: dict[str, object] | None = None


# LLM: 工具来源/保留区均以原四元refs为权威，call_id仅作展示；与scope/base共同写入原owner账本。
# 类用途: 保存一次活动工具压缩候选及准确来源，避免跨轮同名调用被误替代。
@dataclass(frozen=True)
class LiveToolCompactCheckpointRequest:
    thread: ConversationThread
    summary: str
    source_tool_call_ids: tuple[str, ...]
    retained_tool_call_ids: tuple[str, ...]
    projected_tokens_before: int
    projected_tokens_after: int
    policy: RuntimeCompactPolicy
    request_id: str
    attempt_id: str
    source_tool_refs: tuple[dict[str, str], ...]
    retained_tool_refs: tuple[dict[str, str], ...] = ()
    forced: bool = False
    scope: CompactScope = THREAD_COMPACT_SCOPE
    summary_base_checkpoint_id: str | None = None
    provider_compaction: dict[str, object] | None = None


# LLM: v3身份绑定提交前驱、摘要基础、scope、精确覆盖及创建时间；新冷引用与provider范围同样封印。
# 旧inline v3字节身份不变；水合对象仍用冷引用而非重复正文计算身份，热行不能借inline字段覆盖冷证据。
# 重试在新时间创建的是另一候选，原CAS仍只允许一个获胜；旧v1/v2不能使用新身份算法写入。
# 函数用途: 为同一提交候选生成内容身份，防止摘要相同但适用范围不同的候选混同。
def scoped_compact_checkpoint_id(row: dict[str, object]) -> str:
    keys = ("schema", "thread_id", "generation", "previous_checkpoint_id", "summary_base_checkpoint_id",
            "scope", "source_kind", "source_message_ids", "source_tool_refs", "summary_sha256",
            "operation_evidence", "source_end_byte_offset", "retained_tail_message_ids", "retained_tool_call_ids",
            "created_at", "retained_tool_refs")
    values = {key: row.get(key) for key in keys}
    for name in _COLD_PAYLOAD_FIELDS:
        if f'{name}_ref' in row:
            values[name] = None
            values[f'{name}_ref'] = row[f'{name}_ref']
    if 'provider_compaction_ref' in row:
        values['provider_compaction_info'] = row.get('provider_compaction_info')
    if 'carried_view' in row:
        values['carried_view'] = row['carried_view']
    if 'pending_consumption_ids' in row:
        values['pending_consumption_ids'] = row['pending_consumption_ids']
    payload = json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:20]
    return f"compact-v3-{row['generation']}-{digest}"


# LLM: 固定owner根由原home_paths提供；线程必须是单个路径组件，冷引用不接受任意相对路径。
# 函数用途: 获取本owner检查点目录并拒绝路径型线程身份。
def _compact_root(agent, thread_id):
    raw_root = str(getattr(getattr(agent, 'home_paths', None), 'owner_compact_dir', '') or '').strip()
    if not raw_root:
        raise OSError('owner compact directory is unavailable')
    if not isinstance(thread_id, str) or not thread_id or thread_id in {'.', '..'} or Path(thread_id).name != thread_id:
        raise OSError('conversation compact thread identity is invalid')
    return Path(raw_root)


def _cold_payload_bytes(payload):
    return (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + '\n').encode('utf-8')


# LLM: 私有JSON采用indent=2/sort_keys/尾LF，与原原子JSON写者同字节格式；目录和叶均走严格no-follow。
# 已存在内容地址必须逐字相同，不覆盖坏文件；文件落盘先于候选发布，失败最多留下不可见冷孤儿。
# batch 为正在写的证据索引时只暂存，随该批节点一次提交。
# 函数用途: 将完整载荷耐久保存为0600内容寻址对象，返回封印所需的摘要、长度和固定文件名。
def _write_cold_payload(root, thread_id, payload, *, period="day", max_bytes=DEFAULT_MAX_BYTES, batch=None):
    raw = _cold_payload_bytes(payload)
    if len(raw) > _MAX_COLD_PAYLOAD_BYTES:
        raise ValueError('conversation compact cold payload exceeds byte budget')
    digest = hashlib.sha256(raw).hexdigest()
    parts = ('evidence', thread_id, f'{digest}.json')
    if batch is None:
        write_evidence(root, parts, raw, period=period, max_bytes=max_bytes)
    else:
        batch.stage(parts, raw)
    return {'sha256': digest, 'byte_length': len(raw), 'ref': parts[-1]}


# LLM: 缺失载荷单独报告FileNotFoundError供turn路径识别；摘要、长度、JSON与no-follow错误仍拒绝，不降级为空。
#   held 是线程头随同一次CAS带着的那份载荷：段库读得到时照旧以段库为准；段库正被别的会话提交（只认 BUSY/LOCKED）时，
#   字节与封印摘要相同就直接用它，不相同才排队等。缺表、损坏等其它数据库错误照旧报出，不拿它遮住。
# 函数用途: 按需恢复本owner的一份冷证据或供应商记录，验证固定路径、字节长度和SHA256。
def _read_cold_payload(root, thread_id, ref, held=None):
    if type(ref) is not dict or set(ref) != {'sha256', 'byte_length', 'ref'}:
        raise OSError('conversation compact cold payload reference is invalid')
    digest, size = ref['sha256'], ref['byte_length']
    if (type(digest) is not str or len(digest) != 64 or any(ch not in '0123456789abcdef' for ch in digest)
            or type(size) is not int or not 0 < size <= _MAX_COLD_PAYLOAD_BYTES
            or ref['ref'] != f'{digest}.json'):
        raise OSError('conversation compact cold payload reference is invalid')
    parts = ('evidence', thread_id, ref['ref'])
    try:
        raw = read_evidence(root, parts, max_bytes=size, timeout=5.0 if held is None else 0)
    except sqlite3.OperationalError as exc:
        if held is None or not is_sqlite_busy(exc):
            raise
        raw = _cold_payload_bytes(held)
        if hashlib.sha256(raw).hexdigest() != digest:
            raw = read_evidence(root, parts, max_bytes=size)
    if raw is None:
        raise FileNotFoundError('conversation compact cold payload is missing')
    if len(raw) != size or hashlib.sha256(raw).hexdigest() != digest:
        raise OSError('conversation compact cold payload digest or length mismatches')
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise OSError('conversation compact cold payload is unreadable') from exc
    if type(payload) is not dict:
        raise OSError('conversation compact cold payload must be an object')
    return payload


# LLM: 默认显式完整链水合两类载荷；summary reader只在选中后调用，保留旧inline记录原值。
# 冷引用存在时始终从冷对象恢复，忽略热行里可能被伪造的同名inline字段。
# 函数用途: 在不修改原行的情况下恢复实际需要的完整操作证据及供应商密文。
def hydrate_compact_checkpoint(agent, row, held_evidence=None):
    result = dict(row)
    root = _compact_root(agent, row['thread_id'])
    for name in _COLD_PAYLOAD_FIELDS:
        ref = row.get(f'{name}_ref')
        if ref is not None:
            result[name] = _read_cold_payload(root, row['thread_id'], ref,
                                              held_evidence if name == 'operation_evidence' else None)
    return result


# LLM: 摘要基础是适用视图而不是链head；显式基础也必须是该准备代次的同一适用摘要，不能暗中跨任务继承。
# 函数用途: 校验原提交链并固定候选将要继承的摘要引用，不写持久状态。
def _summary_base(agent, request) -> str:
    from .compact_summary_view import resolve_compact_summary_view

    view = resolve_compact_summary_view(agent, request.thread, request.scope)
    requested = request.summary_base_checkpoint_id
    if requested is not None and requested != view.checkpoint_id:
        raise ValueError("compact summary base changed or is outside the requested scope")
    return view.checkpoint_id


# LLM: 所有来源共用v3头和原用量事实；source字段由各来源提供，元数据不授予运行权限。
# 函数用途: 固定检查点的同链前驱、摘要基础、范围和预算，避免两种压缩产生不同权威。
def _checkpoint_payload(agent, request) -> dict[str, object]:
    thread = request.thread
    summary = str(request.summary or "").strip()
    if not summary:
        raise ValueError("compact checkpoint requires a summary")
    backend = getattr(agent, "backend", None)
    return {
        "schema": "conversation_compact_checkpoint.v3", "event": "conversation_compact_checkpoint",
        "status": "validated_candidate", "commit_authority": "conversation_thread.compact_checkpoint_id",
        "previous_checkpoint_id": thread.compact_checkpoint_id, "thread_id": thread.thread_id,
        "previous_generation": thread.compact_generation, "generation": thread.compact_generation + 1,
        "summary_base_checkpoint_id": _summary_base(agent, request), "scope": request.scope.to_dict(),
        "source_message_ids": [], "source_tool_refs": [],
        "source_start_byte_offset": thread.compacted_through_byte_offset,
        "source_end_byte_offset": thread.compacted_through_byte_offset,
        "source_messages": 0, "source_messages_total": thread.compact_source_messages,
        "source_tool_pairs": 0, "source_tool_pairs_total": thread.compact_source_tool_pairs,
        "projected_tokens_before": max(0, int(request.projected_tokens_before)),
        "projected_tokens_after": max(0, int(request.projected_tokens_after)),
        "context_window_tokens": request.policy.context_window_tokens,
        "trigger_percent": request.policy.trigger_percent, "trigger_tokens": request.policy.trigger_tokens,
        "recovery_target_tokens": request.policy.recovery_target_tokens, "forced": bool(request.forced),
        "summary": summary, "summary_sha256": hashlib.sha256(summary.encode("utf-8")).hexdigest(),
        "backend": str(getattr(backend, "name", "") or ""),
        "model": str(getattr(backend, "model_name", "") or ""), "created_at": time.time(),
        # 服务端压缩检查点：summary 是占位文本，真正的内容在这条记录的压缩项里（协议 + 端点决定谁能读）。
        **({"provider_compaction": dict(request.provider_compaction)}
           if isinstance(getattr(request, "provider_compaction", None), dict) else {}),
    }


# LLM: 调用方持原账本锁；排他创建0600旁车，文件及父目录fsync后才允许截断来源，碰撞或错误原样抛出。
# 函数用途: 先耐久保留残尾字节，不覆盖既有取证文件。
def _save_torn_ledger_tail(path, tail):
    sidecar = path.with_name(f'.{path.name}.torn-{int(time.time() * 1000)}')
    with os.fdopen(create_private_file_beneath(path.parent, (sidecar.name,)), 'wb') as saved:
        saved.write(tail)
        saved.flush()
        os.fsync(saved.fileno())
    _sync_parent_directory(sidecar)
    return sidecar


# LLM: 仅由持有locked_json_path的写者调用；只碰末个LF后的字节，完整对象补LF，残尾先0600留证再截断并fsync。
# 函数用途: 封闭断电残尾以保护下一次追加，不改任何完整行的字节或偏移。
def _seal_torn_ledger_tail(path: Path) -> str:
    try:
        path.lstat()
        handle = os.fdopen(open_private_lock_beneath(path.parent, (path.name,)), 'r+b')
    except FileNotFoundError:
        return ''
    with handle:
        size = os.fstat(handle.fileno()).st_size
        if not size:
            return ''
        handle.seek(size - 1)
        if handle.read(1) == b'\n':
            return ''
        end = complete_jsonl_end(handle, size)
        handle.seek(end)
        tail = handle.read(size - end)
        try:
            complete = isinstance(json.loads(tail.decode('utf-8')), dict)
        except (ValueError, UnicodeError, RecursionError):
            complete = False
        sidecar, action = '-', 'completed'
        if complete:
            handle.seek(size)
            handle.write(b'\n')
        else:
            sidecar, action = _save_torn_ledger_tail(path, tail), 'quarantined'
            handle.truncate(end)
        handle.flush()
        os.fsync(handle.fileno())
        logger.warning('COMPACT_LEDGER_TORN_TAIL_SEALED path=%s action=%s bytes=%s sidecar=%s', path, action, len(tail), sidecar)
        return action


# LLM: 唯一追加路径先落私有冷载荷并封印；持原锁封闭残尾后追加候选，head仍仅由原CAS发布。
# 函数用途: 将带冷证据引用的候选写入原owner检查点账本，拒绝不可读超长行且不更新线程。
def compact_consumption_id(row: dict[str, object]) -> str:
    """同一作用域与来源游标在重试生成下具有同一消费身份。"""
    tools = row["source_tool_refs"]
    cursor = {"message_id": row.get("source_end_message_id") or "", "tool_ref": tools[-1] if tools else None}
    encoded = json.dumps([row["scope"], row["thread_id"], cursor], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def wake_compact_curator(agent, thread):
    """发布 CAS 后提示原策展服务，重启时仍可从检查点发现同一工作。"""
    curator = getattr(agent, "memory_curator", None)
    claim = getattr(curator, "claim_compact_checkpoint", None)
    if callable(claim):
        try:
            claim(thread, max_rows=1)
        except Exception as exc:
            logger.warning("CURATOR_COMPACT_WAKE_DEFERRED error_type=%s", type(exc).__name__)
    elif callable(getattr(curator, "request", None)):
        from ..agent_core._finalization_service import _request_memory_curator

        _request_memory_curator(agent, "pre_compact")


# 函数用途: 把一行候选的两类冷载荷换成封印引用，正文并入 batch 随节点一次提交。
def _stage_cold_payloads(root, row, batch):
    for name in _COLD_PAYLOAD_FIELDS:
        if name in row:
            payload = row.pop(name)
            if type(payload) is not dict:
                raise ValueError('conversation compact cold payload must be an object')
            row[f'{name}_ref'] = _write_cold_payload(root, row['thread_id'], payload, batch=batch)
            if name == 'provider_compaction':
                row['provider_compaction_info'] = {key: payload.get(key) for key in ('protocol', 'endpoint')}


def _append_checkpoint(agent, row: dict[str, object]) -> str:
    from .compact_checkpoint_scan import _CHECKPOINT_ROW_MAX_BYTES, checkpoint_row_lookup

    root = _compact_root(agent, row['thread_id'])
    row["pending_consumption_ids"] = [compact_consumption_id(row)]
    row["checkpoint_id"] = scoped_compact_checkpoint_id(row)
    if len((json.dumps(row, ensure_ascii=False, sort_keys=True) + '\n').encode('utf-8')) >= min(_CHECKPOINT_ROW_MAX_BYTES, _ACTIVE_CHECKPOINT_BYTE_BUDGET):
        raise ValueError('conversation compact checkpoint record exceeds byte budget')
    # 私有追加：0600/0700，存量宽权限 checkpoint 账本下次写入即收紧；内容逐字节不变。
    _save_checkpoint_copy(root, row, track=False)
    from .compact_index_lifecycle import index_transaction, pin_checkpoint_indexes

    # 段策略与两处 pin（含副本登记）一次提交；候选此时还没有进账本，中途失败整批不生效。
    with index_transaction(root, row['thread_id']):
        remember_checkpoint_policy(root, row['thread_id'], *segment_policy(agent))
        pin_checkpoint_indexes(root, row)
    path = root / 'conversations' / f"{row['thread_id']}.jsonl"
    with locked_json_path(path):
        _seal_torn_ledger_tail(path)
        append_private_jsonl_records_unlocked(path, [row], sort_keys=True)
        _maintain_active_checkpoints(root, row['thread_id'], path)
        # 持久地址只在原追加写门内发表；普通来源读取不得出生/修复SQLite。
        # 与head读取同一域校验器发表：投影身份一致，每次加载按ID寻址，不再全量重扫并重核热账本摘要。
        with checkpoint_row_lookup(path, validator=_validate_hot_checkpoint_row, publish_projection=True):
            pass
    return row["checkpoint_id"]


# LLM: 同一候选记录双覆盖；短路校验显式关闭来源，双refs与摘要封印后只经一次CAS发布，不改live-tool写入。
# 函数用途: 从同一只读消息序列保存精确覆盖和保留IDs，持久schema及原CAS不变。
def write_compact_checkpoint(agent: SimpleAgent, request: CompactCheckpointRequest) -> str:
    compact_rows = request.compact_rows
    with message_rows_iterator(compact_rows) as rows:
        foreign_source = any(row.thread_id != request.thread.thread_id for row in rows)
    if not compact_rows or foreign_source:
        raise ValueError("conversation compact checkpoint requires source messages from its thread")
    source_ids = [item.message_id for item in compact_rows]
    if any(not isinstance(item, str) or not item.strip() for item in source_ids) or len(set(source_ids)) != len(source_ids):
        raise ValueError("conversation compact source messages need distinct identities")
    refs = compact_tool_refs(list(request.source_tool_refs))
    retained_refs = compact_tool_refs(list(request.retained_tool_refs))
    from .compact_tool_identity import compact_tool_ref_key

    if {compact_tool_ref_key(ref) for ref in refs} & {compact_tool_ref_key(ref) for ref in retained_refs}:
        raise ValueError("compact source and retained tools overlap")
    row = _checkpoint_payload(agent, request)
    row.update({
        "source_kind": "transcript_and_tool_archive" if refs else "transcript", "source_start_message_id": compact_rows[0].message_id,
        "source_end_message_id": compact_rows[-1].message_id,
        "source_end_byte_offset": max(0, int(request.source_end_byte_offset)),
        "source_message_ids": source_ids,
        "source_messages": len(compact_rows),
        "source_tool_refs": list(refs), "source_tool_call_ids": [ref["call_id"] for ref in refs],
        "source_tool_pairs": len(refs), "source_tool_pairs_total": request.thread.compact_source_tool_pairs + len(refs),
        "retained_tool_refs": list(retained_refs), "retained_tool_call_ids": [ref["call_id"] for ref in retained_refs],
        "retained_tool_pairs": len(retained_refs),
        "source_messages_total": request.thread.compact_source_messages + len(compact_rows),
        "retained_tail_start_message_id": request.retained_tail[0].message_id if request.retained_tail else "",
        "retained_tail_end_message_id": request.retained_tail[-1].message_id if request.retained_tail else "",
        "retained_tail_message_ids": [item.message_id for item in request.retained_tail],
        "retained_tail_messages": len(request.retained_tail),
        "operation_evidence": json.loads(json.dumps(request.operation_evidence, ensure_ascii=False)),
    })
    if request.media_policy and (request.media_blocks_archived > 0 or request.media_blocks_summarized > 0):
        row.update({
            "media_policy": request.media_policy, "media_fact_source": request.media_fact_source,
            "media_blocks_archived": int(request.media_blocks_archived),
            "media_blocks_summarized": int(request.media_blocks_summarized), "media_refs": list(request.media_refs),
            **({"media_policy_reason": request.media_policy_reason} if request.media_policy_reason else {}),
        })
    row['carried_view'] = _prepare_carried_view(agent, request, row)
    return _append_checkpoint(agent, row)


# LLM: 运行中摘要覆盖原调用四元身份，不能把摘要请求的request/attempt当作被压调用来源；缺失时拒绝写候选。
# 函数用途: 保存精确工具覆盖和同一摘要基础，仍不改变原工具账或全线程游标。
def write_live_tool_compact_checkpoint(agent: SimpleAgent, request: LiveToolCompactCheckpointRequest) -> str:
    refs = compact_tool_refs(list(request.source_tool_refs))
    retained_refs = compact_tool_refs(list(request.retained_tool_refs))
    source_ids = tuple(ref["call_id"] for ref in refs)
    if not source_ids:
        raise ValueError("live tool compact checkpoint requires source tool pairs")
    if source_ids != request.source_tool_call_ids or tuple(ref["call_id"] for ref in retained_refs) != request.retained_tool_call_ids:
        raise ValueError("compact call projection does not match exact references")
    row = _checkpoint_payload(agent, request)
    base_evidence = request.thread.compact_operation_evidence
    if request.scope.kind != "thread":
        from .compact_summary_view import resolve_compact_summary_view

        base_evidence = resolve_compact_summary_view(agent, request.thread, request.scope).operation_evidence
    row.update({
        "source_kind": "live_tool_ir", "source_start_message_id": "", "source_end_message_id": "",
        "source_tool_call_ids": list(source_ids), "source_tool_refs": list(refs),
        "source_tool_pairs": len(refs), "source_tool_pairs_total": request.thread.compact_source_tool_pairs + len(refs),
        "retained_tool_call_ids": list(request.retained_tool_call_ids),
        "retained_tool_pairs": len(retained_refs), "retained_tool_refs": list(retained_refs),
        "request_id": str(request.request_id or ""), "attempt_id": str(request.attempt_id or ""),
        "operation_evidence": json.loads(json.dumps(base_evidence, ensure_ascii=False)),
    })
    row['carried_view'] = _prepare_carried_view(agent, request, row)
    return _append_checkpoint(agent, row)


# LLM: 完整chain接口保留旧顺序及行形状，校验共用唯一逆向reader；完整返回者仍承担全部正文内存。
# 函数用途: 为需要检查全部快照的调用方返回从旧到新的已提交链，不把orphan算入结果。
def committed_compact_checkpoint_chain(agent: SimpleAgent, thread: ConversationThread) -> tuple[dict[str, object], ...]:
    with closing(iter_committed_compact_checkpoints(agent, thread)) as chain:
        return tuple(reversed(tuple(chain)))


# LLM: 仅接管scanner进入时三类账本错误；yield后的查询/校验不捕获，冷副本也缺失时重抛原异常。
# 函数用途: 为两条读取入口提供只读账本快照，必要时保留原故障并让精确冷寻址接管。
@contextmanager
def _ledger_checkpoint_lookup(path, thread_id, *, validator=None):
    from .compact_checkpoint_scan import checkpoint_row_lookup

    fallback_error = None
    with ExitStack() as stack:
        try:
            lookup = stack.enter_context(checkpoint_row_lookup(path, validator=validator))
        except OSError as error:
            if str(error) not in ('conversation compact checkpoint ledger is unreadable',
                    'conversation compact checkpoint record exceeds byte budget',
                    'conversation compact checkpoint ledger was truncated'):
                raise
            fallback_error = error
            logger.warning('COMPACT_LEDGER_COLD_FALLBACK thread=%s reason=%s', thread_id, error)

            # LLM: 回退只报告热行未命中，不在这里递归读取或吞掉冷行的验证错误。
            # 函数用途: 让原读取循环逐ID使用冷副本。
            def lookup(_checkpoint_id):
                return None
        yield lookup, fallback_error


# LLM: 从原thread head逆序校验后yield；入口故障或缺热行使用冷副本时告警不重复，消费者仍须耗尽且关闭描述符。
# v3内容封印及旧版本合同不变，原writer/CAS唯一；hydrate=False只供摘要元数据选择，完整接口默认恢复冷载荷。
# 函数用途: 为摘要视图提供最新到最旧的只读检查点，完整链不成立时拒绝恢复。
def iter_committed_compact_checkpoints(agent: SimpleAgent, thread: ConversationThread, *, hydrate: bool = True):
    checkpoint_id = str(thread.compact_checkpoint_id or "").strip()
    generation = max(0, int(thread.compact_generation or 0))
    if not checkpoint_id and generation == 0:
        return
    if not checkpoint_id or generation <= 0:
        raise OSError("conversation compact pointer is incomplete")
    home = getattr(agent, "home_paths", None)
    raw_root = str(getattr(home, "owner_compact_dir", "") or "").strip()
    if not raw_root:
        raise OSError("owner compact directory is unavailable")
    path = Path(raw_root) / "conversations" / f"{thread.thread_id}.jsonl"
    with _ledger_checkpoint_lookup(path, thread.thread_id) as (lookup, fallback_error):
        visited: set[str] = set()
        current_id = checkpoint_id
        expected_generation = generation
        while current_id:
            if current_id in visited:
                raise OSError("conversation compact checkpoint chain contains a cycle")
            visited.add(current_id)
            row = lookup(current_id)
            if row is None:
                row = _cold_checkpoint(Path(raw_root), thread.thread_id, current_id, fallback_hot=False)
                if row is not None and fallback_error is None:
                    logger.warning('COMPACT_LEDGER_COLD_FALLBACK thread=%s reason=%s', thread.thread_id, 'missing_hot_row')
            if row is None:
                if fallback_error is not None:
                    raise fallback_error
                raise OSError("conversation compact checkpoint chain is incomplete")
            if str(row.get("thread_id") or "").strip() != thread.thread_id:
                raise OSError("conversation compact checkpoint thread identity mismatches")
            try:
                row_generation = int(row.get("generation") or 0)
            except (TypeError, ValueError) as exc:
                raise OSError("conversation compact checkpoint generation is invalid") from exc
            if row_generation != expected_generation:
                raise OSError("conversation compact checkpoint generation chain mismatches")
            is_v3 = row.get("schema") == "conversation_compact_checkpoint.v3"
            if is_v3 != current_id.startswith("compact-v3-"):
                raise OSError("conversation compact checkpoint version identity mismatches")
            if not is_v3 and any(key in row for key in ("scope", "summary_base_checkpoint_id", "source_tool_refs", "source_message_ids")):
                raise OSError("legacy conversation compact checkpoint contains new scope fields")
            if is_v3 and scoped_compact_checkpoint_id(row) != current_id:
                raise OSError("conversation compact checkpoint content identity mismatches")
            current_id = str(row.get("previous_checkpoint_id") or "").strip()
            expected_generation -= 1
            if hydrate:
                yield hydrate_compact_checkpoint(agent, row)
            elif 'provider_compaction_ref' in row:
                yield {**row, 'provider_compaction': row.get('provider_compaction_info')}
            else:
                yield row
        if expected_generation != 0:
            raise OSError("conversation compact checkpoint chain ended early")


# LLM: 覆盖来自实际适用摘要的语义基础链，不能把同提交链其它任务的来源一起隐藏。
# 函数用途: 返回全线程摘要真正覆盖的工具引用；局部宿主应传入同次已应用的摘要视图。
def committed_live_tool_compact_source_refs(agent: SimpleAgent, thread: ConversationThread) -> tuple[dict[str, object], ...]:
    from .compact_summary_view import resolve_compact_summary_view

    return resolve_compact_summary_view(agent, thread, THREAD_COMPACT_SCOPE).source_tool_refs


# LLM: 记录副本是不可变冷存储，不是提交权威；只有原线程head或其封印目录可赋予可见性。
# track=False 只供紧接着 pin 同一副本的发布路径：pin 在自己的事务里登记它。
# 函数用途: 将候选元数据按原内容身份耐久保存，允许热账本轮转后准确读取。
def _save_checkpoint_copy(root, row, *, track=True):
    from .store_io import read_packed_compact

    checkpoint_id, thread_id = row['checkpoint_id'], row['thread_id']
    name = hashlib.sha256(checkpoint_id.encode('utf-8')).hexdigest() + '.checkpoint.json'
    raw = (json.dumps(row, ensure_ascii=False, sort_keys=True) + '\n').encode('utf-8')
    parts = ('archive', thread_id, name)
    previous = read_bytes_beneath(root, parts, max_bytes=len(raw))
    # 已结算副本可能只在 owner 月段：同字节即视为已保存，不重新出生散叶；不同字节同样拒绝。
    packed = read_packed_compact(root, parts, max_bytes=len(raw)) if previous is None else None
    if (previous if previous is not None else packed) not in (None, raw):
        raise OSError('conversation compact immutable checkpoint copy mismatches')
    if previous is None and packed is None:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        write_bytes_atomic_beneath(root, parts, raw)
    elif previous is not None:
        _touch_node(root, parts, raw)
    if track:
        evidence_node_store(root, ('evidence', thread_id, 'indexes')).track_file('copy', name)


# LLM: 冷副本缺失才按精确ID查热账本；刚查过热账本的调用方禁重试；任何已有冷副本损坏不回退。
# 函数用途: 在归档被删时保留幸存热行的读取能力，不枚举目录、不封尾、不写修复或改变提交权威。
def _cold_checkpoint(root, thread_id, checkpoint_id, *, fallback_hot=True):
    from .compact_checkpoint_scan import (
        _CHECKPOINT_ROW_MAX_BYTES,
        _parse_row,
        checkpoint_row_lookup,
    )
    from .store_io import read_packed_compact

    name = hashlib.sha256(checkpoint_id.encode('utf-8')).hexdigest() + '.checkpoint.json'
    parts = ('archive', thread_id, name)
    raw = read_bytes_beneath(root, parts, max_bytes=_CHECKPOINT_ROW_MAX_BYTES)
    row = None
    if raw is None and fallback_hot:
        with checkpoint_row_lookup(root / 'conversations' / f'{thread_id}.jsonl', validator=_validate_hot_checkpoint_row) as lookup:
            row = lookup(checkpoint_id)
    if raw is None and row is None:
        # 散叶与热行都缺时才查 owner 月段中的已结算副本；字节与原散叶相同，后续身份校验不变。
        raw = read_packed_compact(root, parts, max_bytes=_CHECKPOINT_ROW_MAX_BYTES)
        if raw is None:
            return None
    if raw is not None:
        row = _parse_row(raw)
    if row is None or row.get('checkpoint_id') != checkpoint_id or row.get('thread_id') != thread_id:
        raise OSError('conversation compact archived checkpoint identity mismatches')
    if row.get('schema') == 'conversation_compact_checkpoint.v3' and scoped_compact_checkpoint_id(row) != checkpoint_id:
        raise OSError('conversation compact checkpoint content identity mismatches')
    return row


# LLM: 持canonical账本锁；只跳_parse_row拒绝的非对象坏行并每次告警一次，下一次轮转丢弃；有效行原规则不变。
# 函数用途: 同时约束热账本条数与严格小于2MiB的字节数，保存地址、文件身份和归档水位。
def _maintain_active_checkpoints(root, thread_id, path):
    from .compact_checkpoint_scan import _checkpoint_byte_rows, _parse_row

    with path.open('rb', buffering=0) as handle:
        through = handle.seek(0, 2)
        handle.seek(0)
        rows, skipped = [], False
        for offset, raw in _checkpoint_byte_rows(handle, through):
            try:
                row = _parse_row(raw)
            except OSError:
                if not skipped:
                    logger.warning('COMPACT_LEDGER_ROW_SKIPPED thread=%s byte=%s', thread_id, offset)
                    skipped = True
                continue
            rows.append((raw, row))
    rows = [(raw, row) for raw, row in rows if row is not None]
    archived_floor = 0
    if len(rows) > _ACTIVE_CHECKPOINT_HIGH_WATER_COUNT or sum(len(raw) for raw, _ in rows) >= _ACTIVE_CHECKPOINT_BYTE_BUDGET:
        keep, retained_bytes = 0, 0
        for raw, _row in reversed(rows):
            if keep >= MAX_ACTIVE_COMPACT_CHECKPOINTS or retained_bytes + len(raw) >= _ACTIVE_CHECKPOINT_BYTE_BUDGET:
                break
            keep += 1
            retained_bytes += len(raw)
        if not keep:
            raise ValueError('conversation compact checkpoint exceeds hot byte budget')
        old, rows = rows[:-keep], rows[-keep:]
        for _, row in old:
            if row.get('thread_id') != thread_id:
                raise OSError('conversation compact archive thread identity mismatches')
            _save_checkpoint_copy(root, row)
        if old:
            raw = b''.join(raw for raw, _ in old)
            first, last = int(old[0][1]['generation']), int(old[-1][1]['generation'])
            name = f'gen-{first}-{last}-{hashlib.sha256(raw).hexdigest()[:16]}.jsonl'
            write_bytes_atomic_beneath(root, ('archive', thread_id, name), raw)
            archived_floor = last
        write_bytes_atomic_beneath(root, ('conversations', path.name), b''.join(raw for raw, _ in rows))
    # 归档水位单调：本次未切出旧行（只刷新活动文件）时沿用上次水位，不把已存在的冷段谎报为0。
    archived_floor = max(archived_floor, _previous_archived_floor(root, thread_id, path))
    stamp = path.stat()
    offsets, cursor = {}, 0
    for raw, row in rows:
        offsets[row['checkpoint_id']] = {
            'offset': cursor, 'length': len(raw), 'generation': row['generation'],
            'sha256': hashlib.sha256(raw).hexdigest(),
        }
        cursor += len(raw)
    meta = {
        'schema': 'conversation_compact_meta.v1', 'thread_id': thread_id,
        'dev': stamp.st_dev, 'ino': stamp.st_ino, 'size': stamp.st_size, 'offsets': offsets,
        'latest_generation': max((int(row['generation']) for _, row in rows), default=0),
        'archived_up_to_generation': archived_floor, 'commit_authority': 'conversation_thread.compact_checkpoint_id',
    }
    write_text_atomic_beneath(root, ('conversations', path.with_suffix('.meta.json').name),
                              json.dumps(meta, ensure_ascii=False, sort_keys=True) + '\n')


# LLM: 元数据只是派生观测，冷段文件才是归档事实；坏/缺/他线程元数据按旧行为从0起算，不阻断提交。
# 函数用途: 读取上次写出的归档水位，供本次只刷新活动文件时保持单调。
def _previous_archived_floor(root, thread_id, path):
    name = path.with_suffix('.meta.json').name
    try:
        raw = read_bytes_beneath(root, ('conversations', name), max_bytes=_ACTIVE_CHECKPOINT_BYTE_BUDGET)
        meta = json.loads(raw) if raw is not None else None
    except (OSError, ValueError):
        return 0
    floor = meta.get('archived_up_to_generation') if type(meta) is dict and meta.get('thread_id') == thread_id else 0
    return floor if type(floor) is int and floor > 0 else 0


# LLM: 有界热区包括未采用scope，仍核对其摘要；域回调不是通用scanner的默认schema，更换回调要重验缓存。
# 函数用途: 保留未采用已提交摘要损坏也拒绝恢复的原合同。
def _validate_hot_checkpoint_row(row):
    from .compact_summary_view import _validate_summary

    if 'summary' in row and 'summary_sha256' in row:
        _validate_summary(row)


# LLM: 只寻址原线程确切head；成功代读缺热行时补告警但不重复入口告警，后续身份、代次、边界校验不捕获。
# 函数用途: 常数上界恢复当前已提交的单条检查点，验证身份与代次而不走历史链。
def load_latest_committed_compact_checkpoint(agent, thread):
    checkpoint_id = str(thread.compact_checkpoint_id or '')
    generation = int(thread.compact_generation or 0)
    if not checkpoint_id and generation == 0:
        return None
    if not checkpoint_id or generation <= 0:
        raise OSError('conversation compact pointer is incomplete')
    root = _compact_root(agent, thread.thread_id)
    path = root / 'conversations' / f'{thread.thread_id}.jsonl'
    with _ledger_checkpoint_lookup(path, thread.thread_id, validator=_validate_hot_checkpoint_row) as (lookup, fallback_error):
        row = lookup(checkpoint_id)
    if row is None:
        row = _cold_checkpoint(root, thread.thread_id, checkpoint_id, fallback_hot=False)
        if row is not None and fallback_error is None:
            logger.warning('COMPACT_LEDGER_COLD_FALLBACK thread=%s reason=%s', thread.thread_id, 'missing_hot_row')
    if row is None:
        if fallback_error is not None:
            raise fallback_error
        raise OSError('conversation compact checkpoint chain is incomplete')
    if row.get('thread_id') != thread.thread_id or row.get('generation') != generation:
        raise OSError('conversation compact checkpoint generation or thread mismatches')
    is_v3 = row.get('schema') == 'conversation_compact_checkpoint.v3'
    if is_v3 != checkpoint_id.startswith('compact-v3-'):
        raise OSError('conversation compact checkpoint version identity mismatches')
    if is_v3 and scoped_compact_checkpoint_id(row) != checkpoint_id:
        raise OSError('conversation compact checkpoint content identity mismatches')
    receipt = (thread.metadata or {}).get('compact_commit_boundary')
    expected = {'checkpoint_id': checkpoint_id, 'generation': generation,
                'boundary_message_id': thread.compacted_through_message_id,
                'summary_sha256': hashlib.sha256(thread.summary.encode('utf-8')).hexdigest()}
    if receipt is not None and receipt != expected:
        raise OSError('conversation compact committed boundary mismatches')
    return row


# LLM: scope键完整保留所有身份；时间键固定宽度，浮点时间正数的IEEE大端序与数值次序一致。
# 函数用途: 为不可变目录生成准确作用域键和允许时钟回退的时间上界键。
def _scope_key(scope):
    return json.dumps(scope.to_dict(), ensure_ascii=False, sort_keys=True, separators=(',', ':'))


# LLM: generation作为同时间后缀，边界查询用全f包含同一时间的所有已提交代次。
# 函数用途: 将正时间及代次编码成固定64位有序索引键。
def _timeline_key(created_at, generation=None):
    import struct

    prefix = struct.pack('>d', float(created_at)).hex()
    return prefix + (f'{generation:016x}' if generation is not None else 'f' * 16) + 'f' * 32


# LLM: 普通摘要对所有后端可读；密文只按原protocol/endpoint身份归类，不以模型名扩大可读范围。
# 函数用途: 给摘要base链的兼容回退目录生成固定族键。
def _readability_key(record):
    return '*' if record is None else json.dumps(
        {key: record.get(key) for key in ('protocol', 'endpoint')}, sort_keys=True, separators=(',', ':'),
    )


# LLM: 新锚点只继承实际summary_base的覆盖，提交前驱只更新可选scope目录；所有根都由新候选ID封印。
#   row 的两类冷载荷在此原地换成封印引用，与两棵索引的节点同批提交，不再各占一次独占提交。
# 函数用途: 把累计覆盖和scope/后端回退目录改成固定深度不可变根，热行仅保留有界近期引用。
def _prepare_carried_view(agent, request, row):
    from .compact_summary_view import resolve_compact_summary_view

    root, thread_id = _compact_root(agent, row['thread_id']), row['thread_id']
    period, max_bytes = segment_policy(agent)
    index = CompactEvidenceIndex(root, ('evidence', thread_id, 'indexes'), period=period, max_bytes=max_bytes)
    timeline = CompactEvidenceIndex(root, ('evidence', thread_id, 'timeline'), ordered=True, period=period,
                                    max_bytes=max_bytes, batch=index)
    with index.write_batch():
        _stage_cold_payloads(root, row, index)
        view = resolve_compact_summary_view(agent, request.thread, request.scope)
        base = view.carried_metadata
        previous = load_latest_committed_compact_checkpoint(agent, request.thread)
        previous_meta = previous.get('carried_view', {}) if previous is not None else {}
        scopes, times = previous_meta.get('scope_heads'), previous_meta.get('thread_timeline')
        if previous is not None:
            if not previous_meta:
                # 旧格式仅在首次新写入时完整验证、建目录；后续代次不再重复历史链。
                for old in reversed(tuple(iter_committed_compact_checkpoints(agent, request.thread, hydrate=False))):
                    _save_checkpoint_copy(root, old)
                    descriptor = _checkpoint_descriptor(old)
                    from .compact_summary_view import _checkpoint_scope

                    old_scope = _checkpoint_scope(old)
                    scopes = index.put(scopes, _scope_key(old_scope), descriptor)
                    if old_scope == THREAD_COMPACT_SCOPE:
                        times = timeline.put(times, _timeline_key(old['created_at'], old['generation']), descriptor)
            else:
                descriptor = _checkpoint_descriptor(previous)
                scopes = index.put(scopes, _scope_key(CompactScope.from_dict(previous['scope'])), descriptor)
                if CompactScope.from_dict(previous['scope']) == THREAD_COMPACT_SCOPE:
                    times = timeline.put(times, _timeline_key(previous['created_at'], previous['generation']), descriptor)
        messages, tools = base.get('messages'), base.get('tools')
        message_count, tool_count = int(base.get('message_count', 0)), int(base.get('tool_count', 0))
        # LLM: 批量put_absent与逐键put根字节相同（树形只由键集合决定），只省去中间版本节点文件
        if not base and view.checkpoint_id:
            legacy_messages = dict.fromkeys(view.source_message_ids, True)
            messages = index.put_absent(messages, legacy_messages.items())
            message_count += len(view.source_message_ids)
            legacy_tools = {}
            for ref in view.source_tool_refs:
                legacy_tools[json.dumps(ref, sort_keys=True)] = {'ref': ref, 'order': tool_count}
                tool_count += 1
            tools = index.put_absent(tools, legacy_tools.items())
        # 本代来源ID一次共享前缀批量查询，节点每次提交至多读一次，不对每行重走根到叶。
        known = index.get_many(messages, row['source_message_ids'])
        new_messages = {identity: True for identity in row['source_message_ids'] if known[identity] is None}
        messages = index.put_absent(messages, new_messages.items())
        message_count += len(new_messages)
        new_tools = {}
        tool_keys = [(json.dumps(ref, sort_keys=True), ref) for ref in row['source_tool_refs']]
        known = index.get_many(tools, [key for key, _ in tool_keys])
        for key, ref in tool_keys:
            if key not in new_tools and known[key] is None:
                new_tools[key] = {'ref': ref, 'order': tool_count}
                tool_count += 1
        tools = index.put_absent(tools, new_tools.items())
        recent_messages = list(dict.fromkeys([*(base['recent_messages'] if base else tuple(view.source_message_ids)),
                                            *row['source_message_ids']]))[-256:]
        recent_tools = {json.dumps(ref, sort_keys=True): ref for ref in (
            *(base['recent_tools'] if base else view.source_tool_refs), *row['source_tool_refs'],
        )}
        variants = base.get('readable_bases')
        lineage = base.get('checkpoint_lineage')
        if view.checkpoint_id:
            lineage = index.put(lineage, view.checkpoint_id, True)
            old = _cold_checkpoint(root, thread_id, view.checkpoint_id)
            if old is not None:
                variants = index.put(variants, _readability_key(old.get('provider_compaction_info', old.get('provider_compaction'))),
                                     _checkpoint_descriptor(old))
        return {
            'schema': 'conversation_carried_view.v1', 'base_checkpoint_id': row['summary_base_checkpoint_id'],
            'scope': row['scope'], 'messages': messages, 'tools': tools,
            'message_count': message_count, 'tool_count': tool_count,
            'recent_messages': recent_messages, 'recent_tools': list(recent_tools.values())[-128:],
            'legacy_message_end_ids': list(view.legacy_message_end_ids),
            'scope_heads': scopes, 'thread_timeline': times, 'readable_bases': variants,
            'checkpoint_lineage': lineage,
        }


# LLM: 目录值不复制摘要或证据，原ID和generation将由读取者核对；候选未提交不会进入获胜者的目录。
# 函数用途: 提供不可变目录最小寻址事实。
def _checkpoint_descriptor(row):
    return {'checkpoint_id': row['checkpoint_id'], 'generation': row['generation'], 'created_at': row['created_at']}


# LLM: R3-2 计时：三段互斥，索引查询时间在外层读文件/解析阶段里扣除，三段之和约等于 compact_load；计时对象只属于
#   一次加载（ContextVar 按线程/上下文隔离），并发回合互不累加。计时直接绑定 time.perf_counter，不受替换本模块
#   time（检查点时间戳）的影响。
# 类用途: 累计一次 Compact 加载的读文件、解析、索引查询耗时（毫秒）与缓存模式。
@dataclass(slots=True)
class _CompactLoadTiming:
    read_ms: float = 0.0
    parse_ms: float = 0.0
    index_ms: float = 0.0
    index_depth: int = 0
    mode: str = "bypass"

    # 函数用途: 计量一个读文件或解析阶段，扣除其中嵌套的索引查询耗时。
    @contextmanager
    def phase(self, name: str):
        started = perf_counter()
        index_before = self.index_ms
        try:
            yield
        finally:
            spent = max(0.0, (perf_counter() - started) * 1000 - (self.index_ms - index_before))
            if name == "read":
                self.read_ms += spent
            else:
                self.parse_ms += spent


_COMPACT_LOAD_TIMING: ContextVar[_CompactLoadTiming | None] = ContextVar("compact_load_timing", default=None)


# 函数用途: 在上下文内把一次加载的计时对象设为当前计时（退出即恢复）。
@contextmanager
def _compact_load_timing(timing: _CompactLoadTiming):
    token = _COMPACT_LOAD_TIMING.set(timing)
    try:
        yield timing
    finally:
        _COMPACT_LOAD_TIMING.reset(token)


# LLM: 只计最外层索引调用（嵌套 get/range_max 不重复计）；没有活动计时的调用方零开销。
# 函数用途: 把本线程一次证据索引查询的耗时记入当前加载计时。
@contextmanager
def _index_query_timer():
    timing = _COMPACT_LOAD_TIMING.get()
    if timing is None:
        yield
        return
    timing.index_depth += 1
    started = perf_counter()
    try:
        yield
    finally:
        timing.index_depth -= 1
        if not timing.index_depth:
            timing.index_ms += (perf_counter() - started) * 1000


# 函数用途: 读取一个路径的文件代次指纹；不存在返回 None，其它读错误照常上抛。
def _path_stamp(path: Path):
    try:
        return cache_stat_signature(os.stat(path))
    except (FileNotFoundError, NotADirectoryError):
        return None


# LLM: 值是已按内容地址（sha256+长度）核验过的不可变原字节；键带 owner 根和段库身份，段库或段卷被删除、替换，或索引被别的
#   进程改写、就地恢复会换键，原记忆随 LRU 退役，自愈仍由原读取路径判定；其它会话追加记录不换键。锁内只做字典操作。
# 函数用途: 读取一个记忆节点的原字节。
def _memo_get(key):
    with _NODE_MEMO_LOCK:
        raw = _NODE_MEMO.get(key)
        if raw is not None:
            _NODE_MEMO.move_to_end(key)
        return raw


# 函数用途: 记住一个已核验节点的原字节，并按条数与字节上限淘汰最久未用项。
def _memo_put(key, raw: bytes) -> None:
    with _NODE_MEMO_LOCK:
        if key in _NODE_MEMO:
            _NODE_MEMO.move_to_end(key)
            return
        _NODE_MEMO[key] = raw
        _NODE_MEMO_TOTAL["bytes"] += len(raw) + _NODE_MEMO_OVERHEAD_BYTES
        while _NODE_MEMO and (len(_NODE_MEMO) > COMPACT_EVIDENCE_NODE_MEMO_MAX_NODES
                              or _NODE_MEMO_TOTAL["bytes"] > COMPACT_EVIDENCE_NODE_MEMO_MAX_BYTES):
            _, old = _NODE_MEMO.popitem(last=False)
            _NODE_MEMO_TOTAL["bytes"] -= len(old) + _NODE_MEMO_OVERHEAD_BYTES


# 函数用途: 清空证据节点原字节记忆（仅测试与诊断使用；生产按 LRU 有界淘汰，键含段存储身份戳，重建后自然失配）。
def clear_compact_evidence_node_memo() -> None:
    with _NODE_MEMO_LOCK:
        _NODE_MEMO.clear()
        _NODE_MEMO_TOTAL["bytes"] = 0


# 函数用途: 返回证据节点记忆的当前条数及估算字节。
def compact_evidence_node_memo_stats() -> dict[str, int]:
    with _NODE_MEMO_LOCK:
        return {"nodes": len(_NODE_MEMO), "node_bytes": _NODE_MEMO_TOTAL["bytes"]}


# LLM: 一次查询内本线程最多同时持有段索引库与一个段卷两条只读连接（与原 read_packed 嵌套打开的上限相同），
#   不跨查询保留连接，也不持有跨语句事务；连接打开仍走原 _database 的身份、侧车与准入校验。
# 类用途: 证据索引一次批量查询的只读连接会话与节点记忆代次。
class _NodeReadSession:
    __slots__ = ("root", "scope", "_stack", "_index_db", "_volume", "_volume_stack", "_volume_db")

    # 函数用途: 绑定 owner Compact 根和所属索引冻结的段库身份。
    def __init__(self, root: Path, scope: tuple | None):
        self.root = root
        self.scope = scope
        self._stack = ExitStack()
        self._index_db = None
        self._volume = None
        self._volume_stack = None
        self._volume_db = None

    # 函数用途: 惰性打开并复用段索引库只读连接。
    def index_db(self):
        if self._index_db is None:
            db = self._stack.enter_context(_database(self.root))
            db.execute(f"PRAGMA cache_size=-{_SESSION_PAGE_CACHE_BYTES // 1024}")
            self._index_db = db
        return self._index_db

    # 函数用途: 打开指定段卷的只读连接，换卷时先关闭上一卷。
    def volume_db(self, name: str):
        if name != self._volume:
            self._close_volume()
            stack = ExitStack()
            try:
                db = stack.enter_context(_database(self.root, name))
                db.execute(f"PRAGMA cache_size=-{_SESSION_PAGE_CACHE_BYTES // 1024}")
            except BaseException:
                stack.close()
                raise
            self._volume, self._volume_stack, self._volume_db = name, stack, db
        return self._volume_db

    # 函数用途: 关闭当前段卷连接。
    def _close_volume(self):
        stack, self._volume, self._volume_stack, self._volume_db = self._volume_stack, None, None, None
        if stack is not None:
            stack.close()

    # 函数用途: 关闭本会话打开的全部连接。
    def close(self):
        try:
            self._close_volume()
        finally:
            self._stack.close()


# LLM: R3-2：与 CompactEvidenceIndex 同一引用、封印、路由与读取校验；只改变物理读取方式：批量查询按层读取、同会话
#   复用连接、命中内容寻址记忆时免去 SQLite。任何异常形态（缺头、坏长度、段缺失、坏节点、写批次暂存中）一律交回原
#   _load，由原实现给出与基线完全相同的回退或错误。写路径（put/_save/write_batch）原样继承。
# 类用途: 供 Compact 摘要视图与覆盖查询使用的只读加速证据索引。
class CachedCompactEvidenceIndex(CompactEvidenceIndex):
    # 函数用途: 绑定原索引参数（与 CompactEvidenceIndex 同名同默认值）并创建按线程隔离的读取会话槽。
    def __init__(self, root, parts, *, ordered=False, period="day", max_bytes=DEFAULT_MAX_BYTES):
        super().__init__(root, parts, ordered=ordered, period=period, max_bytes=max_bytes)
        self._reads = threading.local()

    # 索引随一次视图解析新建；身份在首次查询时取一次，不为每个键重列段目录。
    @cached_property
    def _segments(self):
        return segment_identity(self.root)

    # 函数用途: 判断本线程是否有尚未落盘的写批次（此时必须走原读取器以看见暂存节点）。
    def _staging(self) -> bool:
        return getattr(self._local, "pending", None) is not None

    # 函数用途: 为本线程打开或复用一次查询的读取会话，最外层退出时关闭连接。
    @contextmanager
    def _read_session(self):
        session = getattr(self._reads, "session", None)
        if session is not None:
            yield session
            return
        session = _NodeReadSession(Path(self.root), self._segments)
        self._reads.session = session
        try:
            yield session
        finally:
            self._reads.session = None
            session.close()

    # 函数用途: 单键查询；带预算或暂存时沿原实现，其余在读取会话内复用连接与记忆。
    def get(self, reference, key: str, *, read_budget=None):
        if read_budget is not None or self._staging():
            return super().get(reference, key, read_budget=read_budget)
        with _index_query_timer(), self._read_session():
            return super().get(reference, key)

    # LLM: 与原深度优先 get_many 同一结果，坏节点照常抛错；按层批量读取让同层节点共用一次连接并按段卷分组，避免原实现
    #   每节点开关两条 SQLite 连接。带取消检查的调用方（可中断的压缩/后台路径）与写批次暂存中一律沿原逐节点读取器，
    #   保持原“每读一个节点前检查一次取消”的响应粒度与可观测调用序列；Gateway 加载不带取消检查。
    # 函数用途: 按共享前缀批量点查，只读取请求键经过的分支。
    def get_many(self, reference, keys, *, check_cancelled=None):
        if check_cancelled is not None or self._staging():
            return super().get_many(reference, keys, check_cancelled=check_cancelled)
        with _index_query_timer(), self._read_session() as session:
            routes = {key: self._route(key) for key in dict.fromkeys(keys)}
            values = dict.fromkeys(routes)
            level = [(reference, list(routes))] if routes else []
            depth = 0
            while level:
                live = [(current, group) for current, group in level if current is not None]
                if not live:
                    break
                nodes = self._load_level(session, [current for current, _ in live])
                following = []
                for (_current, group), node in zip(live, nodes, strict=True):
                    if "entries" in node:
                        entries = node["entries"]
                        for key in group:
                            values[key] = entries.get(key)
                        continue
                    if depth == 64:
                        raise _invalid_immutable_index("immutable index depth exceeds hash width")
                    branches: dict[str, list] = {}
                    for key in group:
                        branches.setdefault(routes[key][depth], []).append(key)
                    children = node["children"]
                    following.extend((children.get(digit), matching) for digit, matching in branches.items())
                level = following
                depth += 1
            return values

    # 函数用途: 有序索引范围最大值查询；在读取会话内复用连接与记忆。
    def range_max(self, reference, boundary: str):
        if self._staging():
            return super().range_max(reference, boundary)
        with _index_query_timer(), self._read_session():
            return super().range_max(reference, boundary)

    # LLM: 只有本线程处于读取会话时才走加速读取；put/items 等会话外调用与带预算读取沿原实现。
    # 函数用途: 读取一个有界不可变节点。
    def _load(self, reference, *, read_budget=None):
        session = getattr(self._reads, "session", None)
        if session is None or read_budget is not None or self._staging():
            return super()._load(reference, read_budget=read_budget)
        return self._load_level(session, (reference,))[0]

    # LLM: 记忆命中仍重新解析出独立字典（调用方可改动返回节点）；未命中的同层节点先查段头再按段卷分组读取。
    # 函数用途: 读取一层节点，返回与引用同序的节点列表。
    def _load_level(self, session: _NodeReadSession, references):
        root_key = str(self.root)
        nodes: list = [None] * len(references)
        misses = []
        for position, reference in enumerate(references):
            ref = _reference(reference)
            memo_key = (root_key, session.scope, self.parts, ref["ref"])
            raw = _memo_get(memo_key)
            if raw is not None and len(raw) == ref["byte_length"]:
                nodes[position] = _node_body(raw)
            else:
                misses.append((position, reference, ref, memo_key))
        if misses:
            self._read_packed_level(session, misses, nodes)
        return nodes

    # LLM: 校验与原 read_packed 逐项相同（头存在、长度与封印、段内 sha256、节点长度与形状）。段索引 heads 以 path 为主键、
    #   items 以 (path, sha) 为主键、段卷 records 以 (original_relpath, sha256) 为主键，所以按层 IN 批量查询与原逐条
    #   fetchone 逐行相同。批量查询失败、头缺失或不合规、记录缺失/分片/损坏的节点不在此判错：记录先交原 _raw 逐条读取，
    #   仍不满足的节点全部交回原 _load，保留原有的旧散文件回退与错误类型。
    # 函数用途: 从段索引与段卷批量读取一层未命中节点并写入记忆。
    def _read_packed_level(self, session: _NodeReadSession, misses, nodes) -> None:
        delegate = []
        by_volume: dict[str, list] = {}
        heads = self._packed_heads(session, misses)
        # 按节点名（同命名空间下即段内路径序）分组，相邻键共用 B 树页；结果仍按引用原位置写回，不改变返回顺序。
        for item in sorted(misses, key=lambda item: item[2]["ref"]):
            head = heads.get(item[2]["ref"]) if heads is not None else None
            if head is None:
                delegate.append(item)
            else:
                by_volume.setdefault(head[0], []).append((item, head))
        for volume, items in sorted(by_volume.items()):
            try:
                segment = session.volume_db(volume)
            except _ERRORS:
                delegate.extend(item for item, _head_row in items)
                continue
            records = _packed_records(segment, [head[1] for _item, head in items])
            for item, (_volume, path, sha, size) in items:
                position, _reference_value, ref, memo_key = item
                try:
                    raw = records.get((path, sha, size)) if records is not None else None
                    if raw is None:
                        raw = _raw(segment, "records", session.root, path, sha, size)
                    elif hashlib.sha256(raw).hexdigest() != sha:
                        raise OSError("COMPACT_EVIDENCE_SEGMENT_DAMAGED：请保留原件并从备份核实段")
                    if len(raw) != ref["byte_length"]:
                        raise _invalid_immutable_index("immutable index byte length mismatches")
                    node = _node_body(raw)
                except _ERRORS:
                    delegate.append(item)
                    continue
                _memo_put(memo_key, raw)
                nodes[position] = node
        for position, reference, _ref, _memo_key in sorted(delegate, key=lambda item: item[0]):
            nodes[position] = CompactEvidenceIndex._load(self, reference)

    # LLM: 与原 _load 两次 read_packed 同一先后（先原路径、再两位分片别名）与同一长度/封印校验；返回 {节点名: (段卷,
    #   相对路径, sha256, 字节数)}，头缺失或不合规的节点不在结果中（交回原 _load，原实现此时走旧散文件回退）。
    #   打开段索引或批量查询本身失败时返回 None，由调用方把整层交回原读取器。
    # 函数用途: 按层批量查询一组节点在段索引中的可见版本。
    def _packed_heads(self, session: _NodeReadSession, misses):
        try:
            db = session.index_db()
            candidates = []
            for _position, _reference_value, ref, _memo_key in misses:
                name = ref["ref"]
                candidates.append((ref, _relative((*self.parts, name)), _relative((*self.parts, name[:2], name))))
            found = {}
            for chunk in _lookup_chunks([path for _ref, *paths in candidates for path in paths]):
                for path, volume, sha, size in db.execute(_PACKED_HEADS_SQL, chunk):
                    found[path] = (volume, sha, size)
        except _ERRORS:
            return None
        heads = {}
        for ref, first, alias in candidates:
            name, path, head = ref["ref"], first, found.get(first)
            if head is None:
                path, head = alias, found.get(alias)
            if head is None:
                continue
            volume, sha, stored = head
            if (type(stored) is not int or not 0 < stored <= min(ref["byte_length"], _MAX_RECORD_BYTES)
                    or (_NODE.fullmatch(name) and sha != name[:-5])):
                continue
            heads[name] = (volume, path, sha, stored)
        return heads


_LOOKUP_PLACEHOLDERS = ",".join("?" * _PACKED_LOOKUP_BATCH_COUNT)
_PACKED_HEADS_SQL = ("SELECT h.path,i.volume,i.sha,i.size FROM heads h JOIN items i ON i.path=h.path AND i.sha=h.sha "
                     f"WHERE h.path IN ({_LOOKUP_PLACEHOLDERS})")
_PACKED_RECORDS_SQL = ("SELECT original_relpath,sha256,size,raw FROM records "
                       f"WHERE original_relpath IN ({_LOOKUP_PLACEHOLDERS}) AND span IS NULL AND length(raw)=size")


# 函数用途: 把去重后的查询参数按固定个数分块，末块以首个参数补齐（重复参数不改变 IN 的结果）。
def _lookup_chunks(values):
    unique = list(dict.fromkeys(values))
    for start in range(0, len(unique), _PACKED_LOOKUP_BATCH_COUNT):
        chunk = unique[start:start + _PACKED_LOOKUP_BATCH_COUNT]
        yield chunk + [chunk[0]] * (_PACKED_LOOKUP_BATCH_COUNT - len(chunk))


# LLM: 只批量取内联完整记录（span 为空且长度等于 size，与原 _raw 的内联分支同一条件）；分片、缺失或不合规记录不在结果中，
#   由调用方交原 _raw 逐条读取。批量查询失败返回 None，调用方整卷逐条走原 _raw。
# 函数用途: 按层批量读取一组相对路径在某个段卷中的内联记录，键为 (相对路径, sha256, 字节数)。
def _packed_records(segment, paths):
    found = {}
    try:
        for chunk in _lookup_chunks(paths):
            for path, sha, size, raw in segment.execute(_PACKED_RECORDS_SQL, chunk):
                found[(path, sha, size)] = raw
    except _ERRORS:
        return None
    return found

__all__ = [
    "COMPACT_EVIDENCE_NODE_MEMO_MAX_BYTES",
    "COMPACT_EVIDENCE_NODE_MEMO_MAX_NODES",
    "CachedCompactEvidenceIndex",
    "CompactCheckpointRequest",
    "LiveToolCompactCheckpointRequest",
    "scoped_compact_checkpoint_id",
    "committed_compact_checkpoint_chain",
    "committed_live_tool_compact_source_refs",
    "write_live_tool_compact_checkpoint",
    "write_compact_checkpoint",
    "clear_compact_evidence_node_memo",
    "compact_evidence_node_memo_stats",
]
