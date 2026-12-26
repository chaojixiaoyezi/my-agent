# LLM: 自动晋升须先核来源、权威、证据并完整快照CAS审核；原quota→policy→candidate→formal/index/mark及condense不拆。
# 模块用途: 唯一候选晋升算法，合格候选自动归档；C不缓存source、不将长业务或费用搬进Root。
from __future__ import annotations

"""统一候选证据审核、冲突裁决和正式晋升服务。"""

# LLM: 正式晋升仅经本服务；自动审核与人工审核共守原quota/policy/candidate锁、证据及精确目标CAS，AGENTS禁写。
# 模块用途: 核验候选后沿原正式仓库归档并标promoted，保留人工审核与已提交删除恢复。

import hashlib
import json
import logging
import re
import sqlite3
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Protocol

from ..backends.bounded_call import BoundedCallExitUnconfirmedError
from ..capability.persona_repository import (
    PersonaMutationRequest,
    PersonaRepository,
    _mutate_persona_document,
    persona_entry_id,
)
from ..common.cache_freshness import cache_entry_trustworthy
from ..common.global_write_commit import GlobalWriteCommitUnavailable
from ..common.json_io import (
    locked_json_path,
    read_json_object_report,
    write_json_file_atomic_unlocked,
)
from ..common.step_looks import step_real_path
from ..common.tool_index_stream import (
    InvalidToolIndexObject,
    tool_index_prescreen_pattern,
)
from ..conversation.learning_source import projection_is_learnable
from ..io.cursor_cache import CursorCache, file_stamp
from ..user_space.owner_policy import read_learning_exclusions
from ..user_space.owner_quota import (
    OwnerQuotaAdmission,
    OwnerQuotaExceeded,
    OwnerQuotaLockContention,
)
from ..user_space.tool_output_index import (
    iter_decoded_tool_index_objects,
    tool_output_index_paths_for_lookup,
)
from . import project_bindings
from .candidate_models import (
    _MAX_CONTENT_CHARS,
    MEMORY_VALIDITY_CONFLICT,
    CandidateObservation,
    MemoryCandidate,
    MemoryScope,
    host_promotion_mode,
    normalize_reference_list,
    normalized_validity_window,
    stable_candidate_id,
)
from .candidates import (
    PROMOTION_BATCH_MAX_COUNT,
    CandidateService,
    CandidateStateChangedError,
    _unique_candidate_batch,
    bounded_candidate_batch,
)
from .jsonl import (
    JsonlMemory,
    MemoryLibraryWriteCapExceeded,
    MemoryRecord,
    MemorySubjectConflict,
    MemoryVersionConflict,
    _managed_learning_policy_block,
    _managed_policy_scope,
)
from .learning_exclusions import excluded_candidate_ids
from .lessons import (
    HotRuleRepository,
    LessonHeatUnavailableError,
    LessonRepository,
    LessonRoutingPendingError,
    lesson_heat_rows,
)
from .operations import memory_content_hash, normalized_memory_content
from .promotion_supersede import AUTO_SUPERSEDED_REASON, bind_same_subject_supersession
from .security import redact_memory_quote

# LLM: working_agreement 第 1 期起与事实/事件/项目同走唯一长期库（JSONL），不再写 AGENTS。
_LONG_TERM_REF_PREFIX = "memory/long_term/memory.jsonl#"
_LONG_TERM_TARGET_TYPES = frozenset({"long_term_fact", "event", "project", "working_agreement"})
_AUTOMATIC_PROMOTION: ContextVar[tuple[int, str] | None] = ContextVar("automatic_memory_promotion", default=None)
# 默认补全可与批准合并写；公开补全口被显式覆盖时仍须沿其原契约执行。
_DEFAULT_FILL_LONG_TERM_TARGET = CandidateService.fill_long_term_target

# 写路径查重:表述变体(LCS 覆盖率)与长度差双闸,只合并"逐字近重复"的同一断言,
# 绝不把不同事实(加信息/换词义)并掉——漏并多存一条,误并丢信息,后者更糟。

# 英文关键词最短 3 个字符：太短没有区分度；只收 ASCII 词面，用于 BM25 跨语言命中。
_EN_KEYWORD_MIN_LEN_CHARS = 3
# 每条记录最多保留 12 个英文关键词：关键词集合有界。
_EN_KEYWORD_MAX_COUNT = 12
_EN_KEYWORD_STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "from", "that", "this", "have", "has",
        "was", "were", "will", "would", "should", "could", "about", "into",
    }
)


# LLM: 工具证据结果由 Tool Agent 权威接口提供；Memory 不读取模型文字或自建工具成功状态机。
# 类用途: 表示一次 operation/call 的已核验终态和 canonical ref。
@dataclass(frozen=True)
class VerifiedToolEvidence:
    successful: bool
    terminal_status: str
    canonical_ref: dict[str, object]
    effect_outcome: str = ""
    # 参数只供本次证据核对，不进入 Candidate/promotion_ref 或对模型回放。
    parameters: dict[str, object] = field(default_factory=dict, repr=False, compare=False)


# LLM: Protocol 是 Memory 对工具模块的唯一依赖面，具体 ledger/状态字段仍归 Tool Agent。
# 类用途: 由工具运行层按 operation_id/call_id 核验正式成功终态。
class ToolEvidenceVerifier(Protocol):
    # LLM: 实现必须查询 Tools 权威账本并返回 typed 终态，不能信任候选自填的 status。
    # 函数用途: 核验一条工具证据引用是否对应真实成功终态。
    def verify(self, ref: dict[str, object]) -> VerifiedToolEvidence | None: ...


# LLM: 消息核验必须回到 ConversationStore；候选内保存的 role/hash/quote 不是自证。
# 类用途: 由 owner ConversationStore 精确核验 user_explicit 来源。
class MessageEvidenceVerifier(Protocol):
    # LLM: 实现必须查询当前 owner ConversationStore 并核对 message/thread/role/hash/quote。
    # 函数用途: 核验一条 user_explicit 消息引用。
    def verify(self, ref: dict[str, object]) -> dict[str, object] | None: ...


# LLM: 缺少 Tool Agent verifier 时 tool_verified 自动/手动晋升都 fail closed。
# 类用途: 默认工具证据核验器。
class RejectingToolEvidenceVerifier:
    # LLM: 没有正式 Tools 适配器时固定拒绝，不能降级信任模型声明。
    # 函数用途: 对无法核验的工具引用返回未通过。
    def verify(self, ref: dict[str, object]) -> VerifiedToolEvidence | None:
        del ref
        return None


# LLM: 缺少 ConversationStore 时 user_explicit 不得靠候选自称升级为事实。
# 类用途: 默认消息证据核验器。
class RejectingMessageEvidenceVerifier:
    # LLM: 没有 ConversationStore 适配器时固定拒绝，不能用候选字段自证 user_explicit。
    # 函数用途: 对无法核验的消息引用返回未通过。
    def verify(self, ref: dict[str, object]) -> dict[str, object] | None:
        del ref
        return None


# LLM: 依赖对象列明晋升使用的全部规范权威以代替宽构造器，不包含替代持久化回调。
# 类用途: 汇总 Candidate、长期记忆、Persona、lesson、HOT 与证据核验器。
@dataclass(frozen=True)
class MemoryPromotionDependencies:
    candidates: CandidateService
    long_term: JsonlMemory
    persona: PersonaRepository
    lessons: LessonRepository
    hot: HotRuleRepository
    message_verifier: MessageEvidenceVerifier | None = None
    tool_verifier: ToolEvidenceVerifier | None = None
    # LLM: 学习排除复核的会话绑定来源（conversation_store）；None 时提交路径不做名单复核，
    #   保持既有调用方行为，接线后提交在 policy 锁内复核（mc4-3103）。
    exclusion_store: object | None = None
    # LLM: 程序性 Skill 候选入队委托；None 时使用同 owner 下的 SkillLearningStore FIFO 队列。
    skill_carrier_enqueue: Callable[[Iterable[MemoryCandidate]], Mapping[str, object]] | None = None


# LLM: 重复门槛策略不可变且独立于仓库，避免配置或测试把 lesson 门槛误用于 HOT。
# 类用途: 保存 lesson/HOT 重复证据门槛。
@dataclass(frozen=True)
class MemoryPromotionPolicy:
    lesson_min_occurrences: int = 2
    hot_min_occurrences: int = 3


# LLM: 此适配器优先读取运行门账本；只有原审计早于 operation_id 字段的精确旧调用身份才回退到规范 owner 工具输出索引。
# 类用途: 按 owner/run/operation 或唯一的 run/call 归档核验工具成功终态。
class LocalStoreToolEvidenceVerifier:
    # LLM: owner_id 是不可变核验边界；owner_root 只读，仅从规范 blobs/tool_outputs 索引补全旧证据。
    # 函数用途: 初始化工具账本与 owner 私有归档的只读 Memory 适配器。
    def __init__(
        self,
        ledger_store: object,
        *,
        owner_id: str,
        owner_root: str | Path | None = None,
    ) -> None:
        self.ledger_store = ledger_store
        self.owner_id = str(owner_id or "").strip()
        self.owner_root = (
            step_real_path(Path(owner_root).expanduser())
            if str(owner_root or "").strip()
            else None
        )

    # LLM: 候选的状态与副作用字段仅供参考，精确账本证据优先；归档回退必须匹配唯一运行/调用/工具身份及类型化成功操作事实。
    # LLM: C实际LocalStore连接出生native不得被宽catch变成缺证据，普通读取失败仍原fallback，不新增证据状态。
    # 函数用途: 核验原工具终态，保实际来源拒绝对象与原档案回退边界。
    def verify(self, ref: dict[str, object]) -> VerifiedToolEvidence | None:
        owner_id = str(ref.get("owner_id") or "").strip()
        run_id = str(ref.get("run_id") or "").strip()
        operation_id = str(ref.get("operation_id") or "").strip()
        if not self.owner_id or owner_id != self.owner_id or not run_id:
            return None
        reader = getattr(self.ledger_store, "get_runtime_gate_ledger", None)
        record = None
        if operation_id and callable(reader):
            try:
                record = reader(run_id=run_id, operation_id=operation_id)
            except Exception:
                record = None
        if record is not None:
            return _verified_runtime_gate_record(self.owner_id, ref, record)
        return self._verify_owner_tool_archive(ref, run_id=run_id)

    # LLM: 旧原始审计可能缺 operation_id 而 owner 工具索引仍保留；只解析唯一精确调用身份，歧义或坏 JSON 均保守拒绝。
    # 函数用途: 从 owner 工具输出索引补核验旧 run/call/tool 引用。
    def _verify_owner_tool_archive(
        self,
        ref: dict[str, object],
        *,
        run_id: str,
    ) -> VerifiedToolEvidence | None:
        if self.owner_root is None:
            return None
        call_id = str(ref.get("tool_call_id") or ref.get("call_id") or "").strip()
        tool_name = str(ref.get("tool_name") or ref.get("tool") or "").strip()
        claimed_operation_id = str(ref.get("operation_id") or "").strip()
        if not call_id or not tool_name:
            return None
        matches = _owner_tool_archive_matches(
            self.owner_root,
            _ToolArchiveMatch(run_id, call_id, tool_name, claimed_operation_id),
        )
        by_identity: dict[str, dict[str, object]] = {}
        for item in matches:
            identity = str(item.get("scoped_call_id") or f"{run_id}:{call_id}").strip()
            by_identity[identity] = item
        if len(by_identity) != 1:
            return None
        row = next(iter(by_identity.values()))
        operation = row.get("tool_operation")
        execution = row.get("tool_execution")
        if not isinstance(operation, dict) or not isinstance(execution, dict):
            return None
        resolved_operation_id = str(operation.get("operation_id") or "").strip()
        successful = (
            row.get("ok") is True
            and str(row.get("status") or "").strip().lower()
            in {"ok", "done", "succeeded"}
            and str(operation.get("status") or "").strip().lower() == "succeeded"
            and execution.get("handler_executed") is True
            and bool(resolved_operation_id)
        )
        parameters = row.get("parameters")
        return VerifiedToolEvidence(
            successful=successful,
            terminal_status="succeeded" if successful else "failed",
            canonical_ref={
                "owner_id": self.owner_id,
                "run_id": run_id,
                "operation_id": resolved_operation_id,
                "call_id": call_id,
                "tool": tool_name,
                "status": "succeeded" if successful else str(row.get("status") or ""),
                "source": "tool_output_index",
            },
            effect_outcome="confirmed" if successful else "unknown",
            parameters=dict(parameters) if isinstance(parameters, dict) else {},
        )


# LLM: 适配器只显式把旧账本终态 done 迁移为规范 ToolResult 终态 succeeded，不接受其他别名或正文推断。
# 函数用途: 将一条 runtime gate 记录投影成 Memory 的规范工具证据。
def _verified_runtime_gate_record(
    owner_id: str,
    ref: dict[str, object],
    record: object,
) -> VerifiedToolEvidence:
    raw_status = str(getattr(record, "status", "") or "").strip().lower()
    successful = raw_status in {"succeeded", "done"}
    terminal_status = "succeeded" if successful else raw_status
    parameters = getattr(record, "parameters", {})
    canonical = {
        "owner_id": owner_id,
        "run_id": str(getattr(record, "run_id", "") or ""),
        "operation_id": str(getattr(record, "operation_id", "") or ""),
        "tool": str(getattr(record, "tool", "") or ""),
        "status": terminal_status,
    }
    call_id = str(ref.get("call_id") or ref.get("tool_call_id") or "").strip()
    if call_id:
        canonical["call_id"] = call_id
    effect_source_ref = str(ref.get("effect_source_ref") or "").strip()
    if effect_source_ref:
        canonical["effect_source_ref"] = effect_source_ref
    return VerifiedToolEvidence(
        successful=successful,
        terminal_status=terminal_status,
        canonical_ref=canonical,
        effect_outcome="confirmed" if successful else "unknown",
        parameters=dict(parameters) if isinstance(parameters, dict) else {},
    )


# LLM: 原四元匹配条件打包传递，归属仍由owner根与结构化字段证明，不从正文或字节预筛推断成功。
# 类用途: 保存记忆晋升要核对的run/call/tool/operation身份。
@dataclass(frozen=True)
class _ToolArchiveMatch:
    run_id: str
    call_id: str
    tool_name: str
    operation_id: str


# LLM: 共用唯一索引读取器，任一坏JSON/非对象/IO/UTF-8仍拒绝该文件；语法校验不构造无关历史对象。
# 函数用途: 按原owner边界和四元身份流式筛选工具证据，不保存整份索引。
def _owner_tool_archive_matches(owner_root: Path, query: _ToolArchiveMatch) -> list[dict[str, object]]:
    prescreen = next((pattern for value in (query.run_id, query.call_id, query.operation_id, query.tool_name)
                      if (pattern := tool_index_prescreen_pattern((value,))) is not None), None)
    matches: list[dict[str, object]] = []
    for path in tool_output_index_paths_for_lookup(owner_root):
        matches.extend(_archive_file_matches(path, query, prescreen))
    return matches


# LLM: 文件级拒绝必须在扫描结束后提交候选；异常只吞原read_jsonl_objects_report会报告的IO/UTF-8和对象坏行。
# 函数用途: 验证一个索引文件并返回精确身份匹配的记录，坏文件没有部分证据。
def _archive_file_matches(path: Path, query: _ToolArchiveMatch, prescreen: re.Pattern[bytes] | None) -> list[dict[str, object]]:
    try:
        lines = iter_decoded_tool_index_objects(path, prescreen, validate_objects=True)
        return [row for _, row in lines if _archive_record_matches(row, query)]
    except (OSError, UnicodeDecodeError, InvalidToolIndexObject):
        return []


# LLM: 对象合法性由全行校验保证；精确比较保持原str/or/strip及嵌套operation_id规则，重复项仍保留。
# 函数用途: 判断一条工具索引记录是否对应需要核验的旧工具调用。
def _archive_record_matches(row: dict[str, object], query: _ToolArchiveMatch) -> bool:
    if not isinstance(row, dict):
        return False
    operation = row.get("tool_operation")
    operation_id = str(operation.get("operation_id") or "").strip() if isinstance(operation, dict) else ""
    return (str(row.get("run_id") or "").strip() == query.run_id
            and str(row.get("call_id") or "").strip() == query.call_id
            and str(row.get("tool") or "").strip() == query.tool_name
            and (not query.operation_id or operation_id == query.operation_id))


# LLM: verifier 流式查一条真实消息并核验 thread/role/hash/quote，不把整段原话返回调用方。
# 类用途: 将 ConversationStore 接到 PromotionService 的 typed evidence contract。
class ConversationMessageEvidenceVerifier:
    # LLM: 缓存只保存最多256个文件/消息键、每键8份已核验短quote证明，不保留完整消息对象或正文。
    # 函数用途: 初始化当前owner只读消息核验器及可随时丢弃的有界证明缓存。
    def __init__(self, conversation_store: object) -> None:
        self.conversation_store = conversation_store
        self._proof_cache = CursorCache(256)

    # LLM: 命中仍逐次核对hash/role/quote；新quote、文件变更或无真实路径时回原Store，缓存不能授权另一消息。
    # 函数用途: 核验消息证据，稳定文件重复引用复用最小证明，不复制或缓存历史正文。
    def verify(self, ref: dict[str, object]) -> dict[str, object] | None:
        thread_id = str(ref.get("thread_id") or "").strip()
        message_id = str(ref.get("message_id") or "").strip()
        messages = getattr(self.conversation_store, 'messages', None)
        reader = getattr(messages, 'by_id_report', None)
        if not thread_id or not message_id or not callable(reader):
            return None
        key = self._file_key(thread_id, message_id)
        quote = str(ref.get("quote") or "").strip()
        cached = self._proof_cache.get(key) if key is not None else None
        reader_identity = getattr(reader, "__func__", reader)
        proofs = cached[1] if cached is not None and cached[0] is reader_identity else {}
        proof = proofs.get(quote)
        if proof is not None:
            return dict(proof) if _proof_matches(ref, proof) else None
        message, errors = reader(thread_id, message_id)
        if (errors or message is None or str(getattr(message, "thread_id", "")) != thread_id
                or str(getattr(message, "message_id", "")) != message_id):
            return None
        content = str(message.content or "")
        redacted_content = redact_memory_quote(content)
        content_hash = "sha256:" + hashlib.sha256(content.encode("utf-8", "replace")).hexdigest()
        claimed_hash = str(ref.get("content_hash") or "")
        if (
            claimed_hash != content_hash
            or not quote
            or len(quote) > 300
            or (quote not in content and quote not in redacted_content)
        ):
            return None
        claimed_role = str(ref.get("role") or message.role)
        if claimed_role != str(message.role):
            return None
        proof = {
            "message_id": message_id,
            "thread_id": thread_id,
            "role": str(message.role),
            "channel": str(message.channel),
            "content_hash": content_hash,
            "quote": quote,
            "created_at": float(message.created_at),
        }
        if key is not None:
            if key != self._file_key(thread_id, message_id):
                return None
            proofs = {**proofs, quote: dict(proof)}
            if len(proofs) > 8:
                proofs.pop(next(iter(proofs)))
            self._proof_cache.put(key, (reader_identity, proofs))
        return proof

    # LLM: 只用当前Store canonical路径和五字段stamp；近期文件与没有真实文件路径的替身不缓存。
    # 函数用途: 按Store实例、根目录、线程和消息隔离证据证明，文件改写/替换后自然失效。
    def _file_key(self, thread_id: str, message_id: str):
        try:
            storage = self.conversation_store.storage
            path = storage.message_path(thread_id)
            stamp = file_stamp(path.stat())
            if cache_entry_trustworthy(stamp.mtime_ns):
                return id(self.conversation_store), str(storage.root), thread_id, message_id, stamp
        except (AttributeError, OSError, TypeError, ValueError):
            pass
        return None


# LLM: 只复用已由原消息核验的短标量证明，调用方当前声明仍须逐项匹配；不读正文、不写任何账本。
# 函数用途: 判断重复引用是否与缓存的同一hash、角色和短引文完全一致。
def _proof_matches(ref: dict, proof: dict) -> bool:
    return (str(ref.get("content_hash") or "") == proof["content_hash"]
            and str(ref.get("role") or proof["role"]) == proof["role"]
            and str(ref.get("quote") or "").strip() == proof["quote"])


_FEEDBACK_REVIEW_PREFIX = "memory_feedback_review_pending:"
_FEEDBACK_REVIEW_END = "memory_feedback_review_pending;"
_FEEDBACK_REVIEW_DONE = "memory_feedback_review_done:"
_FEEDBACK_REVIEW_CURSOR = "memory_feedback_review_cursor"
_FEEDBACK_NOTE_PREFIX = "memory_feedback_note:"


def _feedback_review_scope(record):
    from .recall import dream_relocation_attributes

    attrs = dream_relocation_attributes(record)
    try:
        return MemoryScope.for_new_observation({key: attrs.get(key) for key in ("scope_type", "scope_key")})
    except ValueError:
        return None


def _feedback_metadata(conn, key):
    row = conn.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
    return row[0] if row is not None else ""


def register_memory_feedback(runtime_db, *, record: MemoryRecord, version: int, verdict: str,
                             task_identity: str, note: str):
    """Commit the first receipt, note and validated review scope together."""
    entry_id = record.entry_id
    receipt_id = hashlib.sha256(f"{entry_id}\0{version}\0{task_identity}".encode()).hexdigest()
    note_key = _FEEDBACK_NOTE_PREFIX + receipt_id
    pending_key = _FEEDBACK_REVIEW_PREFIX + receipt_id
    with runtime_db.transaction() as conn:
        inserted = False
        if record.version == version:
            inserted = conn.execute(
                "INSERT INTO memory_feedback_receipts (receipt_id, entry_id, version, verdict, task_identity, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(entry_id, version, task_identity) DO NOTHING",
                (receipt_id, entry_id, version, verdict, task_identity, time.time()),
            ).rowcount == 1
        pending = _feedback_metadata(conn, pending_key)
        if record.version != version and not pending:
            return None
        receipt = conn.execute(
            "SELECT receipt_id, entry_id, version, verdict, task_identity, created_at "
            "FROM memory_feedback_receipts WHERE receipt_id=?", (receipt_id,),
        ).fetchone()
        if receipt is None:
            return None
        if inserted and note:
            conn.execute("INSERT INTO metadata (key, value) VALUES (?, ?)", (note_key, note))
        saved_note = _feedback_metadata(conn, note_key)
        published = _feedback_metadata(conn, _FEEDBACK_REVIEW_DONE + receipt_id)
        if not pending and not published and record.version == version:
            scope = _feedback_review_scope(record)
            if inserted and scope is None:
                scope = MemoryScope("personal", "personal")
            # An older receipt can be backfilled only from its exact, explicitly scoped formal version.
            if scope is not None:
                pending = json.dumps(scope.to_dict())
                conn.execute("INSERT INTO metadata (key, value) VALUES (?, ?)", (pending_key, pending))
    return dict(receipt), inserted, saved_note, pending, published


def has_pending_memory_feedback_reviews(conn) -> bool:
    return conn.execute(
        "SELECT 1 FROM metadata WHERE key >= ? AND key < ? LIMIT 1",
        (_FEEDBACK_REVIEW_PREFIX, _FEEDBACK_REVIEW_END),
    ).fetchone() is not None


def _pending_memory_feedback_page(conn, *, after, limit):
    return conn.execute(
        "SELECT f.*, m.key AS pending_key, m.value AS pending_scope, n.value AS note "
        "FROM metadata AS m LEFT JOIN memory_feedback_receipts AS f "
        "ON f.receipt_id=substr(m.key, ?) "
        "LEFT JOIN metadata AS n ON n.key=? || f.receipt_id "
        "WHERE m.key > ? AND m.key < ? ORDER BY m.key LIMIT ?",
        (len(_FEEDBACK_REVIEW_PREFIX) + 1, _FEEDBACK_NOTE_PREFIX, after, _FEEDBACK_REVIEW_END, limit),
    ).fetchall()


def recover_memory_feedback_reviews(runtime_db, candidates, *, limit):
    """Repair one indexed page, with SQLite closed before candidate publication."""
    from ..io.readonly_sqlite import readonly_sqlite_connection

    limit = min(PROMOTION_BATCH_MAX_COUNT, max(1, limit))
    with readonly_sqlite_connection(runtime_db.db_path, require_private_directory=False) as conn:
        conn.row_factory = sqlite3.Row
        after = _feedback_metadata(conn, _FEEDBACK_REVIEW_CURSOR)
        if not after.startswith(_FEEDBACK_REVIEW_PREFIX):
            after = _FEEDBACK_REVIEW_PREFIX
        rows = _pending_memory_feedback_page(conn, after=after, limit=limit)
        if not rows and after != _FEEDBACK_REVIEW_PREFIX:
            rows = _pending_memory_feedback_page(conn, after=_FEEDBACK_REVIEW_PREFIX, limit=limit)
    for row in rows:
        try:
            if row["receipt_id"] is None:
                raise ValueError("MEMORY_FEEDBACK_RECEIPT_MISSING")
            materialize_memory_feedback_review(
                runtime_db, candidates, receipt=dict(row), note=row["note"] or "",
                pending=row["pending_scope"],
            )
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            logging.getLogger(__name__).warning(
                "MEMORY_FEEDBACK_REVIEW_PENDING receipt_id=%s error_type=%s next_action=retry_owner_maintenance",
                row["receipt_id"], type(exc).__name__,
            )
    if rows:
        # Resume after the attempted page so persistent failures cannot starve later receipts.
        with runtime_db.transaction() as conn:
            conn.execute(
                "INSERT INTO metadata (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (_FEEDBACK_REVIEW_CURSOR, rows[-1]["pending_key"]),
            )


def project_memory_feedback_hints(runtime_db, entries: list[dict[str, object]]) -> dict[str, object] | None:
    """为可见条目的确切版本附加只读提示，按冷热检索页大小批量点查。"""
    if runtime_db is None or not entries:
        return None
    from ..io.readonly_sqlite import readonly_sqlite_connection

    keys = [(str(entry["entry_id"]), int(entry["version"])) for entry in entries]
    pairs = ", ".join("(?, ?)" for _ in keys)
    try:
        with readonly_sqlite_connection(runtime_db.db_path, require_private_directory=False) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                f"WITH requested(entry_id, version) AS (VALUES {pairs}) "
                "SELECT f.receipt_id, f.entry_id, f.version, f.verdict, f.created_at "
                "FROM requested AS r JOIN memory_feedback_receipts AS f ON f.receipt_id = ("
                "SELECT receipt_id FROM memory_feedback_receipts WHERE entry_id=r.entry_id AND version=r.version "
                "ORDER BY created_at DESC, receipt_id DESC LIMIT 1)",
                tuple(value for key in keys for value in key),
            ).fetchall()
    except (sqlite3.Error, OSError) as exc:
        return {"status": "unavailable", "error_code": "TOOL_EXECUTION_FAILED", "error_type": type(exc).__name__,
                "hint": "可继续核对正式条目，稍后重试以读取纠正线索。"}
    hints = {(row["entry_id"], row["version"]): dict(row) for row in rows}
    for entry, key in zip(entries, keys, strict=True):
        if key in hints:
            entry["feedback"] = hints[key]
    return None


def materialize_memory_feedback_review(runtime_db, candidates, *, receipt, note, pending):
    """Acknowledge the receipt only after its exact candidate is durable."""
    receipt_id = str(receipt["receipt_id"])
    scope = MemoryScope.for_new_observation(json.loads(pending))
    content = f"核对记忆条目 {receipt['entry_id']} 的第 {receipt['version']} 版，反馈为 {receipt['verdict']}。"
    if note:
        content += f" 说明：{note}"
    observed_at = datetime.fromtimestamp(float(receipt["created_at"]), timezone.utc).isoformat()
    observation = CandidateObservation(
        candidate_type="discard", origin="model_inferred", content=content[:_MAX_CONTENT_CHARS], scope=scope,
        subject_key=f"memory-feedback.{receipt_id}", proposed_action="none", promotion_target="none",
        target_entry_id=str(receipt["entry_id"]), target_entry_version=int(receipt["version"]),
        observation_id=receipt_id, observed_at=observed_at,
        evidence_refs=({"kind": "memory_feedback", "ref_id": receipt_id, "entry_id": str(receipt["entry_id"]),
                        "version": int(receipt["version"]), "verdict": receipt["verdict"]},),
        source_task_ids=(str(receipt["task_identity"]),),
    )
    candidate_id = stable_candidate_id(
        candidate_type=observation.candidate_type, content=observation.content, subject_key=observation.subject_key,
        scope=scope, proposed_action=observation.proposed_action, target_entry_id=observation.target_entry_id,
    )
    try:
        candidate = candidates.get(candidate_id)
    except KeyError:
        candidates.observe(observation)
        candidate = candidates.get(candidate_id)
    if (candidate.candidate_id != candidate_id or candidate.subject_key != observation.subject_key
            or candidate.target_entry_id != observation.target_entry_id
            or candidate.target_entry_version != observation.target_entry_version
            or candidate.scope != scope.to_dict() or candidate.promotion_target != "none"
            or candidate.proposed_action != "none"):
        raise ValueError("MEMORY_FEEDBACK_REVIEW_IDENTITY_MISMATCH")
    with runtime_db.transaction() as conn:
        removed = conn.execute("DELETE FROM metadata WHERE key=? AND value=?",
                               (_FEEDBACK_REVIEW_PREFIX + receipt_id, pending)).rowcount
        if removed:
            conn.execute("INSERT INTO metadata (key, value) VALUES (?, ?)",
                         (_FEEDBACK_REVIEW_DONE + receipt_id, candidate_id))
    return candidate_id, candidate.status


# LLM: result 只说明机器决策和正式 ref，不包含候选或历史记忆正文。
# 类用途: 给 CLI、Curator 和测试返回统一晋升结果。
@dataclass(frozen=True)
class MemoryPromotionResult:
    candidate_id: str
    promoted: bool
    status: str
    reason_code: str
    promotion_ref: str = ""
    formal_memory_changed: bool = False
    # 自动同主题替换时被替换的旧条目身份（entry_id/version/content_hash，不含正文）；其它情况为 None。
    superseded: dict[str, object] | None = None
    project_binding_status: str = ""
    target_entry_id: str = ""
    target_entry_version: int | None = None

    # LLM: 结果只序列化决策码和正式ref；未新增提交时省略变更标志、没有替换时省略 superseded，保持旧消费者字段兼容。
    # 函数用途: 将晋升结果转换为 CLI/Curator 可消费字典。
    def to_dict(self) -> dict[str, object]:
        payload = asdict(self)
        if not self.formal_memory_changed:
            payload.pop("formal_memory_changed")
        if not self.project_binding_status:
            payload.pop("project_binding_status")
        if not self.target_entry_id:
            payload.pop("target_entry_id")
        if self.target_entry_version is None:
            payload.pop("target_entry_version")
        if self.superseded is None:
            payload.pop("superseded")
        return payload


# LLM: 提交上下文显式携带外层 quota；不把准入藏在 service 的可变属性中，线程间不会串用。
# 类用途: 保存一次提交的审阅者、确认事实和已领取的配额准入。
@dataclass(frozen=True)
class _PromotionWriteContext:
    reviewer: str
    confirmed: bool
    admission: OwnerQuotaAdmission


# LLM: 正式目标写入处显式携带副作用事实；引用被复用不等于本轮写入。
# 类用途: 区分实际提交与仅采用已有正式引用。
@dataclass(frozen=True)
class _TargetCommit:
    reference: str
    changed: bool
    # 自动同主题替换时记录被替换旧条目的身份；普通提交为 None。
    superseded: dict[str, object] | None = None
    project_binding_status: str = ""


# LLM: 四种目标共用唯一仓库，接收已经取得的外层配额准入。
# 类用途: 执行正式目标写入，不重复获取 owner quota 锁。
class _PromotionCommitMixin:
    # LLM: 每个正式目标只有一个repository，正式变更只取其锁内回执；引用复用不能猜成一次新写入。
    # 函数用途: 提交目标并返回正式引用及本次真实写入事实。
    def _commit_target(
        self,
        candidate: MemoryCandidate,
        context: _PromotionWriteContext,
    ) -> _TargetCommit:
        target = _promotion_target(candidate)
        if target == "long_term":
            return self._commit_long_term(candidate, context.admission)
        if target in {"user", "soul", "agents"}:
            return self._commit_persona(
                candidate,
                target,
                context,
            )
        if target == "lesson":
            if str(candidate.proposed_action or "").strip().lower() == "remove":
                raise ValueError("LESSON_ACTION_UNSUPPORTED")
            if _is_skill_carrier_candidate(candidate):
                raise _PromotionBlocked(candidate.status, "SKILL_CARRIER_REQUIRED")
            _ensure_lesson_not_tombstoned(self, candidate)
            if candidate.proposed_action in {"replace", "merge"}:
                lesson, changed = self.lessons.supersede_with_receipt(
                    candidate,
                    target_lesson_id=candidate.target_entry_id,
                    hot=self.hot,
                    expected_revision=candidate.target_entry_version,
                    min_occurrences=self.lesson_min_occurrences,
                )
            else:
                lesson, changed = self.lessons.promote_with_receipt(
                    candidate,
                    min_occurrences=self.lesson_min_occurrences,
                )
            return _TargetCommit(lesson.path + "#" + lesson.lesson_id, changed)
        if target == "hot":
            _ensure_lesson_not_tombstoned(self, candidate)
            lock_cm = (
                self.lessons.lifecycle_lock()
                if hasattr(self.lessons, "lifecycle_lock")
                else nullcontext()
            )
            with lock_cm:
                lesson = self.lessons.get(candidate.target_entry_id)
                if getattr(lesson, "status", "active") != "active":
                    raise ValueError("HOT_TARGET_ARCHIVED_OR_MISSING")
                # 热度快照在进 HOT 写锁前无锁读取一次，HOT 锁内不再取 lesson/routing 锁。
                hot, changed = self.hot.promote_with_receipt(
                    candidate,
                    lesson=lesson,
                    min_occurrences=self.hot_min_occurrences,
                    heat_rows=lesson_heat_rows(self.lessons),
                )
            return _TargetCommit("memory-hot.md#" + hot.hot_id, changed)
        raise ValueError(f"candidate promotion_target {target!r} is not promotable")

    # LLM: subject 冲突只在同 scope 内；新时间不能覆盖，replace/remove 必须精确 target_entry_id。
    # 函数用途: 按 proposed_action 分发长期记忆提交。
    def _commit_long_term(self, candidate: MemoryCandidate, admission: OwnerQuotaAdmission) -> _TargetCommit:
        if candidate.candidate_type not in _LONG_TERM_TARGET_TYPES:
            raise ValueError("candidate type cannot be stored in long_term memory")
        if candidate.origin == "model_inferred" and candidate.candidate_type != "working_agreement":
            raise ValueError("model_inferred candidate cannot become a formal fact")
        _ensure_recallable_scope_for_add(candidate)
        scope = MemoryScope.from_value(candidate.scope)
        existing = _same_subject_scope(self.long_term.locate_for_promotion(
            entry_id=candidate.target_entry_id or _long_term_entry_id(candidate.candidate_id),
            subject_key=candidate.subject_key, scope=(scope.scope_type, scope.scope_key)), candidate)
        if candidate.proposed_action == "add":
            same_content = _same_content_in(existing, candidate)
            if same_content is not None:
                if not long_term_validity_matches(same_content, candidate):
                    raise _PromotionConflict(MEMORY_VALIDITY_CONFLICT, (same_content.entry_id,),
                                             target=same_content)
                return _long_term_commit(self, candidate, same_content, changed=False)
            return self._commit_long_term_add(candidate, existing, admission)
        return self._commit_long_term_existing(candidate, existing, admission)

    # LLM: 保留原 add 调用接缝；独立提交原语仍共用已有准入、冲突判据和确定性 ID。
    # 函数用途: 委托正式仓库提交新增长期事实，不隐式改为替换。
    def _commit_long_term_add(self, candidate: MemoryCandidate, existing: list[MemoryRecord], admission: OwnerQuotaAdmission) -> _TargetCommit:
        return _commit_long_term_add(self, candidate, existing, admission)

    # LLM: replace/merge 必须精确 target_entry_id 且 target 在 same subject scope 内；提交前必须
    # 确认持久化的观察版本与目标一致；缺版本或版本变化按冲突阻断，不以墙钟或临提交版本补猜；
    # 读取与提交之间的并发由 apply_batch 的 expected_version CAS 兜底并同样转成冲突结果。
    # 函数用途: 提交对既有长期条目的 replace/merge/remove。
    def _commit_long_term_existing(
        self,
        candidate: MemoryCandidate,
        existing: list[MemoryRecord],
        admission: OwnerQuotaAdmission,
    ) -> _TargetCommit:
        target = candidate.target_entry_id
        if not target or target not in {item.entry_id for item in existing}:
            raise _PromotionConflict(
                "TARGET_ENTRY_NOT_IN_SAME_SUBJECT_SCOPE",
                tuple(item.entry_id for item in existing),
            )
        prior = next(item for item in existing if item.entry_id == target)
        stale_code = _stale_target_observation(candidate, prior)
        if stale_code:
            raise _PromotionConflict(stale_code, (target,))
        action = candidate.proposed_action
        if action in {"replace", "merge"}:
            try:
                record = self.long_term.apply_batch(
                    [
                        {
                            "action": "replace",
                            "entry_id": target,
                            "content": candidate.content,
                            "kind": _long_term_kind(candidate.candidate_type),
                            "tags": [candidate.candidate_type, candidate.origin],
                            "attributes": _long_term_commit_attributes(self, candidate),
                            "source": f"candidate:{candidate.candidate_id}",
                            "expires_at": _expiry_epoch(candidate.valid_until),
                            "expected_version": candidate.target_entry_version,
                        }
                    ], _admission=admission,
                )[0]
            except MemoryVersionConflict:
                raise _PromotionConflict("TARGET_ENTRY_CONCURRENT_WRITE", (target,)) from None
            return _long_term_commit(self, candidate, record, changed=True)
        if action == "remove":
            try:
                self.long_term.apply_batch([{"action": "remove", "entry_id": target,
                    "source": f"candidate:{candidate.candidate_id}", "expected_version": candidate.target_entry_version}],
                    _admission=admission)
            except MemoryVersionConflict:
                raise _PromotionConflict("TARGET_ENTRY_CONCURRENT_WRITE", (target,)) from None
            return _TargetCommit(_LONG_TERM_REF_PREFIX + target + ":removed", True)
        raise ValueError("long_term promotion proposed_action must be add/replace/remove/merge")

    # LLM: USER仍核user_explicit，SOUL仍需原确认；AGENTS最终提交一律拒绝，只能由用户 /agents 预览确认。
    # confirmation. 第 0 期（v2）：promotion 的最终提交入口一律拒绝 agents——本方法对 agents
    # 直接抛出稳定的 _PromotionBlocked，任何到达提交层的路径都无法再写 AGENTS；用户直接要求
    # 写AGENTS走用户 /agents 预览确认，不经本服务。
    # 函数用途: 通过唯一 PersonaRepository 提交人格目标。
    def _commit_persona(
        self,
        candidate: MemoryCandidate,
        target: str,
        context: _PromotionWriteContext,
    ) -> _TargetCommit:
        reviewer, confirmed = context.reviewer, context.confirmed
        if target == "agents":
            raise _PromotionBlocked(candidate.status, "AGENTS_WRITE_USER_ONLY")
        if target in {"user", "soul"} and candidate.origin != "user_explicit":
            raise ValueError(f"{target.upper()} promotion requires user_explicit evidence")
        if target == "soul" and not confirmed:
            raise ValueError("SOUL promotion requires explicit user confirmation")
        if target == "user" and candidate.candidate_type not in {
            "user_profile",
            "user_preference",
        }:
            raise ValueError("USER promotion requires profile/preference candidate")
        if target == "soul" and candidate.candidate_type != "soul_change":
            raise ValueError("SOUL promotion requires soul_change candidate")
        action = candidate.proposed_action
        if action == "merge":
            action = "replace"
        if action not in {"add", "replace", "remove"}:
            raise ValueError("Persona promotion action is unsupported")
        scope = MemoryScope.from_value(candidate.scope)
        content = _scoped_persona_content(candidate.content, scope) if action != "remove" else ""
        if action == "add":
            adopted = self._adopt_existing_persona_tool_write(candidate, target=target)
            if adopted:
                return _TargetCommit(adopted, False)
        quote = next(
            (str(ref.get("quote") or "") for ref in candidate.source_message_refs if str(ref.get("quote") or "")),
            "",
        )
        result = _mutate_persona_document(self.persona, context.admission,
            PersonaMutationRequest(
                target=target,
                action=action,
                content=content,
                entry_id=candidate.target_entry_id,
                source_quote=quote,
                confirmed=confirmed or target in {"user", "agents"},
                source=f"memory-promotion:{reviewer}:{candidate.candidate_id}",
            )
        )
        entry_id = str(result.get("entry_id") or candidate.target_entry_id)
        return _TargetCommit(f"{target.upper()}.md#{entry_id or result.get('sha256', '')}", bool(result.get("changed")))

    # LLM: 保留原提交接缝，结构化事实验证独立于写入编排，避免四目标 mixin 继续膨胀。
    # 函数用途: 委托只读验证器复用本回合已正式提交的人格事实引用。
    def _adopt_existing_persona_tool_write(
        self,
        candidate: MemoryCandidate,
        *,
        target: str,
    ) -> str:
        return _adopt_existing_persona_tool_write(self, candidate, target=target)


# LLM: add 与写入编排分开，不隐式转 replace；同 subject/scope 冲突与空提交仍按原身份判据拒绝。
# 函数用途: 用已领取的准入向唯一长期仓库提交 add，返回确定性正式引用。
def _commit_long_term_add(
    service: MemoryPromotionService,
    candidate: MemoryCandidate,
    existing: list[MemoryRecord],
    admission: OwnerQuotaAdmission,
) -> _TargetCommit:
    if existing:
        raise _PromotionConflict(
            "SUBJECT_SCOPE_CONFLICT_REQUIRES_REPLACE",
            tuple(item.entry_id for item in existing),
        )
    entry_id = _long_term_entry_id(candidate.candidate_id)
    record = service.long_term.apply_batch(
        [
            {
                "action": "add",
                "entry_id": entry_id,
                "role": "user" if candidate.origin == "user_explicit" else "system",
                "content": candidate.content,
                "kind": _long_term_kind(candidate.candidate_type),
                "tags": [candidate.candidate_type, candidate.origin],
                "attributes": _long_term_commit_attributes(service, candidate),
                "source": f"candidate:{candidate.candidate_id}",
                "expires_at": _expiry_epoch(candidate.valid_until),
            }
        ], _admission=admission,
    )
    if not record:
        matches = service.long_term.locate_for_promotion(entry_id=entry_id, content_hash=memory_content_hash(candidate.content))
        raise _PromotionConflict(
            "LONG_TERM_ADD_IDEMPOTENCY_IDENTITY_MISMATCH",
            _exact_content_entry_ids(matches, candidate),
        )
    return _long_term_commit(service, candidate, record[0], changed=True)


# LLM: add与旧格式删除恢复必须共用精确ID派生，不能按内容或subject猜历史归属。
# 函数用途: 从候选稳定ID计算唯一正式记忆条目ID。
def _long_term_entry_id(candidate_id: str) -> str:
    return "memory-" + hashlib.sha256(candidate_id.encode("utf-8")).hexdigest()[:24]


# LLM: 已被 update_persona 提交的同一事实只认成功工具、精确参数、确定性 ID 与当前仓库，不写改述。
# 函数用途: 只读核对既有工具写入的人格条目，返回精确引用或空串。
def _adopt_existing_persona_tool_write(
    service: MemoryPromotionService,
    candidate: MemoryCandidate,
    *,
    target: str,
) -> str:
    target_entry_id = str(candidate.target_entry_id or "").strip()
    if not target_entry_id or not candidate.source_tool_refs:
        return ""
    report = service.persona.list_entries(target)
    entries = report.get("entries")
    current_entries = entries if isinstance(entries, list) else []
    for ref in candidate.source_tool_refs:
        verified = service.tool_verifier.verify(ref)
        if verified is None or not _is_successful_persona_add(verified, target=target):
            continue
        direct_content = str(verified.parameters.get("content") or "").strip()
        if not direct_content or persona_entry_id(target, direct_content) != target_entry_id:
            continue
        if any(
            isinstance(entry, dict)
            and str(entry.get("entry_id") or "").strip() == target_entry_id
            and str(entry.get("content") or "").strip() == direct_content
            for entry in current_entries
        ):
            return f"{target.upper()}.md#{target_entry_id}"
    return ""


# LLM: 完整顺序为 quota→policy→正式目标；冲突候选提交在退出外锁后执行，不能 policy→quota。
# 函数用途: 在 policy 锁内复核名单后提交目标，失败按稳定码返回。
def _commit_with_exclusion_guard(
    service: MemoryPromotionService,
    candidate: MemoryCandidate,
    *,
    reviewer: str,
    confirmed: bool,
) -> tuple[_TargetCommit, MemoryCandidate]:
    try:
        return _commit_admitted_or_supersede(service, candidate, (reviewer, confirmed))
    except _PromotionConflict as exc:
        blocked = service.candidates.transition(exc.candidate or candidate, "blocked_conflict",
            reviewer=reviewer, review_note=exc.reason_code, conflicts_with=list(exc.conflicts_with))
        raise _PromotionBlocked(blocked.status, exc.reason_code, target=exc.target) from None
    except MemoryLibraryWriteCapExceeded as exc:
        # 写入硬帽拒绝（设计 §3.5.1）：候选保持原状态、不丢弃；结构化码原样上抛。
        raise _PromotionBlocked(candidate.status, exc.code) from None


# LLM: 先按原样提交；只有 conservative_v2 自动批次里的唯一同主题冲突才先落盘版本绑定、再按 replace 重试一次。
#   重试仍走原 quota→policy→名单→候选快照→正式库链和 expected_version CAS，并发写入照旧报 TARGET_ENTRY_CONCURRENT_WRITE；
#   重试冲突附带已绑定的新快照，调用方据此转 blocked_conflict，不会拿旧快照做 CAS。
# 函数用途: 提交候选；符合条件的同主题冲突改为安全的版本绑定替换并在结果中标出被替换的旧条目。
def _commit_admitted_or_supersede(service, candidate, review, *, complete: bool = True):
    try:
        return _commit_admitted(service, candidate, review, complete=complete)
    except _PromotionConflict as exc:
        bound = bind_same_subject_supersession(service, candidate, exc, reviewer=review[0])
        if bound is None:
            raise
    candidate, superseded = bound
    try:
        outcome, committed = _commit_admitted(service, candidate, review, complete=complete)
    except _PromotionConflict as exc:
        exc.candidate = candidate
        raise
    return replace(outcome, superseded=superseded), committed


# LLM: quota→受管policy→学习名单→候选→formal；自动策略锁内重核并贯穿写入，JSONL复用精确活锁。
# 函数用途: 依目标的原配额策略领取准入，在名单锁内核对并写入正式目标。
def _commit_admitted(service: MemoryPromotionService, candidate: MemoryCandidate, review: tuple[str, bool],
                     *, complete: bool = True) -> tuple[_TargetCommit, MemoryCandidate]:
    enforcer = service.persona.quota_enforcer
    if _promotion_target(candidate) == "long_term" and service.long_term.quota_enforcer is not None:
        enforcer = service.long_term.quota_enforcer
    with enforcer.admission() as admission:
        with _managed_policy_scope(service.persona.owner_home) as governance:
            if _AUTOMATIC_PROMOTION.get() == (id(service), candidate.candidate_id):
                code = _managed_learning_policy_block(governance, _promotion_target(candidate))
                if code:
                    raise _PromotionBlocked(candidate.status, code)
            return _commit_governed(service, candidate, review, admission, complete=complete)


# LLM: 已持quota和受管policy；复用原名单/candidate/formal事务，不再领准入或治理锁。
# 函数用途: 在当前治理策略保护下完成原候选正式提交。
def _commit_governed(service, candidate, review, admission, *, complete: bool = True):
    with _learning_exclusion_scope(service), service.candidates.locked_snapshot(candidate):
        _ensure_not_excluded(service, candidate)
        context = _PromotionWriteContext(*review, admission)
        outcome = _commit_target_blocked(service, candidate, context)
        promoted = _complete_candidate_commit(service, candidate, context, outcome.reference) if complete else candidate
        return outcome, promoted


# LLM: 调用方已正式提交并持quota/policy/候选锁；删除终态写入失败须保留本轮提交事实及清理责任。
# 函数用途: 正式写入后同步候选终态，失败时准确报告删除已提交而非吞掉异常。
def _complete_candidate_commit(service, candidate, context, promotion_ref):
    from ._jsonl_indexing import removal_cleanup_phase

    is_remove = candidate.proposed_action == 'remove' and _promotion_target(candidate) == 'long_term'
    with removal_cleanup_phase(formal_memory_changed=True, enabled=is_remove):
        return service.candidates.mark_promoted_admitted(candidate.candidate_id, context.admission,
            (context.reviewer, promotion_ref, ""))


# LLM: 准入与写入共用同一目标解析，空/none 的用户事实仍落 long_term，不能错领 disabled persona 配额。
# 函数用途: 统一规范化最终晋升目标，保持原用户事实默认落点。
def _promotion_target(candidate: MemoryCandidate) -> str:
    from .candidate_models import effective_promotion_target

    return effective_promotion_target(candidate.promotion_target, candidate.origin, candidate.candidate_type)


# 函数用途: 持有原policy锁覆盖候选/formal同步提交，不创建第二名单状态。
@contextmanager
def _learning_exclusion_scope(service: MemoryPromotionService) -> Iterator[None]:
    if service.exclusion_store is None:
        yield
        return
    with locked_json_path(service.persona.owner_home / "memory_policy.json"):
        yield


# LLM: 名单不可读或来源命中都拒绝提交（fail-closed）；只读结构化 refs 与通道绑定。
# 函数用途: 在 policy 锁内复核候选来源是否命中学习排除名单。
def _ensure_not_excluded(service: MemoryPromotionService, candidate: MemoryCandidate) -> None:
    code = _learning_exclusion_block(service, candidate)
    if code:
        raise _PromotionBlocked(candidate.status, code)


# LLM: 接线学习排除仓库时只按最新结构化名单与来源判定；读取失败保守阻断，不从正文猜测来源或绕过现有 policy 锁。
# 函数用途: 读最新名单并判定一条候选是否命中；返回稳定原因码或空串。
def _learning_exclusion_block(
    service: MemoryPromotionService, candidate: MemoryCandidate
) -> str:
    if service.exclusion_store is None:
        return ""
    entries, error = read_learning_exclusions(
        SimpleNamespace(
            owner_memory_policy_json=service.persona.owner_home / "memory_policy.json"
        )
    )
    if error is not None:
        return "LEARNING_SOURCE_UNREADABLE"
    excluded = frozenset(entry.channel_conversation_id for entry in entries)
    if not excluded:
        return ""
    hits = excluded_candidate_ids(
        conversation_store=service.exclusion_store,
        rows=[candidate],
        excluded_conversation_ids=excluded,
    )
    return "LEARNING_SOURCE_EXCLUDED" if hits else ""


# LLM: 提交失败已落状态迁移的载体；只把冲突/门槛/版本/热点/墓碑失败转稳定码，未知异常照常外抛。

# 函数用途: 提交目标并把失败转 _PromotionBlocked 或 _PromotionConflict 供主流程返回。
def _commit_target_blocked(
    service: MemoryPromotionService,
    candidate: MemoryCandidate,
    context: _PromotionWriteContext,
) -> _TargetCommit:
    target = _promotion_target(candidate)
    target_id = str(candidate.target_entry_id or "").strip()
    conflicts = (target_id,) if target_id else ()
    try:
        return service._commit_target(candidate, context)
    except KeyError:
        if target == "lesson":
            raise _PromotionConflict("TARGET_LESSON_NOT_FOUND", conflicts) from None
        if target == "hot" and _AUTOMATIC_PROMOTION.get() is not None:
            code = "TARGET_LESSON_NOT_FOUND" if target_id else "AUTO_POLICY_EXACT_TARGET_REQUIRED"
            raise _PromotionConflict(code, conflicts) from None
        raise
    except MemorySubjectConflict as exc:
        if target in {"lesson", "hot"}:
            existing_id = str(getattr(exc, "existing_entry_id", "") or "").strip()
            conflict_ids = (existing_id,) if existing_id else conflicts
            raise _PromotionConflict("SUBJECT_SCOPE_CONFLICT_REQUIRES_REPLACE", conflict_ids) from None
        raise
    except LessonHeatUnavailableError:
        if target in {"lesson", "hot"}:
            raise _PromotionBlocked(candidate.status, "LESSON_HEAT_UNAVAILABLE") from None
        raise
    except ValueError as exc:
        if target not in {"lesson", "hot"}:
            raise
        msg = str(exc)
        if msg in _PER_ITEM_BARRIER_CODES:
            raise
        if msg.startswith(("MEMORY_TOMBSTONES_UNREADABLE", "MEMORY_TOMBSTONES_MIGRATING")):
            raise _PromotionBlocked(candidate.status, msg.split(":", 1)[0]) from None
        if "LESSON_REVISION_CONFLICT" in msg:
            raise _PromotionConflict("LESSON_REVISION_CONFLICT", conflicts) from None
        if msg.startswith("SUPERSESSION_EXPECTED_REVISION_REQUIRED"):
            raise _PromotionConflict("TARGET_ENTRY_OBSERVATION_VERSION_MISSING", conflicts) from None
        if msg.startswith(("SUPERSESSION_TARGET_REQUIRED", "HOT candidate must target an exact formal lesson_id")):
            raise _PromotionConflict("AUTO_POLICY_EXACT_TARGET_REQUIRED", ()) from None
        if msg.startswith("SUPERSESSION_SCOPE_OR_SUBJECT_MISMATCH"):
            raise _PromotionConflict("SUPERSESSION_SCOPE_OR_SUBJECT_MISMATCH", conflicts) from None
        if msg.startswith("HOT_TARGET_ARCHIVED_OR_MISSING") or "HOT target lesson is not active" in msg:
            raise _PromotionBlocked(candidate.status, "HOT_TARGET_ARCHIVED_OR_MISSING") from None
        if "HOT rule is too long" in msg:
            raise _PromotionConflict("HOT_RULE_TOO_LONG", conflicts) from None
        if "failed memory threat scan" in msg:
            raise _PromotionBlocked(candidate.status, "MEMORY_CONTENT_THREAT_BLOCKED") from None
        if msg.startswith("LESSON_ACTION_UNSUPPORTED"):
            raise _PromotionBlocked(candidate.status, "LESSON_ACTION_UNSUPPORTED") from None
        if "requires repeated" in msg:
            raise _PromotionBlocked(candidate.status, "PROMOTION_THRESHOLD_NOT_MET") from None
        raise


# LLM: 晋升门先统一用 W5 lesson_carrier 判定载体，程序性规则在正式 lesson/S1 之前转入 Skill FIFO；
#   lesson 的 remove 操作不被任何载体支持，必须交回 LESSON_ACTION_UNSUPPORTED。
# 函数用途: 判断候选是否属于应由 Skill 载体接管的程序性 lesson。
def _is_skill_carrier_candidate(candidate: MemoryCandidate) -> bool:
    if _promotion_target(candidate) != "lesson":
        return False
    if str(getattr(candidate, "proposed_action", "") or "").strip().lower() == "remove":
        return False
    from ..capability.skill_proposals import lesson_carrier

    return lesson_carrier(candidate) == "skill"


# LLM: 永久遗忘墓碑同时阻断匹配 ID 与内容摘要的新建或改写 lesson，防止删除后借候选重写复活。
# 函数用途: 核对 lesson/HOT 与程序性候选是否命中长期存储永久墓碑，命中或墓碑异常即抛 ValueError。
def _ensure_lesson_not_tombstoned(
    service: MemoryPromotionService,
    candidate: MemoryCandidate,
) -> None:
    path = getattr(getattr(service, "long_term", None), "path", None)
    if path is None:
        return
    content = str(candidate.content or "").strip()
    digest = memory_content_hash(content) if content else ""
    target_id = str(candidate.target_entry_id or "").strip()
    if not target_id and not digest:
        return
    from .generation_manifest import StorageTombstones

    barrier = StorageTombstones(path)
    barrier.blocked([(target_id, digest)])
    excluded = barrier.excludes(target_id, digest)
    if excluded:
        if isinstance(excluded, str):
            raise ValueError(excluded)
        if target_id and barrier.excludes(target_id, ""):
            raise ValueError("MEMORY_TOMBSTONED_ID")
        raise ValueError("MEMORY_TOMBSTONED_CONTENT")


# LLM: 无外部 W3 注入时走本仓库有界 SkillLearningStore FIFO；只在锁外按确定性 request_key 入队且二次复核可学来源。
# 函数用途: 为程序性 lesson 候选写入 Skill 学习队列并返回每条结构化入队结果。
def _standalone_skill_carrier_enqueue(
    service: MemoryPromotionService,
    candidates: Iterable[MemoryCandidate],
) -> dict[str, dict[str, object]]:
    from ..capability.skill_learning_request import lesson_candidate_request
    from ..capability.skill_learning_store import (
        SkillLearningStore,
        SkillLearningStoreError,
    )

    owner_home = service.persona.owner_home
    store = SkillLearningStore(owner_home / "data" / "skill_learning", owner_home / "skills")
    outcomes: dict[str, dict[str, object]] = {}
    for candidate in candidates:
        source = candidate.learning_source if isinstance(candidate.learning_source, dict) else {}
        if not projection_is_learnable(source):
            outcomes[candidate.candidate_id] = {
                "status": "refused",
                "reason_code": "AUTO_POLICY_LEARNING_SOURCE_UNVERIFIED",
            }
            continue
        request_record = lesson_candidate_request(candidate)
        rkey = str(request_record["request_key"])
        try:
            enqueue_status = store.enqueue(request_record)
        except _UNCERTAIN_PROMOTION_ERRORS:
            raise
        except (OSError, OwnerQuotaExceeded, OwnerQuotaLockContention) as exc:
            outcomes[candidate.candidate_id] = {
                "status": "deferred",
                "reason_code": _recoverable_promotion_reason(exc),
                "request_key": rkey,
            }
        except SkillLearningStoreError as exc:
            outcomes[candidate.candidate_id] = {
                "status": "deferred",
                "reason_code": str(exc.code or "SKILL_LEARNING_QUEUE_ERROR"),
                "request_key": rkey,
            }
        else:
            if enqueue_status in {"queued", "duplicate", "consumed"}:
                outcomes[candidate.candidate_id] = {
                    "status": enqueue_status,
                    "reason_code": "DELEGATED_TO_SKILL_CARRIER",
                    "request_key": rkey,
                }
            elif enqueue_status == "queue_full":
                outcomes[candidate.candidate_id] = {
                    "status": "deferred",
                    "reason_code": "SKILL_LEARNING_QUEUE_FULL",
                    "request_key": rkey,
                }
            elif enqueue_status == "conflict":
                outcomes[candidate.candidate_id] = {
                    "status": "deferred",
                    "reason_code": "SKILL_LEARNING_QUEUE_CONFLICT",
                    "request_key": rkey,
                }
            else:
                outcomes[candidate.candidate_id] = {
                    "status": "deferred",
                    "reason_code": "SKILL_CARRIER_DEFERRED",
                    "request_key": rkey,
                }
    return outcomes


# LLM: Skill 队列接收后候选转为 withdrawn（清除旧义务）；deferred/refused 保持未委托状态且绝不触发 lesson/HOT 或弹窗。
# 函数用途: 将 Skill 载体入队结果收口为统一 MemoryPromotionResult 映射。
def _process_carrier_outcomes(
    service: MemoryPromotionService,
    candidates: tuple[MemoryCandidate, ...],
    raw_outcomes: object,
    *,
    reviewer: str,
) -> dict[str, MemoryPromotionResult]:
    outcome_map: dict[str, object] = {}
    if isinstance(raw_outcomes, Mapping):
        if all(isinstance(raw_outcomes.get(group), (tuple, list)) for group in ("queued", "refused", "deferred")):
            for group in ("queued", "refused", "deferred"):
                for item in raw_outcomes[group]:
                    if isinstance(item, Mapping) and item.get("candidate_id"):
                        outcome_map[str(item["candidate_id"])] = {"status": group, **item}
        else:
            outcome_map = {str(key): value for key, value in raw_outcomes.items()}
    elif isinstance(raw_outcomes, Iterable) and not isinstance(raw_outcomes, (str, bytes)):
        for item in raw_outcomes:
            cid = str(
                (item.get("candidate_id") if isinstance(item, Mapping) else getattr(item, "candidate_id", ""))
                or ""
            ).strip()
            if cid:
                outcome_map[cid] = item
    results: dict[str, MemoryPromotionResult] = {}
    accepted: list[MemoryCandidate] = []
    deferred_items: list[tuple[MemoryCandidate, str]] = []
    for candidate in candidates:
        cid = candidate.candidate_id
        item = outcome_map.get(cid)
        if item is None:
            deferred_items.append((candidate, "SKILL_CARRIER_RESULT_MISSING"))
            continue
        if isinstance(item, str):
            status = item.strip().lower()
            reason_code = ""
        elif isinstance(item, Mapping):
            status = str(item.get("status") or "").strip().lower()
            reason_code = str(item.get("reason_code") or item.get("code") or "").strip()
        else:
            status = str(getattr(item, "status", "") or "").strip().lower()
            reason_code = str(getattr(item, "reason_code", "") or getattr(item, "code", "") or "").strip()
        if status in {"queued", "duplicate", "accepted", "consumed"}:
            accepted.append(candidate)
        elif status == "refused":
            results[cid] = MemoryPromotionResult(
                cid, False, candidate.status, reason_code or "SKILL_CARRIER_REFUSED"
            )
        else:
            deferred_items.append((candidate, reason_code or "SKILL_CARRIER_DEFERRED"))

    if len(accepted) == 1:
        cand = accepted[0]
        cid = cand.candidate_id
        try:
            updated = service.candidates.transition(
                cand,
                "withdrawn",
                reviewer=reviewer,
                review_note="DELEGATED_TO_SKILL_CARRIER",
            )
            results[cid] = MemoryPromotionResult(
                cid,
                False,
                updated.status,
                "DELEGATED_TO_SKILL_CARRIER",
                "",
                formal_memory_changed=False,
            )
        except _UNCERTAIN_PROMOTION_ERRORS:
            raise
        except CandidateStateChangedError as exc:
            results[cid] = MemoryPromotionResult(
                cid, False, exc.status, "CANDIDATE_CHANGED_AFTER_VERIFICATION"
            )
        except (OSError, OwnerQuotaExceeded, OwnerQuotaLockContention) as exc:
            deferred_items.append((cand, _recoverable_promotion_reason(exc)))
    elif accepted:
        changes = [
            (cand, "withdrawn", {"review_note": "DELEGATED_TO_SKILL_CARRIER"})
            for cand in accepted
        ]
        try:
            saved = service.candidates.transition_batch(changes, reviewer=reviewer)
        except _UNCERTAIN_PROMOTION_ERRORS:
            raise
        except (OSError, OwnerQuotaExceeded, OwnerQuotaLockContention) as exc:
            reason = _recoverable_promotion_reason(exc)
            deferred_items.extend((cand, reason) for cand in accepted)
        else:
            for cand, updated in zip(accepted, saved, strict=True):
                cid = cand.candidate_id
                if isinstance(updated, Exception):
                    results[cid] = MemoryPromotionResult(
                        cid,
                        False,
                        getattr(updated, "status", "missing"),
                        "CANDIDATE_CHANGED_AFTER_VERIFICATION",
                    )
                else:
                    results[cid] = MemoryPromotionResult(
                        cid,
                        False,
                        updated.status,
                        "DELEGATED_TO_SKILL_CARRIER",
                        "",
                        formal_memory_changed=False,
                    )

    for cand, code in deferred_items:
        cid = cand.candidate_id
        if cand.status == "approved":
            try:
                results[cid] = _defer_promotion_failure(service, cand, code)
            except _UNCERTAIN_PROMOTION_ERRORS:
                raise
            except (OSError, OwnerQuotaExceeded, OwnerQuotaLockContention) as exc:
                results[cid] = MemoryPromotionResult(
                    cid, False, cand.status, _recoverable_promotion_reason(exc)
                )
        else:
            results[cid] = MemoryPromotionResult(cid, False, cand.status, code)
    return results


# LLM: 委托入队必须在释放 policy/exclusion 锁之后执行（enqueue 内持有 quota→state 锁，避免锁序倒置），
#   且入队前先完成排除名单、受管治理、来源可学性与墓碑门控。
# 函数用途: 对一批已通过前置审核的程序性 lesson 候选执行安全检查并委托给 Skill 学习队列。
def _delegate_procedural_candidates(
    service: MemoryPromotionService,
    candidates: tuple[MemoryCandidate, ...],
    *,
    reviewer: str,
    automatic: bool,
) -> dict[str, MemoryPromotionResult]:
    results: dict[str, MemoryPromotionResult] = {}
    eligible: list[MemoryCandidate] = []
    for candidate in candidates:
        cid = candidate.candidate_id
        if service.exclusion_store is not None:
            with _learning_exclusion_scope(service):
                excl_code = _learning_exclusion_block(service, candidate)
            if excl_code:
                results[cid] = MemoryPromotionResult(cid, False, candidate.status, excl_code)
                continue
        with _managed_policy_scope(service.persona.owner_home) as governance:
            gov_code = _managed_learning_policy_block(governance, "lesson")
        if gov_code:
            if automatic:
                _register_automatic_governance_review(service, candidate, gov_code)
            results[cid] = MemoryPromotionResult(cid, False, candidate.status, gov_code)
            continue
        if not automatic:
            source = candidate.learning_source if isinstance(candidate.learning_source, dict) else {}
            if not projection_is_learnable(source):
                results[cid] = MemoryPromotionResult(
                    cid, False, candidate.status, "AUTO_POLICY_LEARNING_SOURCE_UNVERIFIED"
                )
                continue
        try:
            _ensure_lesson_not_tombstoned(service, candidate)
        except ValueError as exc:
            msg = str(exc)
            prefix = msg.split(":", 1)[0]
            if msg in _PER_ITEM_BARRIER_CODES or prefix in {
                "MEMORY_TOMBSTONES_UNREADABLE",
                "MEMORY_TOMBSTONES_MIGRATING",
            }:
                results[cid] = MemoryPromotionResult(
                    cid,
                    False,
                    candidate.status,
                    msg if msg in _PER_ITEM_BARRIER_CODES else prefix,
                )
                continue
            raise
        eligible.append(candidate)

    if not eligible:
        return results
    eligible_tuple = tuple(eligible)
    enqueue_fn = service.skill_carrier_enqueue
    try:
        raw_outcomes = (
            _standalone_skill_carrier_enqueue(service, eligible_tuple)
            if enqueue_fn is None
            else enqueue_fn(eligible_tuple)
        )
    except _UNCERTAIN_PROMOTION_ERRORS:
        raise
    except (OSError, OwnerQuotaExceeded, OwnerQuotaLockContention) as exc:
        reason = _recoverable_promotion_reason(exc)
        raw_outcomes = {
            row.candidate_id: {"status": "deferred", "reason_code": reason}
            for row in eligible_tuple
        }
    results.update(_process_carrier_outcomes(service, eligible_tuple, raw_outcomes, reviewer=reviewer))
    return results


# LLM: 复用人格写入只信规范核验器输出与精确结构化参数；候选正文、模型状态词和语义相似都不能授权复用。
# 函数用途: 判断核验后的工具证据是否为目标人格文件的成功 add。
def _is_successful_persona_add(
    verified: VerifiedToolEvidence,
    *,
    target: str,
) -> bool:
    canonical_tool = str(verified.canonical_ref.get("tool") or "").strip()
    action = str(verified.parameters.get("action") or "add").strip().lower()
    actual_target = str(verified.parameters.get("target") or "").strip().lower()
    return (
        verified.successful
        and verified.terminal_status == "succeeded"
        and verified.effect_outcome not in {"", "unknown", "not_started"}
        and canonical_tool == "update_persona"
        and action == "add"
        and actual_target == target
    )


# LLM: 只抽出证据/状态变更前的纯判定，保持已晋升→自动权限→AGENTS→排除标记的优先级。
# 函数用途: 返回已有终态或结构化提前拒绝；None表示继续核验证据。
def _promotion_precheck(candidate: MemoryCandidate, automatic: bool) -> MemoryPromotionResult | None:
    if candidate.status == "promoted":
        return MemoryPromotionResult(candidate.candidate_id, True, "promoted", "ALREADY_PROMOTED", candidate.promotion_ref)
    code = _promotion_precheck_code(candidate, automatic)
    if code:
        return MemoryPromotionResult(candidate.candidate_id, False, candidate.status, code)
    return None


# LLM: 仅返回拒绝码，顺序仍为自动权限、AGENTS禁写、排除名单；无状态或存储副作用。
# 函数用途: 用平铺的提前返回保持各项拒绝原因的优先级。
def _promotion_precheck_code(candidate: MemoryCandidate, automatic: bool) -> str:
    if automatic and str(candidate.promotion_mode or "").strip().lower() != "auto_eligible":
        return "PROMOTION_MANUAL_REQUIRED"
    if str(candidate.promotion_target or "").strip().lower() == "agents":
        return "AUTO_AGENTS_WRITE_FORBIDDEN" if automatic else "AGENTS_WRITE_USER_ONLY"
    return str(candidate.promotion_exclusion or "").strip() if automatic else ""


# LLM: 不解析聊天意图；消费宿主来源及typed verifier，自动仅审核结构化合格快照，人工仍走原精确审核。
# 类用途: 唯一执行候选审核及long_term、Persona、lesson与HOT归档，保原安全门和仓库。
class MemoryPromotionService(_PromotionCommitMixin):
    # LLM: 保留唯一权威依赖和默认拒绝核验器；通知选项仅控制提交后的非权威提醒，不放宽任何晋升门。

    # 函数用途: 用真实领域对象装配原晋升服务，C每次末写仍靠当次原scope。
    def __init__(
        self,
        *,
        dependencies: MemoryPromotionDependencies,
        policy: MemoryPromotionPolicy | None = None,
        rule_notices_enabled: bool = True,
        rule_notices_max_chars: int = 1200,
    ) -> None:
        self.rule_notices_enabled = rule_notices_enabled
        self.rule_notices_max_chars = rule_notices_max_chars
        thresholds = policy or MemoryPromotionPolicy()
        self.candidates = dependencies.candidates
        self.long_term = dependencies.long_term
        self.persona = dependencies.persona
        self.lessons = dependencies.lessons
        self.hot = dependencies.hot
        self.message_verifier = (
            dependencies.message_verifier or RejectingMessageEvidenceVerifier()
        )
        self.tool_verifier = dependencies.tool_verifier or RejectingToolEvidenceVerifier()
        self.exclusion_store = dependencies.exclusion_store
        self.skill_carrier_enqueue = dependencies.skill_carrier_enqueue
        self.lesson_min_occurrences = max(2, int(thresholds.lesson_min_occurrences))
        self.hot_min_occurrences = max(3, int(thresholds.hot_min_occurrences))

    # LLM: review只推进唯一CandidateService的结构化审核；最终写入仍重核证据、当前目标版本和候选CAS。
    # 函数用途: 人工审核精确候选；传完整快照时复用原CandidateService的锁内CAS，不允许确认期间换正文。
    def review(
        self,
        candidate_id: str | MemoryCandidate,
        *,
        approved: bool,
        reviewer: str,
        note: str = "",
        proposed_action: str | None = None,
        target_entry_id: str | None = None,
        promotion_target: str | None = None,
    ) -> MemoryCandidate:
        target = "approved" if approved else "rejected"
        return self.candidates.transition(
            candidate_id,
            target,
            reviewer=reviewer,
            review_note=note,
            proposed_action=proposed_action,
            target_entry_id=target_entry_id,
            promotion_target=promotion_target,
        )

    # LLM: 第 0 期（设计 v2 §3.1）：memory promotion 的最终提交入口一律拒绝 agents 目标——
    # 自动、积压重试、人工晋升与审核后提交都算；候选保持原状态并带结构化原因码，不丢弃、
    # 不标失败。用户直接要求写 AGENTS 走 /agents 预览确认，不经本服务。证据、精确 mutation id、
    # 冲突、门槛、临时过期与目标仓库仍照常 fail-closed。
    #   自动身份仅绑定本服务/候选活栈，finally复原；正式提交重核治理，不从reviewer/source猜管理员。
    # 函数用途: 核验证据后提交；批次上下文延后治理，单条调用也在释放业务锁后收尾。
    def promote(
        self,
        candidate_id: str,
        *,
        reviewer: str = "memory-promotion-service",
        automatic: bool = False,
        confirmed: bool = False,
        expected_candidate: MemoryCandidate | None = None,
    ) -> MemoryPromotionResult:
        token = _AUTOMATIC_PROMOTION.set((id(self), candidate_id) if automatic else None)
        try:
            candidate = self.candidates.get(candidate_id)
            if expected_candidate is not None and candidate != expected_candidate:
                return MemoryPromotionResult(candidate_id, False, candidate.status, "CANDIDATE_CHANGED_AFTER_VERIFICATION")
            if _has_promoted_project_binding(candidate):
                return _replay_project_binding(self, candidate)
            with promotion_batch(long_term=self.long_term, candidates=self.candidates):
                try:
                    return self._promote_snapshot(candidate, reviewer=reviewer, automatic=automatic, confirmed=confirmed)
                except CandidateStateChangedError as exc:
                    return MemoryPromotionResult(candidate_id, False, exc.status, "CANDIDATE_CHANGED_AFTER_VERIFICATION")
        finally:
            _AUTOMATIC_PROMOTION.reset(token)

    def recover_feedback_reviews(self, runtime_db, *, owner_home: Path, limit: int) -> None:
        from ..runtime_db.schema import runtime_db_path

        if (self.persona.owner_home != owner_home or runtime_db.db_path != runtime_db_path(owner_home)
                or self.candidates.path != owner_home / "memory" / "candidates.jsonl"):
            raise ValueError("MEMORY_FEEDBACK_OWNER_STORE_MISMATCH")
        recover_memory_feedback_reviews(runtime_db, self.candidates, limit=limit)

    # LLM: 各条仍走原完整审核/CAS；空批也偿还持久治理欠账，condense不持有policy/candidate或配额锁。
    # 函数用途: 成批自动晋升只读筛出的候选，整批只做一次总量治理。
    def promote_ready(self, *, limit: int = 32) -> tuple[MemoryPromotionResult, ...]:
        with promotion_batch(long_term=self.long_term, candidates=self.candidates):
            size = min(PROMOTION_BATCH_MAX_COUNT, limit) if limit > 0 else PROMOTION_BATCH_MAX_COUNT
            rows = self.candidates.readonly_rows(statuses={"pending_review", "approved"}, limit=size)
            return self.promote_batch(rows, reviewer="memory-promotion-service", automatic=True)

    # LLM: 有界完整快照先批量耐久批准，再逐目标沿原quota→policy→candidate→formal提交；最后批量确认终态。
    # 函数用途: 返回与输入逐项对应的原结果；正式提交/候选回执间断时保留义务，重试沿稳定身份/CAS收口。
    def promote_batch(self, expected_candidates, *, reviewer, automatic=False, confirmed=False):
        rows = bounded_candidate_batch(expected_candidates)
        _unique_candidate_batch(rows)
        if not str(reviewer or "").strip():
            raise ValueError("candidate reviewer is required")
        if rows and all(_has_promoted_project_binding(candidate) for candidate in rows):
            return tuple(_retry_verified_project_binding(self, candidate) for candidate in rows)
        from ._jsonl_indexing import RemovalCleanupError, vector_index_batch

        with promotion_batch(long_term=self.long_term, candidates=self.candidates):
            prepared, results = _prepare_promotion_batch(self, rows, reviewer, automatic)
            prepared = list(prepared)
            outcomes, deferred, conflicts = {}, {}, []
            # 向量先批量发表，随后候选终态才可确认；异常退出仍只保留正式事实与原提交责任。
            with vector_index_batch(self.long_term):
                for index, candidate in enumerate(prepared):
                    token = _AUTOMATIC_PROMOTION.set((id(self), candidate.candidate_id) if automatic else None)
                    try:
                        if _promotion_target(candidate) == "long_term":
                            _register_condense_debt(self.long_term, self.candidates)
                        outcome, committed = _commit_admitted_or_supersede(
                            self, candidate, (reviewer, confirmed), complete=False)
                        outcomes[candidate.candidate_id] = outcome
                        if outcome.superseded is not None:
                            # 已落盘的替换绑定是新快照；终态确认必须拿它做 CAS。
                            prepared[index] = committed
                    except _PromotionConflict as exc:
                        conflicts.append((exc.candidate or candidate, "blocked_conflict", {"review_note": exc.reason_code,
                            "conflicts_with": list(exc.conflicts_with)}))
                        results[candidate.candidate_id] = (
                            validity_conflict_result(candidate.candidate_id, exc.target) if exc.target is not None else
                            MemoryPromotionResult(candidate.candidate_id, False, "blocked_conflict", exc.reason_code)
                        )
                    except _PromotionBlocked as exc:
                        deferred[candidate.candidate_id] = exc.reason_code
                        _register_automatic_governance_review(self, candidate, exc.reason_code)
                    except (LessonRoutingPendingError, MemoryLibraryWriteCapExceeded) as exc:
                        code = "LESSON_ROUTING_PENDING" if isinstance(exc, LessonRoutingPendingError) else exc.code
                        results[candidate.candidate_id] = MemoryPromotionResult(candidate.candidate_id, False,
                            candidate.status, code, getattr(exc, "promotion_ref", ""),
                            formal_memory_changed=bool(getattr(exc, "formal_memory_changed", False)))
                    except RemovalCleanupError as exc:
                        results[candidate.candidate_id] = MemoryPromotionResult(candidate.candidate_id, False,
                            candidate.status, "REMOVE_CLEANUP_PENDING", formal_memory_changed=exc.formal_memory_changed)
                    except _UNCERTAIN_PROMOTION_ERRORS:
                        raise
                    except CandidateStateChangedError as exc:
                        results[candidate.candidate_id] = MemoryPromotionResult(candidate.candidate_id, False,
                            exc.status, "CANDIDATE_CHANGED_AFTER_VERIFICATION")
                    except (OSError, OwnerQuotaExceeded, OwnerQuotaLockContention) as exc:
                        deferred[candidate.candidate_id] = _recoverable_promotion_reason(exc)
                    except Exception as exc:  # noqa: BLE001 - deterministic per-item failure keeps its obligation
                        code = str(exc) if str(exc) in _PER_ITEM_BARRIER_CODES else "PROMOTION_ITEM_FAILED"
                        logging.getLogger(__name__).warning(
                            "memory promotion item failed error_type=%s code=%s", type(exc).__name__, code)
                        results[candidate.candidate_id] = MemoryPromotionResult(candidate.candidate_id, False,
                            candidate.status, code)
                    finally:
                        _AUTOMATIC_PROMOTION.reset(token)
            if conflicts:
                _batch_conflict_receipts(self, conflicts, results, reviewer, deferred=deferred)
            _finish_promotion_batch(self, prepared, outcomes, deferred, results, reviewer)
            return tuple(results[row.candidate_id] for row in rows)

    # LLM: 来源/证据/权威/自动政策先核；准备失败同正式提交登记义务，未知执行异常原样传播不自动重放。
    # 函数用途: 准备默认落点与批准，持久保留通过核门后被暂态存储或CAS阻断的提交责任。
    def _promote_snapshot(
        self,
        candidate: MemoryCandidate,
        *,
        reviewer: str,
        automatic: bool,
        confirmed: bool,
    ) -> MemoryPromotionResult:
        from .promotion_remove_recovery import recover_committed_update, recover_promotion_result

        candidate_id = candidate.candidate_id
        validity_conflict = _replay_validity_conflict(self, candidate)
        if validity_conflict is not None:
            return validity_conflict
        recovery = recover_promotion_result(self, candidate, reviewer)
        if recovery is None:
            recovery = recover_committed_update(self, candidate, reviewer)
        if recovery is not None:
            return recovery
        early_result = _promotion_precheck(candidate, automatic)
        if early_result is not None:
            return early_result
        if (automatic and candidate.commit_obligation and candidate.obligation_retry_after
                and datetime.fromisoformat(candidate.obligation_retry_after) > datetime.now(timezone.utc)):
            return MemoryPromotionResult(candidate_id, False, candidate.status, "COMMIT_OBLIGATION_BACKOFF",
                project_binding_status=_deferred_project_binding_status(candidate.obligation_blocked_reason))
        evidence_code = self._verify_evidence(candidate)
        if evidence_code:
            return self._block_missing_evidence(candidate, reviewer, evidence_code)
        if not automatic or candidate.status != "pending_review":
            candidate = self._fill_default_target(candidate, reviewer)
        effective = replace(candidate, promotion_target=_promotion_target(candidate))
        authority_code = _absolute_authority_block(effective)
        if authority_code:
            return MemoryPromotionResult(candidate_id, False, candidate.status, authority_code)
        if automatic:
            policy_code = _automatic_policy_block(effective, owner_home=self.persona.owner_home)
            if policy_code:
                _register_automatic_governance_review(self, candidate, policy_code)
                return MemoryPromotionResult(candidate_id, False, candidate.status, policy_code)
            if effective.proposed_action != "remove" and _is_skill_carrier_candidate(effective):
                return _delegate_procedural_candidates(
                    self, (candidate,), reviewer=reviewer, automatic=True
                )[candidate_id]
            try:
                candidate = self._apply_automatic_policy(candidate, reviewer)
            except _UNCERTAIN_PROMOTION_ERRORS:
                raise
            except CandidateStateChangedError:
                return _defer_promotion_failure(self, candidate, "CANDIDATE_CHANGED_AFTER_VERIFICATION")
            except (OSError, OwnerQuotaExceeded, OwnerQuotaLockContention) as exc:
                return _defer_promotion_failure(self, candidate, _recoverable_promotion_reason(exc))
        if candidate.status != "approved":
            return MemoryPromotionResult(candidate_id, False, candidate.status, "REVIEW_REQUIRED")
        if effective.promotion_target == "lesson" and effective.proposed_action == "remove":
            return _commit_promotion_result(self, candidate, reviewer, confirmed)
        if _is_skill_carrier_candidate(effective):
            return _delegate_procedural_candidates(
                self, (candidate,), reviewer=reviewer, automatic=automatic
            )[candidate_id]
        return _commit_promotion_result(self, candidate, reviewer, confirmed)

    # LLM: 默认同次CAS补落点并批准；显式旧fill覆盖先消费其真实结果，不替它改写none，仍须完整快照CAS。
    # 函数用途: 保留默认单次准备写盘及旧补全扩展合同，耐久批准必须先于正式写入。
    def _apply_automatic_policy(self, candidate: MemoryCandidate, reviewer: str) -> MemoryCandidate:
        if candidate.status != "pending_review":
            return candidate
        target = _promotion_target(candidate)
        fill = self.candidates.fill_long_term_target
        if getattr(fill, "__func__", None) is not _DEFAULT_FILL_LONG_TERM_TARGET:
            candidate = self._fill_default_target(candidate, reviewer)
            target = candidate.promotion_target
        return self.candidates.transition(candidate, "approved", reviewer=reviewer,
            review_note="owner_autonomous_v1：结构化权威与安全门通过。", promotion_target=target)

    # LLM: 与提交/恢复共用目标解析；持久补全使用完整快照CAS，不借用同状态transition空操作。
    # 函数用途: 为符合原默认政策的用户长期事实补上实际保存的落点。
    def _fill_default_target(
        self,
        candidate: MemoryCandidate,
        reviewer: str,
    ) -> MemoryCandidate:
        if (str(candidate.promotion_target or "").strip().lower() in {"", "none"}
                and _promotion_target(candidate) == "long_term"):
            return self.candidates.fill_long_term_target(candidate, reviewer)
        return candidate

    # LLM: 提交在 policy 锁内先复核名单（mc4-3103）：cleanup 的名单追加与晋升提交不能交错，
    #   复核与写入必须在同一临界区；未接线 exclusion_store 时退化为无复核提交。
    # 函数用途: 在 policy 锁内复核名单后提交目标。
    def _commit_with_conflict_handling(
        self,
        candidate: MemoryCandidate,
        reviewer: str,
        confirmed: bool,
    ) -> tuple[_TargetCommit, MemoryCandidate]:
        return _commit_with_exclusion_guard(
            self, candidate, reviewer=reviewer, confirmed=confirmed
        )

    # LLM: 原晋升已经正式提交后才发布通知；失败不能谎报正式写入未发生，记录固定诊断，重复收尾可幂等补发。
    # 函数用途: 返回准确晋升结果，condense欠账由外层原批次完成或耐久保留。
    def _finalize_promotion(
        self,
        candidate: MemoryCandidate,
        reviewer: str,
        outcome: _TargetCommit,
    ) -> MemoryPromotionResult:
        if self.rule_notices_enabled:
            from .rule_notices import publish_promoted_rule

            try:
                publish_promoted_rule(self, candidate, outcome.reference, max_chars=self.rule_notices_max_chars)
            except (OSError, UnicodeError, ValueError):
                logging.getLogger(__name__).warning("RULE_NOTICE_WRITE_FAILED")
        return MemoryPromotionResult(
            candidate.candidate_id,
            True,
            candidate.status,
            AUTO_SUPERSEDED_REASON if outcome.superseded is not None else "PROMOTED",
            outcome.reference,
            formal_memory_changed=outcome.changed,
            superseded=outcome.superseded,
            project_binding_status=outcome.project_binding_status,
        )

    # LLM: user_explicit 逐条回查消息；工具事实及所有声明产物均逐条回查生产调用的宿主成功终态。
    # 函数用途: 返回空字符串表示证据通过，否则返回稳定阻塞码。
    def _verify_evidence(self, candidate: MemoryCandidate) -> str:
        if candidate.origin == "user_explicit":
            if not candidate.source_message_refs:
                return "USER_MESSAGE_EVIDENCE_MISSING"
            verified = [self.message_verifier.verify(ref) for ref in candidate.source_message_refs]
            if not all(verified) or not any(item and item.get("role") == "user" for item in verified):
                return "USER_MESSAGE_EVIDENCE_INVALID"
        from .evidence_admission import tool_evidence_failure

        return tool_evidence_failure(candidate, self.tool_verifier)

    # LLM: 证据失败CAS原快照进入blocked；终态只返回结果，旧失败不得覆盖并发已提交候选。
    # 函数用途: 持久化缺证据阻塞。
    def _block_missing_evidence(
        self,
        candidate: MemoryCandidate,
        reviewer: str,
        reason_code: str,
    ) -> MemoryPromotionResult:
        if candidate.status in {"pending_review", "approved"}:
            blocked = self.candidates.transition(
                candidate,
                "blocked_missing_evidence",
                reviewer=reviewer,
                review_note=reason_code,
            )
            status = blocked.status
        else:
            status = candidate.status
        return MemoryPromotionResult(
            candidate.candidate_id,
            False,
            status,
            reason_code,
        )


# LLM: 与单条同优先级核证、冷却、权威和自动治理；只组织原候选批次，不保存第二份批准状态。
# 函数用途: 逐项预检后一次落盘批准/证据阻塞，返回可正式提交的耐久快照。
def _prepare_promotion_batch(service, rows, reviewer, automatic):
    from .promotion_remove_recovery import recover_committed_update, recover_promotion_result

    changes, ready, procedural, results = [], {}, [], {}
    for expected in rows:
        cid = expected.candidate_id
        try:
            candidate = service.candidates.get(cid)
        except KeyError:
            results[cid] = MemoryPromotionResult(cid, False, "missing", "CANDIDATE_CHANGED_AFTER_VERIFICATION")
            continue
        if candidate != expected:
            results[cid] = MemoryPromotionResult(cid, False, candidate.status, "CANDIDATE_CHANGED_AFTER_VERIFICATION")
            continue
        if _has_promoted_project_binding(candidate):
            results[cid] = _replay_project_binding(service, candidate)
            continue
        validity_conflict = _replay_validity_conflict(service, candidate)
        if validity_conflict is not None:
            results[cid] = validity_conflict
            continue
        recovery = recover_promotion_result(service, candidate, reviewer)
        if recovery is None:
            recovery = recover_committed_update(service, candidate, reviewer)
        if recovery is not None:
            results[cid] = recovery
            continue
        early = _promotion_precheck(candidate, automatic)
        if early is not None:
            results[cid] = early
            continue
        if (automatic and candidate.commit_obligation and candidate.obligation_retry_after
                and datetime.fromisoformat(candidate.obligation_retry_after) > datetime.now(timezone.utc)):
            results[cid] = MemoryPromotionResult(cid, False, candidate.status, "COMMIT_OBLIGATION_BACKOFF",
                project_binding_status=_deferred_project_binding_status(candidate.obligation_blocked_reason))
            continue
        code = service._verify_evidence(candidate)
        if code:
            status = "blocked_missing_evidence" if candidate.status in {"pending_review", "approved"} else candidate.status
            if status != candidate.status:
                changes.append((candidate, status, {"review_note": code}))
            results[cid] = MemoryPromotionResult(cid, False, status, code)
            continue
        effective = replace(candidate, promotion_target=_promotion_target(candidate))
        code = _absolute_authority_block(effective)
        if not code and automatic:
            code = _automatic_policy_block(effective, owner_home=service.persona.owner_home)
        if code:
            if automatic:
                _register_automatic_governance_review(service, candidate, code)
            results[cid] = MemoryPromotionResult(cid, False, candidate.status, code)
            continue
        if effective.proposed_action != "remove" and _is_skill_carrier_candidate(effective):
            if not automatic and candidate.status != "approved":
                results[cid] = MemoryPromotionResult(cid, False, candidate.status, "REVIEW_REQUIRED")
                continue
            procedural.append(candidate)
            continue
        if candidate.status == "pending_review" and automatic:
            changes.append((candidate, "approved", {"promotion_target": effective.promotion_target,
                "review_note": "owner_autonomous_v1：结构化权威与安全门通过。"}))
        elif candidate.status == "approved":
            if candidate.promotion_target in {"", "none"} and effective.promotion_target == "long_term":
                changes.append((candidate, "approved", {"promotion_target": "long_term"}))
        else:
            results[cid] = MemoryPromotionResult(cid, False, candidate.status, "REVIEW_REQUIRED")
            continue
        ready[cid] = candidate
    if changes:
        try:
            saved = service.candidates.transition_batch(changes, reviewer=reviewer)
        except _UNCERTAIN_PROMOTION_ERRORS:
            raise
        except (OSError, OwnerQuotaExceeded, OwnerQuotaLockContention) as exc:
            reason = _recoverable_promotion_reason(exc)
            obligations = list(ready.values())
            saved_obligations = service.candidates.commit_batch(obligations, reviewer=reviewer, promotion_refs={},
                deferred_reasons={row.candidate_id: reason for row in obligations})
            for candidate, saved in zip(obligations, saved_obligations, strict=True):
                code = "CANDIDATE_CHANGED_AFTER_VERIFICATION" if isinstance(saved, Exception) else reason
                results[candidate.candidate_id] = MemoryPromotionResult(candidate.candidate_id, False,
                    getattr(saved, "status", candidate.status), code)
            for candidate, _status, _options in changes:
                if candidate.candidate_id not in ready:
                    # 未通过证据门的候选不能新增提交责任，也不能把未落盘的blocked当已保存事实。
                    current = service.candidates.get(candidate.candidate_id)
                    results[candidate.candidate_id] = MemoryPromotionResult(candidate.candidate_id, False, current.status, reason)
            if procedural:
                results.update(
                    _delegate_procedural_candidates(
                        service, tuple(procedural), reviewer=reviewer, automatic=automatic
                    )
                )
            return (), results
        for (candidate, _status, _options), updated in zip(changes, saved, strict=True):
            cid = candidate.candidate_id
            if isinstance(updated, Exception):
                results[cid] = MemoryPromotionResult(cid, False, getattr(updated, "status", "missing"),
                    "CANDIDATE_CHANGED_AFTER_VERIFICATION")
                ready.pop(cid, None)
            elif cid in ready:
                ready[cid] = updated
    if procedural:
        results.update(
            _delegate_procedural_candidates(
                service, tuple(procedural), reviewer=reviewer, automatic=automatic
            )
        )
    return tuple(ready.values()), results


# LLM: 冲突转换仍按同一快照CAS，失败不碰正式目标；并发终态不能被批次冲突覆盖。
# 函数用途: 批量保存正式目标冲突，并把候选竞争映射回逐项结果。
def _batch_conflict_receipts(service, changes, results, reviewer, *, deferred):
    try:
        saved = service.candidates.transition_batch(changes, reviewer=reviewer)
    except _UNCERTAIN_PROMOTION_ERRORS:
        raise
    except (OSError, OwnerQuotaExceeded, OwnerQuotaLockContention) as exc:
        # 冲突尚未落盘，不能回执blocked；同批其他正式成功项仍须继续终态收口。
        deferred.update(dict.fromkeys((candidate.candidate_id for candidate, _status, _options in changes),
                                     _recoverable_promotion_reason(exc)))
        return
    for (candidate, _status, _options), updated in zip(changes, saved, strict=True):
        if isinstance(updated, Exception):
            results[candidate.candidate_id] = MemoryPromotionResult(candidate.candidate_id, False,
                getattr(updated, "status", "missing"), "CANDIDATE_CHANGED_AFTER_VERIFICATION")


# LLM: 目标成功不等于回执成功；落盘失败只为未收口项记退避，不追加正式内容或丢弃同批成功事实。
# 函数用途: 一次收口所有成功项及暂态失败，精确返回目标引用、实际变更和候选终态。
def _finish_promotion_batch(service, prepared, outcomes, deferred, results, reviewer):
    selected = [row for row in prepared if row.candidate_id in outcomes or row.candidate_id in deferred]
    if not selected:
        return
    refs = {cid: outcome.reference for cid, outcome in outcomes.items()}
    try:
        saved = service.candidates.commit_batch(selected, reviewer=reviewer, promotion_refs=refs, deferred_reasons=deferred)
    except _UNCERTAIN_PROMOTION_ERRORS:
        raise
    except (OSError, OwnerQuotaExceeded, OwnerQuotaLockContention) as exc:
        reason = _recoverable_promotion_reason(exc)
        deferred = {**deferred, **{row.candidate_id: (
            "REMOVE_CLEANUP_PENDING" if row.proposed_action == "remove" and _promotion_target(row) == "long_term"
            else reason) for row in selected if row.candidate_id in outcomes}}
        saved = service.candidates.commit_batch(selected, reviewer=reviewer, promotion_refs={}, deferred_reasons=deferred)
        refs = {}
    for candidate, updated in zip(selected, saved, strict=True):
        cid = candidate.candidate_id
        outcome = outcomes.get(cid)
        if isinstance(updated, Exception):
            results[cid] = MemoryPromotionResult(cid, False, getattr(updated, "status", "missing"),
                "CANDIDATE_CHANGED_AFTER_VERIFICATION", outcome.reference if outcome else "",
                formal_memory_changed=bool(outcome and outcome.changed))
        elif cid in refs:
            results[cid] = service._finalize_promotion(updated, reviewer, outcome)
        else:
            results[cid] = MemoryPromotionResult(cid, False, updated.status, deferred[cid],
                outcome.reference if outcome else "", formal_memory_changed=bool(outcome and outcome.changed),
                project_binding_status=_deferred_project_binding_status(deferred[cid]))


# LLM: owner_home由真实Persona仓库注入，只读原宿主治理；原AGENTS/来源/权威/精确目标门不放宽。
# 函数用途: 返回自动资格及当前管理员治理的稳定阻断码，不写候选或正式库。
def _automatic_policy_block(candidate: MemoryCandidate, *, owner_home: Path | None = None) -> str:
    if str(candidate.promotion_target or "").strip().lower() == "agents":
        return "AUTO_AGENTS_WRITE_FORBIDDEN"
    if owner_home is not None:
        from ..user_space.managed_user_governance import _persona_governance

        code = _managed_learning_policy_block(_persona_governance(owner_home), _promotion_target(candidate))
        if code:
            return code
    # 自动学习对旧空来源也保守关闭；人工审核不调用此策略，不能借空字段授予自动资格。
    source = candidate.learning_source if isinstance(candidate.learning_source, dict) else {}
    if not projection_is_learnable(source):
        return "AUTO_POLICY_LEARNING_SOURCE_UNVERIFIED"
    if host_promotion_mode(candidate) != "auto_eligible":
        return "AUTO_POLICY_AUTHORITY_REQUIRES_REVIEW"
    if candidate.proposed_action in {"replace", "remove", "merge"} and not candidate.target_entry_id:
        return "AUTO_POLICY_EXACT_TARGET_REQUIRED"
    if candidate.conflicts_with:
        return "AUTO_POLICY_CONFLICT_UNRESOLVED"
    scope = MemoryScope.from_value(candidate.scope)
    if scope.scope_type == "temporary" and not candidate.valid_until:
        return "AUTO_POLICY_TEMPORARY_REQUIRES_EXPIRY"
    return ""


# LLM: 只为已核owner的治理阻断提审；同候选完整快照串行去重，原状态机应用批准，不新增候选状态。
# 函数用途: 保留原候选并登记唯一pending_admin_review待管理员处理。
def _register_automatic_governance_review(service, candidate, code):
    if not code.startswith("AUTO_GOVERNANCE_"):
        return
    from ..user_space.governance_review_store import GovernanceReviewStore
    from ..user_space.managed_user_governance import _persona_governance

    context = _persona_governance(service.persona.owner_home)
    if context is None:
        return
    control, identity, home = context
    digest = hashlib.sha256(json.dumps(candidate.to_record(), sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    action = {"candidate_id": candidate.candidate_id, "candidate_sha256": digest}
    name = "memory-review-" + hashlib.sha256(candidate.candidate_id.encode()).hexdigest()
    with control.locked(name):
        # 主管理面只读精确已解析目标的原队列，不向申请者暴露其它owner或批准能力。
        pending = GovernanceReviewStore(home.root).list_reviews(home.owner_id, status_filter="pending_admin_review",
                                                               review_type_filter="memory_promotion")
        if not any(item["requested_action"] == action for item in pending["items"]):
            GovernanceReviewStore(home.root, actor_owner=identity).submit_review(home.owner_id, "memory_promotion",
                action, reason=code)


# LLM: 人工审核也不能把模型推断制造成正式用户事实或SOUL权威；AGENTS禁写与会话/临时范围约束不可绕过。
# AGENTS is user-write-only: every automatic promotion path is blocked earlier in
# _automatic_policy_block (AUTO_AGENTS_WRITE_FORBIDDEN), while temporary/session instructions
# still cannot become a durable USER profile.
# 函数用途: 返回模型自主或人工路径都不能绕过的正式事实与 SOUL/USER 权威阻塞码。
def _absolute_authority_block(candidate: MemoryCandidate) -> str:
    if (
        candidate.origin == "model_inferred"
        and candidate.promotion_target in {"long_term", "user", "soul"}
        and candidate.candidate_type != "working_agreement"
    ):
        # working_agreement 的可信来源由学习来源门承担（§3.3 专门的审核规则）；
        # 事实/事件/项目仍要求 user_explicit/tool_verified。
        return "MODEL_INFERRED_FORMAL_AUTHORITY_FORBIDDEN"
    if (
        candidate.promotion_target in {"user", "soul"}
        and candidate.origin != "user_explicit"
    ):
        return "PERSONA_USER_EXPLICIT_REQUIRED"
    scope = MemoryScope.from_value(candidate.scope)
    if candidate.promotion_target == "user" and scope.scope_type in {
        "session",
        "temporary",
    }:
        return "TEMPORARY_USER_PROFILE_FORBIDDEN"
    return ""




# LLM: 英文关键词只做词面抽取(ASCII 词/小写/停用词过滤),不做词义或翻译判断。
# 函数用途: 从正文抽取英文关键词,供 BM25 臂跨语言命中中文记忆。
def _english_keywords(text: str) -> list[str]:
    words = re.findall(r"[A-Za-z][A-Za-z0-9_-]+", str(text or ""))
    kept: list[str] = []
    for word in words:
        low = word.lower()
        if len(low) < _EN_KEYWORD_MIN_LEN_CHARS or low in _EN_KEYWORD_STOPWORDS:
            continue
        if low not in kept:
            kept.append(low)
    return kept[:_EN_KEYWORD_MAX_COUNT]


# LLM: 与 store 共用同一 normalized 合同，promotion 不复制第三套规范化。
# 函数用途: 在既有同 subject/scope 条目中按规范化正文找同文条目。
def _same_content_in(
    records: list[MemoryRecord],
    candidate: MemoryCandidate,
) -> MemoryRecord | None:
    normalized = normalized_memory_content(candidate.content)
    return next(
        (item for item in records if normalized_memory_content(item.content) == normalized),
        None,
    )


def long_term_validity_matches(record: MemoryRecord, request: MemoryCandidate | CandidateObservation) -> bool:
    attributes = record.attributes or {}
    current_start, current_until = normalized_validity_window(
        attributes.get("valid_from"), attributes.get("valid_until"),
    )
    proposed_start, proposed_until = normalized_validity_window(request.valid_from, request.valid_until)
    if record.expires_at:
        return current_start == proposed_start and record.expires_at == _expiry_epoch(proposed_until)
    return (current_start, current_until) == (proposed_start, proposed_until)


def current_promoted_add_record(memory: JsonlMemory, candidate: MemoryCandidate) -> MemoryRecord | None:
    if (candidate.status != "promoted" or candidate.proposed_action != "add"
            or not candidate.promotion_ref.startswith(_LONG_TERM_REF_PREFIX)):
        return None
    entry_id = candidate.promotion_ref.removeprefix(_LONG_TERM_REF_PREFIX)
    records = _same_subject_scope(memory.read_ids([entry_id]), candidate)
    return _same_content_in(records, candidate)


def validity_conflict_result(candidate_id: str, target: MemoryRecord | None, *,
                             promotion_ref: str = "") -> MemoryPromotionResult:
    if target is not None:
        return MemoryPromotionResult(
            candidate_id, False, "blocked_conflict", MEMORY_VALIDITY_CONFLICT,
            _LONG_TERM_REF_PREFIX + target.entry_id,
            target_entry_id=target.entry_id, target_entry_version=target.version,
        )
    return MemoryPromotionResult(candidate_id, False, "blocked_conflict", MEMORY_VALIDITY_CONFLICT,
                                 promotion_ref)


def current_add_conflict_record(memory, candidate: MemoryCandidate) -> MemoryRecord | None:
    """只按已登记的唯一冲突编号回查，重新核对正式条目的主题与范围。"""
    if (candidate.status != "blocked_conflict" or candidate.proposed_action != "add"
            or _promotion_target(candidate) != "long_term" or len(candidate.conflicts_with) != 1):
        return None
    existing = _same_subject_scope(memory.read_ids(candidate.conflicts_with), candidate)
    return existing[0] if len(existing) == 1 else None


def _replay_validity_conflict(service, candidate: MemoryCandidate) -> MemoryPromotionResult | None:
    current = current_add_conflict_record(service.long_term, candidate)
    target = _same_content_in([current], candidate) if current else None
    if target is not None and not long_term_validity_matches(target, candidate):
        return validity_conflict_result(candidate.candidate_id, target)
    return None


# LLM: 观察入口已拒绝脏值,但已落账的旧候选绕过入口仍会走到晋升边界,必须再校验一次。
# 函数用途: add 候选必须使用可召回的规范 scope,非法即 blocked_conflict,不落任何字节。
def _ensure_recallable_scope_for_add(candidate: MemoryCandidate) -> None:
    if candidate.proposed_action != "add":
        return
    try:
        MemoryScope.for_new_observation(candidate.scope)
    except ValueError as exc:
        raise _PromotionConflict(
            "SCOPE_NOT_RECALLABLE",
            tuple(),
        ) from exc


# LLM: 与写入侧共用 canonical 合同：project 的 project:/task: 前缀是同一身份的两种拼写，
# 同 scope 判定必须归一后比较，否则旧 task:<id> 账本与新 project:<id> 候选会生成第二条
# 正式事实。坏值退回字面相等（不扩大幂等合并范围，fail-closed）。
# 函数用途: 判断 long_term 条目 scope 与候选 scope 是否同一身份。
def _same_scope_identity(scope_type: str, scope_key: object, candidate_scope: MemoryScope) -> bool:
    from .scope_contract import canonical_scope_key

    if scope_type != candidate_scope.scope_type:
        return False
    try:
        return canonical_scope_key(scope_type, scope_key) == canonical_scope_key(
            candidate_scope.scope_type, candidate_scope.scope_key
        )
    except ValueError:
        return str(scope_key or "") == str(candidate_scope.scope_key or "")


# LLM: 正式覆盖只能使用宿主冻结的观察版本；旧缺字段候选保守阻断，墙钟先后不能授予覆盖权。
# 函数用途: 核对目标观察版本并返回稳定冲突码，后续写入继续使用同一版本CAS。
def _stale_target_observation(candidate: MemoryCandidate, prior: MemoryRecord) -> str:
    version = candidate.target_entry_version
    if type(version) is not int or version < 1:
        return "TARGET_ENTRY_OBSERVATION_VERSION_MISSING"
    if prior.version != version:
        return "TARGET_ENTRY_STALE_OBSERVATION"
    return ""


# LLM: conflict 比较明确读取 subject_key + scope_type + scope_key；适用条件文字不参与身份猜测。
# 函数用途: 查找同主题同范围（canonical 等价）的 active 长期记忆。
def _same_subject_scope(
    records: list[MemoryRecord],
    candidate: MemoryCandidate,
) -> list[MemoryRecord]:
    scope = MemoryScope.from_value(candidate.scope)
    result: list[MemoryRecord] = []
    for record in records:
        attributes = record.attributes if isinstance(record.attributes, dict) else {}
        if (
            str(attributes.get("subject_key") or "") == candidate.subject_key
            and _same_scope_identity(
                str(attributes.get("scope_type") or "legacy"),
                attributes.get("scope_key") or "legacy",
                scope,
            )
        ):
            result.append(record)
    return result


# LLM: 空 add 提交只能作为存储/晋升身份漂移的安全诊断；不得按正文返回另一个 scope 的假成功 ref。
# 函数用途: 为结构化冲突结果列出精确同正文旧条目 ID，不负责语义合并或选择替换目标。
def _exact_content_entry_ids(
    records: list[MemoryRecord],
    candidate: MemoryCandidate,
) -> tuple[str, ...]:
    normalized = normalized_memory_content(candidate.content)
    return tuple(
        item.entry_id
        for item in records
        if normalized_memory_content(item.content) == normalized and item.entry_id
    )


_PROJECT_BINDING_BASIS = "project_binding_basis"


def _project_binding_workspaces(candidate):
    from ..tooling.registry_workspace import read_workspace_ref

    if MemoryScope.from_value(candidate.scope).scope_type == "project":
        for ref in candidate.evidence_refs:
            if ref.get("kind") == "workspace_binding":
                workspace = read_workspace_ref({**ref, "workspace_ref": ref.get("ref_id")})
                if workspace is not None:
                    yield workspace


def _long_term_commit_attributes(service, candidate):
    attributes = _long_term_attributes(candidate)
    basis = {}
    for workspace in _project_binding_workspaces(candidate):
        try:
            basis[workspace.workspace_ref] = project_bindings.capture_generation(
                service.persona.owner_home, workspace.root,
            )
        except (OSError, ValueError) as exc:
            _warn_project_binding(exc, "basis")
            # Keep the original candidate retryable until its predecessor can be established.
            raise _PromotionBlocked(candidate.status, project_bindings.PROJECT_BINDINGS_UNREADABLE) from exc
    if basis:
        # The formal commit is the durable proof. Workspace paths remain in candidate evidence.
        attributes[_PROJECT_BINDING_BASIS] = basis
    return attributes


def _publish_project_binding(service, candidate, record):
    if record.source != f"candidate:{candidate.candidate_id}":
        return ""
    basis = record.attributes.get(_PROJECT_BINDING_BASIS)
    if not isinstance(basis, dict):
        return ""
    scope = MemoryScope.from_value(candidate.scope)
    if (record.attributes.get("scope_type"), record.attributes.get("scope_key")) != (scope.scope_type, scope.scope_key):
        return ""
    states = set()
    for workspace in _project_binding_workspaces(candidate):
        expected = basis.get(workspace.workspace_ref)
        if not isinstance(expected, str):
            continue
        try:
            states.add(project_bindings.record(
                service.persona.owner_home, scope.scope_key, workspace.root,
                expected_identity=workspace.root_identity, publication=(expected, candidate.candidate_id),
            ))
        except (OSError, UnicodeError, ValueError) as exc:
            _warn_project_binding(exc, "publication")
            states.add("pending")
    return next((state for state in ("pending", "superseded", "settled") if state in states), "")


def _warn_project_binding(error, phase):
    logging.getLogger(__name__).warning(
        "PROJECT_BINDING_IO_FAILED phase=%s error_type=%s next_action=retry_promotion",
        phase, type(error).__name__,
    )


def _deferred_project_binding_status(reason: str) -> str:
    return "pending" if reason == project_bindings.PROJECT_BINDINGS_UNREADABLE else ""


def _long_term_commit(service, candidate, record, *, changed):
    return _TargetCommit(
        _LONG_TERM_REF_PREFIX + record.entry_id, changed,
        project_binding_status=_publish_project_binding(service, candidate, record),
    )


def _has_promoted_project_binding(candidate: MemoryCandidate) -> bool:
    return (candidate.status == "promoted" and candidate.proposed_action != "remove"
            and candidate.promotion_ref.startswith(_LONG_TERM_REF_PREFIX)
            and any(_project_binding_workspaces(candidate)))


def _retry_verified_project_binding(service, expected: MemoryCandidate) -> MemoryPromotionResult:
    try:
        candidate = service.candidates.get(expected.candidate_id)
    except KeyError:
        return MemoryPromotionResult(expected.candidate_id, False, "missing", "CANDIDATE_CHANGED_AFTER_VERIFICATION")
    if candidate != expected:
        return MemoryPromotionResult(candidate.candidate_id, False, candidate.status,
                                     "CANDIDATE_CHANGED_AFTER_VERIFICATION")
    return _replay_project_binding(service, candidate)


def _replay_project_binding(service, candidate):
    result = MemoryPromotionResult(candidate.candidate_id, True, "promoted", "ALREADY_PROMOTED",
                                   candidate.promotion_ref)
    try:
        records = service.long_term.read_ids([candidate.promotion_ref.removeprefix(_LONG_TERM_REF_PREFIX)])
    except (OSError, UnicodeError, ValueError, sqlite3.Error) as exc:
        _warn_project_binding(exc, "replay")
        return replace(result, project_binding_status="pending")
    if not records or records[0].source != f"candidate:{candidate.candidate_id}":
        return replace(result, project_binding_status="superseded")
    return replace(result, project_binding_status=_publish_project_binding(service, candidate, records[0]))


# LLM: 长期事实 attributes 只保存短结构化 provenance/scope，不复制完整用户原话或工具输出。
# 函数用途: 构造 long_term 记录元数据。
def _long_term_attributes(candidate: MemoryCandidate) -> dict[str, object]:
    scope = MemoryScope.from_value(candidate.scope)
    attributes: dict[str, object] = {
        "candidate_id": candidate.candidate_id,
        "candidate_type": candidate.candidate_type,
        "origin": candidate.origin,
        "subject_key": candidate.subject_key,
        "scope_type": scope.scope_type,
        "scope_key": scope.scope_key,
        "applies_when": scope.applies_when,
        "excludes_when": scope.excludes_when,
        "valid_from": candidate.valid_from,
        "valid_until": candidate.valid_until,
        "keywords_en": _english_keywords(candidate.content),
        "evidence_refs": normalize_reference_list(
            [
                *candidate.source_message_refs,
                *candidate.source_tool_refs,
                *candidate.source_artifact_refs,
                *(ref for ref in candidate.evidence_refs if ref.get("kind") != "workspace_binding"),
            ]
        )[:32],
    }
    # 工作约定与子代理来源：来源投影和 run/task 关联进正式记录，撤回与审计可回溯标签。
    learning = candidate.learning_source if isinstance(candidate.learning_source, dict) else {}
    if learning:
        attributes["learning_source"] = dict(learning)
    if candidate.source_run_ids or candidate.source_task_ids:
        attributes["source_run_ids"] = list(candidate.source_run_ids)[:32]
        attributes["source_task_ids"] = list(candidate.source_task_ids)[:32]
    return attributes


# LLM: lesson 永不写进 long_term；这里只映射允许的事实种类。
# 函数用途: 选择长期记忆 kind。
def _long_term_kind(candidate_type: str) -> str:
    return {
        "long_term_fact": "fact",
        "event": "event",
        "project": "project",
        "working_agreement": "working_agreement",
    }[candidate_type]


# LLM: valid_until是唯一过期来源；转换和正式仓库非负约束共用，工具全批预检可在写入前调用。
# 函数用途: 将带时区ISO失效时间转为已经通过正式约束的epoch。
def _expiry_epoch(value: str) -> float:
    from .jsonl import _operation_expiry

    if not str(value or "").strip():
        return 0.0
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("candidate valid_until lacks timezone")
    return _operation_expiry(parsed.timestamp())


# LLM: Persona 行显式携带 typed scope，避免 macOS/Linux 等不同环境事实变成无范围冲突文本。
# 函数用途: 生成 USER/SOUL/AGENTS 中自包含的一行。
def _scoped_persona_content(content: str, scope: MemoryScope) -> str:
    condition = f"；适用：{scope.applies_when}" if scope.applies_when else ""
    exclusion = f"；不适用：{scope.excludes_when}" if scope.excludes_when else ""
    normalized = " ".join(content.split())
    return f"[{scope.scope_type}:{scope.scope_key}] {normalized}{condition}{exclusion}"


# LLM: 冲突异常只携带稳定 entry IDs 和原因码，不把旧正文回显到 candidate review。
# 类用途: 触发 blocked_conflict 状态迁移。
class _PromotionConflict(RuntimeError):
    # LLM: conflicts_with 只接收精确正式 entry ID，reason_code 保持稳定供状态机消费；
    #   candidate 仅在冲突发生于已落盘的新快照（如替换绑定后重试）时给出，转 blocked_conflict 须用它做 CAS。
    # 函数用途: 构造一次不含正文的晋升冲突。
    def __init__(self, reason_code: str, conflicts_with: tuple[str, ...],
                 candidate: MemoryCandidate | None = None, *, target: MemoryRecord | None = None) -> None:
        self.target = target
        self.reason_code = reason_code
        self.conflicts_with = conflicts_with
        self.candidate = candidate
        super().__init__(reason_code)


# LLM: 提交失败已落状态迁移的载体；只携带稳定 status 与原因码。
# 类用途: 让主流程把 blocked/门槛失败转成 MemoryPromotionResult，不吞回退路径。
class _PromotionBlocked(RuntimeError):
    # LLM: 此异常只运输已迁移状态及稳定原因码，不执行额外状态变更，不携带候选正文。
    # 函数用途: 构造一次已迁移状态的晋升阻断。
    def __init__(self, status: str, reason_code: str, *, target: MemoryRecord | None = None) -> None:
        self.target = target
        self.status = status
        self.reason_code = reason_code
        super().__init__(reason_code)


__all__ = [
    "ConversationMessageEvidenceVerifier",
    "LocalStoreToolEvidenceVerifier",
    "MemoryPromotionDependencies",
    "MemoryPromotionPolicy",
    "MemoryPromotionResult",
    "MemoryPromotionService",
    "MessageEvidenceVerifier",
    "RejectingMessageEvidenceVerifier",
    "RejectingToolEvidenceVerifier",
    "ToolEvidenceVerifier",
    "VerifiedToolEvidence",
]


# LLM: 正式提交前治理标记也受暂态失败处理；未知异常不得转义务重放，CAS不覆盖新终态。
# 函数用途: 把提交与清理的不同终态转换为准确回执，并持久保留已核候选的履约退避。
def _commit_promotion_result(service, candidate, reviewer, confirmed):
    from ._jsonl_indexing import RemovalCleanupError

    candidate_id = candidate.candidate_id
    try:
        if _promotion_target(candidate) == "long_term":
            _register_condense_debt(service.long_term, service.candidates)
        outcome, promoted = service._commit_with_conflict_handling(
            candidate, reviewer, confirmed
        )
    except LessonRoutingPendingError as exc:
        return MemoryPromotionResult(candidate_id, False, candidate.status, "LESSON_ROUTING_PENDING",
                                     exc.promotion_ref, formal_memory_changed=exc.formal_memory_changed)
    except RemovalCleanupError as exc:
        return MemoryPromotionResult(candidate_id, False, candidate.status, "REMOVE_CLEANUP_PENDING",
                                     formal_memory_changed=exc.formal_memory_changed)
    except _PromotionBlocked as exc:
        if exc.target is not None:
            return validity_conflict_result(candidate_id, exc.target)
        if exc.status == candidate.status and candidate.status == "approved":
            result = _defer_promotion_failure(service, candidate, exc.reason_code)
        else:
            result = MemoryPromotionResult(candidate_id, False, exc.status, exc.reason_code)
        _register_automatic_governance_review(service, candidate, exc.reason_code)
        return result
    except _UNCERTAIN_PROMOTION_ERRORS:
        raise
    except CandidateStateChangedError:
        return _defer_promotion_failure(service, candidate, "CANDIDATE_CHANGED_AFTER_VERIFICATION")
    except (OSError, OwnerQuotaExceeded, OwnerQuotaLockContention) as exc:
        return _defer_promotion_failure(service, candidate, _recoverable_promotion_reason(exc))
    except ValueError as exc:
        if str(exc) in _PER_ITEM_BARRIER_CODES:
            return MemoryPromotionResult(candidate_id, False, candidate.status, str(exc))
        raise
    return service._finalize_promotion(promoted, reviewer, outcome)


# LLM: 仅按异常类型分类已确认可恢复的失败，不从异常文字或超时推断执行状态；未知类型由调用方先排除。
# 函数用途: 为批准准备和正式写入返回一致的IO、锁及容量退避原因。
def _recoverable_promotion_reason(error):
    if isinstance(error, OwnerQuotaExceeded):
        return "PROMOTION_CAPACITY_BLOCKED"
    if isinstance(error, (OwnerQuotaLockContention, BlockingIOError)):
        return "PROMOTION_LOCK_BLOCKED"
    return "PROMOTION_IO_BLOCKED"


# LLM: 先CAS旧核验快照；竞争后只对当前自动候选重新核全部门并单次CAS登记退避，不推进状态或重放正式写。
# 函数用途: 持久化准备及提交失败的义务；新终态或不再合格的快照保持原样，持续写失败则明确外抛。
def _defer_promotion_failure(service, candidate, reason):
    try:
        saved = service.candidates.defer_commit(candidate, reason)
    except CandidateStateChangedError:
        current = service.candidates.get(candidate.candidate_id)
        changed = MemoryPromotionResult(candidate.candidate_id, False, current.status,
                                        "CANDIDATE_CHANGED_AFTER_VERIFICATION")
        if (current.status not in {"pending_review", "approved"}
                or _AUTOMATIC_PROMOTION.get() != (id(service), candidate.candidate_id)
                or _promotion_precheck(current, True) is not None
                or service._verify_evidence(current)
                or _absolute_authority_block(replace(current, promotion_target=_promotion_target(current)))
                or _automatic_policy_block(replace(current, promotion_target=_promotion_target(current)),
                                           owner_home=service.persona.owner_home)):
            return changed
        service.candidates.defer_commit(current, reason)
        return changed
    return MemoryPromotionResult(candidate.candidate_id, False, saved.status, reason,
                                 project_binding_status=_deferred_project_binding_status(reason))




# LLM: 上下文只聚合本批现有仓库和欠账代次，不授运行权、不缓存quota或来源；退出未知时必须保留全部标记。
# 类用途: 保存一份正式库的待治理责任，condense只在全部候选业务锁释放后执行。
@dataclass(frozen=True)
class _CondenseDebt:
    memory: object
    marker: Path
    generation: str


# LLM: 未知标记属于共享批次而非某层try；捕获内层异常不能恢复外层的治理资格。
# 类用途: 聚合本批欠账，并记住任何嵌套层出现过的执行未知。
@dataclass
class _PromotionBatchState:
    debts: dict = field(default_factory=dict)
    uncertain: bool = False


_PROMOTION_BATCH: ContextVar[_PromotionBatchState | None] = ContextVar("memory_promotion_batch", default=None)
_PER_ITEM_BARRIER_CODES = frozenset({"MEMORY_TOMBSTONED_CONTENT", "MEMORY_TOMBSTONED_ID"})
_UNCERTAIN_PROMOTION_ERRORS = (
    BoundedCallExitUnconfirmedError,
    GlobalWriteCommitUnavailable,
)


# LLM: 显式上下文跨lambda保留原批次，嵌套不提前收尾；未知/取消不condense，普通失败仍保留原异常与耐久欠账。
# 函数用途: 嵌套共享不可逆未知状态；最外层在全部业务锁退出后才每库治理一次。
@contextmanager
def promotion_batch(*, long_term=None, candidates=None):
    active = _PROMOTION_BATCH.get()
    batch = active if active is not None else _PromotionBatchState()
    token = _PROMOTION_BATCH.set(batch) if active is None else None
    try:
        _resume_condense_debt(long_term, candidates)
        yield
    except _UNCERTAIN_PROMOTION_ERRORS:
        batch.uncertain = True
        raise
    except BaseException as exc:
        if not isinstance(exc, Exception):
            batch.uncertain = True
        raise
    finally:
        if token is not None:
            _PROMOTION_BATCH.reset(token)
            if not batch.uncertain:
                _finish_condense_debts(batch.debts)


# LLM: 同根保持旧标记位置；独立协调根仅按已注入formal定位实际根，relative及formal身份校验不变，不丢旧欠账。
# 函数用途: 保留原治理标记并支持候选仓库与正式库使用不同的选定根。
def _condense_scope(memory, candidates) -> tuple[Path, str]:
    root = candidates.path.parent.resolve()
    formal = memory.path.resolve()
    if not formal.is_relative_to(root):
        root = formal.parent.parent if formal.parent.name == "long_term" else formal.parent
    relative = str(formal.relative_to(root))
    return root / "curator" / "pending_condense.json", relative


# LLM: 读取保持严格schema与formal身份；坏标记不能被当作空欠账覆盖，不从正文推断治理授权。
# 函数用途: 读取可跨重启恢复的治理责任，损坏时显式报错。
def _read_condense_marker(path: Path, formal: str) -> dict:
    report = read_json_object_report(path, context="memory.promotion.pending_condense")
    if report.load_error:
        raise RuntimeError("PROMOTION_PENDING_CONDENSE_CORRUPT")
    payload = report.payload
    through = payload.get("through")
    if payload and (set(payload) != {"schema", "formal", "pending", "generation", "through"}
                    or payload.get("schema") != "memory.pending_condense.v1"
                    or payload.get("formal") != formal or type(payload.get("pending")) is not bool
                    or not isinstance(payload.get("generation"), str) or not payload["generation"]
                    or (through is not None and (not isinstance(through, list) or len(through) != 5
                                                 or any(type(value) is not int for value in through)))):
        raise RuntimeError("PROMOTION_PENDING_CONDENSE_CORRUPT")
    return payload


# LLM: 标记写入沿原native末门，不持候选/政策/配额锁；每代正式写前落盘，未确认写入会阻断正式提交。
# 函数用途: 写入或完成同一份治理标记，不发出任何模型或网络请求。
def _write_condense_marker(path: Path, payload: dict) -> None:
    write_json_file_atomic_unlocked(path, payload, sort_keys=True)


# LLM: 本批同一原memory根只登记一次；新代先落耐久标记，旧批完成时不能清掉并发新代的欠账。
# 函数用途: 在第一条正式写入前登记批次condense责任，批准仍由原候选事务先行持久化。
def _register_condense_debt(memory, candidates) -> None:
    batch = _PROMOTION_BATCH.get()
    if batch is None:
        raise RuntimeError("promotion batch context is missing")
    debts = batch.debts
    path, formal = _condense_scope(memory, candidates)
    if str(path) in debts:
        _check_condense_formal(debts[str(path)], memory)
        return
    generation = uuid.uuid4().hex
    with locked_json_path(path):
        current = _read_condense_marker(path, formal)
        _write_condense_marker(path, {"schema": "memory.pending_condense.v1", "formal": formal,
                                     "pending": True, "generation": generation, "through": current.get("through")})
    debts[str(path)] = _CondenseDebt(memory, path, generation)


# LLM: 空批也检查当前owner唯一欠账；只恢复已声明的原仓库，缺正式依赖的测试替身不猜仓库或构造新服务。
# 函数用途: pending或正式版本晚于上次治理起点都要补跑，避免并发空批提前清账后丢掉迟到提交。
def _resume_condense_debt(memory, candidates) -> None:
    if memory is None or candidates is None:
        return
    path, formal = _condense_scope(memory, candidates)
    batch = _PROMOTION_BATCH.get()
    debts = batch.debts if batch is not None else {}
    if debts is not None and str(path) in debts:
        _check_condense_formal(debts[str(path)], memory)
        return
    current = _read_condense_marker(path, formal)
    if current and (current.get("pending") or current.get("through") != _condense_file_version(memory)):
        _register_condense_debt(memory, candidates)


# LLM: 只确认condense开始前的原正式版本，绝不把收尾时的更晚提交宣称已覆盖；治理自身改写可多补一轮，不能少治理。
# 函数用途: 锁外每批每库治理一次，同代CAS记起点版本；失败或晚到正式写保留可恢复的版本欠账。
def _finish_condense_debts(debts: dict) -> None:
    for debt in debts.values():
        try:
            through = _condense_file_version(debt.memory)
            debt.memory.condense()
            with locked_json_path(debt.marker):
                formal = str(debt.memory.path.resolve().relative_to(debt.marker.parent.parent))
                current = _read_condense_marker(debt.marker, formal)
                if current.get("generation") == debt.generation and current.get("pending"):
                    _write_condense_marker(debt.marker, {**current, "pending": False, "through": through})
        except _UNCERTAIN_PROMOTION_ERRORS:
            raise
        except Exception:
            logging.getLogger(__name__).warning("memory promotion pending_condense retained")


# LLM: 版本来自原正式文件五字段stat而非候选内容或另建权威；缺文件用None，权限和其它I/O错误不能伪装成空。
# 函数用途: 给耐久欠账绑定已覆盖版本的保守下界，检测旧批清账后的迟到正式提交。
def _condense_file_version(memory) -> list[int] | None:
    try:
        info = memory.path.stat()
    except FileNotFoundError:
        return None
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


# LLM: 一个原候选根只绑定唯一正式库；批内命中也须核规范路径，禁止跳过formal身份检查静默漏治理。
# 函数用途: 拒绝同一欠账标记混用不同正式文件的错误依赖绑定。
def _check_condense_formal(debt: _CondenseDebt, memory) -> None:
    if debt.memory.path.resolve() != memory.path.resolve():
        raise RuntimeError("PROMOTION_PENDING_CONDENSE_FORMAL_MISMATCH")
