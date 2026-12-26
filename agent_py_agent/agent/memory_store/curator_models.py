# LLM: 后台模型只能生成 CuratorExtraction；运行、游标、租约、状态和 ID 均由宿主持有，不由模型自报取得权威。
# 模块用途: 统一 Curator 配置、持久状态及严格模型输出合同，避免不同供应商产生第二套记忆字段与游标语义。
from __future__ import annotations

"""Memory Curator 的配置、durable state 和严格模型输出合同。"""

import hashlib
import json
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

from .candidate_models import (
    CANDIDATE_TYPES,
    PROMOTION_TARGETS,
    PROPOSED_ACTIONS,
    CandidateObservation,
    MemoryScope,
    normalize_reference_list,
)
from .curator_schema import (
    CuratorOutputViolation,
    build_curator_response_schema,
    normalize_curator_response_defaults,
    validate_curator_response_payload,
)
from .daily import DailyMemoryEvent
from .retention_scan_budget import (
    RETENTION_SCAN_SLICE_BYTES,
    RETENTION_SCAN_SLICE_ENTRIES,
    RETENTION_SCAN_SLICE_MS,
)

CURATOR_STATE_SCHEMA_VERSION = "my-agent.memory-curator-state.v1"
CURATOR_RUN_SCHEMA_VERSION = "my-agent.memory-curator-run.v2"
CURATOR_OUTPUT_SCHEMA_VERSION = "my-agent.memory-curator-output.v3"
CURATOR_MODEL_ORIGINS = frozenset(
    {"user_explicit", "tool_verified", "model_inferred"}
)
CURATOR_TRIGGER_REASONS = frozenset(
    {
        "turn_threshold",
        "interval",
        "pre_compact",
        "session_close",
        "reset",
        "task_complete",
        "daily_finalize",
        "admin",
        "migration",
    }
)

# LLM: Curator 单批消息条数与模型调用重试次数，2026-09-28 参数减量 C 组后不再是用户参数；只在这里保留一份定义，
# 后台记忆整理一次最多送 80 条消息：批量有界，防单批模型调用过大。
CURATOR_BATCH_MESSAGE_LIMIT_COUNT = 80
# 单批模型调用失败最多重试 1 次：失败即让位，避免无界重试。
CURATOR_MAX_RETRY_COUNT = 1


# LLM: 这是 Curator 唯一有效配置快照；含策展预算、晋升策略与 lesson/HOT 重复门槛，不保留单独覆盖协议或型号的拼接旁路。
# 类用途: 从 AgentConfig 提取后台策展开关、批量、超时、晋升策略与重复观察门槛。
@dataclass(frozen=True)
class MemoryCuratorConfig:
    enabled: bool = True
    model_profile: str = ""
    interval_seconds: int = 10_800
    turn_threshold: int = 10
    batch_message_limit: int = CURATOR_BATCH_MESSAGE_LIMIT_COUNT
    max_input_chars: int = 40_000
    user_profile_dream_entry_threshold: int = 70
    user_profile_dream_token_threshold: int = 5000
    timeout_seconds: int = 90
    max_retries: int = CURATOR_MAX_RETRY_COUNT
    daily_finalize_hour: int = 23
    auto_promotion_policy: str = "conservative_v1"
    lesson_min_occurrences: int = 2
    hot_min_occurrences: int = 3
    task_file_evidence_max_chars: int = 4000
    cross_thread_dedupe_window_seconds: int = 600
    # 宿主已有预算原值透传；同一次消息发现/定位共用，不能由批量大小抬高小配置。
    retention_scan_slice_entries: int = RETENTION_SCAN_SLICE_ENTRIES
    retention_scan_slice_bytes: int = RETENTION_SCAN_SLICE_BYTES
    retention_scan_slice_ms: int = RETENTION_SCAN_SLICE_MS
    # 教训按未命中/已替代保留天数自动归档；0 表示只重建路由与热度、不归档文件。
    lesson_archive_days: int = 15

    # LLM: 只从已 normalize 的 AgentConfig 读取固定引用、门槛和证据/去重预算，0值原样保留，不另解析配置文件。
    # 函数用途: 构造一次运行不可变配置，让 Curator 收集与晋升使用真实配置值。
    @classmethod
    def from_agent_config(cls, config: object) -> MemoryCuratorConfig:
        raw_archive_days = getattr(config, "memory_lesson_archive_days", 15)
        raw_dream_entries = getattr(config, "user_profile_dream_entry_threshold", 70)
        raw_dream_tokens = getattr(config, "user_profile_dream_token_threshold", 5000)
        return cls(
            enabled=bool(getattr(config, "memory_curator_enabled", True)),
            model_profile=str(getattr(config, "memory_curator_model_profile", "") or "").strip(),
            interval_seconds=int(getattr(config, "memory_curator_interval_seconds", 10_800)),
            turn_threshold=int(getattr(config, "memory_curator_turn_threshold", 10)),
            max_input_chars=int(getattr(config, "memory_curator_max_input_chars", 40_000)),
            user_profile_dream_entry_threshold=max(
                0,
                int(70 if raw_dream_entries is None else raw_dream_entries),
            ),
            user_profile_dream_token_threshold=max(
                0,
                int(5000 if raw_dream_tokens is None else raw_dream_tokens),
            ),
            timeout_seconds=int(getattr(config, "memory_curator_timeout_seconds", 90)),
            daily_finalize_hour=int(
                getattr(config, "memory_curator_daily_finalize_hour", 23)
            ),
            auto_promotion_policy=str(
                getattr(
                    config,
                    "memory_curator_auto_promotion_policy",
                    "conservative_v1",
                )
                or "conservative_v1"
            ).strip(),
            lesson_min_occurrences=max(2, int(getattr(config, "memory_lesson_min_occurrences", 2) or 2)),
            hot_min_occurrences=max(3, int(getattr(config, "memory_hot_min_occurrences", 3) or 3)),
            task_file_evidence_max_chars=int(getattr(config, "memory_curator_task_file_evidence_max_chars", 4000)),
            cross_thread_dedupe_window_seconds=int(getattr(config, "memory_curator_cross_thread_dedupe_window_seconds", 600)),
            retention_scan_slice_entries=getattr(config, "retention_scan_slice_entries", RETENTION_SCAN_SLICE_ENTRIES),
            retention_scan_slice_bytes=getattr(config, "retention_scan_slice_bytes", RETENTION_SCAN_SLICE_BYTES),
            retention_scan_slice_ms=getattr(config, "retention_scan_slice_ms", RETENTION_SCAN_SLICE_MS),
            lesson_archive_days=max(
                0,
                int(15 if raw_archive_days is None else raw_archive_days),
            ),
        )

    # LLM: revision 反映策展语义/预算；新增字段为默认值时剔除，保持既有state的修订哈希，非默认值仍参与计算。
    # 函数用途: 生成短配置修订号。
    def revision(self) -> str:
        revision_fields = asdict(self)
        for name, default in (("retention_scan_slice_entries", RETENTION_SCAN_SLICE_ENTRIES),
                ("retention_scan_slice_bytes", RETENTION_SCAN_SLICE_BYTES), ("retention_scan_slice_ms", RETENTION_SCAN_SLICE_MS)):
            if revision_fields.get(name) == default:
                revision_fields.pop(name, None)
        if revision_fields.get("lesson_min_occurrences") == 2:
            revision_fields.pop("lesson_min_occurrences", None)
        if revision_fields.get("hot_min_occurrences") == 3:
            revision_fields.pop("hot_min_occurrences", None)
        if revision_fields.get("task_file_evidence_max_chars") == 4000:
            revision_fields.pop("task_file_evidence_max_chars", None)
        if revision_fields.get("cross_thread_dedupe_window_seconds") == 600:
            revision_fields.pop("cross_thread_dedupe_window_seconds", None)
        if revision_fields.get("lesson_archive_days") == 15:
            revision_fields.pop("lesson_archive_days", None)
        if revision_fields.get("user_profile_dream_entry_threshold") == 70:
            revision_fields.pop("user_profile_dream_entry_threshold", None)
        if revision_fields.get("user_profile_dream_token_threshold") == 5000:
            revision_fields.pop("user_profile_dream_token_threshold", None)
        material = json.dumps(revision_fields, sort_keys=True, separators=(",", ":"))
        return "curator-config-" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


# owner 没有可用模型是需要人处理的永久配置问题，不是临时故障：退避拉长到一小时，避免每个维护周期都重建
# owner 实例、整批收集后再失败；配好模型后（IM owner 空闲回收后重建会读到新配置）最迟一小时恢复。
CURATOR_MODEL_NOT_CONFIGURED = "CURATOR_MODEL_NOT_CONFIGURED"
# 模型未配置时最多等 1 小时再重试：避免高频空转，配好后最迟一小时恢复。
CURATOR_NOT_CONFIGURED_RETRY_SECONDS = 3600


# 同一批输入（同一起始游标）连续确定性失败到上限后写进 state 的失败码：退避拉长，防止大批次被无限重放烧额度。
CURATOR_REPLAY_BREAKER_OPEN = "CURATOR_REPLAY_BREAKER_OPEN"
# 同一起始游标连续确定性失败几次就熔断（含本次）：3 次足以排除偶发，又不至于多烧几次大调用。
CURATOR_REPLAY_BREAKER_FAILURE_COUNT = 3
# 熔断后的退避秒数：同一批最多每小时重放一次；输入变了或成功后自动恢复原节奏。
CURATOR_REPLAY_BREAKER_RETRY_SECONDS = 3600
# 对同一输入重放大概率得到同样结果的失败码（提交被拒、输出解析失败）；网络、额度、超时类不算，它们自己有退避。
CURATOR_REPLAY_DETERMINISTIC_CODES = frozenset({"CURATOR_COMMIT_FAILED", "CURATOR_SCHEMA_INVALID"})


# LLM: 增量输入读取失败（CURATOR_INPUT_*，如审计账不可读）同一游标重放也必然同样失败，与提交被拒/解析失败同属确定性；
#   不纳入则每个维护周期（30–300 秒）整批重采一次、永不退避（2026-11-08 真机：同一游标连续失败 191 次，每次 9–49 秒 CPU）。
# 函数用途: 判断一个失败码对同一批输入的重放是否确定性失败，熔断计数与 curator._replay_breaker 共用这一口径。
def curator_replay_deterministic(failure_code: str) -> bool:
    return failure_code in CURATOR_REPLAY_DETERMINISTIC_CODES or str(failure_code or "").startswith("CURATOR_INPUT_")


_RETRY_SECONDS_BY_CODE = {CURATOR_MODEL_NOT_CONFIGURED: CURATOR_NOT_CONFIGURED_RETRY_SECONDS,
                          CURATOR_REPLAY_BREAKER_OPEN: CURATOR_REPLAY_BREAKER_RETRY_SECONDS}


# LLM: 唯一的失败退避口径，发现层 owner_wake_discovery 与 curator._run_pending_when_due 都必须调用它；只按
#   结构化失败码判断，不读异常正文。连续失败时呈 10m -> 30m -> 60m 阶梯递增，探测成功后立即归零自动恢复。
# 函数用途: 按上次失败码与连续失败次数给出这次重试前要等待的秒数。
def curator_failure_retry_seconds(
    failure_code: str, base_seconds: int, *, consecutive_failures: int = 0
) -> int:
    code_floor = _RETRY_SECONDS_BY_CODE.get(failure_code, base_seconds)
    if consecutive_failures <= 0:
        return code_floor
    step = 600 if consecutive_failures == 1 else (1800 if consecutive_failures == 2 else 3600)
    return max(step, code_floor)



# LLM: 纯函数；previous 是本次之前最近的已结束运行记录（新到旧）。本次失败码是确定性失败，且之前紧挨着的
#   CURATOR_REPLAY_BREAKER_FAILURE_COUNT-1 条全是同一起始游标上的确定性失败时返回 True。中间夹一次成功或游标变了就不算。
#   project 给出时（按会话模型分组整理），游标先投影到本组的会话再比较；调用方负责把 previous 先筛成同一组模型的记录。
# 函数用途: 判断这一次失败是否让同一批输入的重放达到熔断上限。
def curator_replay_breaker_tripped(failure_code: str, cursor_before: dict, previous: list,
                                   project: Callable[[dict], object] | None = None) -> bool:
    needed = CURATOR_REPLAY_BREAKER_FAILURE_COUNT - 1
    window = previous[:needed]
    view = project or (lambda value: value)
    return (curator_replay_deterministic(failure_code) and len(window) == needed
            and all(row.status == "failed" and curator_replay_deterministic(row.failure_code)
                    and view(row.cursor_before) == view(cursor_before) for row in window))


# LLM: 记忆整理按“消息来源会话的主代理模型”分组时的一组模型：backend 由组合根建好注入，本模块不 import settings/backends。
#   group_key 是生效的模型档案编号（同编号即同组）；is_default 表示这是 owner 默认模型那组（工具审计事件只跟这组走，
#   确定性失败的补跑也用这组）。provider/model 写进运行记录，按组熔断时用它筛同组的历史运行。
# 类用途: 描述一次整理可用的一组模型。
@dataclass(frozen=True)
class CuratorModelRoute:
    group_key: str
    backend: object
    provider: str
    model: str
    is_default: bool = False
    availability_key: str = field(default="", repr=False)


# LLM: 组合根按会话的结构化模型选择（ConversationThread.model_profile_id）只读解析后交给 Curator；
#   thread_groups 把会话映射到组，fallback_reasons 记录哪些会话退回了默认模型以及结构化原因（未选模型、档案不可用等）。
#   不在列表里的会话按默认组处理。warnings 是整批共用的宿主警告（如指定整理档案在本 owner 解析不到、改用默认模型时的
#   curator_profile_unavailable_fallback:<原因>），每次运行都写进运行记录。
# 类用途: 一次整理批次里各会话该用哪组模型的路由表。
@dataclass(frozen=True)
class CuratorModelRouting:
    default: CuratorModelRoute
    routes: dict[str, CuratorModelRoute] = field(default_factory=dict)
    thread_groups: dict[str, str] = field(default_factory=dict)
    fallback_reasons: dict[str, str] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()

    # LLM: 只读；会话没有路由或路由指向不存在的组时回到默认组，不猜。
    # 函数用途: 取出某个会话要用的那组模型。
    def route_for(self, thread_id: str) -> CuratorModelRoute:
        return self.routes.get(self.thread_groups.get(thread_id, ""), self.default)


# LLM: state 是每 owner 唯一游标和 lease 权威；不能在 Gateway 内存另存一份成功游标。
# 类用途: 持久化增量消息/audit 位置、运行健康、累计数量和待处理触发。
@dataclass
class MemoryCuratorState:
    schema_version: str = CURATOR_STATE_SCHEMA_VERSION
    last_processed_message_id: str = ""
    last_processed_audit_event_id: str = ""
    per_thread_cursors: dict[str, str] = field(default_factory=dict)
    last_run_at: str = ""
    last_success_at: str = ""
    last_failure_at: str = ""
    last_failure_code: str = ""
    active_lease: dict[str, object] = field(default_factory=dict)
    processed_count: int = 0
    candidate_count: int = 0
    daily_event_count: int = 0
    config_revision: str = ""
    pending_reasons: list[str] = field(default_factory=list)
    pending_reason_generations: dict[str, int] = field(default_factory=dict)
    pending_requested_at: str = ""
    last_daily_finalize_date: str = ""
    last_committed_run_id: str = ""
    candidate_scan_cursor: dict = field(default_factory=dict)
    consecutive_failures: int = 0
    # 冲突置顶：上轮判成冲突的正式目标 ID（去重、最近的在后、最多 16 条），下轮正式窗口按 ID 点查带上它们。
    conflict_pin_ids: list[str] = field(default_factory=list)
    pending_local_dates: list[dict[str, object]] = field(default_factory=list)
    first_enable_after: float = 0.0
    compact_consumption_cursors: dict[str, dict[str, object]] = field(default_factory=dict)
    compact_scan_stamp: str = ""
    compact_wake_generation: int = 0
    # 仅一条可丢弃的调度回执；不是成功游标、任务或租约。
    dispatch_retry: dict = field(default_factory=dict)
    # 原线程发现完整走过一轮且没有可消费消息时的来源身份。旧版丢弃它只需重新核对。
    checked_threads: str = ""

    # LLM: 空对象=首次初始化(允许); 非空但无任何已知字段=纯未知字段
    # fail-closed(seq1625 P0 遗留: {"not":"a state"} 不得静默复用默认 state);
    # 部分未知(含已知字段)按已知子集恢复, 兼容旧 state 文件历史字段。
    # 函数用途: 从 state.json 严格恢复 durable state。
    @classmethod
    def from_dict(cls, payload: dict[str, object]) -> MemoryCuratorState:
        if not payload:
            return cls()
        known = cls.__dataclass_fields__
        filtered = {key: value for key, value in payload.items() if key in known}
        if not filtered:
            unknown = sorted(str(key) for key in payload)
            raise ValueError(
                f"memory curator state contains only unknown fields: {unknown}"
            )
        if not _valid_dispatch_retry(filtered.get("dispatch_retry")):
            filtered.pop("dispatch_retry", None)  # 坏提示只触发重探，不丢弃权威游标。
        checked = filtered.get("checked_threads")
        if (not isinstance(checked, str) or len(checked) != 32
                or any(char not in "0123456789abcdef" for char in checked)):
            filtered.pop("checked_threads", None)
        if "conflict_pin_ids" in filtered:
            # 置顶只是加速线索：坏值按规则清洗，不让它拖垮整份游标权威。
            filtered["conflict_pin_ids"] = merge_conflict_pins((), add=filtered["conflict_pin_ids"])
        try:
            state = cls(**filtered)
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid memory curator state") from exc
        validate_curator_state(state)
        return state

    # LLM: state 写入前必须完整验证，不能让坏 cursor 在下一轮被静默重置。
    # 函数用途: 输出 state.json 对象。
    def to_dict(self) -> dict[str, object]:
        validate_curator_state(self)
        return asdict(self)


# LLM: 模型只提出 Daily 语义和最小证据选择；运行 ID、时间和账本顺序字段全部由宿主引用推导或分配。
# 类用途: 解析一条严格策展每日事件草稿并承接宿主补全字段。
@dataclass(frozen=True)
class CuratorDailyDraft:
    event_type: str
    summary: str
    actor: str
    origin: str
    session_id: str = ""
    thread_id: str = ""
    request_id: str = ""
    task_id: str = ""
    run_id: str = ""
    message_refs: tuple[dict[str, object], ...] = ()
    tool_refs: tuple[dict[str, object], ...] = ()
    artifact_refs: tuple[dict[str, object], ...] = ()
    decisions: tuple[str, ...] = ()
    lessons: tuple[str, ...] = ()
    next_actions: tuple[str, ...] = ()
    created_at: str = ""

    # LLM: 所有 identity/time/order 都已由宿主验证或补充，模型不能在此选择运行作用域。
    # 函数用途: 构造待提交 DailyMemoryEvent。
    def to_daily_event(self, *, curator_run_id: str, extracted_at: str) -> DailyMemoryEvent:
        return DailyMemoryEvent(
            event_type=self.event_type,
            summary=self.summary,
            actor=self.actor,
            origin=self.origin,
            session_id=self.session_id,
            thread_id=self.thread_id,
            request_id=self.request_id,
            task_id=self.task_id,
            run_id=self.run_id,
            message_refs=self.message_refs,
            tool_refs=self.tool_refs,
            artifact_refs=self.artifact_refs,
            decisions=self.decisions,
            lessons=self.lessons,
            next_actions=self.next_actions,
            created_at=self.created_at,
            extracted_at=extracted_at,
            curator_run_id=curator_run_id,
        )


# LLM: 模型输出只表达提炼结果和处理声明；cursor 最终值仍由宿主核对输入顺序后计算。
# 类用途: 表示一次通过严格 JSON Schema 的 Curator 响应。
@dataclass(frozen=True)
class CuratorExtraction:
    daily_events: tuple[CuratorDailyDraft, ...]
    candidates: tuple[CandidateObservation, ...]
    processed_message_refs: tuple[dict[str, object], ...]
    processed_audit_refs: tuple[dict[str, object], ...]
    unresolved_refs: tuple[dict[str, object], ...]
    warnings: tuple[str, ...]
    next_cursor: dict[str, object]
    # 只由宿主校验器产生，模型Schema不暴露；拒绝只贡献无正文版本约束，不贡献候选资格。
    rejected_target_bindings: tuple[dict[str, object], ...] = ()


# LLM: run audit 不含输入正文和候选正文，只保存数量、游标、模型和稳定失败码。
# 类用途: 返回显式 CLI/Gateway 可观察的一次策展结果。
@dataclass(frozen=True)
class CuratorRunResult:
    run_id: str
    status: str
    reason: str
    provider: str
    model: str
    processed_messages: int = 0
    processed_audit_events: int = 0
    daily_events: int = 0
    candidates: int = 0
    failure_code: str = ""
    warnings: tuple[str, ...] = ()
    promotion_results: tuple[dict[str, object], ...] = ()
    formal_commits: int = 0
    cleanup_recovered: int = 0
    cleanup_pending: int = 0

    # LLM: CLI/Gateway只消费无正文回执、状态与计数；本轮正式提交与历史清理分列，不将恢复虚报成新增事实。
    # 函数用途: 将一次 Curator 运行结果转换为可序列化字典。
    def to_dict(self) -> dict[str, object]:
        return asdict(self)


# 单个 owner 的晋升游标最多保留的精确候选重试条目数。
CANDIDATE_SCAN_MAX_RETRY_ENTRIES = 128


def _valid_dispatch_retry(value):
    return (isinstance(value, dict) and set(value) == {"revision", "config", "attempt", "until"}
            and all(isinstance(value[k], str) and 0 < len(value[k]) <= 64 for k in ("revision", "config"))
            and type(value["attempt"]) is int and 0 <= value["attempt"] <= 3
            and type(value["until"]) in (int, float) and 0 <= value["until"] < float("inf"))


def _valid_candidate_scan_retry(retry) -> bool:
    from .curator_due import parse_time

    return isinstance(retry, dict) and len(retry) <= CANDIDATE_SCAN_MAX_RETRY_ENTRIES and all(
        isinstance(candidate_id, str) and candidate_id
        and isinstance(item, dict) and set(item) == {"retry_at", "binding_only"}
        and isinstance(item["retry_at"], str) and parse_time(item["retry_at"]) is not None
        and type(item["binding_only"]) is bool
        for candidate_id, item in retry.items()
    )


def validate_curator_state(state: MemoryCuratorState) -> None:
    if state.schema_version != CURATOR_STATE_SCHEMA_VERSION:
        raise ValueError("unsupported memory curator state schema_version")
    if not isinstance(state.per_thread_cursors, dict) or not all(
        isinstance(key, str) and isinstance(value, str)
        for key, value in state.per_thread_cursors.items()
    ):
        raise ValueError("memory curator per_thread_cursors must be string map")
    if (not isinstance(state.candidate_scan_cursor, dict)
            or len(json.dumps(state.candidate_scan_cursor)) > 32768
            or not isinstance(state.candidate_scan_cursor.get("pending", []), list)
            or len(state.candidate_scan_cursor.get("pending", [])) > 128
            or not _valid_candidate_scan_retry(state.candidate_scan_cursor.get("retry", {}))
            or type(state.candidate_scan_cursor.get("scan_active", False)) is not bool):
        raise ValueError("memory curator candidate scan cursor is invalid")
    if state.dispatch_retry != {} and not _valid_dispatch_retry(state.dispatch_retry):
        raise ValueError("invalid curator dispatch retry")
    if not isinstance(state.active_lease, dict):
        raise ValueError("memory curator active_lease must be an object")
    if any(
        int(value) < 0
        for value in (state.processed_count, state.candidate_count, state.daily_event_count, getattr(state, "consecutive_failures", 0) or 0)
    ):
        raise ValueError("memory curator counters cannot be negative")
    if not isinstance(state.pending_reasons, list) or any(
        reason not in CURATOR_TRIGGER_REASONS for reason in state.pending_reasons
    ):
        raise ValueError("memory curator pending_reasons contains unsupported reason")
    if not isinstance(state.pending_reason_generations, dict) or any(
        reason not in CURATOR_TRIGGER_REASONS
        or isinstance(generation, bool)
        or not isinstance(generation, int)
        or generation < 0
        for reason, generation in state.pending_reason_generations.items()
    ):
        raise ValueError("memory curator pending_reason_generations must be a non-negative reason map")
    from .curator_schema import validate_pending_local_dates

    validate_pending_local_dates(state.pending_local_dates)
    if (type(state.first_enable_after) not in (int, float) or not 0 <= state.first_enable_after < float("inf")
            or type(state.compact_wake_generation) is not int or state.compact_wake_generation < 0
            or not isinstance(state.compact_scan_stamp, str)
            or state.compact_scan_stamp and not state.compact_scan_stamp.isdecimal()
            or not isinstance(state.compact_consumption_cursors, dict)):
        raise ValueError("invalid curator catch-up state")
    for cursor in state.compact_consumption_cursors.values():
        if (not isinstance(cursor, dict) or type(cursor.get("through")) is not int or cursor["through"] < 0
                or "next_id" in cursor and (type(cursor.get("head")) is not int
                    or type(cursor.get("next_generation")) is not int
                    or not cursor["head"] > cursor["next_generation"] > cursor["through"]
                    or not isinstance(cursor["next_id"], str) or not cursor["next_id"])):
            raise ValueError("invalid curator compact consumption cursor")
    pins = state.conflict_pin_ids
    if (not isinstance(pins, list) or len(pins) > CONFLICT_PIN_MAX_ENTRIES
            or any(not isinstance(item, str) or not item or len(item) > _CONFLICT_PIN_ID_MAX_CHARS
                   or item != item.strip() for item in pins)
            or len(set(pins)) != len(pins)):
        raise ValueError("memory curator conflict_pin_ids is invalid")


# 冲突置顶最多 16 条：只给模型重看最近的冲突目标，旧的按最近最少用的顺序挤掉，状态文件不会越长越大。
CONFLICT_PIN_MAX_ENTRIES = 16
# 单个正式条目 ID 的长度上限；正常 ID 只有几十个字符，超长值视为坏数据丢弃。
_CONFLICT_PIN_ID_MAX_CHARS = 200


# LLM: 纯函数、不读写文件；先删 remove，再把 add 逐个移到队尾（去重即刷新；同轮新冲突优先于已解决），
#   超出上限从队头丢。非字符串、空串、超长或带首尾空白的值一律丢弃，读坏状态与写新状态共用这一条规则。
# 函数用途: 计算冲突置顶清单的新值（有界、去重、最近使用在后）。
def merge_conflict_pins(current, *, add=(), remove=()) -> list[str]:
    def valid(items) -> list[str]:
        if not isinstance(items, (list, tuple)):
            return []
        return [item for item in items if isinstance(item, str) and item
                and len(item) <= _CONFLICT_PIN_ID_MAX_CHARS and item == item.strip()]

    dropped = set(valid(remove))
    result = [item for item in dict.fromkeys(valid(current)) if item not in dropped]
    for item in valid(add):
        if item in result:
            result.remove(item)
        result.append(item)
    return result[-CONFLICT_PIN_MAX_ENTRIES:]


# LLM: 缺失可空顶层字段的宿主默认值(warnings=[] 等);只用于模型偶发漏字段的确定性补全,不引入新权威。
_EMPTY_FIELD_DEFAULT = {
    "daily_events": [],
    "candidates": [],
    "processed_message_refs": [],
    "processed_audit_refs": [],
    "unresolved_refs": [],
    "warnings": [],
    "next_cursor": {"per_thread_cursors": [], "last_audit_event_id": None},
}


# LLM: 只接受 response.text 中一个 JSON 对象；不从代码块或前后自然语言猜 JSON。不合合同一律抛
#   curator_schema.CuratorOutputViolation（ValueError，消息原文不变，仍归 CURATOR_SCHEMA_INVALID），带宿主短码和只由
#   schema 字段名拼成的路径，供失败诊断写“哪一项不合格”（2026-10-02）。
# 函数用途: 把 provider 输出转成严格 daily/candidate extraction，不合格时说明是哪一项。
def parse_curator_extraction(text: str) -> CuratorExtraction:
    try:
        payload = json.loads(str(text or ""))
    except json.JSONDecodeError as exc:
        raise CuratorOutputViolation("curator response is not strict JSON", code="json_invalid", path="$") from exc
    if not isinstance(payload, dict) or payload.get("schema_version") != CURATOR_OUTPUT_SCHEMA_VERSION:
        raise CuratorOutputViolation("unsupported curator output schema_version", code="schema_version_unsupported",
                                     path="$.schema_version")
    required = {
        "schema_version",
        "daily_events",
        "candidates",
        "processed_message_refs",
        "processed_audit_refs",
        "unresolved_refs",
        "warnings",
        "next_cursor",
    }
    missing = required - set(payload)
    extra = set(payload) - required
    if extra:
        raise CuratorOutputViolation("curator response fields do not match the strict contract", code="unknown_property", path="$")
    # 宿主容错:模型偶发漏掉可空顶层字段(如 warnings)时按空默认补全,不阻断整批。
    # 结构化生成仍强制主字段;缺失补全是纯宿主侧确定性修复,不引入新权威。
    if missing:
        payload = {**payload, **{key: _EMPTY_FIELD_DEFAULT[key] for key in missing}}
    # 宿主容错: 仅补齐候选条目及scope中偶发省略的可空标量字段，不填补scope本身或来源事实。
    if isinstance(payload.get("candidates"), list):
        normalized_candidates: list[object] = []
        for item in payload["candidates"]:
            if not isinstance(item, dict):
                normalized_candidates.append(item)
                continue
            normalized_item: dict[str, object] = {
                "observed_at": None,
                "valid_from": None,
                "valid_until": None,
                "target_entry_id": None,
                "link_candidate_id": None,
                **item,
            }
            if isinstance(normalized_item.get("scope"), dict):
                normalized_item["scope"] = {
                    "applies_when": None,
                    "excludes_when": None,
                    **normalized_item["scope"],
                }
            normalized_candidates.append(normalized_item)
        payload["candidates"] = normalized_candidates
    schema = curator_response_schema(include_host_defaults=True)
    payload, normalized_paths, normalized_count = normalize_curator_response_defaults(payload, schema)
    validate_curator_response_payload(payload, schema)
    normalization_warnings = ()
    if normalized_count:
        normalization_warnings = ("curator_schema_defaults=" + json.dumps({
            "count": normalized_count, "paths": normalized_paths,
            "omitted": normalized_count - len(normalized_paths),
        }, ensure_ascii=False, separators=(",", ":")),)
    return CuratorExtraction(
        daily_events=tuple(_parse_daily_draft(item) for item in _object_array(payload, "daily_events")),
        candidates=tuple(_parse_candidate_observation(item) for item in _object_array(payload, "candidates")),
        processed_message_refs=tuple(normalize_reference_list(payload["processed_message_refs"])),
        processed_audit_refs=tuple(normalize_reference_list(payload["processed_audit_refs"])),
        unresolved_refs=tuple(normalize_reference_list(payload["unresolved_refs"])),
        warnings=(*normalization_warnings, *tuple(_short_string_array(payload, "warnings", max_items=32, max_chars=500))),
        next_cursor=_object(payload, "next_cursor"),
    )


# LLM: daily draft 未知字段一律拒绝，防 provider 把原始 content/output 偷塞到旁路字段。
# 函数用途: 解析单条 daily 模型草稿。
def _parse_daily_draft(payload: dict[str, object]) -> CuratorDailyDraft:
    allowed = set(CuratorDailyDraft.__dataclass_fields__)
    if set(payload) - allowed:
        raise ValueError("curator daily event contains unknown fields")
    for field_name in ("event_type", "summary", "actor", "origin"):
        if not str(payload.get(field_name) or "").strip():
            raise ValueError(f"curator daily event requires {field_name}")
    return CuratorDailyDraft(
        event_type=str(payload["event_type"]),
        summary=str(payload["summary"]),
        actor=str(payload["actor"]),
        origin=str(payload["origin"]),
        session_id=str(payload.get("session_id") or ""),
        thread_id=str(payload.get("thread_id") or ""),
        request_id=str(payload.get("request_id") or ""),
        task_id=str(payload.get("task_id") or ""),
        run_id=str(payload.get("run_id") or ""),
        message_refs=tuple(normalize_reference_list(payload.get("message_refs") or [])),
        tool_refs=tuple(normalize_reference_list(payload.get("tool_refs") or [])),
        artifact_refs=tuple(normalize_reference_list(payload.get("artifact_refs") or [])),
        decisions=tuple(_short_string_array(payload, "decisions")),
        lessons=tuple(_short_string_array(payload, "lessons")),
        next_actions=tuple(_short_string_array(payload, "next_actions")),
        created_at=str(payload.get("created_at") or ""),
    )


# LLM: CandidateObservation 解析只允许模型提出字段；host-owned ID/status/reviewer 不可由模型覆盖，
#   learning_source与target_entry_version是宿主事实，模型输出里出现也直接拒绝。
# 函数用途: 将一条策展候选草稿交给唯一 CandidateService。
def _parse_candidate_observation(payload: dict[str, object]) -> CandidateObservation:
    allowed = set(CandidateObservation.__dataclass_fields__) - {"learning_source", "target_entry_version"}
    if set(payload) - allowed:
        raise ValueError("curator candidate contains host-owned or unknown fields")
    return CandidateObservation(
        candidate_type=str(payload.get("candidate_type") or ""),
        content=str(payload.get("content") or ""),
        subject_key=str(payload.get("subject_key") or ""),
        scope=MemoryScope.from_value(payload.get("scope")),
        origin=str(payload.get("origin") or "model_inferred"),
        evidence_refs=tuple(normalize_reference_list(payload.get("evidence_refs") or [])),
        source_message_refs=tuple(
            normalize_reference_list(payload.get("source_message_refs") or [])
        ),
        source_tool_refs=tuple(normalize_reference_list(payload.get("source_tool_refs") or [])),
        source_artifact_refs=tuple(
            normalize_reference_list(payload.get("source_artifact_refs") or [])
        ),
        source_task_ids=tuple(_short_string_array(payload, "source_task_ids")),
        source_run_ids=tuple(_short_string_array(payload, "source_run_ids")),
        observed_at=str(payload.get("observed_at") or ""),
        valid_from=str(payload.get("valid_from") or ""),
        valid_until=str(payload.get("valid_until") or ""),
        confidence=float(payload.get("confidence") or 0.0),
        proposed_action=str(payload.get("proposed_action") or "add"),
        target_entry_id=str(payload.get("target_entry_id") or ""),
        conflicts_with=tuple(_short_string_array(payload, "conflicts_with")),
        promotion_target=str(payload.get("promotion_target") or "long_term"),
        observation_id=str(payload.get("observation_id") or ""),
        link_candidate_id=str(payload.get("link_candidate_id") or ""),
    )


# LLM: 模型数组字段必须真的是对象数组，不能接受 JSON 字符串内嵌第二次解析。
# 函数用途: 读取顶层对象数组。
def _object_array(payload: dict[str, object], name: str) -> list[dict[str, object]]:
    value = payload.get(name)
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise CuratorOutputViolation(f"curator {name} must be an array of objects", code="invalid_type", path=f"$.{name}")
    return [dict(item) for item in value]


# LLM: next_cursor 只作为模型声明保存/核验，不能接受数组或字符串猜测。
# 函数用途: 读取顶层对象字段。
def _object(payload: dict[str, object], name: str) -> dict[str, object]:
    value = payload.get(name)
    if not isinstance(value, dict):
        raise CuratorOutputViolation(f"curator {name} must be an object", code="invalid_type", path=f"$.{name}")
    return dict(value)


# LLM: warnings/IDs 都必须有界，不能成为规避 max_input/output 的长文本通道。
# 函数用途: 读取短字符串数组。
def _short_string_array(
    payload: dict[str, object],
    name: str,
    *,
    max_items: int = 64,
    max_chars: int = 500,
) -> list[str]:
    value = payload.get(name, [])
    if not isinstance(value, (list, tuple)):
        raise CuratorOutputViolation(f"curator {name} must be a string array", code="invalid_type", path=f"$..{name}")
    items = [str(item).strip() for item in value if str(item).strip()]
    if len(items) > max_items or any(len(item) > max_chars for item in items):
        raise CuratorOutputViolation(f"curator {name} exceeds bounded output limits", code="bounded_limit_exceeded",
                                     path=f"$..{name}")
    return list(dict.fromkeys(items))


# LLM: response_schema 是 provider 输出约束，不授权任何工具或副作用。
# 函数用途: 提供各 provider 共用的严格顶层 JSON Schema。
def curator_response_schema(*, include_host_defaults: bool = False) -> dict[str, Any]:
    return build_curator_response_schema(
        output_version=CURATOR_OUTPUT_SCHEMA_VERSION,
        candidate_types=CANDIDATE_TYPES,
        origins=CURATOR_MODEL_ORIGINS,
        actions=PROPOSED_ACTIONS,
        promotion_targets=PROMOTION_TARGETS,
        include_host_defaults=include_host_defaults,
    )


__all__ = [
    "CONFLICT_PIN_MAX_ENTRIES",
    "CURATOR_MODEL_NOT_CONFIGURED",
    "CURATOR_REPLAY_BREAKER_FAILURE_COUNT",
    "CURATOR_REPLAY_BREAKER_OPEN",
    "CURATOR_REPLAY_BREAKER_RETRY_SECONDS",
    "CURATOR_REPLAY_DETERMINISTIC_CODES",
    "curator_replay_breaker_tripped",
    "curator_replay_deterministic",
    "CURATOR_NOT_CONFIGURED_RETRY_SECONDS",
    "CURATOR_OUTPUT_SCHEMA_VERSION",
    "CURATOR_MODEL_ORIGINS",
    "CURATOR_RUN_SCHEMA_VERSION",
    "CURATOR_STATE_SCHEMA_VERSION",
    "CURATOR_TRIGGER_REASONS",
    "CuratorDailyDraft",
    "CuratorExtraction",
    "CuratorRunResult",
    "MemoryCuratorConfig",
    "MemoryCuratorState",
    "curator_failure_retry_seconds",
    "curator_response_schema",
    "merge_conflict_pins",
    "parse_curator_extraction",
    "validate_curator_state",
]
