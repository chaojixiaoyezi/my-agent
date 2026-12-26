# LLM: 本模块只读权威经历并生成预览；临时关系注释绑定来源和正式版本，锚点复用权威范围键，不写游标、不推断候选、不复制工具大输出。
# 模块用途: 把精确消息与审计游标后的新事件及同范围只读锚点整理为后台模型的有界 JSON 输入。
from __future__ import annotations

"""从 ConversationStore 与 owner audit 增量构造有界 Curator 输入。"""

import hashlib
import json
import math
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from ..common.cache_freshness import cache_entry_trustworthy
from ..conversation.learning_source import derive_source_projection, projection_is_learnable
from ..conversation.message_cursor import pass_position_scope
from ..io.cursor_cache import CursorCache, file_stamp
from .curator_audit_cursor import AuditCoverage, AuditRead, collect_audit_window
from .curator_formal import CuratorFormalMemoryInput
from .curator_models import MemoryCuratorConfig, MemoryCuratorState
from .learning_exclusions import thread_is_excluded
from .learning_source_authority import message_thread_source
from .scope_contract import canonical_scope_key

# 消息预览最多 6000 字符：多轮消息给足上下文又不过载。
_MESSAGE_PREVIEW_CHARS = 6_000
# 审计事件预览最多 1000 字符：事件详情截断，保留判定要点。
_AUDIT_PREVIEW_CHARS = 1_000
_SUCCESS_TOOL_STATUSES = frozenset(
    {"success", "succeeded", "ok", "completed", "committed", "applied"}
)
_INCOMPLETE_TOOL_EFFECTS = frozenset({"unknown", "not_started", "failed"})
# 可覆盖生产万级冷线程；仅保存文件指纹与游标，淘汰只会恢复原只读扫描。
_COLD_THREAD_EOF = CursorCache(16_384)
# 线程发现每个来源根只存一个目录续点；与逐线程EOF分开，避免旧线程大量命中挤掉owner公平续点。
_CURATOR_THREAD_DISCOVERY_MAX_ROOTS_COUNT = 16_384
_THREAD_DISCOVERY = CursorCache(_CURATOR_THREAD_DISCOVERY_MAX_ROOTS_COUNT)
# 每个来源根最多暂存一份待服务资格投影；不保留title/summary/整份metadata或消息正文。
_CURATOR_THREAD_OBSERVATION_MAX_BYTES = 8 * 1024

ToolReferenceQuery = Callable[[Path, tuple[str, ...], int], dict[str, object]]


# LLM: full_content 只在宿主内用于 quote/hash 核验，to_model 永远只发有界预览。
# 类用途: 保存一条待策展 ConversationStore 消息和可验证引用。
@dataclass(frozen=True)
class CuratorMessageInput:
    message_id: str
    thread_id: str
    role: str
    channel: str
    created_at: float
    full_content: str
    content_preview: str
    content_hash: str
    metadata: dict[str, object]
    # LLM: 消息所属线程的宿主来源投影（收集时读取，供候选来源判定用）；缺字段的旧线程为空（未知）。
    thread_source: dict[str, object] = field(default_factory=dict)
    referenced_files: tuple[dict[str, object], ...] = ()
    # 只由收集器生成；原始消息metadata不能自报广播身份。
    broadcast: dict[str, object] = field(default_factory=dict)

    # LLM: 运行身份只取宿主元数据；广播字段只取收集器冻结投影，原消息hash不变，模型不能自报去重键。
    # 函数用途: 生成可由宿主核验的消息证据引用并规范化 Gateway 请求编号。
    def ref(self) -> dict[str, object]:
        result: dict[str, object] = {
            "message_id": self.message_id,
            "thread_id": self.thread_id,
            "role": self.role,
            "channel": self.channel,
            "created_at": _iso_from_epoch(self.created_at),
            "content_hash": self.content_hash,
        }
        aliases = {
            "session_id": ("session_id",),
            "request_id": ("request_id", "gateway_request_id"),
            "task_id": ("task_id",),
            "run_id": ("run_id",),
        }
        for key, source_keys in aliases.items():
            value = next(
                (
                    str(self.metadata.get(source_key) or "").strip()
                    for source_key in source_keys
                    if str(self.metadata.get(source_key) or "").strip()
                ),
                "",
            )
            if value:
                result[key] = value
        return {**result, **self.broadcast}

    # LLM: preview与已核验文件摘录各自有界，完整工具正文不进入模型；文件证据不改变消息来源授权。
    # 函数用途: 把一条消息转成 Curator 严格输入对象。
    def to_model(self) -> dict[str, object]:
        return {
            **self.ref(),
            "content_preview": self.content_preview,
            "content_chars": len(self.full_content),
            "content_truncated": len(self.content_preview) < len(self.full_content),
            "metadata": _bounded_metadata(self.metadata),
            **({"referenced_files": list(self.referenced_files)} if self.referenced_files else {}),
        }


# LLM: audit payload 只保留工具/任务状态、hash、预览和引用，不携带 raw/output/content 正文。
# 类用途: 保存一条待策展 owner audit 事件。
@dataclass(frozen=True)
class CuratorAuditInput:
    event_id: str
    event_type: str
    created_at: str
    status: str
    operation_id: str
    tool_call_id: str
    tool_name: str
    tool_success: bool | None
    error_code: str
    effect_outcome: str
    session_id: str
    thread_id: str
    request_id: str
    task_id: str
    run_id: str
    content_hash: str
    source_ref: str
    artifact_ref: str
    artifact_hash: str
    artifact_size_bytes: int
    preview: str
    # 宿主在收集时冻结，不进入ref/to_model，不允许提取模型提交该字段。
    learning_source: dict[str, object] = field(default_factory=dict)

    # LLM: 事件类型与两个工具身份字段均取自 owner 审计行；status=ok 的助手轮次不能仅凭 ID 查找就成为工具引用。
    # 函数用途: 判断这是否是一条具有完整宿主身份的真实工具调用事件。
    def is_tool_call(self) -> bool:
        tool_name = self.tool_name.strip().lower()
        return (
            self.event_type.strip().lower() == "tool_call"
            and tool_name not in {"", "unknown"}
            and bool(self.tool_call_id.strip())
        )

    # LLM: tool_success 是宿主归档投影的规范 ToolResult.ok；副作用为 unknown/not_started 时保守拒绝，正式晋升写入长期记忆前仍须复核操作权威账。
    # 函数用途: 判断工具事件能否作为 Curator 的成功工具证据。
    def is_verified_success(self) -> bool:
        return (
            self.is_tool_call()
            and self.tool_success is True
            and self.status.strip().lower() in _SUCCESS_TOOL_STATUSES
            and self.effect_outcome.strip().lower() not in _INCOMPLETE_TOOL_EFFECTS
        )

    # LLM: 一条 audit 事件的最小证据引用；空字段不发送——56 行里 11 个恒空字段的键名与空值
    #   要占掉约 240 字符/行，属于同一批材料里的零信息重复。缺失即表示该字段为空，与显式空串语义一致。
    #   正文仍未进入引用；preview 由 to_model 单独投影。
    # 函数用途: 生成一条运行事件的最小证据引用。
    def ref(self) -> dict[str, object]:
        values: dict[str, object] = {
            "event_id": self.event_id,
            "event_type": self.event_type,
            "created_at": self.created_at,
            "status": self.status,
            "operation_id": self.operation_id,
            "tool_call_id": self.tool_call_id,
            "tool_name": self.tool_name,
            "tool_success": self.tool_success,
            "error_code": self.error_code,
            "effect_outcome": self.effect_outcome,
            "session_id": self.session_id,
            "thread_id": self.thread_id,
            "request_id": self.request_id,
            "task_id": self.task_id,
            "run_id": self.run_id,
            "content_hash": self.content_hash,
            "source_ref": self.source_ref,
            "artifact_ref": self.artifact_ref,
            "artifact_hash": self.artifact_hash,
            "artifact_size_bytes": self.artifact_size_bytes,
        }
        return {key: value for key, value in values.items() if value not in ("", None, 0)}

    # LLM: 模型只能看到有界 preview；完整工具大输出继续由 artifact 权威保存。
    # 函数用途: 把一条 audit 事件转成 Curator 输入对象。
    def to_model(self) -> dict[str, object]:
        return {**self.ref(), "preview": self.preview}


# LLM: 标注只属于当前批次的模型输入，既非证据也非持久状态；来源消失或正文摘要变化时不得继续发送。
# 类用途: 保存原生决策给提取模型的临时标签和优先级，不具备修改记忆或游标的权限。
@dataclass(frozen=True)
class CuratorDecisionAnnotation:
    source_kind: str
    source_id: str
    content_hash: str
    tag: str = ""
    priority: str = ""
    model: str = ""
    input_digest: str = ""
    tag_outcome: str = ""
    priority_outcome: str = ""
    required_refs: tuple[tuple[str, str], ...] = ()


# LLM: 关系只覆盖精确来源与正式条目的一对，不是候选、证据、动作或全库覆盖证明；版本归原仓库。
# 类用途: 保存提取前可选关系建议，既不持久化也不能触发记忆修改。
@dataclass(frozen=True)
class CuratorRelationAnnotation:
    source_kind: str
    source_id: str
    content_hash: str
    authority_type: str
    authority_id: str
    authority_ref: str
    authority_version: int
    formal_content_hash: str
    relation: str
    model: str
    input_digest: str
    coverage: str = "presented_pair_only"


# LLM: batch 保存的是这次 lease 看到的精确输入顺序；关系注释只附当前双边引用，不成为候选或正式记忆的第二状态。
# 类用途: 为 prompt、证据核验和 cursor 计算提供同一输入快照。
@dataclass(frozen=True)
class CuratorInputBatch:
    messages: tuple[CuratorMessageInput, ...]
    audit_events: tuple[CuratorAuditInput, ...]
    formal_memories: tuple[CuratorFormalMemoryInput, ...] = ()
    load_errors: tuple[dict[str, object], ...] = ()
    # 可降级读取错误(如 formal 记忆整体失败):与 load_errors 严格语义不同,只记不阻断。
    formal_memory_errors: tuple[dict[str, object], ...] = ()
    # 正式窗口在完整覆盖下确认已不存在的冲突置顶目标；只供提交后清理置顶，不发送模型。
    formal_pin_misses: tuple[str, ...] = ()
    decision_annotations: tuple[CuratorDecisionAnnotation, ...] = ()
    relation_annotations: tuple[CuratorRelationAnnotation, ...] = ()
    # 排除名单过滤后整个 audit 窗口被跳过的游标（原始窗口最后一条 event_id）；空串表示无跳过。
    skipped_audit_cursor: str = ""
    # 消息级 learning_excluded 连续前缀被宿主核验跳过的线程游标；坏线程不写入此表。
    skipped_message_cursors: dict[str, str] = field(default_factory=dict)
    candidate_anchors: tuple[dict[str, object], ...] = ()
    message_scan_partial: bool = False
    audit_scan_partial: bool = False
    audit_positions: dict[str, dict] = field(default_factory=dict)
    audit_range_endpoint: dict | None = None
    message_scan_reasons: tuple[str, ...] = ()
    # 只有原消息读取调用已绑定的线程可独立隔离；正文和游标不发送模型，诊断随原运行账保存。
    isolated_message_errors: tuple[dict[str, object], ...] = ()
    date_backlog: bool = False
    # 规范存储里已沉淀为缺失的线程：其 audit 事件按排除规则跳过，这里只留无正文诊断供运行账记录原因。
    quarantined_audit_threads: tuple[dict[str, object], ...] = ()
    checked_threads: str = ""

    # LLM: 原始消息/游标完整保留，仅模型视图聚合跨线程广播；标签和关系仍核原来源hash与正式版本。
    # 函数用途: 生成一次后台模型调用的完整结构化输入。
    def to_model_payload(self) -> dict[str, object]:
        payload = {
            "messages": _broadcast_model_messages(self.messages),
            "audit_events": [item.to_model() for item in self.audit_events],
            "formal_memories": [item.to_model() for item in self.formal_memories],
        }
        if self.candidate_anchors:
            payload["candidate_anchors"] = list(self.candidate_anchors)
        refs = {("message", item.message_id, item.content_hash) for item in self.messages}
        refs.update(("audit", item.event_id, item.content_hash) for item in self.audit_events)
        annotations = [{**vars(item), "required_refs": [{"kind": kind, "ref": ref} for kind, ref in item.required_refs]}
                       for item in self.decision_annotations if (item.source_kind, item.source_id, item.content_hash) in refs]
        if annotations:
            payload["decision_annotations"] = annotations
        formal_refs = {(item.authority_type, item.authority_id, item.authority_ref, item.authority_version, item.content_hash)
                       for item in self.formal_memories}
        relations = [dict(vars(item)) for item in self.relation_annotations
                     if (item.source_kind, item.source_id, item.content_hash) in refs
                     and (item.authority_type, item.authority_id, item.authority_ref, item.authority_version, item.formal_content_hash) in formal_refs]
        if relations:
            payload["relation_annotations"] = relations
        return payload

    # LLM: 轮次阈值只统计结构化 role=user 的新消息，不解析正文或 assistant 摘要。
    # 函数用途: 计算本批游标后的真实用户轮次数。
    def user_turns(self) -> int:
        return sum(1 for item in self.messages if item.role == "user")


# 宿主 owner 类型；三类 owner 在各自物理库里都只有 global/personal 两个固定范围（与前台召回同一对）。
_HOST_OWNER_KINDS = frozenset({"main", "user", "group"})


# LLM: 本批允许的 typed 范围只来自宿主：owner 固定范围 + 本批消息会话（session）+ 消息/审计里的 task_id（project），
#   全部经 canonical_scope_key 归一，坏值只跳过不扩大；不借前台“库里已有项目”的兼容召回范围。物理 owner 库是外层边界。
#   owner_kind 为空是没绑定宿主身份的旧构造（测试/独立调用），沿用同一对固定范围；认不出的类型只给本批自己证明的范围。
# 函数用途: 为正式窗口的索引截取和候选锚点提供同一份规范范围。
def curator_batch_scopes(batch, owner_kind: str = "") -> frozenset[tuple[str, str]]:
    kind = str(owner_kind or "").strip()
    scopes: set[tuple[str, str]] = set()
    if not kind or kind in _HOST_OWNER_KINDS:
        scopes.update({("personal", "personal"), ("global", "global")})
    for message in batch.messages:
        if message.thread_id:
            _add_anchor_scope(scopes, "session", message.thread_id)
        task_id = str(message.metadata.get("task_id") or "")
        if task_id:
            _add_anchor_scope(scopes, "project", task_id)
    for event in batch.audit_events:
        if event.task_id:
            _add_anchor_scope(scopes, "project", event.task_id)
    return frozenset(scopes)


# LLM: 复用规范scope合同；非法宿主ID只跳过该范围，不扩大权限或阻断其它合法范围，每类每范围三条且总计十二条。
# 函数用途: 按本批宿主结构化范围提供可精确链接的lesson/HOT锚点，避免同一经验因范围键漂移而反复新建。
def attach_candidate_anchors(batch, candidates):
    scopes = curator_batch_scopes(batch)
    anchors, counts = [], {}
    rows = candidates.anchor_rows(scopes)
    for row in sorted(rows, key=lambda item: (item.last_observed_at, item.candidate_id), reverse=True):
        scope = (row.scope["scope_type"], row.scope["scope_key"])
        key = (*scope, row.candidate_type)
        if (scope not in scopes or row.candidate_type not in {"lesson", "hot_rule"}
                or row.proposed_action != "add" or counts.get(key, 0) >= 3):
            continue
        counts[key] = counts.get(key, 0) + 1
        anchors.append({"candidate_id": row.candidate_id, "candidate_type": row.candidate_type,
            "content": row.content[:300], "subject_key": row.subject_key, "scope": dict(row.scope),
            "promotion_target": row.promotion_target, "target_entry_id": row.target_entry_id,
            "occurrence_count": row.occurrence_count, "last_observed_at": row.last_observed_at})
        if len(anchors) >= 12:
            break
    return replace(batch, candidate_anchors=tuple(anchors))


# LLM: 只捕获规范scope校验的值错误；单条脏ID不能变为个人/全局范围，也不吞其它仓库或执行异常。
# 函数用途: 安全收集一个合法范围，非法或空前缀仅跳过当前条目。
def _add_anchor_scope(scopes, scope_type, value):
    try:
        key = canonical_scope_key(scope_type, value)
    except ValueError:
        return
    scopes.add((scope_type, key))


# LLM: 此适配器只从既有运行记忆控制面读取有界元数据；不读产物正文，也不把输出索引状态视为执行权威。
# 类用途: 从当前 owner 的规范 tool-output 索引补全 Curator 的 artifact 引用、哈希和大小。
@dataclass(frozen=True)
class CuratorToolReferenceSource:
    owner_root: Path
    query: ToolReferenceQuery

    # LLM: 必须提供精确结构化运行与调用身份，返回路径必须位于当前 owner 根内，禁止索引引入其他 owner 的引用。
    #   批量契约：一次调用对全部 run 只查一遍（读取器每批只 glob、只顺序扫描一次索引）；
    #   整批失败时给每个 run 复制同类型错误——旧路径里每个 run 的独立查询都会在同一个
    #   确定性原因上失败，逐条等价。
    #   错误合同（mc4-1302，3a 已接受的有意变化）：本读取只依赖工具输出索引；daily/*/events.jsonl
    #   与 memory_archive/compact_applies/ledger.jsonl 损坏（非法 UTF-8）不再连带失败（旧路径会因
    #   整读它们而给每个 run 报 UnicodeDecodeError）。这是行为改进，不是等价修改。
    # 函数用途: 为一批 audit 工具事件读取有界、owner 隔离的大输出引用元数据。
    def read(
        self,
        audit_events: tuple[CuratorAuditInput, ...],
        *,
        limit_per_run: int,
    ) -> tuple[dict[tuple[str, str], dict[str, object]], list[dict[str, object]]]:
        refs: dict[tuple[str, str], dict[str, object]] = {}
        errors: list[dict[str, object]] = []
        run_ids = sorted(
            {
                event.run_id
                for event in audit_events
                if event.run_id and event.tool_call_id
            }
        )
        if not run_ids:
            return refs, errors
        try:
            limit = max(1, min(2_048, int(limit_per_run)))
            result = self.query(self.owner_root, tuple(run_ids), limit)
        except (OSError, UnicodeError, ValueError) as exc:
            return refs, _all_run_errors(run_ids, exc)
        if result.get("ok") is not True:
            return refs, _all_run_errors(run_ids, ValueError("control plane failed"))
        rows_by_run = result.get("tool_outputs_by_run")
        if not isinstance(rows_by_run, dict):
            return refs, _all_run_errors(run_ids, ValueError("invalid tool_outputs"))
        for run_id in run_ids:
            rows = rows_by_run.get(run_id)
            if not isinstance(rows, list):
                errors.append(_tool_reference_error(ValueError("invalid tool_outputs"), run_id=run_id))
                continue
            run_refs, run_errors = _run_refs_and_errors(run_id, rows, self.owner_root)
            refs.update(run_refs)
            errors.extend(run_errors)
        return refs, errors


# LLM: 消息来源包把 ConversationStore 与 owner 学习排除名单绑成一个只读输入；排除判定只影响
#   消息收集，审计与正式记忆投影不受影响。
# 类用途: 绑定一次消息收集的会话存储与 owner 学习排除名单。
@dataclass(frozen=True)
class CuratorMessageSource:
    conversation_store: object
    # 学习排除名单（channel_conversation_id 集合）：命中的会话在读取消息前跳过、游标不动；
    # None 表示名单不可读的 fail-closed——本轮不收集任何会话消息，修复后从原游标重放。
    excluded_conversation_ids: frozenset[str] | None = frozenset()


# LLM: 消息走typed cursor；广播只附冻结计数身份，文件仅取同请求成功归档，仍共守整批字符预算。
# 函数用途: 收集所有线程游标后的有界消息和 audit 事件。
def collect_curator_inputs(
    *,
    message_source: CuratorMessageSource,
    audit_dir: str | Path,
    state: MemoryCuratorState,
    config: MemoryCuratorConfig,
    formal_memories: tuple[CuratorFormalMemoryInput, ...] = (),
    tool_reference_source: CuratorToolReferenceSource | None = None,
    scan_budget=None,
    source_range=None,
) -> CuratorInputBatch:
    skipped_message_cursors: dict[str, str] = {}
    scan_state = {"partial": False, "reasons": ()}
    messages, message_errors = _collect_messages(
        source=message_source,
        cursors=state.per_thread_cursors,
        limit=config.batch_message_limit,
        max_chars=config.max_input_chars,
        skipped_cursors=skipped_message_cursors,
        budget=scan_budget, scan_state=scan_state, first_enable_after=state.first_enable_after,
        thread_bounds=None if source_range is None else source_range["messages"],
    )
    message_errors, isolated_message_errors = split_message_load_errors(message_errors)
    remaining_chars = max(
        1_000,
        config.max_input_chars
        - len(json.dumps([item.to_model() for item in messages], ensure_ascii=False)),
    )
    audit_coverage = AuditCoverage()
    quarantined_audit_threads: list[dict[str, object]] = []
    if (message_source.excluded_conversation_ids is None
            or source_range is not None and (not source_range["audit"]
                or source_range["audit"] == state.last_processed_audit_event_id)):
        # fail-closed：名单不可读时本轮不消费任何 audit，也不推进游标，修复后整段重放。
        audit_events, audit_errors, skipped_audit_cursor = [], [], ""
    else:
        audit_events, audit_errors = _collect_audit(
            Path(audit_dir),
            after_event_id=state.last_processed_audit_event_id,
            limit=config.batch_message_limit,
            max_chars=remaining_chars,
            coverage=audit_coverage,
            end_event_id=source_range["audit"] if source_range else "",
            endpoint=source_range.get("audit_endpoint") if source_range else None,
        )
        audit_thread_ids, scope_errors, quarantined_audit_threads = _audit_window_excluded_thread_ids(
            message_source, audit_events,
            # 模块 time 只用于 monotonic 预算（测试会替换它）；沉淀界限取墙钟 UTC。
            settled_before=datetime.now(timezone.utc).timestamp() - max(0, int(config.interval_seconds)))
        audit_errors.extend(scope_errors)
        if audit_thread_ids is None:
            # 未核对的身份整页保留，不能借后面的健康事件把原游标跨过去。
            audit_events, skipped_audit_cursor = [], ""
        else:
            audit_events, skipped_audit_cursor = _filter_excluded_audit(audit_events, audit_thread_ids)
            if state.first_enable_after:
                from .curator_due import parse_time

                index = 0
                for event in audit_events:
                    created = parse_time(event.created_at)
                    if created is None or created.timestamp() >= state.first_enable_after:
                        break
                    skipped_audit_cursor = event.event_id
                    index += 1
                audit_events = audit_events[index:]
                # 如果有待处理事件，原审计游标由完整前缀提交函数推进。
                if audit_events:
                    skipped_audit_cursor = ""
    tool_reference_errors: list[dict[str, object]] = []
    if tool_reference_source is not None and audit_events:
        refs, tool_reference_errors = tool_reference_source.read(
            tuple(audit_events),
            limit_per_run=max(64, config.batch_message_limit * 8),
        )
        audit_events = _enrich_audit_artifact_refs(audit_events, refs)
        fitted_events = _fit_audit_budget(audit_events, max_chars=remaining_chars)
        audit_coverage.partial |= len(fitted_events) < len(audit_events)
        audit_events = fitted_events
    batch = CuratorInputBatch(
        messages=tuple(messages),
        audit_events=tuple(audit_events),
        formal_memories=tuple(formal_memories),
        load_errors=(*message_errors, *audit_errors, *tool_reference_errors),
        skipped_audit_cursor=skipped_audit_cursor,
        skipped_message_cursors=skipped_message_cursors,
        message_scan_partial=scan_state["partial"],
        audit_scan_partial=audit_coverage.partial,
        audit_positions=audit_coverage.positions,
        audit_range_endpoint=audit_coverage.endpoint,
        message_scan_reasons=scan_state["reasons"],
        isolated_message_errors=isolated_message_errors,
        quarantined_audit_threads=tuple(quarantined_audit_threads),
        checked_threads=scan_state.get("checked_threads", ""),
    )
    if tool_reference_source is not None:
        from .task_file_evidence import attach_task_file_evidence

        batch = attach_task_file_evidence(batch, tool_reference_source.owner_root,
            max_chars=getattr(config, "task_file_evidence_max_chars", 4000), max_input_chars=config.max_input_chars)
    batch = replace(batch, messages=_with_broadcast_identity(batch.messages,
        window_seconds=getattr(config, "cross_thread_dedupe_window_seconds", 600)))
    return _fit_input_payload(batch, max_chars=config.max_input_chars)


# LLM: 新增广播来源/证据也计入同一预算；只裁尾部保持每线程和审计原始连续前缀，原文/hash不变。
# 函数用途: 在返回完整JSON前收紧输入，单条消息只缩预览，不让扩展字段突破预算。
def dated_curator_prefix(batch, now, *, through_date=""):
    """每个源只取同一本地日的连续前缀，禁止跨过未确认的日期边界写游标。"""
    from .curator_due import parse_time

    fallback = now.date().isoformat()
    def local_day(item):
        if isinstance(item, CuratorMessageInput):
            return datetime.fromtimestamp(item.created_at, now.tzinfo).date().isoformat()
        instant = parse_time(item.created_at)
        return instant.astimezone(now.tzinfo).date().isoformat() if instant else fallback

    message_days = [local_day(item) for item in batch.messages]
    event_days = [local_day(item) for item in batch.audit_events]
    heads = {}
    for item, day in zip(batch.messages, message_days):
        heads.setdefault(item.thread_id, day)
    days = [*heads.values(), *event_days[:1]]
    if not days:
        return batch, ""
    chosen = min(days)
    if through_date and chosen > through_date:
        return replace(batch, messages=(), audit_events=(),
                       audit_scan_partial=batch.audit_scan_partial and not event_days), ""
    messages, events, stopped = [], [], set()
    backlog = False
    for item, day in zip(batch.messages, message_days):
        if day != chosen:
            stopped.add(item.thread_id)
        if item.thread_id in stopped:
            backlog |= not through_date or day <= through_date
        else:
            messages.append(item)
    audit_partial = batch.audit_scan_partial
    for index, (event, day) in enumerate(zip(batch.audit_events, event_days)):
        if day != chosen:
            backlog |= not through_date or any(rest <= through_date for rest in event_days[index:])
            if through_date and day > through_date:
                audit_partial = False
            break
        events.append(event)
    return replace(batch, messages=tuple(messages), audit_events=tuple(events),
                   date_backlog=backlog, audit_scan_partial=audit_partial), chosen


def _fit_input_payload(batch, *, max_chars):
    while (excess := len(json.dumps(batch.to_model_payload(), ensure_ascii=False)) - max_chars) > 0:
        if len(batch.audit_events) > 1 or batch.audit_events and batch.messages:
            batch = replace(batch, audit_events=batch.audit_events[:-1], audit_scan_partial=True)
        elif batch.audit_events:
            event = batch.audit_events[0]
            if not event.preview:
                break
            event = replace(event, preview=event.preview[:max(0, len(event.preview) - excess)])
            batch = replace(batch, audit_events=(event,))
        elif len(batch.messages) > 1:
            batch = replace(batch, messages=batch.messages[:-1])
        elif batch.messages:
            message = batch.messages[0]
            if message.content_preview:
                message = replace(message, content_preview=message.content_preview[:max(0, len(message.content_preview) - excess)])
            elif message.referenced_files:
                message = replace(message, referenced_files=())
            elif message.broadcast:
                message = replace(message, broadcast={})
            else:
                break
            batch = replace(batch, messages=(message,))
        else:
            break
    return batch


# LLM: 合格用户消息即冻结潜在广播指纹，以跨批匹配；不改内部空白，已读取文件版本参与身份，单线程计数仍独立。
# 函数用途: 附加独立内容指纹和时间桶，保持原消息hash、正文及来源授权不变。
def _with_broadcast_identity(messages, *, window_seconds: int = 600):
    result = [replace(item, broadcast={}) for item in messages]
    for index, item in enumerate(messages):
        source = derive_source_projection(item.metadata)
        if source is None and "learning_source" not in item.metadata:
            source = item.thread_source
        if (item.role != "user" or not projection_is_learnable(source) or not item.full_content.strip()
                or not math.isfinite(item.created_at) or window_seconds <= 0):
            continue
        material = json.dumps([unicodedata.normalize("NFC", item.full_content),
            sorted((ref["path"], ref["sha256"]) for ref in item.referenced_files)], ensure_ascii=False)
        digest = hashlib.sha256(material.encode("utf-8")).hexdigest()
        result[index] = replace(item, broadcast={"broadcast_hash": digest,
            "broadcast_bucket": int(item.created_at // window_seconds), "broadcast_window_seconds": window_seconds})
    return tuple(result)


# LLM: 仅模型视图折叠跨线程同指纹；同线程重复另起观察，各来源文件证据完整保留，原消息游标不变。
# 函数用途: 显示广播代表正文及每个线程各自的已核验读取证据。
def _broadcast_model_messages(messages):
    result, groups = [], {}
    for item in messages:
        key = tuple(item.broadcast.get(name) for name in ("broadcast_hash", "broadcast_bucket", "broadcast_window_seconds"))
        if not item.broadcast:
            result.append(item.to_model())
        else:
            source = {**item.ref(), **({"referenced_files": list(item.referenced_files)} if item.referenced_files else {})}
            entry = next((row for row in groups.get(key, ()) if item.thread_id not in row["thread_ids"]), None)
            if entry is None:
                entry = {**item.to_model(), "broadcast_sources": [], "thread_ids": []}
                result.append(entry)
                groups.setdefault(key, []).append(entry)
            entry["broadcast_sources"].append(source)
            entry["thread_ids"].append(item.thread_id)
    return result


# LLM: threads.list_report 逐记录错误只隔离该线程；无身份错误和 messages.after_report 读错仍阻断游标。
# 两个读取能力来自同一 ConversationStore 的显式领域，不探测旧方法或建立第二份消息来源。
# 学习排除名单与线程只读标记在读取任何消息前生效；消息级严格True标记有界跨页跳过并记录跳过游标前缀。
# 函数用途: 收集预算内消息；排除来源先跳过，已确认EOF且文件未变的冷线程不再调用消息读取器。
def _collect_messages(
    *,
    source: CuratorMessageSource,
    cursors: dict[str, str],
    limit: int,
    max_chars: int,
    skipped_cursors: dict[str, str] | None = None,
    budget=None, scan_state=None, first_enable_after=0.0, thread_bounds=None,
) -> tuple[list[CuratorMessageInput], list[dict[str, object]]]:
    conversation_store = source.conversation_store
    list_report = getattr(getattr(conversation_store, 'threads', None), 'list_report', None)
    after_report = getattr(getattr(conversation_store, 'messages', None), 'after_report', None)
    if budget is None:
        if not callable(list_report) or not callable(after_report):
            raise TypeError("ConversationStore lacks incremental Memory Curator read contract")
    elif not all(callable(method) for method in (getattr(conversation_store.threads, 'page_report', None),
            getattr(conversation_store.threads, 'record_snapshot_report', None),
            getattr(conversation_store.messages, 'after_slice_report', None))):
        raise TypeError("ConversationStore lacks bounded Memory Curator read contract")
    window = None
    if thread_bounds is not None:
        threads, thread_errors = [], []
        for thread_id, end in thread_bounds.items():
            if end == cursors.get(thread_id, ""):
                continue
            if budget is None:
                thread, error = conversation_store.threads.load_report(thread_id)
            else:
                if budget.exhausted():
                    thread_errors.append({"partial_reason": "curator_date_range_read_budget"})
                    break
                frame, error = conversation_store.threads.record_snapshot_report(
                    thread_id, max_bytes=budget.max_bytes - budget.size,
                )
                thread = frame.record if frame is not None else None
                budget.charge(entries=1, size=frame.observation.stat.st_size if frame is not None else 0)
            if error:
                thread_errors.append(error)
            if thread:
                threads.append(thread)
    elif budget is not None:
        threads, thread_errors, window = _message_thread_window(conversation_store, budget)
    else:
        threads, thread_errors = list_report(limit=0)
    unreadable_thread_ids = {str(item["thread_id"]) for item in thread_errors if item.get("thread_id") and not item.get("partial_reason")}
    errors: list[dict[str, object]] = [dict(item) for item in thread_errors if not item.get("thread_id")]
    if source.excluded_conversation_ids is None:
        # fail-closed：名单不可读时本轮不学任何会话；消息留在原游标后，名单修复后重放。
        return [], errors
    selected: list[CuratorMessageInput] = []
    state = {
        "store": conversation_store,
        "after_report": after_report,
        "first_enable_after": first_enable_after,
        "thread_bounds": thread_bounds or {},
        "limit": limit,
        "max_chars": max_chars,
        "used_chars": 0,
        "selected": selected,
        "errors": errors,
        "skipped_cursors": skipped_cursors,
        # 已精确隔离的坏线程不会变成永久未结；延后读取与无身份错误仍保留义务。
        "budget": budget, "scan_partial": budget is not None and any(
            item.get("partial_reason") or not item.get("thread_id") for item in thread_errors),
        "scan_reasons": {str(item["partial_reason"]) for item in thread_errors if item.get("partial_reason")},
    }
    ordered = threads if window is not None else sorted(threads, key=lambda item: (float(item.updated_at), str(item.thread_id)))
    serviced = 0
    for index, thread in enumerate(ordered):
        if (len(selected) >= limit or int(state["used_chars"]) >= max_chars
                or (budget is not None and budget.exhausted())):
            break
        serviced += 1
        if (str(thread.thread_id) in unreadable_thread_ids or _thread_learning_excluded(thread)
                or thread_is_excluded(thread, source.excluded_conversation_ids)):
            continue
        # 单线程至多 16 页按上一页末条 ID 续读；作用域内复用本次刚读过的热文件位置，不改游标或页合同。
        with pass_position_scope():
            if budget is None:
                _collect_thread_messages(state, thread, str(cursors.get(str(thread.thread_id)) or ""))
            else:
                from .retention_scan_budget import RetentionScanBudget

                remaining = max(1, len(ordered) - index)
                child = RetentionScanBudget(max(1, (budget.max_entries - budget.entries) // remaining),
                    max(1, budget.max_bytes - budget.size),
                    min(budget.deadline, time.monotonic() + max(0, budget.deadline - time.monotonic()) / remaining))
                from ..conversation.message_cursor_slice import MessageReadAllowance

                if "allowance" not in state:
                    state["allowance"] = MessageReadAllowance(budget)
                state["read_slice"] = MessageReadAllowance(child, state["allowance"])
                try:
                    _collect_thread_messages(state, thread, str(cursors.get(str(thread.thread_id)) or ""))
                finally:
                    budget.charge(entries=child.entries, size=child.size)
    partial = bool(state["scan_partial"] or (
        budget is not None and serviced < len(ordered) and budget.exhausted()))
    if window is not None:
        key, checkpoint = window
        checkpoint["waiting"] = [thread.thread_id for thread in ordered[serviced:]] + checkpoint.pop("unloaded", [])
        candidate = checkpoint.pop("memo_candidate", None)
        if (candidate is not None and checkpoint["waiting"] and candidate["thread_id"] == checkpoint["waiting"][0]
                and _thread_packet_trusted(candidate)):
            checkpoint["memo"] = candidate
        else:
            checkpoint.pop("memo", None)
            if checkpoint["waiting"] and serviced == 0 and ordered:
                # 易变或无法缓存的超大来源转下一轮，保持partial；不能永远占住本页后续线程。
                checkpoint["waiting"] = checkpoint["waiting"][1:]
                state["scan_partial"] = True
        current_directory = _threads_dir_stamp(conversation_store.storage.threads_dir)
        changed = current_directory != checkpoint.get("directory_stamp")
        partial = bool(state["scan_partial"] or changed or checkpoint["waiting"] or not checkpoint["complete"])
        checkpoint["round_partial"] = bool(checkpoint.get("round_partial") or state["scan_partial"] or changed)
        if selected or errors or thread_errors or skipped_cursors or source.excluded_conversation_ids:
            checkpoint["checked_threads"] = ""
        if checkpoint["complete"] and not checkpoint["waiting"]:
            partial = partial or checkpoint["round_partial"]
            if not partial and scan_state is not None:
                scan_state["checked_threads"] = checkpoint.get("checked_threads", "")
            checkpoint = {"cursor": {}, "waiting": [], "complete": False, "round_partial": False}
        _THREAD_DISCOVERY.put(key, checkpoint)
    if scan_state is not None:
        scan_state["partial"] = partial
        scan_state["reasons"] = tuple(sorted(state["scan_reasons"]))
    return selected, errors


# 函数用途: 把原线程页的首代次绑定到规范根、旧线程目录、消息目录及运行库身份。刚改过的不留证明。
def checked_thread_revision(root, current):
    from ..common.cache_freshness import cache_stat_signature
    from ..user_space import kept_files

    if current is None:
        return ""
    signature = [str(root), current]
    try:
        for folder in (root / "threads", root / "messages"):
            try:
                info = folder.lstat()
            except FileNotFoundError:  # absent: 入库后旧目录可以不存在，旧写者一建目录便使旧证明失效。
                signature.append(None)
                continue
            if not cache_entry_trustworthy(max(info.st_mtime_ns, info.st_ctime_ns)):
                return ""
            signature.append(cache_stat_signature(info))
        ref = kept_files.resolve_kept_dir_ref(root / "threads")
        if current.dev == 0 and ref is not None:
            info = kept_files.db_path_for_root(ref.root, ref.family.scope).lstat()
            signature.append((info.st_dev, info.st_ino))
    except OSError:
        # keep: 来源身份不完整不生成空闲证明，原消息页仍按原有读错规则推进。
        return ""
    return hashlib.blake2b(repr(signature).encode("utf-8", "surrogatepass"), digest_size=16).hexdigest()


def _threads_dir_stamp(threads_dir):
    import stat
    from types import SimpleNamespace

    from ..user_space import kept_files

    tok = kept_files.change_token(threads_dir)
    if tok is not None:
        return file_stamp(SimpleNamespace(
            st_dev=0, st_ino=1, st_mode=stat.S_IFDIR | 0o700, st_nlink=2,
            st_size=0, st_mtime_ns=int(tok) + 1, st_ctime_ns=int(tok) + 1,
        ))
    try:
        return file_stamp(threads_dir.lstat())
    except FileNotFoundError:  # absent: missing threads directory yields None stamp
        return None


def _thread_packet(frame, *, compact=False):
    thread = frame.record
    metadata = getattr(thread, "metadata", {}) or {}
    projected = {"learning_excluded": _thread_learning_excluded(thread),
                 "bot_mode": "query_readonly" if metadata.get("bot_mode") == "query_readonly" else ""}
    derived = derive_source_projection(metadata)
    if derived is not None:
        projected["learning_source"] = derived
    payload = {"thread_id": thread.thread_id, "updated_at": thread.updated_at,
        "canonical_user_id": thread.canonical_user_id, "channel_bindings": [row.to_dict() for row in thread.channel_bindings],
        "learning_source": thread.learning_source, "metadata": projected, "_pending_predecessor": frame.predecessor}
    if compact:
        payload.update(compact_checkpoint_id=thread.compact_checkpoint_id, compact_generation=thread.compact_generation)
    raw = json.dumps(payload, ensure_ascii=False)
    if len(raw.encode('utf-8')) > _CURATOR_THREAD_OBSERVATION_MAX_BYTES:
        return None
    return {"thread_id": thread.thread_id, "payload": raw, "sources": (frame.observation,)}


def _thread_packet_trusted(packet):
    from ..conversation.message_cursor_slice import source_stamp_is_trustworthy

    return all(
        (source.stat.st_dev == 0 and source.parents == ())
        or source_stamp_is_trustworthy(file_stamp(source.stat), source.changed_ns)
        for source in packet["sources"]
    )


def _restore_thread_packet(store, packet, budget):
    from ..common.nofollow_fs import inspect_file_snapshot_beneath
    from ..user_space import kept_files

    if not _thread_packet_trusted(packet):
        return False
    for source in packet["sources"]:
        if budget.exhausted():
            return None
        candidate = store.storage.root.joinpath(*source.parts)
        if kept_files.active_ref(candidate) is not None:
            try:
                st = kept_files.stat(candidate)
            except FileNotFoundError:  # absent: kept thread removed since packet capture
                return False
            if (
                source.stat.st_dev != 0
                or source.stat.st_ino != st.revision
                or source.stat.st_size != st.st_size
                or source.stat.st_mtime_ns != st.st_mtime_ns
            ):
                return False
            continue
        actual = inspect_file_snapshot_beneath(store.storage.root, source.parts)
        if (actual is None or file_stamp(actual.stat) != file_stamp(source.stat)
                or actual.parents != source.parents or actual.changed_ns != source.changed_ns):
            return False
    return True


def _thread_from_packet(store, packet, budget):
    from ..conversation.models import ConversationThread
    from ..conversation.store_threads import thread_publication_matches
    from ..user_space import kept_files

    payload = json.loads(packet["payload"])
    pending = payload.pop("_pending_predecessor", None)
    if pending is not None:
        if budget.exhausted():
            return None, packet, {"partial_reason": "slice_budget"}
        predecessor, scope = pending
        path = store.storage.thread_path(predecessor)
        try:
            amount = (
                kept_files.stat(path).st_size
                if kept_files.active_ref(path) is not None
                else path.stat().st_size
            )
        except FileNotFoundError:
            return None, None, None
        if amount > budget.max_bytes:
            return None, None, {"partial_reason": "publication_record_exceeds_supported_limit"}
        if amount > budget.max_bytes - budget.size:
            return None, packet, {"partial_reason": "publication_read_budget"}
        frame, error = store.threads.record_snapshot_report(predecessor, max_bytes=budget.max_bytes - budget.size)
        budget.charge(size=frame.observation.stat.st_size if frame is not None else amount)
        if error is not None:
            return None, packet, error
        if frame is None or not thread_publication_matches(payload["thread_id"], frame.record, scope):
            return None, None, None
        packet = {**packet, "payload": json.dumps(payload, ensure_ascii=False),
                  "sources": (*packet["sources"], frame.observation)}
    return ConversationThread.from_dict(payload), packet, None


def compact_thread_scan(store, budget, observe):
    """从原线程记录分页读已发布 head，不遍历孤立候选账本。"""
    threads, errors, (key, checkpoint) = _message_thread_window(store, budget, lane="compact")
    waiting = checkpoint.pop("unloaded", [])
    checkpoint["waiting"] = waiting
    checkpoint["memo"] = checkpoint.pop("memo_candidate", None) if waiting else None
    complete = checkpoint["complete"] and not waiting
    # 同一轮内任何 earlier 页未核清都要再扫，不能凭最后一页发布完成。
    observed = [observe(thread) for thread in threads]
    checkpoint["round_partial"] = checkpoint["round_partial"] or bool(errors) or not all(observed)
    _THREAD_DISCOVERY.put(key, checkpoint if not complete else {
        "cursor": {}, "waiting": [], "complete": False, "round_partial": False,
    })
    return complete and not checkpoint["round_partial"]


def _message_thread_window(store, budget, *, lane="messages"):
    from ..user_space import kept_files

    key = ("curator-thread-discovery", lane, str(store.storage.root))
    checkpoint = dict(_THREAD_DISCOVERY.get(key) or {"cursor": {}, "waiting": [], "complete": False, "round_partial": False})
    current = _threads_dir_stamp(store.storage.threads_dir)
    previous = checkpoint.get("directory_stamp")
    if lane == "messages" and "directory_stamp" not in checkpoint:
        checkpoint["checked_threads"] = checked_thread_revision(store.storage.threads_dir.parent, current)
    if previous is not None and current != previous:
        checkpoint["round_partial"] = True
        if current is None or not current.same_file(previous):
            checkpoint.update(cursor={}, waiting=[], complete=False, memo=None)
    checkpoint["directory_stamp"] = current
    waiting = list(checkpoint["waiting"])
    rows, errors = [], []
    if not waiting:
        waiting, errors, cursor, complete = store.threads.page_report(cursor=checkpoint["cursor"], budget=budget)
        checkpoint.update(cursor=cursor, complete=complete)
    memo = checkpoint.get("memo")
    checkpoint["memo_candidate"] = None
    visited = 0
    while waiting and not budget.exhausted() and visited < min(16, budget.max_entries):
        tid = waiting.pop(0)
        visited += 1
        packet = memo if memo is not None and memo["thread_id"] == tid else None
        if packet is not None:
            try:
                restored = _restore_thread_packet(store, packet, budget)
            except OSError as exc:
                from ..runtime_errors import runtime_error_report

                errors.append({"thread_id": tid, **runtime_error_report(exc, context="conversation.threads.page")})
                continue
            if restored is None:
                waiting.insert(0, tid)
                break
            if not restored:
                packet = None
        reused = packet is not None
        if packet is None:
            path = store.storage.thread_path(tid)
            try:
                amount = (
                    kept_files.stat(path).st_size
                    if kept_files.active_ref(path) is not None
                    else path.stat().st_size
                )
            except FileNotFoundError:
                continue
            if amount > budget.max_bytes:
                errors.append({"thread_id": tid, "partial_reason": "thread_record_exceeds_supported_limit"})
                continue
            if amount > budget.max_bytes - budget.size:
                waiting.insert(0, tid)
                break
            frame, error = store.threads.record_snapshot_report(tid, max_bytes=budget.max_bytes - budget.size)
            budget.charge(size=frame.observation.stat.st_size if frame is not None else amount)
            if error is not None:
                errors.append(error)
                continue
            if frame is None:
                continue
            packet = _thread_packet(frame, compact=lane == "compact")
            if packet is None:
                errors.append({"thread_id": tid, "partial_reason": "thread_observation_exceeds_supported_limit"})
                continue
        thread, packet, error = _thread_from_packet(store, packet, budget)
        if error is not None:
            errors.append({"thread_id": tid, **error})
        if packet is not None and checkpoint["memo_candidate"] is None:
            checkpoint["memo_candidate"] = packet
        if thread is not None:
            rows.append(thread)
        elif packet is not None:
            waiting.insert(0, tid)
            break
        if reused:
            # 已付过整头字节的候选必须先服务，不先加载另一个大头又把全部额度花完。
            break
    checkpoint["unloaded"] = waiting
    checkpoint["waiting"] = []
    rows.sort(key=lambda item: (float(item.updated_at), str(item.thread_id)))
    return rows, errors, (key, checkpoint)


# LLM: 单线程有界多页读取：跨过 learning_excluded=True 的消息并记录连续前缀跳过游标，遇读错即清空跳过记录。
# 函数用途: 从单个会话增量收集预算内待提取消息。
def _collect_thread_messages(state: dict[str, object], thread: object, cursor: str) -> None:
    thread_id = str(thread.thread_id)
    end = state["thread_bounds"].get(thread_id)
    if end:
        messages = state["store"].messages
        read_slice = state.get("read_slice")
        if read_slice is None:
            boundary, load_errors = messages.by_id_report(thread_id, end)
            located = boundary is not None
        else:
            outcome = messages.after_slice_report(
                thread_id, after_message_id=end, limit=1, budget=read_slice, locate_only=True)
            located, load_errors = outcome.located, outcome.load_errors
            if outcome.reason:
                state["scan_reasons"].add(outcome.reason)
        if load_errors or not located:
            state["errors"].extend(load_errors)
            state["scan_partial"] = True
            return
    eof_key = _cold_thread_key(state["store"], thread_id, cursor)
    if eof_key is not None and _COLD_THREAD_EOF.get(eof_key):
        return
    scan_cursor = cursor
    seen_cursors = {scan_cursor}
    thread_selected = False
    selected: list[CuratorMessageInput] = state["selected"]  # type: ignore[assignment]
    errors: list[dict[str, object]] = state["errors"]  # type: ignore[assignment]
    skipped_cursors: dict[str, str] | None = state["skipped_cursors"]  # type: ignore[assignment]
    after_report = state["after_report"]
    limit = int(state["limit"])
    for _page in range(16):
        page_limit = max(1, limit - len(selected))
        partial = False
        if state.get("budget") is not None:
            read_slice = state["read_slice"]
            if read_slice.exhausted():
                state["scan_partial"] = True
                break
            outcome = state["store"].messages.after_slice_report(thread_id,
                after_message_id=scan_cursor, limit=page_limit, budget=read_slice)
            entries, load_errors, partial = outcome.rows, outcome.load_errors, outcome.partial or outcome.has_more
            if outcome.reason:
                state["scan_reasons"].add(outcome.reason)
            state["scan_partial"] = bool(state["scan_partial"] or partial)
        else:
            entries, load_errors = after_report(thread_id, after_message_id=scan_cursor, limit=page_limit)  # type: ignore[operator]
        if load_errors:
            # 归属取自本次已调用的原线程读口，不能从错误路径或正文猜；不符的自报身份仍整批拒绝。
            for item in load_errors:
                report = dict(item)
                if report.get("thread_id", thread_id) == thread_id:
                    report.update(thread_id=thread_id, scope_resolution="thread_read_isolated")
                errors.append(report)
            # 某后续页失败时，连同该线程此前本批材料撤回，防其它线程的提交跨过未知消息。
            selected[:] = [item for item in selected if item.thread_id != thread_id]
            state["used_chars"] = sum(len(json.dumps(item.to_model(), ensure_ascii=False)) for item in selected)
            if skipped_cursors is not None:
                skipped_cursors.pop(thread_id, None)
            break
        if not entries:
            if partial:
                break
            if not thread_selected and scan_cursor == cursor and eof_key is not None and eof_key == _cold_thread_key(state["store"], thread_id, cursor):
                _COLD_THREAD_EOF.put(eof_key, True)
            break
        scan_cursor, thread_selected, stopped = _consume_thread_page(
            state, entries, thread, (scan_cursor, thread_selected)
        )
        if stopped or len(entries) < page_limit or not scan_cursor or scan_cursor in seen_cursors:
            break
        seen_cursors.add(scan_cursor)


def split_message_load_errors(errors):
    """只拆出原线程调用已核实的局部读错；全局、无身份及错身份错误继续阻断。"""
    blocking, isolated = [], []
    for error in errors:
        target = isolated if error.get("scope_resolution") == "thread_read_isolated" and error.get("thread_id") else blocking
        target.append(error)
    return tuple(blocking), tuple(isolated)


# LLM: 处理单页返回的消息：严格跳过 learning_excluded=True 并按字符/条数预算收口。
# 函数用途: 遍历一页增量消息并追加到批列表。
def _consume_thread_page(
    state: dict[str, object],
    entries: list[object],
    thread: object,
    page_state: tuple[str, bool],
) -> tuple[str, bool, bool]:
    scan_cursor, thread_selected = page_state
    thread_id = str(thread.thread_id)
    selected: list[CuratorMessageInput] = state["selected"]  # type: ignore[assignment]
    skipped_cursors: dict[str, str] | None = state["skipped_cursors"]  # type: ignore[assignment]
    limit = int(state["limit"])
    max_chars = int(state["max_chars"])
    for entry in entries:
        entry_id = str(entry.message_id)
        metadata = entry.metadata if isinstance(entry.metadata, dict) else {}
        end = state["thread_bounds"].get(thread_id)
        reached_end = entry_id == end
        if metadata.get("learning_excluded") is True or float(entry.created_at) < state["first_enable_after"]:
            scan_cursor = entry_id
            if skipped_cursors is not None and not thread_selected:
                skipped_cursors[thread_id] = entry_id
            if reached_end:
                return scan_cursor, thread_selected, True
            continue
        used_chars = int(state["used_chars"])
        remaining = max_chars - used_chars
        if remaining < 300:
            return scan_cursor, thread_selected, True
        content = str(entry.content or "")
        preview = content[: min(_MESSAGE_PREVIEW_CHARS, max(200, remaining - 250))]
        item = CuratorMessageInput(
            message_id=entry_id,
            thread_id=str(entry.thread_id),
            role=str(entry.role),
            channel=str(entry.channel),
            created_at=float(entry.created_at),
            full_content=content,
            content_preview=preview,
            content_hash=_content_hash(content),
            metadata=dict(metadata),
            thread_source=dict(message_thread_source(thread, entry) or {}),
        )
        item_chars = len(json.dumps(item.to_model(), ensure_ascii=False))
        if selected and used_chars + item_chars > max_chars:
            return scan_cursor, thread_selected, True
        selected.append(item)
        state["used_chars"] = used_chars + item_chars
        thread_selected = True
        scan_cursor = entry_id
        if len(selected) >= limit or reached_end:
            return scan_cursor, thread_selected, True
    return scan_cursor, thread_selected, False


# LLM: 只从原Store的canonical路径读五字段stat；fresh、缺失或替身无路径时不缓存，任何变更回到原报告。
# 函数用途: 为已确认追平的线程建立有界进程内EOF键，不保存消息正文或改变持久游标。
def _cold_thread_key(store, thread_id: str, cursor: str):
    storage = getattr(store, "storage", None)
    path_for = getattr(storage, "message_path", None)
    if not callable(path_for):
        return None
    try:
        path = path_for(thread_id)
        stamp = file_stamp(path.stat())
        if cache_entry_trustworthy(stamp.mtime_ns):
            return id(store), str(path.absolute()), cursor, stamp
    except (OSError, ValueError, TypeError):
        pass
    return None


# LLM: 仅宿主线程metadata的严格True或query_readonly能排除；缺省/旧记录不凭正文猜来源。
# 函数用途: 在消息和审计收集前识别不可学习线程。
def _thread_learning_excluded(thread: object) -> bool:
    metadata = getattr(thread, "metadata", None)
    return isinstance(metadata, dict) and (
        metadata.get("thread_kind") == "agent" or metadata.get("learning_excluded") is True
        or metadata.get("bot_mode") == "query_readonly"
    )


# 原有界候选页只点查不同的非空线程身份；空thread_id宿主事件保留原合同，不枚举库存。
# 精确归属的坏线程沿原隔离规则跳过；无身份错误或错配仍未知，整页不消费。缺源只在本线程本页事件都早于
# settled_before（一个策展间隔前）时才算已沉淀的缺失：按同一排除规则跳过（不进模型），并返回无正文诊断。
def _audit_window_excluded_thread_ids(
    source: CuratorMessageSource, events: list[CuratorAuditInput], *, settled_before: float | None = None,
) -> tuple[frozenset[str] | None, list[dict[str, object]], list[dict[str, object]]]:
    if source.excluded_conversation_ids is None:
        return None, [], []
    thread_ids = sorted({event.thread_id for event in events if event.thread_id})
    if not thread_ids:
        return frozenset(), [], []
    loader = getattr(source.conversation_store.threads, 'load_report', None)
    excluded = set()
    quarantined = []
    for thread_id in thread_ids:
        failure = {"context": "memory_curator.audit_thread", "error_code": "AUDIT_THREAD_UNAVAILABLE",
                   "error_type": "LookupError", "thread_id": thread_id, "scope_resolution": "thread_unknown"}
        if not callable(loader):
            return None, [failure], []
        try:
            thread, error = loader(thread_id)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            return None, [{**failure, "error_type": type(exc).__name__}], []
        if error is not None:
            if not isinstance(error, dict) or error.get('thread_id') != thread_id:
                return None, [failure], []
            excluded.add(thread_id)
            continue
        if thread is None:
            settled = _audit_thread_absence_settled(events, thread_id, settled_before)
            if settled is None:
                return None, [failure], []
            excluded.add(thread_id)
            quarantined.append({"thread_id": thread_id, "error_code": "AUDIT_THREAD_UNAVAILABLE",
                                "scope_resolution": "thread_missing", "events": settled})
            continue
        if str(getattr(thread, 'thread_id', '') or '') != thread_id:
            return None, [{**failure, "scope_resolution": "thread_mismatch"}], []
        if (_thread_learning_excluded(thread)
                or thread_is_excluded(thread, source.excluded_conversation_ids)):
            excluded.add(thread_id)
    return frozenset(excluded), [], quarantined


# LLM: 规范线程文件缺失可能是刚建线程的短暂竞态；只有本页该线程全部事件都有可解析时间且早于界限才算沉淀，
#   任何时间缺失/不可解析/较新都返回 None，让调用方按原合同整页保留重试。
# 函数用途: 判断缺失线程在本 audit 页的事件是否都已早于沉淀界限，返回其事件数或 None。
def _audit_thread_absence_settled(
    events: list[CuratorAuditInput], thread_id: str, settled_before: float | None,
) -> int | None:
    if settled_before is None:
        return None
    from .curator_due import parse_time

    count = 0
    for event in events:
        if event.thread_id != thread_id:
            continue
        instant = parse_time(event.created_at)
        if instant is None or instant.timestamp() >= settled_before:
            return None
        count += 1
    return count or None


# LLM: 排除会话的 audit 事件不进入模型输入；窗口整段被排除时给出可安全跳过的游标，
#   否则同一窗口每轮都被重新扫描（游标不推进就永远停在原地）。
# 函数用途: 按排除 thread 集合过滤 audit 事件并返回可跳过的游标。
def _filter_excluded_audit(
    events: list[CuratorAuditInput],
    excluded_thread_ids: frozenset[str],
) -> tuple[list[CuratorAuditInput], str]:
    if not excluded_thread_ids or not events:
        return events, ""
    kept = [event for event in events if event.thread_id not in excluded_thread_ids]
    if kept:
        return kept, ""
    return kept, str(events[-1].event_id or "")


# LLM: audit经有界只读定位缓存按原日分片/行顺序扫描；失效同算法重定位，保留全部原错误，不推进持久cursor。
# 函数用途: 收集 last_processed_audit_event_id 后的有界 audit 预览。
def _collect_audit(
    audit_dir: Path,
    *,
    after_event_id: str,
    limit: int,
    max_chars: int,
    coverage: AuditCoverage | None = None,
    end_event_id: str = "",
    endpoint: dict | None = None,
) -> tuple[list[CuratorAuditInput], list[dict[str, object]]]:
    request = AuditRead(audit_dir, after_event_id, limit, max_chars, end_event_id, endpoint)
    return collect_audit_window(request, _audit_input, coverage=coverage)


# LLM: 字段选择只认 audit 结构键，preview 也有固定上限且不读取 content_path 指向的大正文。
# 函数用途: 把 audit row 转成安全 Curator 输入。
def _audit_input(payload: dict[str, object]) -> CuratorAuditInput:
    preview = str(
        payload.get("preview")
        or payload.get("content_preview")
        or payload.get("summary")
        or payload.get("message_preview")
        or ""
    )[:_AUDIT_PREVIEW_CHARS]
    artifact_ref = str(
        payload.get("artifact_ref")
        or payload.get("content_path")
        or payload.get("output_ref")
        or ""
    )
    tool_success = payload.get("tool_success")
    if not isinstance(tool_success, bool):
        tool_success = None
    return CuratorAuditInput(
        event_id=str(payload.get("event_id") or ""),
        event_type=str(
            payload.get("event_type") or payload.get("event") or payload.get("action") or ""
        ),
        created_at=_audit_time(payload),
        status=str(payload.get("status") or payload.get("effect_outcome") or ""),
        operation_id=str(payload.get("operation_id") or ""),
        tool_call_id=str(payload.get("tool_call_id") or payload.get("call_id") or ""),
        tool_name=str(payload.get("tool_name") or payload.get("tool") or ""),
        tool_success=tool_success,
        error_code=str(payload.get("error_code") or ""),
        effect_outcome=str(payload.get("effect_outcome") or ""),
        session_id=str(payload.get("session_id") or ""),
        thread_id=str(payload.get("thread_id") or ""),
        request_id=str(payload.get("request_id") or payload.get("gateway_request_id") or ""),
        task_id=str(payload.get("task_id") or ""),
        run_id=str(payload.get("run_id") or ""),
        content_hash=str(payload.get("content_hash") or payload.get("sha256") or ""),
        source_ref=str(payload.get("source_ref") or ""),
        artifact_ref=artifact_ref,
        artifact_hash="",
        artifact_size_bytes=0,
        preview=preview,
    )


# LLM: 补全仅按精确 run_id/tool_call_id 匹配，不复制状态、操作或输出正文，不能把普通审计事件升级为成功工具证据。
# 函数用途: 把规范 tool-output artifact 元数据合并到对应 Curator audit 事件。
def _enrich_audit_artifact_refs(
    events: list[CuratorAuditInput],
    refs: dict[tuple[str, str], dict[str, object]],
) -> list[CuratorAuditInput]:
    enriched: list[CuratorAuditInput] = []
    for event in events:
        ref = refs.get((event.run_id, event.tool_call_id))
        if not ref:
            enriched.append(event)
            continue
        enriched.append(
            replace(
                event,
                artifact_ref=str(ref.get("artifact_ref") or ""),
                artifact_hash=str(ref.get("artifact_hash") or ""),
                artifact_size_bytes=int(ref.get("artifact_size_bytes") or 0),
            )
        )
    return enriched


# LLM: 产物补全后仍须遵守查找前同一模型输入预算；截取必须保留审计追加顺序的前缀以维持游标推进规则。
# 函数用途: 在补全 artifact 元数据后重新施加 audit 字符预算。
def _fit_audit_budget(
    events: list[CuratorAuditInput],
    *,
    max_chars: int,
) -> list[CuratorAuditInput]:
    selected: list[CuratorAuditInput] = []
    used_chars = 0
    for event in events:
        item_chars = len(json.dumps(event.to_model(), ensure_ascii=False))
        if selected and used_chars + item_chars > max_chars:
            break
        selected.append(event)
        used_chars += item_chars
    return selected


# LLM: 只允许精确的产物标量元数据离开控制面；参数、来源输入、摘要和内嵌输出字段均丢弃。
# 函数用途: 校验并压缩一条 tool-output 索引记录。
def _bounded_tool_output_ref(
    row: dict[str, object],
    *,
    owner_root: Path,
    run_id: str,
) -> dict[str, object]:
    if str(row.get("kind") or "") != "tool_output":
        return {}
    row_run_id = str(row.get("run_id") or "").strip()
    call_id = str(row.get("call_id") or "").strip()
    path_text = str(row.get("path") or "").strip()
    if row_run_id != run_id or not call_id or not path_text:
        return {}
    try:
        root = owner_root.expanduser().resolve(strict=False)
        path = Path(path_text).expanduser().resolve(strict=False)
        path.relative_to(root)
    except (OSError, ValueError) as exc:
        raise ValueError("tool artifact escaped owner root") from exc
    digest = _normalized_sha256(row.get("sha256"))
    try:
        size_bytes = max(0, int(row.get("size_bytes") or 0))
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid tool artifact size") from exc
    return {
        "tool_call_id": call_id,
        "artifact_ref": str(path),
        "artifact_hash": digest,
        "artifact_size_bytes": size_bytes,
    }


# LLM: 哈希归一必须校验完整摘要，不能把模型式标签或截断值当成持久产物身份。
# 函数用途: 规范化 tool-output SHA-256 为统一的 sha256: 前缀格式。
def _normalized_sha256(value: object) -> str:
    text = str(value or "").strip().lower()
    if text.startswith("sha256:"):
        text = text[7:]
    if len(text) != 64 or any(char not in "0123456789abcdef" for char in text):
        return ""
    return f"sha256:{text}"


# LLM: 工具引用诊断仅保留类型与运行等元数据，不把坏账本行或产物正文泄露到 Curator 状态和运行日志。
# 函数用途: 生成稳定的 tool-output 引用读取错误。
def _tool_reference_error(exc: BaseException, *, run_id: str) -> dict[str, object]:
    return {
        "context": "memory_curator.tool_reference_read",
        "error_code": "TOOL_REFERENCE_READ_FAILED",
        "error_type": type(exc).__name__,
        "run_id": run_id,
    }


# LLM: 批量读取器整批失败时（读文件出错、查询失败、返回结构不对），旧路径里每个 run 的独立查询都会
#   在同一个确定性原因上失败；这里给每个请求的 run 复制同一条错误，保持错误集合逐条等价。
# 函数用途: 为一次批量查询里的每个 run 生成同类型的读取错误。
def _all_run_errors(run_ids: list[str], exc: BaseException) -> list[dict[str, object]]:
    return [_tool_reference_error(exc, run_id=run_id) for run_id in run_ids]


# LLM: 单个 run 的行处理与旧路径逐条相同（非 dict 行、decode_error 行、越界/坏 size、合法行覆盖写入）；
#   行序由读取器保证与旧全量查询一致，因此同一 (run_id, call_id) 的覆盖结果也一致。
# 函数用途: 把一个 run 的索引行转成有界引用，并收集逐行错误。
def _run_refs_and_errors(
    run_id: str,
    rows: list[object],
    owner_root: Path,
) -> tuple[dict[tuple[str, str], dict[str, object]], list[dict[str, object]]]:
    refs: dict[tuple[str, str], dict[str, object]] = {}
    errors: list[dict[str, object]] = []
    for row in rows:
        if not isinstance(row, dict):
            errors.append(_tool_reference_error(ValueError("invalid tool output row"), run_id=run_id))
            continue
        if str(row.get("kind") or "") == "control_plane_decode_error":
            errors.append(
                {
                    "context": "memory_curator.tool_reference_read",
                    "error_code": "TOOL_REFERENCE_READ_FAILED",
                    "error_type": "InvalidJsonlRow",
                    "run_id": run_id,
                    "line": int(row.get("line_number") or 0),
                }
            )
            continue
        try:
            ref = _bounded_tool_output_ref(row, owner_root=owner_root, run_id=run_id)
        except (OSError, ValueError) as exc:
            errors.append(_tool_reference_error(exc, run_id=run_id))
            continue
        if ref:
            refs[(run_id, str(ref["tool_call_id"]))] = ref
    return refs, errors


# LLM: metadata 仅白名单短标量，避免把隐藏工具结果或 provider payload 带进后台模型。
# 函数用途: 提取 request/task/run/channel 等消息元数据。
def _bounded_metadata(payload: dict[str, object]) -> dict[str, object]:
    allowed = {
        "reason",
        "dedupe_key",
    }
    result: dict[str, object] = {}
    for key in sorted(allowed):
        value = payload.get(key)
        if isinstance(value, (str, int, float, bool)) and len(str(value)) <= 500:
            result[key] = value
    return result


# LLM: content hash 是用户原话证据校验用的精确 UTF-8 hash，不用规范化内容 hash 替代。
# 函数用途: 计算 ConversationStore 正文 SHA-256。
def _content_hash(content: str) -> str:
    return "sha256:" + hashlib.sha256(content.encode("utf-8", "replace")).hexdigest()


# LLM: audit 时间可能是 ISO 或 epoch；只做格式归一，不用时间决定事实真伪。
# 函数用途: 返回模型可读的 audit 创建时间。
def _audit_time(payload: dict[str, object]) -> str:
    raw = payload.get("created_at") or payload.get("observed_at") or payload.get("timestamp")
    if isinstance(raw, (int, float)):
        return _iso_from_epoch(float(raw))
    return str(raw or "")


# LLM: epoch 转换固定 UTC，顺序仍以文件行和 ConversationStore append 为权威。
# 函数用途: 格式化消息时间。
def _iso_from_epoch(value: float) -> str:
    return datetime.fromtimestamp(max(0.0, value), tz=timezone.utc).isoformat()


__all__ = [
    "CuratorAuditInput",
    "CuratorFormalMemoryInput",
    "CuratorInputBatch",
    "CuratorMessageInput",
    "CuratorMessageSource",
    "CuratorToolReferenceSource",
    "collect_curator_inputs",
]
