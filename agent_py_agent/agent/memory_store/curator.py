# LLM: 队列只读按可提交、可学待首次审核、可补旧来源三档选择；重复证据共用原仓库，触发/真实batch及lease不改。
# LLM: 原策展只提交候选且正式内容仍需F4用户确认；入口空短核与文件短事务均消费原平台门，模型等待不持T，未结原对象不得失败清账。
# 模块用途: 运行真实输入/原pending/日终触发的按组策展，落候选、游标和失败事实，不凭待审候选新增运行或扩大正式写权限。
from __future__ import annotations

"""Gateway 正式后台主链使用的唯一 Memory Curator 服务。"""

# LLM: 所有触发、提取和提交沿同一 state/后端/校验器；原运输或物理退出未结必须保原异常和租约，不落普通失败或改用默认模型。
# 模块用途: 调度增量策展及整批提交，保留用户确认、分组游标和未结执行责任。
# 恢复和领取使用 committer 的同一规范临界区，模型只在解锁且获得租约后执行。

import inspect
import json
import logging
import os
import re
import time
import uuid
from collections.abc import Callable
from contextlib import closing, nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

from ..backends.bounded_call import BoundedCallExitUnconfirmedError, model_lease_scope
from ..backends.errors import ModelNotConfiguredError
from ..backends.provider_headers import provider_session_scope
from ..common.json_io import read_json_object_report
from ..common.log_redaction import redact_sensitive_text
from ..contracts.diagnostics import redact_diagnostic_text
from ..conversation.background_shutdown import (
    BackgroundAdmissionClosed,
    BackgroundCommitRefused,
    check_maintenance_admission,
    commit_transition_gate,
)
from ..conversation.learning_source import projection_is_learnable
from .candidate_models import (
    CandidateObservation,
    MemoryCandidate,
    host_promotion_mode,
    utc_now_iso,
)
from .candidates import (
    PROMOTION_BATCH_MAX_COUNT,
    CandidateService,
    CandidateStateChangedError,
    CandidateStoreCorruptError,
    CandidateTransitionError,
)
from .curator_backend import (
    CuratorModelAttempt,
    CuratorModelCallError,
    CuratorModelTimeoutError,
    CuratorRepairDeferred,
    attempt_shape_payload,
    extract_with_retries,
    extraction_budget_seconds,
    fit_batch_to_input_budget,
    last_model_attempts,
    shrink_batch_for_timeout,
)
from .curator_commit import (
    CuratorBatchCommit,
    CuratorBatchCommitError,
    CuratorBatchCommitter,
    CuratorCommitRecoveryError,
)
from .curator_due import (
    candidate_scan_cadence,
    interval_elapsed,
)
from .curator_due import (
    localized_now as _localized_now,
)
from .curator_due import (
    parse_time as _parse_time,
)
from .curator_formal import FORMAL_QUERY_MAX_CHARS, FormalMemorySource, FormalMemoryWindow
from .curator_inputs import (
    CuratorInputBatch,
    CuratorMessageSource,
    CuratorToolReferenceSource,
    _collect_messages,
    attach_candidate_anchors,
    collect_curator_inputs,
    curator_batch_scopes,
    split_message_load_errors,
)
from .curator_models import (
    CANDIDATE_SCAN_MAX_RETRY_ENTRIES,
    CURATOR_MODEL_NOT_CONFIGURED,
    CURATOR_REPLAY_BREAKER_FAILURE_COUNT,
    CURATOR_REPLAY_BREAKER_OPEN,
    CuratorExtraction,
    CuratorModelRouting,
    CuratorRunResult,
    MemoryCuratorConfig,
    MemoryCuratorState,
    curator_failure_retry_seconds,
    curator_replay_breaker_tripped,
    curator_replay_deterministic,
    validate_curator_state,
)
from .curator_routing import (
    CURATOR_DEFAULT_FALLBACK_CODES,
    CURATOR_MODEL_GROUP_MAX_COUNT,
    CURATOR_TRANSIENT_FALLBACK_FAILURE_COUNT,
    combined_run_result,
    group_breaker_history,
    group_cursor_view,
    route_batch,
    transient_fallback_code,
    transient_fallback_warning,
)
from .curator_run_log import (
    RUN_WARNING_MAX_CHARS,
    RUN_WARNINGS_MAX_COUNT,
    CuratorRunLog,
    CuratorRunRecord,
    project_cursor_payload,
)
from .curator_state import (
    CuratorLeaseLostError,
    CuratorLeaseRequest,
    CuratorStateCorruptError,
    CuratorSuccessCommit,
    MemoryCuratorStateStore,
    _sha256_file,
)
from .curator_validation import CuratorCursorAdvance, next_cursors, validate_extraction
from .daily import DailyMemoryEvent, DailyMemoryStore
from .learning_exclusions import sync_learning_exclusion_marks
from .lessons import _MAX_HOT_RULE_CHARS, _evidence_groups, _has_evidence

if TYPE_CHECKING:
    from .promotion import MemoryPromotionResult

_LOGGER = logging.getLogger(__name__)
_RUN_STATUSES = frozenset({"succeeded", "failed", "busy", "disabled", "not_due"})
_REASON_PRIORITY = (
    "pre_compact",
    "session_close",
    "reset",
    "task_complete",
    "admin",
    "daily_finalize",
    "turn_threshold",
    "interval",
    "migration",
)


# LLM: 只节流维护性终态冷归档，不改变到期判定、pending原因或真实run的提交路径；首拍执行，普通失败也沿原周期节流；未知执行不记完成。
# 函数用途: 判断本策展实例距上次已知终态归档尝试是否已满一个策展周期。
def _terminal_compaction_due(curator: object) -> bool:
    last = getattr(curator, "_terminal_compaction_at", None)
    eff = getattr(curator, "_effective_config", None)
    cfg = eff() if callable(eff) else getattr(curator, "config", None)
    interval = max(1, int(getattr(cfg, "interval_seconds", 1) or 1))
    return last is None or time.monotonic() - last >= interval


# LLM: 运行中优先复用租约开始时冻结的 live 配置，避免配置热更新在一次运行中途裂脑。
# 函数用途: 解析当前运行上下文应使用的 MemoryCuratorConfig 快照。
def _context_config(curator: object, context: object | None = None) -> MemoryCuratorConfig:
    if context is not None:
        route = getattr(context, "route", None)
        if isinstance(route, dict):
            frozen = route.get("_effective_config")
            if isinstance(frozen, MemoryCuratorConfig):
                return frozen
    eff = getattr(curator, "_effective_config", None)
    return eff() if callable(eff) else curator.config


# LLM: 维护失败必须保留具体领域错误码而不泄漏路径或敏感正文；用于 run_maintenance_if_due 诊断字段。
# 函数用途: 将维护步骤确定性异常映射为稳定错误码。
def _maintenance_error_code(exc: BaseException) -> str:
    from ..common.nofollow_fs import NoFollowPathError
    from ..user_space.owner_quota import (
        OwnerQuotaExceeded,
        OwnerQuotaLockContention,
        OwnerQuotaUnavailable,
    )
    from .jsonl import MemoryAuthorityCorruptError
    from .lessons import LessonHeatUnavailableError, LessonRoutingPendingError

    if isinstance(exc, NoFollowPathError):
        return "CURATOR_MAINTENANCE_SYMLINK_FORBIDDEN"
    if isinstance(exc, OwnerQuotaLockContention):
        return "CURATOR_MAINTENANCE_QUOTA_LOCK_CONTENTION"
    if isinstance(exc, OwnerQuotaExceeded):
        return "CURATOR_MAINTENANCE_QUOTA_EXCEEDED"
    if isinstance(exc, OwnerQuotaUnavailable):
        return "CURATOR_MAINTENANCE_QUOTA_UNAVAILABLE"
    if isinstance(exc, MemoryAuthorityCorruptError):
        return "CURATOR_MAINTENANCE_AUTHORITY_CORRUPT"
    if isinstance(exc, LessonHeatUnavailableError):
        return "CURATOR_MAINTENANCE_LESSON_HEAT_UNAVAILABLE"
    if isinstance(exc, LessonRoutingPendingError):
        return "CURATOR_MAINTENANCE_LESSON_ROUTING_PENDING"
    if isinstance(exc, CandidateStoreCorruptError):
        return "CURATOR_MAINTENANCE_CANDIDATES_CORRUPT"
    if isinstance(exc, OSError):
        return "CURATOR_MAINTENANCE_IO_ERROR"
    if isinstance(exc, (ValueError, TypeError, json.JSONDecodeError)):
        msg = str(exc or "").strip().split(":", 1)[0].strip()
        if msg and msg.isascii() and all(ch.isalnum() or ch == "_" for ch in msg):
            return msg[:64]
        return "CURATOR_MAINTENANCE_INVALID_STATE"
    return f"CURATOR_MAINTENANCE_{type(exc).__name__.upper()}"


# LLM: 输入权威损坏与供应商或 Schema 失败须分开分类；输入无法安全读取时始终阻止游标推进。
# 类用途: 表示 ConversationStore、audit 或正式记忆输入无法安全读取。
class CuratorInputError(RuntimeError):
    """保留原失败码，并单独携带无正文、无路径的输入诊断。"""

    def __init__(self, code: str, *, load_errors=()) -> None:
        super().__init__(code)
        self.input_diagnostic = {}
        if load_errors:
            first = load_errors[0]
            self.input_diagnostic = {
                "input_error_type": str(first.get("error_type") or "unknown")[:60],
                "input_context": str(first.get("context") or "unknown")[:64],
                "input_error_count": len(load_errors),
            }


# LLM: 服务实例的运行身份不可变，并出现在每份结果与审计中；模型切换必须显式可见，无需改变 Schema。
# 类用途: 保存 Curator 实际 provider、model、owner 与时区。
@dataclass(frozen=True)
class MemoryCuratorIdentity:
    provider: str = ""
    model: str = ""
    owner_id: str = ""
    timezone_name: str = ""


# LLM: 依赖集合明确策展无工具执行能力；只读输入、规范仓库和宿主verifier共用原权威，不装Skill发布器。
# there is no ToolRegistry, file tool, persona tool, remember tool, or Skill installer field.
# 类用途: 汇总 Curator 所需的只读输入、规范仓库和可选正式记忆投影。
@dataclass(frozen=True)
class MemoryCuratorDependencies:
    backend: object
    conversation_store: object
    audit_dir: Path
    state_store: MemoryCuratorStateStore
    daily_store: DailyMemoryStore
    candidate_service: CandidateService
    run_log: CuratorRunLog
    identity: MemoryCuratorIdentity = MemoryCuratorIdentity()
    formal_memory_source: FormalMemorySource | None = None
    tool_reference_source: CuratorToolReferenceSource | None = None
    # 与Promotion使用同一宿主账本核验器；缺失时工具引用失败关闭，不能在合并后才拒绝。
    tool_evidence_verifier: object | None = None
    promotion_callback: Callable[[str], object] | None = None
    # 成批晋升入口：收按原序去重的完整候选快照（每批至多PROMOTION_BATCH_MAX_COUNT条），返回逐项对应结果；
    # 注入后优先于逐条promotion_callback，未注入的旧调用方仍走逐条回调。
    promotion_batch_callback: Callable[
        [tuple[MemoryCandidate, ...]],
        tuple[MemoryPromotionResult, ...],
    ] | None = None
    # 升级自愈:每次持 lease 执行前自动应用 Memory v2 迁移(幂等),失败不阻断提炼。
    migration_service: object | None = None
    annotate_batch: Callable[[CuratorInputBatch, str, float], tuple[CuratorInputBatch, tuple[str, ...]]] | None = None
    # 记忆整理按会话的主代理模型走：组合根在“没指定整理档案”时注入，传入本批会话编号，返回各会话该用哪组模型；
    # 为 None（指定了档案、旧调用方、测试替身）时全批用 backend，与改动前一致。
    model_router: Callable[[tuple[str, ...]], CuratorModelRouting] | None = None
    # 学习排除名单读取：返回 (被排除的 channel_conversation_id 集合, 是否不可读)；不可读时
    # fail-closed——本轮不收集会话消息、不做补晋升，修复后从原游标重放。None 表示不启用排除。
    learning_exclusions: Callable[[], tuple[frozenset[str], bool]] | None = None
    # 名单修订号读取：提交前记录「判定基于哪一版名单」并进入运行警告；None 或读取失败按 0。
    learning_exclusions_revision: Callable[[], int] | None = None
    # 动态配置读取器：按运行期热更新后的 AgentConfig 读取维护周期与 lesson 归档天数。
    config_provider: Callable[[], object] | None = None
    # 可选人格仓库：供 USER.md 周期性做梦整合与 thread prefix 失效使用；未注入时由运行期按 owner_home 解析。
    persona: object | None = None
    # 可选 Daily 经历检索投影（daily_index.DailyEventIndex）：提交放锁后写入本轮 Daily 经历，维护节拍有界对账；
    # None（旧调用方、测试替身、无本地检索库）时不写投影，Daily 权威照常提交。
    daily_index: object | None = None
    provider_ready: Callable[[datetime | None], bool] | None = None


# LLM: 运行上下文把已领取的租约与运行前游标快照绑定，避免辅助函数误用后续可变状态。
# 类用途: 保存一次 Curator lease 运行的宿主身份和旧状态。
@dataclass(frozen=True)
class _RunContext:
    reason: str
    run_id: str
    lease_id: str
    started_at: str
    expires_at: str
    state_before: MemoryCuratorState
    recovery: dict[str, object]
    # 本次运行实际用的那组模型（provider/model/backend/会话/是否带审计/剩余组数/补跑失败码），由 _execute 填写，
    # 成功与失败记账都从这里取；没有路由时为空，记账回到服务实例的 provider/model。
    route: dict[str, object] = field(default_factory=dict)


# LLM: 锁前输入仅是可丢弃快照；取得租约后重核游标、配置与排除名单，不能把快照当运行权威。
# 类用途: 携带到期检查已经读到的批次，避免同一次运行重复扫描会话和审计。
@dataclass(frozen=True)
class _PrecollectedBatch:
    batch: CuratorInputBatch
    state: MemoryCuratorState
    config_revision: str
    exclusions: frozenset[str]
    exclusions_revision: int


_CONFIG_PROVIDER_ATTR_MAP: tuple[tuple[str, str], ...] = (
    ("memory_curator_enabled", "enabled"),
    ("memory_curator_model_profile", "model_profile"),
    ("memory_curator_interval_seconds", "interval_seconds"),
    ("memory_curator_turn_threshold", "turn_threshold"),
    ("memory_curator_max_input_chars", "max_input_chars"),
    ("memory_curator_timeout_seconds", "timeout_seconds"),
    ("memory_curator_daily_finalize_hour", "daily_finalize_hour"),
    ("memory_curator_auto_promotion_policy", "auto_promotion_policy"),
    ("memory_lesson_min_occurrences", "lesson_min_occurrences"),
    ("memory_hot_min_occurrences", "hot_min_occurrences"),
    ("memory_curator_task_file_evidence_max_chars", "task_file_evidence_max_chars"),
    ("memory_curator_cross_thread_dedupe_window_seconds", "cross_thread_dedupe_window_seconds"),
    ("retention_scan_slice_entries", "retention_scan_slice_entries"),
    ("retention_scan_slice_bytes", "retention_scan_slice_bytes"),
    ("retention_scan_slice_ms", "retention_scan_slice_ms"),
    ("memory_lesson_archive_days", "lesson_archive_days"),
    ("user_profile_dream_entry_threshold", "user_profile_dream_entry_threshold"),
    ("user_profile_dream_token_threshold", "user_profile_dream_token_threshold"),
)


# LLM: 触发/调度/失败结果与执行链分离:Lifecycle 只做持久化触发、lease 获取与结果构造,
# 不直接读写 Daily/Candidate。
# 类用途: 提供 Curator 触发登记、到期调度与失败结果构造。
class _CuratorLifecycleMixin:
    # LLM: 触发只持久化原因；compact、任务与通道入口不在此同步调用模型或写入日报及长期记忆。
    # 函数用途: 幂等登记一次统一后台策展请求。
    def request(self, reason: str) -> dict[str, object]:
        state = self.state_store.request(reason)
        return {
            "requested": True,
            "reason": reason,
            "pending_reasons": list(state.pending_reasons),
            "requested_at": state.pending_requested_at,
        }

    # LLM: 到期运行只依据配置、租约和真实输入/日终；待确认候选不单独触发空run，普通维护遇前台延后，pre_compact仍守原屏障。
    # 函数用途: 按原pending、输入和时间事实调度到期批次，不以候选来源资格替代当前工作或用户确认。
    # 函数用途: 在原请求仍开放时调度策展；轮次采集只做一次，租约内复核后复用。
    def _effective_config(self) -> MemoryCuratorConfig:
        base = self.config
        provider = getattr(self, "config_provider", None)
        if not callable(provider):
            return base
        try:
            raw = provider()
        except Exception:
            _LOGGER.warning("curator config_provider failed; using startup config")
            return base
        if raw is None:
            return base
        if isinstance(raw, MemoryCuratorConfig):
            return raw
        parsed = MemoryCuratorConfig.from_agent_config(raw)
        init_config = getattr(self, "_init_config", base)
        init_provider_cfg = getattr(self, "_init_provider_config", None)
        pinned_fields = getattr(self, "_pinned_init_fields", frozenset())
        updates: dict[str, object] = {}
        for src_attr, dst_attr in _CONFIG_PROVIDER_ATTR_MAP:
            if not hasattr(raw, src_attr):
                continue
            if getattr(base, dst_attr) != getattr(init_config, dst_attr):
                continue
            if dst_attr in pinned_fields and (
                init_provider_cfg is None
                or getattr(parsed, dst_attr) == getattr(init_provider_cfg, dst_attr)
            ):
                continue
            val = getattr(parsed, dst_attr)
            if val != getattr(base, dst_attr):
                updates[dst_attr] = val
        return replace(base, **updates) if updates else base

    def _maintenance_owner_home(self) -> Path | None:
        cand_path = getattr(getattr(self, "candidate_service", None), "path", None)
        if isinstance(cand_path, Path):
            return cand_path.parent.parent if cand_path.parent.name == "memory" else cand_path.parent
        return None

    # LLM: 不依赖模型配置或 turn_threshold 的纯本地周期维护（lesson 归档、长期访问刷盘、终态候选冷归档）；
    #   严禁读取或消费 SkillLearning FIFO 请求，且 HOT 置顶读取失败时 fail-closed 不跳过置顶做归档。
    # 函数用途: 按 live 配置与 owner 策略执行一次无模型维护节拍。
    def run_maintenance_if_due(self, *, now: datetime | None = None) -> dict[str, object]:
        from ..backends.request_scope import foreground_model_active
        from ..user_space.managed_owner_generation import require_managed_owner_generation
        from ..user_space.owner_policy import effective_memory_enabled

        require_managed_owner_generation("request_admission")
        live_cfg = self._effective_config()
        if not live_cfg.enabled:
            return {
                "status": "disabled",
                "reason": "disabled",
                "lessons_maintained": False,
                "candidates_compacted": False,
                "access_flushed": False,
                "archive_days": live_cfg.lesson_archive_days,
                "lesson_report": {},
            }
        owner_home = self._maintenance_owner_home()
        if owner_home is not None:
            policy_path = owner_home / "memory_policy.json"
            if policy_path.is_symlink() or policy_path.exists():
                policy_report = read_json_object_report(
                    policy_path, context="curator.memory_policy"
                )
                if policy_report.load_error is not None:
                    return {
                        "status": "blocked",
                        "reason": "memory_policy_unreadable",
                        "lessons_maintained": False,
                        "candidates_compacted": False,
                        "access_flushed": False,
                        "archive_days": live_cfg.lesson_archive_days,
                        "lesson_report": {},
                    }
                if not effective_memory_enabled(policy_report.payload):
                    return {
                        "status": "disabled",
                        "reason": "memory_policy_disabled",
                        "lessons_maintained": False,
                        "candidates_compacted": False,
                        "access_flushed": False,
                        "archive_days": live_cfg.lesson_archive_days,
                        "lesson_report": {},
                    }
                if policy_report.payload.get("memory_curator_enabled") is False:
                    return {
                        "status": "disabled",
                        "reason": "memory_curator_disabled",
                        "lessons_maintained": False,
                        "candidates_compacted": False,
                        "access_flushed": False,
                        "archive_days": live_cfg.lesson_archive_days,
                        "lesson_report": {},
                    }
        if self.backend is not None and foreground_model_active(self.backend):
            return {
                "status": "busy",
                "reason": "foreground_model_active",
                "lessons_maintained": False,
                "candidates_compacted": False,
                "access_flushed": False,
                "archive_days": live_cfg.lesson_archive_days,
                "lesson_report": {},
            }
        current = _localized_now(now, self.timezone_name)
        interval = max(1, int(live_cfg.interval_seconds or 1))
        mono_now = time.monotonic()
        last_mono = getattr(self, "_maintenance_at", None)
        last_now_ts = getattr(self, "_maintenance_now_ts", None)
        import sqlite3

        from ..owner_wake_discovery import (
            _memory_read_index_pending,
            clear_memory_read_index_blocked,
            note_memory_read_index_blocked,
        )

        read_index_pending = owner_home is not None and _memory_read_index_pending(owner_home)
        if now is not None:
            now_ts = current.timestamp()
            if (
                not read_index_pending
                and last_now_ts is not None
                and 0.0 <= (now_ts - last_now_ts) < interval
            ):
                return {
                    "status": "not_due",
                    "reason": "interval",
                    "lessons_maintained": False,
                    "candidates_compacted": False,
                    "access_flushed": False,
                    "archive_days": live_cfg.lesson_archive_days,
                    "lesson_report": {},
                }
        elif (
            not read_index_pending
            and last_mono is not None
            and (mono_now - last_mono) < interval
        ):
            return {
                "status": "not_due",
                "reason": "interval",
                "lessons_maintained": False,
                "candidates_compacted": False,
                "access_flushed": False,
                "archive_days": live_cfg.lesson_archive_days,
                "lesson_report": {},
            }

        partial = False
        lessons_maintained = False
        candidates_compacted = False
        access_flushed = False
        dream_consolidated = False
        daily_index_maintained = False
        lesson_report: dict[str, object] = {}
        dream_report: dict[str, object] = {}
        daily_index_report: dict[str, object] = {}
        step_errors: dict[str, str] = {}
        lessons = getattr(self.formal_memory_source, "lessons", None)
        hot = getattr(self.formal_memory_source, "hot", None)
        long_term = getattr(self.formal_memory_source, "long_term", None)
        maintain_fn = getattr(lessons, "maintain", None)

        from ..common.nofollow_fs import NoFollowPathError
        from ..user_space.owner_quota import OwnerQuotaExceeded, OwnerQuotaUnavailable
        from ._jsonl_indexing import _NATIVE_MEMORY_ERRORS
        from .jsonl import MemoryAuthorityCorruptError
        from .lessons import LessonHeatUnavailableError, LessonRoutingPendingError
        from .promotion import _UNCERTAIN_PROMOTION_ERRORS

        uncertain_errors = (
            *_UNCERTAIN_PROMOTION_ERRORS,


            BoundedCallExitUnconfirmedError,
            CuratorLeaseLostError,
        )
        deterministic_errors = (
            OSError,
            NoFollowPathError,
            OwnerQuotaExceeded,
            OwnerQuotaUnavailable,
            MemoryAuthorityCorruptError,
            LessonHeatUnavailableError,
            LessonRoutingPendingError,
            CandidateStoreCorruptError,
            CandidateTransitionError,
            CandidateStateChangedError,
            ValueError,
            TypeError,
            json.JSONDecodeError,
        )

        try:
            self.committer.reconcile_transaction_backlog(now=current.astimezone(timezone.utc))
        except (OSError, ValueError, CuratorCommitRecoveryError) as exc:
            partial = True
            step_errors["transaction_recovery"] = _maintenance_error_code(exc)
            _LOGGER.warning(
                "CURATOR_TRANSACTION_MAINTENANCE_FAILED error_type=%s "
                "effect_outcome=partial_or_not_started "
                "next_action=inspect the recovery cursor and retry maintenance", type(exc).__name__,
            )

        def _load_hot_pins() -> tuple[tuple[str, ...], bool]:
            if hot is None:
                return (), False
            hot_path = getattr(hot, "path", None)
            if hot_path is not None:
                try:
                    if Path(hot_path).is_symlink():
                        return (), False
                except OSError:
                    return (), False
            try:
                records = hot.list()
            except uncertain_errors:
                raise
            except Exception:
                return (), False
            pins: list[str] = []
            for rec in records:
                lid = str(getattr(rec, "lesson_id", "") or "").strip()
                if lid:
                    pins.append(lid)
                lref = str(getattr(rec, "lesson_ref", "") or "").strip()
                if lref:
                    pins.append(lref)
            return tuple(dict.fromkeys(pins)), True

        if callable(maintain_fn):
            try:
                raw_report = maintain_fn(
                    now=current,
                    archive_days=live_cfg.lesson_archive_days,
                    batch_count=live_cfg.retention_scan_slice_entries,
                    batch_bytes=live_cfg.retention_scan_slice_bytes,
                    batch_ms=live_cfg.retention_scan_slice_ms,
                    pin_loader=_load_hot_pins,
                )
            except uncertain_errors:
                raise
            except deterministic_errors as exc:
                partial = True
                step_errors["lessons"] = _maintenance_error_code(exc)
            else:
                lessons_maintained = True
                if isinstance(raw_report, dict):
                    lesson_report = raw_report
                    cov = raw_report.get("coverage")
                    cov_partial = cov == "partial" or (
                        isinstance(cov, dict)
                        and cov.get("status") not in (None, "complete")
                    )
                    if (
                        cov_partial
                        or raw_report.get("status") == "partial"
                        or raw_report.get("pins_complete") is False
                        or bool(raw_report.get("incomplete"))
                    ):
                        partial = True
        rebuild_fn = getattr(long_term, "rebuild_read_index", None)
        if callable(rebuild_fn):
            slice_entries = max(
                1,
                min(
                    1000,
                    int(live_cfg.retention_scan_slice_entries or 1000),
                ),
            )
            try:
                coverage = rebuild_fn(batch_size=slice_entries)
            except (*uncertain_errors, *_NATIVE_MEMORY_ERRORS):
                raise
            except Exception as exc:
                partial = True
                step_errors["read_index"] = _maintenance_error_code(exc)
                if owner_home is not None and not isinstance(exc, sqlite3.OperationalError):
                    note_memory_read_index_blocked(owner_home, interval)
            else:
                if owner_home is not None:
                    clear_memory_read_index_blocked(owner_home)
                if isinstance(coverage, dict) and coverage.get("status") not in {
                    "complete",
                    "unmigrated",
                }:
                    partial = True
        flush_fn = getattr(long_term, "flush_access_events", None)
        if callable(flush_fn):
            try:
                flush_fn()
            except uncertain_errors:
                raise
            except deterministic_errors as exc:
                partial = True
                step_errors["access_flush"] = _maintenance_error_code(exc)
            else:
                access_flushed = True
        check_maintenance_admission()
        if _terminal_compaction_due(self):
            try:
                self.candidate_service.compact_terminal_candidates(now=current)
            except BackgroundAdmissionClosed:
                raise
            except uncertain_errors:
                raise
            except deterministic_errors as exc:
                partial = True
                step_errors["candidate_compaction"] = _maintenance_error_code(exc)
            else:
                self._terminal_compaction_at = time.monotonic()
                candidates_compacted = True
        # Daily 经历检索投影对账：每轮最多核对一页投影行、补建几个日期分片；读不出的分片不删，失败只记本步错误。
        maintain_daily_index = getattr(getattr(self, "daily_index", None), "maintain", None)
        if callable(maintain_daily_index):
            try:
                daily_index_report = maintain_daily_index()
            except uncertain_errors:
                raise
            except (*deterministic_errors, sqlite3.Error) as exc:
                partial = True
                step_errors["daily_index"] = _maintenance_error_code(exc)
            else:
                daily_index_maintained = True

        dream_home = owner_home or getattr(self.persona, "owner_home", None)
        if dream_home is not None:
            from ..capability.persona_repository import (
                PersonaRepository,
                PersonaRepositoryError,
            )
            from .user_profile_dream import run_user_profile_dream_if_due

            live_agent_cfg = None
            if callable(self.config_provider):
                try:
                    live_agent_cfg = self.config_provider()
                except Exception:
                    live_agent_cfg = None
            dream_persona = self.persona if isinstance(self.persona, PersonaRepository) else None
            try:
                dream_report = run_user_profile_dream_if_due(
                    owner_home=Path(dream_home),
                    persona_repository=dream_persona,
                    long_term_store=long_term,
                    conversation_store=self.conversation_store,
                    backend=self.backend,
                    config=live_agent_cfg if live_agent_cfg is not None else live_cfg,
                    entry_threshold=live_cfg.user_profile_dream_entry_threshold,
                    token_threshold=live_cfg.user_profile_dream_token_threshold,
                    cooldown_seconds=live_cfg.interval_seconds,
                    now=current,
                )
            except uncertain_errors:
                raise
            except (*deterministic_errors, PersonaRepositoryError, RuntimeError) as exc:
                partial = True
                step_errors["user_profile_dream"] = _maintenance_error_code(exc)
            else:
                if dream_report.get("status") == "consolidated":
                    dream_consolidated = True

        if not partial and not step_errors:
            self._maintenance_at = time.monotonic()
            if now is not None or getattr(self, "_maintenance_now_ts", None) is None:
                self._maintenance_now_ts = current.timestamp()

        any_progress = (lessons_maintained or access_flushed or candidates_compacted or dream_consolidated
                        or daily_index_maintained)
        if step_errors and not any_progress:
            status = "failed"
        elif partial or step_errors:
            status = "partial"
        else:
            status = "succeeded"
        reason = next(iter(step_errors.values())) if step_errors else "maintenance"
        return {
            "status": status,
            "reason": reason,
            "lessons_maintained": lessons_maintained,
            "candidates_compacted": candidates_compacted,
            "access_flushed": access_flushed,
            "archive_days": live_cfg.lesson_archive_days,
            "lesson_report": lesson_report,
            **({"user_profile_dream": dream_report} if dream_report else {}),
            **({"daily_index": daily_index_report} if daily_index_report else {}),
            **({"errors": step_errors} if step_errors else {}),
        }

    def claim_compact_checkpoint(self, thread, *, state=None, max_rows=None, budget=None):
        """按已发布 head 对账，旧检查点只推进观察代次。"""
        from ..conversation.compact_checkpoint import (
            compact_consumption_id,
            iter_committed_compact_checkpoints,
        )

        storage = getattr(self.conversation_store, "storage", None)
        root = getattr(storage, "compact_root", None)
        indexed = self.state_store.runtime_repository is not None
        current = state if indexed or state is not None else self.state_store.load()
        if root is None or not self._effective_config().enabled:
            return current
        entry = self.state_store.compact_cursor(thread.thread_id, state=current)
        through = entry.get("through", 0)
        if thread.compact_generation <= through:
            return current
        reading = thread
        head = entry.get("head", thread.compact_generation)
        if entry.get("next_id"):
            reading = replace(thread, compact_checkpoint_id=entry["next_id"], compact_generation=entry["next_generation"])
        agent = SimpleNamespace(home_paths=SimpleNamespace(owner_compact_dir=root))
        progress = {"through": head}
        pending_id = entry.get("pending_id", "")
        last_id = entry.get("last_id", "")
        limit = max(1, max_rows or self._effective_config().batch_message_limit)
        with closing(iter_committed_compact_checkpoints(agent, reading, hydrate=False)) as rows:
            for index, row in enumerate(rows):
                generation = row["generation"]
                if generation <= through:
                    break
                ids = row.get("pending_consumption_ids", [])
                if ids and ids != [compact_consumption_id(row)]:
                    raise OSError("invalid compact consumption IDs")
                if ids and not pending_id:
                    pending_id = ids[0]
                if budget is not None:
                    budget.charge(entries=1)
                if (index + 1 >= limit or budget is not None and budget.exhausted()) and generation - 1 > through:
                    progress = {"through": through, "head": head, "next_generation": generation - 1,
                                "next_id": row["previous_checkpoint_id"], "pending_id": pending_id, "last_id": last_id}
                    break
        complete = "next_id" not in progress
        if complete:
            progress["last_id"] = pending_id or last_id
        return self.state_store.claim_compact_work(
            thread.thread_id, entry, progress, wake=complete and bool(pending_id) and pending_id != last_id,
        )

    def _reconcile_compact_work(self, state, config):
        from .curator_due import compact_thread_stamp
        from .curator_inputs import compact_thread_scan
        from .retention_scan_budget import RetentionScanBudget

        storage = getattr(self.conversation_store, "storage", None)
        root = getattr(storage, "compact_root", None)
        if root is None or not (root / "archive").is_dir():
            return state
        stamp = compact_thread_stamp(storage.threads_dir)
        if not stamp or stamp == state.compact_scan_stamp:
            return state
        budget = RetentionScanBudget.default(config)

        def observe(thread):
            nonlocal state
            if not thread.compact_checkpoint_id:
                return True
            already = self.state_store.compact_cursor(thread.thread_id, state=state).get("through", 0)
            if already >= thread.compact_generation:
                return True
            if budget.exhausted():
                return False
            try:
                state = self.claim_compact_checkpoint(thread, state=state, budget=budget) or state
            except (OSError, ValueError) as exc:
                _LOGGER.warning("CURATOR_COMPACT_RECONCILE_DEFERRED error_type=%s", type(exc).__name__)
                return False
            cursor = self.state_store.compact_cursor(thread.thread_id, state=state)
            return cursor.get("through", 0) >= thread.compact_generation

        complete = compact_thread_scan(self.conversation_store, budget, observe)
        if complete and stamp == compact_thread_stamp(storage.threads_dir):
            state = self.state_store.record_compact_scan(stamp, expected=state.compact_scan_stamp)
        return self.state_store.include_compact_wake(state)

    def run_if_due(self, *, now: datetime | None = None) -> CuratorRunResult:

        from ..user_space.managed_owner_generation import require_managed_owner_generation

        require_managed_owner_generation("request_admission")
        live_cfg = self._effective_config()
        if not live_cfg.enabled:
            return self._result(status="disabled", reason="interval")
        if self.dependencies.provider_ready and not self.dependencies.provider_ready(now):
            return self._result(status="not_due", reason="interval")
        try:
            state = self.state_store.load()
            state = self.state_store.migrate_compact_cursors(state, limit=live_cfg.batch_message_limit)
        except CuratorStateCorruptError as exc:
            return self._corrupt_failure("interval", exc)
        current = _localized_now(now, self.timezone_name)
        state = self._reconcile_compact_work(state, live_cfg)
        pending = _pending_reason(state.pending_reasons)
        from ..backends.request_scope import foreground_model_active

        if pending != "pre_compact" and foreground_model_active(self.backend):
            return self._result(status="busy", reason=pending or "interval")
        # 维护只冷归档已冷却终态详情；pending/approved、人格和正式长期记忆均不参与。
        # archive-first及原quota→candidate顺序由唯一候选仓库负责，失败不得伪装成not_due。
        # 普通失败不改归档文件，只记维护欠账并节流；健康策展继续，未知执行仍原样上抛。
        check_maintenance_admission()
        if _terminal_compaction_due(self):
            try:
                self.candidate_service.compact_terminal_candidates(now=current)
            except BackgroundAdmissionClosed:
                raise
            except BoundedCallExitUnconfirmedError:
                raise
            except Exception as exc:
                from .promotion import _UNCERTAIN_PROMOTION_ERRORS
                if isinstance(exc, (*_UNCERTAIN_PROMOTION_ERRORS, CuratorLeaseLostError)):
                    raise
                self._terminal_compaction_warning = (f"CURATOR_CANDIDATE_ARCHIVE_FAILED:{type(exc).__name__}",)
                _LOGGER.warning("memory_curator_archive_skipped:%s", self._terminal_compaction_warning[0])
            else:
                self._terminal_compaction_warning = ()
            self._terminal_compaction_at = time.monotonic()

        def finish(result):
            warnings = getattr(self, "_terminal_compaction_warning", ())
            return replace(result, warnings=tuple(dict.fromkeys((*result.warnings, *warnings)))) if warnings else result

        check_maintenance_admission()
        try:
            self.run_maintenance_if_due(now=current)
        except BackgroundAdmissionClosed:
            raise
        except Exception as exc:
            from .promotion import _UNCERTAIN_PROMOTION_ERRORS

            if isinstance(
                exc,
                (
                    *_UNCERTAIN_PROMOTION_ERRORS,


                    BoundedCallExitUnconfirmedError,
                    CuratorLeaseLostError,
                ),
            ):
                raise
            _LOGGER.warning(
                "memory_curator_maintenance_skipped:%s",
                _maintenance_error_code(exc),
            )
        check_maintenance_admission()
        from .curator_due import daily_finalize_date, unresolved_local_range

        daily_due = bool(daily_finalize_date(
            state, current, live_cfg.daily_finalize_hour, window_seconds=live_cfg.interval_seconds,
        ))
        retry_range = unresolved_local_range(state, current)
        if (retry_range is not None and getattr(self, "_last_due_work", "") != "date_replay"
                and not foreground_model_active(self.backend)):
            self._last_due_work = "date_replay"
            return finish(self.run(reason="interval", now=current, scheduled=True, date_replay=retry_range))
        # 原两种工作每拍只领一项；日终失败也让下一拍的待办获得机会，不抢当前前台学习。
        # 任何待办都与日终轮流领拍，持续到来的待办不能把当天收尾挤出时间窗；日终同样守失败退避，退避中的那一拍不占轮次。
        if (daily_due and not foreground_model_active(self.backend)
                and (not pending or getattr(self, "_last_due_work", "") != "daily_finalize")):
            result = self._run_pending_when_due(state, "daily_finalize", current, effective_config=live_cfg)
            if result.status != "not_due":
                self._last_due_work = "daily_finalize"
            return finish(result)
        if pending:
            self._last_due_work = pending
            return finish(self._run_pending_when_due(
                state, pending, current, effective_config=live_cfg
            ))
        from .curator_due import candidate_scan_deadline, candidate_source_present
        scan_deadline = candidate_scan_deadline(state, live_cfg.interval_seconds,
            source_present=not state.candidate_scan_cursor and candidate_source_present(self.candidate_service.path)
        ) if self._promotion_backlog_enabled(effective_config=live_cfg) else None
        if scan_deadline is not None and current.timestamp() >= scan_deadline:
            return finish(self._resume_candidate_promotions(current, effective_config=live_cfg))
        # due 判定也遵守学习排除名单：名单不可读时按 fail-closed 不收集任何消息（不会因名单
        # 会话的旧消息误触发一次运行）；快照进入 _execute 后复核再复用。不可读的诊断要随
        # not_due 一起返回，不能显示成没有原因的普通 not_due（mc4-3106）。
        excluded_ids, exclusion_warnings = self._learning_exclusions_for_run()
        if excluded_ids is None:
            return finish(self._result(
                status="not_due", reason="interval", warnings=exclusion_warnings
            ))
        config_revision = live_cfg.revision()
        exclusions_revision = self._read_exclusions_revision()
        state = _first_enable_state(state, current, live_cfg.interval_seconds)
        interval_due_elapsed = interval_elapsed(state, current, live_cfg.interval_seconds)
        batch = self._collect(
            state,
            include_formal=False,
            include_audit=interval_due_elapsed,
            excluded_conversation_ids=excluded_ids,
            effective_config=live_cfg,
        )
        if not interval_due_elapsed and (batch.load_errors or batch.user_turns() >= live_cfg.turn_threshold):
            batch = self._collect(
                state,
                include_formal=False,
                include_audit=True,
                excluded_conversation_ids=excluded_ids,
                effective_config=live_cfg,
            )
        precollected = _PrecollectedBatch(batch, state, config_revision, excluded_ids, exclusions_revision)
        if batch.load_errors:
            return finish(self.run(reason="interval", now=current, precollected_batch=precollected, scheduled=True))
        if batch.message_scan_partial and not _has_committable_input(batch):
            return finish(self._result(status="busy", reason="interval", warnings=_message_scan_warnings(batch)))
        if batch.user_turns() >= live_cfg.turn_threshold:
            self._last_due_work = "turn_threshold"
            return finish(self.run(reason="turn_threshold", now=current, precollected_batch=precollected, scheduled=True))
        if _interval_due(batch, state, current, live_cfg.interval_seconds) or (
                state.first_enable_after and not state.last_success_at and _has_committable_input(batch)):
            self._last_due_work = "interval"
            return finish(self.run(reason="interval", now=current, precollected_batch=precollected, scheduled=True))
        if retry_range is not None:
            return finish(self.run(reason="interval", now=current, scheduled=True, date_replay=retry_range))
        return finish(self._result(status="busy" if batch.message_scan_partial else "not_due", reason="interval",
                            warnings=_message_scan_warnings(batch) if batch.message_scan_partial else ()))

    def _resume_candidate_promotions(
        self,
        current,
        *,
        effective_config: MemoryCuratorConfig | None = None,
    ):
        """原维护节拍的纯晋升续办：不收集输入、不调用提取模型、不推进日报或消息游标。"""
        from .curator_lease import (
            curator_lease_heartbeat,
            curator_lease_interruption_guard,
            release_curator_lease,
        )
        live_cfg = effective_config or self._effective_config()
        acquired = self.committer.recover_and_acquire(CuratorLeaseRequest(
            "interval", live_cfg.revision(), _lease_seconds(live_cfg), current, purpose="candidate_scan"))
        if acquired is None:
            return self._result(status="busy", reason="interval")
        context = _run_context("interval", *acquired)
        context.route["_effective_config"] = live_cfg
        with curator_lease_interruption_guard(self.state_store, context.lease_id):
            try:
                with curator_lease_heartbeat(self.state_store, context.lease_id, _lease_seconds(live_cfg)):
                    read_warnings = []
                    _, warnings, receipts = self._run_promotion_page(
                        context, live_cfg, read_warnings=read_warnings,
                    )
                release_curator_lease(self.state_store, context.lease_id)
                from .curator_promotion_receipts import promotion_counts
                return CuratorRunResult(run_id=context.run_id, status="succeeded", reason="interval",
                    provider="", model="", warnings=tuple(dict.fromkeys((*read_warnings, *warnings))), promotion_results=receipts, **promotion_counts(receipts))
            except BoundedCallExitUnconfirmedError:
                raise
            except Exception as exc:
                return self._commit_failure(context, exc)

    # LLM: 冷却只约束已持久化的失败待办请求；限制供应商重试但不删触发原因、不跳过输入。退避时长与 owner_wake_discovery 共用
    # curator_failure_retry_seconds：普通失败沿维护周期（30–300 秒），CURATOR_MODEL_NOT_CONFIGURED 等一小时，
    # 两处必须同源，否则发现层会在 curator 仍退避时反复重建 owner 实例（2026-09-26 真机）。
    # 函数用途: 判断 pending reason 现在执行还是等待失败退避；没配模型的 owner 每小时最多试一次。
    def _run_pending_when_due(
        self,
        state: MemoryCuratorState,
        pending: str,
        current: datetime,
        *,
        effective_config: MemoryCuratorConfig | None = None,
    ) -> CuratorRunResult:
        live_cfg = effective_config or self._effective_config()
        last_failure = _parse_time(state.last_failure_at)
        retry_after = curator_failure_retry_seconds(
            state.last_failure_code,
            max(30, min(300, live_cfg.interval_seconds)),
            consecutive_failures=max(0, int(getattr(state, "consecutive_failures", 0) or 0)),
        )
        from .curator_due import range_failure_backoff

        if (
            state.last_failure_code
            and last_failure is not None
            and (current - last_failure).total_seconds() < retry_after
            and not range_failure_backoff(state)
        ):
            return self._result(status="not_due", reason=pending)
        return self.run(reason=pending, now=current, scheduled=True)

    # LLM: 提交后报告失败沿route冻结的已提交游标记账；提交前仍保原游标。执行未知先原样透传，不写失败账。
    # 函数用途: 记录普通失败但不倒退已经成功的游标，保证后续增量审计和恢复不断链。
    # LLM: 仅文件短操作持原T/P3/P5再业务锁；未结typed原样越过best-effort，不写失败账或补默认模型，main F4确认/分组/原pending保持。
    # 函数用途: 在当前原执行权可核实的短窗口内更新既有策展文件，不把未知当普通失败。
    def _commit_failure(
        self,
        context: _RunContext,
        exc: BaseException,
    ) -> CuratorRunResult:
        if isinstance(exc, BoundedCallExitUnconfirmedError):
            raise exc
        committed_cursor = context.route.get("committed_cursor")
        if committed_cursor is not None:
            context = replace(context, state_before=replace(
                context.state_before,
                per_thread_cursors=dict(committed_cursor["per_thread_cursors"]),
                last_processed_audit_event_id=committed_cursor["last_audit_event_id"],
            ))
        failure_code = _failure_code(exc)
        finished_at = utc_now_iso()
        state_code, breaker_warnings = _replay_breaker(self.run_log, context, failure_code)
        provider = str(context.route.get("provider", self.provider_name))
        model = str(context.route.get("model", self.model_name))
        try:
            self.run_log.append(
                _failed_run_record(
                    context,
                    provider=provider,
                    model=model,
                    finished_at=finished_at,
                    failure_code=failure_code,
                    failure_diagnostic=_failure_diagnostic(exc),
                    # 缩批/重试的形状来自本线程最后一次 extract_with_retries;失败时它是唯一能
                    # 说明"空批失败还是大批量超时"的证据,所以必须在失败审计里落盘。
                    # 路由警告（默认模型来源、档案退回原因）也进失败记录，总数给失败诊断留一个位置。
                    attempt_warnings=(*breaker_warnings, *context.route.get("warnings", ()), *context.route.get("failure_warnings", ()),
                                      *_attempt_shape_warnings(last_model_attempts()))[: RUN_WARNINGS_MAX_COUNT - 1],
                ),
                **({"relevant_thread_ids": tuple(context.route["batch_thread_ids"])}
                   if context.route.get("batch_thread_ids") else {}),
            )
        except BoundedCallExitUnconfirmedError:
            raise
        except Exception:
            failure_code = state_code = "CURATOR_RUN_AUDIT_FAILED"
        try:
            live_cfg = _context_config(self, context)
            range_work = context.route.get("date_range")
            previous = context.route.get("date_replay")
            detach = (range_work is not None and previous is None and committed_cursor is None
                      and state_code == CURATOR_REPLAY_BREAKER_OPEN
                      and len(context.state_before.pending_local_dates) < live_cfg.batch_message_limit)
            work = range_work if detach else previous or context.route.get("finalize_work")
            date_fields = {}
            if work is not None and committed_cursor is None:
                count = int(work["failure_count"]) + 1
                retry_seconds = curator_failure_retry_seconds(
                    state_code, max(30, min(300, live_cfg.interval_seconds)), consecutive_failures=count,
                )
                retry_at = (_parse_time(finished_at) + timedelta(seconds=retry_seconds)).isoformat()
                date_fields = {"date_work": {**work, "failure_type": state_code, "failed_at": finished_at,
                                              "failure_count": count, "retry_at": retry_at},
                               "previous_date_work": None if detach else work, "detach_range": detach}
            self.state_store.commit_failure(
                lease_id=context.lease_id, failure_code=state_code, now=finished_at, **date_fields,
            )
            from ..settings.curator_profile import record_auxiliary_profile_failure
            profile_to_cool = str(context.route.get("group_key") or getattr(live_cfg, "model_profile", "") or "").strip()
            # Resolved routes own their precise cooldown. Never poison every owner's "selected" alias.
            if profile_to_cool and not context.route.get("availability_key"):
                record_auxiliary_profile_failure(profile_to_cool, failure_code)
        except CuratorStateCorruptError as exc:
            # 失败落账阶段发现 state 损坏: 同样隔离留证, 不推进任何事实。
            return self._corrupt_failure(context.reason, exc)
        except CuratorLeaseLostError:
            pass
        return CuratorRunResult(
            run_id=context.run_id,
            status="failed",
            reason=context.reason,
            provider=provider,
            model=model,
            failure_code=failure_code,
        )

    # LLM: 损坏 state 的失败路径与普通失败分离: 独立错误码 CURATOR_STATE_CORRUPT(不伪装
    # CURATOR_SCHEMA_INVALID), 原子 quarantine 原文件留不可变副本, run_log 落幂等审计。
    # 哨兵存在后不再重复隔离; quarantine/哨兵写失败转 CURATOR_STATE_QUARANTINE_FAILED
    # 保持可观测, 每 tick 单次尝试, 绝不循环重试或伪造自愈成功。
    # 函数用途: 返回损坏隔离后的稳定失败结果并落无正文审计。
    # LLM: 仅文件短操作持原T/P3/P5再业务锁；未结typed原样越过best-effort，不写失败账或补默认模型，main F4确认/分组/原pending保持。
    # 函数用途: 在当前原执行权可核实的短窗口内更新既有策展文件，不把未知当普通失败。
    def _corrupt_failure(self, reason: str, exc: CuratorStateCorruptError) -> CuratorRunResult:
        failure_code = "CURATOR_STATE_CORRUPT"
        finished_at = utc_now_iso()
        # 隔离失败退避: 同 error_class 在冷却窗口内复用上次失败审计(不新增行),
        # 期满才再试——防 quarantine 长期失败时 run_log 无限刷屏。
        if not self.state_store.quarantine_backoff_eligible(exc.error_class, now=finished_at):
            return self._quarantine_backoff_reuse(reason, exc, finished_at)
        quarantine: dict[str, object] | None = None
        try:
            quarantine = self.state_store.quarantine_corrupt(
                error_class=exc.error_class,
                now=finished_at,
            )
        except BoundedCallExitUnconfirmedError:
            raise
        except Exception:
            failure_code = "CURATOR_STATE_QUARANTINE_FAILED"
        if failure_code == "CURATOR_STATE_QUARANTINE_FAILED":
            # 隔离写失败: 每次尝试都是独立失败事件。哨兵可能已由本次尝试半写成功,
            # 不能用哨兵时间/派生 run_id(会与后续成功隔离的幂等记录碰撞); 用当前时刻
            # + 一次性 run_id, 失败可观测且每次可见, 不伪造幂等。
            run_id = "memory-curator-corrupt-" + uuid.uuid4().hex
            record_time = finished_at
            quarantine = {}
            try:
                # 记录退避事实(含本次一次性 run_id): 冷却窗口内复用本审计, 不新增行。
                self.state_store.record_quarantine_backoff(
                    exc.error_class, now=finished_at, run_id=run_id
                )
            except BoundedCallExitUnconfirmedError:
                raise
            except Exception:  # noqa: BLE001 退避留痕失败不掩盖隔离失败本身
                pass
        else:
            if quarantine is None:
                try:
                    quarantine = self.state_store.corrupt_evidence() or {}
                except BoundedCallExitUnconfirmedError:
                    raise
                except Exception:
                    quarantine = {}
            run_id = _corrupt_run_id(quarantine)
            # 审计时间戳用隔离时间(首次)或哨兵时间(重复 run): record_id 稳定, 幂等合并不刷屏。
            record_time = str(quarantine.get("quarantined_at") or finished_at)
        warnings = [
            f"state_quarantined:{path}"
            for path in [str(quarantine.get("quarantine_path") or "")]
            if path
        ]
        record = CuratorRunRecord(
            run_id=run_id,
            lease_id="",
            status="failed",
            reason=reason,
            provider=self.provider_name,
            model=self.model_name,
            started_at=record_time,
            finished_at=record_time,
            failure_code=failure_code,
            warnings=tuple(warnings),
        )
        try:
            self.run_log.append(record)
        except BoundedCallExitUnconfirmedError:
            raise
        except Exception:
            failure_code = "CURATOR_RUN_AUDIT_FAILED"
        return CuratorRunResult(
            run_id=run_id,
            status="failed",
            reason=reason,
            provider=self.provider_name,
            model=self.model_name,
            failure_code=failure_code,
        )

    # LLM: 退避窗口内不重复尝试隔离, 复用上一次失败审计: 同 run_id/时间 → append
    # 幂等合并不新增行(record_id 稳定), 失败仍可观测(上次审计在), 不伪造自愈。
    # 函数用途: 隔离失败冷却期内返回与上次一致的可观测失败结果。
    # LLM: 仅文件短操作持原T/P3/P5再业务锁；未结typed原样越过best-effort，不写失败账或补默认模型，main F4确认/分组/原pending保持。
    # 函数用途: 在当前原执行权可核实的短窗口内更新既有策展文件，不把未知当普通失败。
    def _quarantine_backoff_reuse(
        self,
        reason: str,
        exc: CuratorStateCorruptError,
        finished_at: str,
    ) -> CuratorRunResult:
        marker = self.state_store.quarantine_backoff_evidence()
        record = _quarantine_failure_record(marker, reason, self.provider_name, self.model_name, finished_at)
        failure_code = "CURATOR_STATE_QUARANTINE_FAILED"
        try:
            self.run_log.append(record)  # 幂等: 同 record_id 合并不新增行
        except BoundedCallExitUnconfirmedError:
            raise
        except Exception:
            failure_code = "CURATOR_RUN_AUDIT_FAILED"
        return CuratorRunResult(
            run_id=record.run_id,
            status="failed",
            reason=reason,
            provider=self.provider_name,
            model=self.model_name,
            failure_code=failure_code,
        )

    # LLM: 领取租约前的恢复错误不能安全改写状态或虚构运行 ID；持久待办请求保留给运维修复与重试。
    # 函数用途: 返回未取得 lease 时的稳定失败结果。
    def _unleased_failure(
        self, reason: str, failure_code: str, *, recovery_error: BaseException | None = None,
    ) -> CuratorRunResult:
        warnings = (_recovery_failure_warning(recovery_error),) if recovery_error is not None else ()
        return CuratorRunResult(
            run_id="",
            status="failed",
            reason=reason,
            provider=self.provider_name,
            model=self.model_name,
            failure_code=failure_code,
            warnings=warnings,
        )

    # LLM: 未实际运行的结果共用同一枚举校验，绝不合成运行 ID。
    #   诊断 warning（如名单不可读）要能随非运行结果返回，调用方不必从日志猜原因（mc4-3106）。
    # 函数用途: 构造 disabled、busy 或 not_due 结果。
    def _result(
        self,
        *,
        status: str,
        reason: str,
        warnings: tuple[str, ...] = (),
    ) -> CuratorRunResult:
        if status not in _RUN_STATUSES:
            raise ValueError("unsupported memory curator result status")
        return CuratorRunResult(
            run_id="",
            status=status,
            reason=reason,
            provider=self.provider_name,
            model=self.model_name,
            warnings=warnings,
        )


# LLM: 提取/提交/晋升链与触发调度分离:Execution 只消费已持 lease 的上下文,把输入快照、
# 模型提取、整批事务和提交后晋升收拢在一条可审计路径上。
# 类用途: 提供 Curator 的持 lease 执行链。
class _CuratorExecutionMixin:
    # LLM: 可选前置标注只能附于临时输入；提取/证据验证在任何权威提交前完成，材料及游标仍由原链持有。
    # 后台提取自带宿主会话:按 owner_id + run_id 走与前台同一原语 provider_session_scope,不冒用前台线程会话;
    # 同一 run 的同输入重试/缩批共享同一会话值,退出即复位。改动时同步 test_memory_curator_v2 的会话头用例。
    # 函数用途: 持租约后复核并复用预采集输入，补一次正式记忆快照，再按最终预算提取与提交。
    def _execute(self, context: _RunContext, *, precollected_batch: _PrecollectedBatch | None = None) -> CuratorRunResult:
        preflight_warnings = self._preflight_migration()
        # 学习排除名单先于收集与晋升生效：不可读时 fail-closed，非空先标记历史待定候选再收集。
        excluded_ids, exclusion_warnings = self._prepare_exclusion_context()
        preflight_warnings = (*preflight_warnings, *exclusion_warnings)
        batch = self._execution_batch(context, precollected_batch, excluded_ids)
        replay = context.route.get("date_replay")
        if batch.load_errors:
            isolated = None if replay is not None else _isolate_breaker_load_errors(self.run_log, context, batch)
            if isolated is None:
                raise CuratorInputError(_load_error_code(batch.load_errors), load_errors=batch.load_errors)
            batch, isolation_warning = isolated
            preflight_warnings = (*preflight_warnings, isolation_warning)
            context.route["failure_warnings"] = (*context.route.get("failure_warnings", ()), isolation_warning)
        day = ""
        if context.route.get("scheduled") and replay is None:
            from .curator_inputs import dated_curator_prefix

            batch, day = dated_curator_prefix(
                batch, _localized_now(_parse_time(context.started_at), self.timezone_name),
                through_date=str(context.route.get("finalize_date") or ""),
            )
        context.route["failure_warnings"] = (*context.route.get("failure_warnings", ()), *_message_read_warnings(batch))
        if not batch.messages and not batch.audit_events:
            if replay is not None and not (batch.skipped_message_cursors or batch.skipped_audit_cursor):
                raise CuratorInputError("CURATOR_INPUT_READ_FAILED", load_errors=(
                    {"context": "memory_curator.date_range", "error_code": "CURATOR_INPUT_READ_FAILED"},
                ))
            if batch.message_scan_partial and not _has_committable_input(batch):
                # 原_run_leased先停心跳再释放本lease；pending原因及全部消费游标保留。
                return self._result(status="busy", reason=context.reason, warnings=_message_scan_warnings(batch))
            return self._commit_batch(
                context, batch, None, extra_warnings=preflight_warnings
            )
        # 按会话的主代理模型挑出这一次处理的那组会话；没有路由时全批照旧。
        batch = _apply_route(context, batch, self.dependencies.model_router)
        batch = attach_candidate_anchors(batch, self.candidate_service)
        context.route["batch_thread_ids"] = tuple(dict.fromkeys(item.thread_id for item in batch.messages))
        # 先按最终提示实测长度裁进预算：超预算的积压只截尾部、留给下一轮重放，不能让同一批反复失败卡住游标。
        live_cfg = _context_config(self, context)
        source_count = len(batch.messages) + len(batch.audit_events)
        batch, fit_warnings = fit_batch_to_input_budget(batch, max_chars=live_cfg.max_input_chars)
        if day and len(batch.messages) + len(batch.audit_events) < source_count:
            batch = replace(batch, date_backlog=True)
        if day:
            context.route["date_range"] = _date_range_work(context.state_before, day, batch)
        from .curator_due import range_failure_backoff

        if replay is not None:
            context.route["date_range"] = replay
            breaker_state = replace(
                context.state_before, last_failure_code=CURATOR_REPLAY_BREAKER_OPEN,
                consecutive_failures=replay["failure_count"] + CURATOR_REPLAY_BREAKER_FAILURE_COUNT - 1,
            )
            batch, at_floor, breaker_warnings = _breaker_replay_batch(replace(context, state_before=breaker_state), batch)
        elif context.route.get("scheduled") and range_failure_backoff(context.state_before):
            at_floor, breaker_warnings = False, ()
        else:
            batch, at_floor, breaker_warnings = _breaker_replay_batch(context, batch)
        preflight_warnings = (*preflight_warnings, *fit_warnings, *breaker_warnings)
        context.route["failure_warnings"] = (*context.route.get("failure_warnings", ()), *breaker_warnings)
        annotate = self.dependencies.annotate_batch
        if annotate is not None:
            batch, decision_warnings = annotate(batch, context.run_id, _annotation_deadline(context, live_cfg))
            preflight_warnings = (*preflight_warnings, *decision_warnings)
        try:
            with model_lease_scope(context.lease_id):
                attempt, validated = self._extract_for_route(context, batch)
        except BoundedCallExitUnconfirmedError:
            raise
        except Exception as exc:
            # 熔断重放已缩到下限仍解析失败：只隔离这一条队首输入并提交跳过游标，其余输入与日终收尾继续。
            if not at_floor or _failure_code(exc) != "CURATOR_SCHEMA_INVALID":
                raise
            quarantined, warning = _quarantine_breaker_floor(batch)
            return self._commit_batch(context, quarantined, None, extra_warnings=(*preflight_warnings, warning))
        if attempt.shrink_attempts:
            preflight_warnings = (
                *preflight_warnings,
                f"memory_curator_input_shrunk:{attempt.shrink_attempts}",
            )
        settled = attempt.batch
        if day and len(settled.messages) + len(settled.audit_events) < source_count:
            settled = replace(settled, date_backlog=True)
        return self._commit_batch(context, settled, validated, extra_warnings=preflight_warnings)

    # LLM: 仅完整匹配锁内游标、实际配置及排除集合/修订号才复用；任何变化沿原入口重读。
    # 函数用途: 给已领取的运行选择安全输入；正式快照只读一次，最终fit会连正式内容一起重裁预算。
    def _execution_batch(self, context, precollected, excluded_ids) -> CuratorInputBatch:
        state = _date_input_state(context)
        live_cfg = _context_config(self, context)
        replay = context.route.get("date_replay")
        if (replay is None and precollected is not None
                and precollected.state.per_thread_cursors == state.per_thread_cursors
                and precollected.state.last_processed_audit_event_id == state.last_processed_audit_event_id
                and precollected.state.first_enable_after == state.first_enable_after
                and precollected.config_revision == live_cfg.revision()
                and precollected.exclusions == excluded_ids
                and precollected.exclusions_revision == self._read_exclusions_revision()):
            window = self._formal_snapshot(effective_config=live_cfg, query=_formal_query(precollected.batch.messages),
                                           pinned_ids=tuple(state.conflict_pin_ids), batch=precollected.batch)
            return _with_formal_window(precollected.batch, window)
        return self._collect(
            state,
            include_formal=True,
            excluded_conversation_ids=excluded_ids,
            effective_config=live_cfg,
            source_range=None if replay is None else replay["source_range"],
        )

    # LLM: 升级自愈:每次持 lease 提炼前幂等应用 Memory v2 迁移,失败只记 warning 不阻断。
    # 函数用途: 每次执行前应用 Memory v2 迁移,返回可展示的迁移 warning。
    # LLM: 仅文件短操作持原T/P3/P5再业务锁；未结typed原样越过best-effort，不写失败账或补默认模型，main F4确认/分组/原pending保持。
    # 函数用途: 在当前原执行权可核实的短窗口内更新既有策展文件，不把未知当普通失败。
    def _preflight_migration(self) -> tuple[str, ...]:
        if self.migration_service is None:
            return ()
        try:
            report = self.migration_service.apply()
        except BoundedCallExitUnconfirmedError:
            raise
        except Exception as exc:
            return (f"memory_migration_failed:{_failure_code(exc)}",)
        if report.applied:
            return (
                f"memory_migration_applied:candidates={report.migrated_candidates},"
                f"daily={report.migrated_daily_events}",
            )
        return ()

    # LLM: Formal memory 走固定子预算;due 检查省略它,实际 run 包含它而不动游标契约。
    #   名单随消息来源包传入：名单会话读取前跳过（游标不动），None 表示不可读的 fail-closed。
    # 函数用途: 收集一次有界增量输入快照。
    def _collect(
        self,
        state: MemoryCuratorState,
        *,
        include_formal: bool,
        include_audit: bool = True,
        excluded_conversation_ids: frozenset[str] | None = frozenset(),
        effective_config: MemoryCuratorConfig | None = None,
        source_range=None,
    ) -> CuratorInputBatch:
        live_cfg = effective_config or self._effective_config()
        # 先按预留的正式窗口上限收好本批消息，再用本批用户原话去挑相关正式记忆，正式窗口只读一次；
        # 没有接正式记忆来源时不预留。
        include_formal = include_formal and self.formal_memory_source is not None
        reserved_formal_chars = _formal_char_budget(live_cfg) if include_formal else len(json.dumps([]))
        input_config = replace(
            live_cfg,
            max_input_chars=max(
                2_000,
                live_cfg.max_input_chars - 7_000 - reserved_formal_chars,
            ),
        )
        from .retention_scan_budget import RetentionScanBudget

        scan_budget = RetentionScanBudget.default(live_cfg)
        message_source = CuratorMessageSource(
            conversation_store=self.conversation_store,
            excluded_conversation_ids=excluded_conversation_ids,
        )
        if include_audit:
            batch = collect_curator_inputs(
                message_source=message_source,
                audit_dir=self.audit_dir,
                state=state,
                config=input_config,
                tool_reference_source=self.tool_reference_source,
                scan_budget=scan_budget,
                source_range=source_range,
            )
            from .curator_learning_source import attach_audit_sources

            batch = attach_audit_sources(batch, self.conversation_store, self.owner_id)
        else:
            skipped_message_cursors: dict[str, str] = {}
            scan_state: dict[str, object] = {"partial": False, "reasons": ()}
            messages, message_errors = _collect_messages(
                source=message_source,
                cursors=state.per_thread_cursors,
                limit=input_config.batch_message_limit,
                max_chars=input_config.max_input_chars,
                skipped_cursors=skipped_message_cursors,
                budget=scan_budget,
                scan_state=scan_state,
                first_enable_after=state.first_enable_after,
            )
            message_errors, isolated_message_errors = split_message_load_errors(message_errors)
            batch = CuratorInputBatch(
                messages=tuple(messages),
                audit_events=(),
                load_errors=tuple(message_errors),
                skipped_audit_cursor="",
                skipped_message_cursors=skipped_message_cursors,
                message_scan_partial=bool(scan_state["partial"]),
                message_scan_reasons=tuple(scan_state["reasons"]),
                isolated_message_errors=isolated_message_errors,
            )
        if include_formal:
            window = self._formal_snapshot(effective_config=live_cfg, query=_formal_query(batch.messages),
                                           pinned_ids=tuple(state.conflict_pin_ids), batch=batch)
            batch = _with_formal_window(batch, window)
        return batch

    # LLM: 正式记忆只作为预算内增强输入，普通读错保持原降级诊断；执行未结不得被降级吞掉。
    #   查询来自本批用户原话，置顶来自上轮冲突目标；窗口自带的覆盖缺口原样带回，不在这里重新判定。
    #   生产正式来源总按本批宿主范围（owner 类型 + 消息会话 + 消息/审计任务）读取；只认 read() 旧签名的替身照旧调用。
    # 函数用途: 为实际执行补一次正式记忆快照，不重新读取会话或审计材料。
    def _formal_snapshot(
        self,
        *,
        effective_config: MemoryCuratorConfig | None = None,
        query: str = "",
        pinned_ids: tuple[str, ...] = (),
        batch: CuratorInputBatch | None = None,
    ) -> FormalMemoryWindow:
        source = self.formal_memory_source
        if source is None:
            return FormalMemoryWindow()
        live_cfg = effective_config or self._effective_config()
        scoped = ({"scopes": curator_batch_scopes(batch, source.owner_kind)}
                  if batch is not None and isinstance(source, FormalMemorySource) else {})
        try:
            formal = source.read(
                max_items=32, max_chars=_formal_char_budget(live_cfg), query=query, pinned_ids=pinned_ids, **scoped,
            )
        except BoundedCallExitUnconfirmedError:
            raise
        except Exception as exc:
            return FormalMemoryWindow(errors=({"code": _failure_code(exc), "detail": str(exc)[:200]},))
        return FormalMemoryWindow(formal, errors=getattr(formal, "errors", ()),
                                  missing_pins=getattr(formal, "missing_pins", ()))

    # LLM: 候选及版本约束共用事务；成功返回立即冻结已提交游标供报告失败使用，执行未知透传且不释放租约。
    # 函数用途: 提交批次后记住真正推进的位置，再做晋升与报告，避免尾段失败把运行链接回旧游标。
    def _commit_batch(
        self,
        context: _RunContext,
        batch: CuratorInputBatch,
        extraction: CuratorExtraction | None,
        *,
        extra_warnings: tuple[str, ...] = (),
    ) -> CuratorRunResult:
        # LLM: 先统一提取候选的落点输出（含来源/身份事实），再做身份冲突过滤；两步都在租约内完成。
        extra_warnings = (*extra_warnings, *_message_read_warnings(batch))
        target_day = context.route.get("finalize_date")
        more_groups = bool(target_day and context.route.get("remaining"))
        needs_continuation = batch.date_backlog or batch.message_scan_partial or batch.audit_scan_partial or more_groups
        if batch.message_scan_partial:
            extra_warnings = (*extra_warnings, *_message_scan_warnings(batch))
        if batch.audit_scan_partial:
            extra_warnings = (*extra_warnings, "audit_scan_partial")
        outputs = _prepare_outputs(
            context, batch, extraction, owner=self.dependencies.identity.owner_id
        )
        prepared = _without_identity_conflicts(self.candidate_service, outputs)
        finished_at = utc_now_iso()
        from ..settings.curator_profile import clear_auxiliary_profile_cooldown
        live_cfg = _context_config(self, context)
        profile_to_clear = str(context.route.get("group_key") or getattr(live_cfg, "model_profile", "") or "").strip()
        if profile_to_clear and not context.route.get("availability_key"):
            clear_auxiliary_profile_cooldown(profile_to_clear)
        run_record = _successful_run_record(
            context,
            prepared,
            provider=str(context.route.get("provider", self.provider_name)),
            model=str(context.route.get("model", self.model_name)),
            finished_at=finished_at,
            extra_warnings=extra_warnings,
        )
        run_record = self.run_log.cursor_record(
            run_record,
            relevant_thread_ids=tuple(
                dict.fromkeys((*(item.thread_id for item in batch.messages), *batch.skipped_message_cursors))
            ),
        )
        replay = context.route.get("date_replay")
        finalize_work = context.route.get("finalize_work")
        finalize_date = ""
        pending_dates = None
        if replay is not None:
            pending_dates = _settle_date_range(context, prepared.cursor, audit_endpoint=batch.audit_range_endpoint)
            prepared = replace(prepared, cursor=replace(
                prepared.cursor, per_thread_cursors=context.state_before.per_thread_cursors,
                last_audit_event_id=context.state_before.last_processed_audit_event_id,
            ))
        elif target_day:
            if (not batch.message_scan_partial and not batch.date_backlog and not batch.audit_scan_partial
                    and not more_groups
                    and prepared.cursor.processed_messages == len(batch.messages)
                    and prepared.cursor.processed_audit_events == len(batch.audit_events)):
                finalize_date = target_day
                pending_dates = [row for row in context.state_before.pending_local_dates if row != finalize_work]
        elif not (batch.message_scan_partial or batch.audit_scan_partial):
            finalize_date = _finalize_date(context.reason, self.timezone_name, started_at=context.started_at)
        state_commit = _success_commit(context, prepared, finished_at=finished_at, finalize_date=finalize_date,
                                       pending_dates=pending_dates)
        request = CuratorBatchCommit(
            run_record=run_record,
            state_commit=state_commit,
            daily_events=prepared.daily_events,
            candidate_observations=prepared.candidates,
            rejected_target_bindings=prepared.rejected_target_bindings,
        )

        def commit():
            # 用原待办原因保留余下输入，续办代次与游标推进同过重启提交门。
            if needs_continuation:
                self.state_store.request(context.reason)
            try:
                return self.committer.commit(request)
            except (BoundedCallExitUnconfirmedError, BackgroundCommitRefused, CuratorCommitRecoveryError):
                raise
            except Exception as exc:
                raise CuratorBatchCommitError("curator batch commit failed") from exc

        committed = commit_transition_gate(commit, owner="memory_curator", watermark=context.lease_id)
        context.route["committed_cursor"] = _cursor_payload(
            prepared.cursor.per_thread_cursors,
            prepared.cursor.last_audit_event_id,
        )
        extra_warnings = (*extra_warnings, *self._index_committed_daily_events(committed))
        return self._post_commit_report(context, batch, prepared, committed, extra_warnings)

    # LLM: 四账本事务已提交且锁已释放才写检索投影；投影失败只进本次运行警告（带异常类型或失败条数），
    #   不回滚、不改游标和成功状态，执行未结类异常照常上抛。读取端另按 Daily 分片核对可见性，维护节拍会从原件补建，
    #   漏写只是暂时搜不到，不会出现过期行。
    # 函数用途: 把本轮已提交的 Daily 经历写进本地检索投影，返回需要附加的运行警告。
    def _index_committed_daily_events(self, committed) -> tuple[str, ...]:
        index = getattr(self, "daily_index", None)
        events = tuple(getattr(committed, "daily_events", ()) or ())
        if index is None or not events:
            return ()
        try:
            report = index.index(events)
        except BoundedCallExitUnconfirmedError:
            raise
        except Exception as exc:
            _LOGGER.warning("DAILY_EVENT_INDEX_SKIPPED type=%s", type(exc).__name__)
            return (f"daily_event_index_failed:{type(exc).__name__}",)
        failed = int(report.get("failed", 0) or 0) if isinstance(report, dict) else 0
        return (f"daily_event_index_failed:{failed}",) if failed else ()

    # LLM: 置顶只认宿主结构化事实：提交时已是 blocked_conflict 的候选及晋升回执为 blocked_conflict 的候选
    #   （回执不带目标，按 ID 点查最终候选取 conflicts_with）；成功晋升的 replace/merge/remove 目标和完整覆盖下
    #   已消失的目标移出。置顶只影响下轮正式窗口，不触发运行、不动游标；单条候选读不出只少加一条，不让本轮失败。
    # 函数用途: 在仍持租约时按本轮结果增删冲突置顶目标。
    def _refresh_conflict_pins(self, context, batch, committed, receipts) -> None:
        add: list[str] = []
        for item in committed.candidates:
            if str(getattr(item, "status", "") or "") == "blocked_conflict":
                add.extend(getattr(item, "conflicts_with", ()) or ())
        remove = list(batch.formal_pin_misses)
        pinned = set(context.state_before.conflict_pin_ids)
        for receipt in receipts:
            blocked = receipt.get("status") == "blocked_conflict"
            if not blocked and not (pinned and receipt.get("promoted")):
                continue
            try:
                candidate = self.candidate_service.get(str(receipt.get("candidate_id") or ""))
            except (KeyError, OSError, ValueError):
                continue
            if blocked:
                add.extend(candidate.conflicts_with)
            elif candidate.proposed_action in {"replace", "merge", "remove"} and candidate.target_entry_id:
                remove.append(candidate.target_entry_id)
        if add or remove:
            self.state_store.update_conflict_pins(context.lease_id, add=add, remove=remove)

    # LLM: 提交后仍持同一租约；新候选与积压去重晋升，回执分开计正式提交、旧清理恢复和待办，不回滚已成功事务。
    # 函数用途: 在租约尾段晋升并把逐条无正文结果交给CLI/Gateway。
    def _post_commit_report(
        self,
        context: _RunContext,
        batch: CuratorInputBatch,
        prepared: _PreparedOutputs,
        committed: CuratorBatchCommit,
        extra_warnings: tuple[str, ...],
    ) -> CuratorRunResult:
        # 提交后的自动晋升只消费宿主按结构化字段标出的 auto_eligible 候选；SOUL、agents 目标
        # 和无正式权威的候选不会进入回调（v2：可晋升判定与最终提交入口的硬拦同步）。
        live_cfg = _context_config(self, context)
        promotable = [
            item.candidate_id
            for item in committed.candidates
            if str(getattr(item, "promotion_mode", "") or "").strip().lower()
            == "auto_eligible"
            and str(getattr(item, "status", "") or "").strip().lower()
            in {"pending_review", "approved"}
            and str(getattr(item, "promotion_target", "") or "").strip().lower()
            != "agents"
        ]
        from .curator_promotion_receipts import promotion_counts

        read_warnings = []
        promoted, promotion_warnings, receipts = self._run_promotion_page(
            context, live_cfg, read_warnings=read_warnings, new_ids=promotable,
        )
        self._refresh_conflict_pins(context, batch, committed, receipts)
        warnings = (
            *prepared.warnings,
            *extra_warnings,
            *(
                f"formal_memory_read_skipped:{item.get('code', 'UNKNOWN')}"
                for item in batch.formal_memory_errors
            ),
            *promotion_warnings,
            *read_warnings,
        )
        if promoted:
            warnings = (*warnings, f"auto_promoted:{promoted}")
        return CuratorRunResult(
            run_id=context.run_id,
            status="succeeded",
            reason=context.reason,
            provider=str(context.route.get("provider", self.provider_name)),
            model=str(context.route.get("model", self.model_name)),
            processed_messages=prepared.cursor.processed_messages,
            processed_audit_events=prepared.cursor.processed_audit_events,
            daily_events=len(committed.daily_events),
            candidates=len(committed.candidates),
            warnings=warnings,
            promotion_results=receipts,
            **promotion_counts(receipts),
        )


# LLM: 学习排除名单的读取、同步与过滤集中在这里：名单不可读时 fail-closed（消息收集与补晋升都跳过），
#   命中名单只做结构化判定，不阻断策展主链；Execution 只调用本类方法拿结果。
# 类用途: 提供 Curator 的学习排除名单读取、标记同步与候选过滤。
class _CuratorExclusionMixin:
    # LLM: 只按结构化学习排除名单同步既有待定候选；不可读保留 None 的关闭式语义，不从正文推导排除关系。
    # 函数用途: 读取名单并同步历史待定候选的排除标记，返回 (排除集合或 None, 警告)。
    def _prepare_exclusion_context(self) -> tuple[frozenset[str] | None, tuple[str, ...]]:
        excluded_ids, warnings = self._learning_exclusions_for_run()
        if not excluded_ids:
            return excluded_ids, warnings
        return excluded_ids, (*warnings, *self._sync_learning_exclusions(excluded_ids))

    # LLM: 名单不可读时返回空（宁可不晋升也不误晋升）；判定只读结构化 refs 与通道绑定，不写标记。
    # 函数用途: 从待晋升候选里剔除来源命中学习排除名单的条目。
    def _drop_excluded_promotable(self, rows: list, *, warnings_out: list[str] | None = None,
                                   unknown_out: set[str] | None = None) -> list:
        excluded_ids, unreadable = self._learning_exclusions_for_run()
        if unreadable:
            if warnings_out is not None:
                warnings_out.extend(unreadable)
            if unknown_out is not None:
                unknown_out.update(row.candidate_id for row in rows)
            return []
        if not excluded_ids:
            return rows
        from .learning_exclusions import candidate_exclusion_report
        report = candidate_exclusion_report(conversation_store=self.conversation_store, rows=rows,
                                            excluded_conversation_ids=excluded_ids)
        hit_ids = report["excluded_candidate_ids"] | report["unknown_candidate_ids"]
        if unknown_out is not None:
            unknown_out.update(report["unknown_candidate_ids"])
        if warnings_out is not None:
            warnings_out.extend(item["code"] for item in report["errors"])
        if not hit_ids:
            return rows
        return [
            row
            for row in rows
            if str(getattr(row, "candidate_id", "") or "") not in hit_ids
        ]

    # LLM: 名单不可读（文件损坏/结构非法）时 fail-closed：返回 None 让消息收集与补晋升都跳过；
    #   warning 码稳定，便于 run 审计回溯。依赖未注入时不排除任何会话。
    # 函数用途: 读取本次运行的学习排除名单，返回 (排除集合或 None, 警告)。
    def _learning_exclusions_for_run(
        self,
    ) -> tuple[frozenset[str] | None, tuple[str, ...]]:
        if self.learning_exclusions is None:
            return frozenset(), ()
        try:
            ids, unreadable = self.learning_exclusions()
        except Exception:
            return None, ("learning_exclusions_unreadable",)
        if unreadable:
            return None, ("learning_exclusions_unreadable",)
        return frozenset(str(item) for item in ids if str(item).strip()), ()

    # LLM: 标记同步只做结构化映射（名单会话→thread→候选 refs），失败只记 warning 不阻断策展主链。
    # 函数用途: 把名单会话的既有待定候选标记为排除，返回可展示警告。
    # LLM: 仅文件短操作持原T/P3/P5再业务锁；未结typed原样越过best-effort，不写失败账或补默认模型，main F4确认/分组/原pending保持。
    # 函数用途: 在当前原执行权可核实的短窗口内更新既有策展文件，不把未知当普通失败。
    def _sync_learning_exclusions(self, excluded_ids: frozenset[str]) -> tuple[str, ...]:
        try:
            report = sync_learning_exclusion_marks(
                conversation_store=self.conversation_store,
                candidate_service=self.candidate_service,
                excluded_conversation_ids=excluded_ids,
            )
        except BoundedCallExitUnconfirmedError:
            raise
        except Exception:
            return ("learning_exclusion_sync_failed",)
        marked = int(report.get("marked") or 0)
        diagnostics = tuple(item["code"] for item in report.get("errors", ()))
        return (*((f"learning_exclusion_marked:{marked}",) if marked else ()), *diagnostics)


# LLM: 仅用 MemoryCandidate 正式字段做结构性否决；临时范围只认 scope/valid_until，HOT与精确目标门与Promotion一致。
# 函数用途: 剔除结构不合格候选，不写账，不授来源、证据或 CAS 权限。
def _candidate_structurally_promotable(row) -> bool:
    target = str(getattr(row, "promotion_target", "") or "").strip().lower()
    if str(getattr(row, "promotion_mode", "") or "").strip().lower() != "auto_eligible":
        return False
    if (target in {"agents", "soul"} or bool(getattr(row, "conflicts_with", None))
            or bool(str(getattr(row, "promotion_exclusion", "") or "").strip())):
        return False
    if str(getattr(row, "proposed_action", "") or "") in {"replace", "remove", "merge"} and not str(
            getattr(row, "target_entry_id", "") or "").strip():
        return False
    scope = getattr(row, "scope", None)
    scope_type = str(scope.get("scope_type") if isinstance(scope, dict) else getattr(scope, "scope_type", "") or "")
    if scope_type == "temporary" and (not str(getattr(row, "valid_until", "") or "").strip() or target == "user"):
        return False
    if target == "user" and scope_type == "session":
        return False
    if target in {"lesson", "hot"} and not _has_evidence(row):
        return False
    return target != "hot" or (bool(str(getattr(row, "target_entry_id", "") or "").strip())
                               and len(str(getattr(row, "content", "") or "").strip()) <= _MAX_HOT_RULE_CHARS)


# LLM: 共用原证据组/材料判据和实际晋升门槛；用户明确lesson保首次豁免，正式验证和提交仍归PromotionService。
# 函数用途: 只读判断结构合格候选能否立即过重复门槛，供积压过滤与排序共用。
def _candidate_repetition_ready(row, *, lesson_min_occurrences: int = 2, hot_min_occurrences: int = 3) -> bool:
    if not _candidate_structurally_promotable(row):
        return False
    target = str(getattr(row, "promotion_target", "") or "").strip().lower()
    if target == "lesson":
        from ..capability.skill_proposals import lesson_carrier

        if lesson_carrier(row) == "skill":
            return True
        explicit = str(getattr(row, "origin", "") or "") == "user_explicit" and bool(getattr(row, "source_message_refs", None))
        return explicit or (int(getattr(row, "occurrence_count", 0) or 0) >= max(2, int(lesson_min_occurrences or 2))
                            and len(_evidence_groups(row)) >= 2)
    if target == "hot":
        return (int(getattr(row, "occurrence_count", 0) or 0) >= max(3, int(hot_min_occurrences or 3))
                and len(_evidence_groups(row)) >= 1)
    return True


# LLM: 逐条与成批共用同一回执投影：删除待清理进警告，只有本轮正式变更才计入晋升数。
# 函数用途: 将一条晋升结果追加为无正文回执，返回是否计入本轮正式提交。
def _append_promotion_receipt(receipts: list[dict], warnings: list[str], candidate_id: str, result: object) -> bool:
    from .curator_promotion_receipts import promotion_receipt

    receipt = promotion_receipt(candidate_id, result)
    receipts.append(receipt)
    if receipt['reason_code'] == 'REMOVE_CLEANUP_PENDING':
        warnings.append('REMOVE_CLEANUP_PENDING')
    return bool(receipt['promoted'] and receipt['formal_memory_changed'])


_RETRY_PROMOTION_CODES = frozenset({
    "CANDIDATE_CHANGED_AFTER_VERIFICATION",
    "COMMIT_OBLIGATION_BACKOFF",
    "PROMOTION_IO_BLOCKED",
    "PROMOTION_LOCK_BLOCKED",
    "PROMOTION_CAPACITY_BLOCKED",
})


# 先结构过滤再三档稳定排序，最终审核与 CAS 仍由原晋升服务执行。
class _CuratorPromotionMixin:
    # LLM: 只检查原消息引用是否有可回查线程；不证明消息真实或来源可学，不写来源/候选，最终晋升仍核原证据。
    # 函数用途: 让有会话仓库且带线程引用的空来源旧候选保留最低档回查机会。
    def _can_backfill_empty_source(self, row) -> bool:
        if self.conversation_store is None:
            return False
        return any(isinstance(ref, dict) and bool(str(ref.get("thread_id") or "").strip())
                   for ref in (getattr(row, "source_message_refs", None) or ()))

    # LLM: 单条读取坏项以partial诊断隔离并公平续扫；整源不可核实与未结执行仍失败，正式写入权限边界保持。
    # 函数用途: 为积压晋升排序，不把候选账本损坏伪装成没有待办。
    def _pending_promotable_candidate_ids(
        self,
        *,
        limit: int = 32,
        lease_id: str = "",
        scanned_at: str = "",
        cursor_out: dict | None = None,
        warnings_out: list[str] | None = None,
        effective_config: MemoryCuratorConfig | None = None,
        binding_out: list[str] | None = None,
    ) -> list[str]:
        """已落库、待自主晋升或待门槛重试的候选 ID；坏项披露partial，整源失败显式报错。

        这里只筛结构与排队次序；真实来源、证据、目标版本和最终提交仍由PromotionService复核。
        """
        live_cfg = effective_config or self._effective_config()
        try:
            scan = self.state_store.load().candidate_scan_cursor if lease_id else getattr(self, "_candidate_scan_cursor", {})
            if binding_out is not None and "retry" not in scan:
                scan = {}
            pending = scan.get("pending", [])
            source_cursor = scan.get("scan") or {}
            # 同一轮的未覆盖事实跨pending/后续页保留；回到规范起点后重新核整轮，不永久屏蔽。
            carry_partial = bool(scan.get("partial") is True and (pending or
                                 source_cursor.get("position", source_cursor.get("offset", 0))))
            read_partial = False
            if limit > 0:
                if binding_out is None:
                    window = self.candidate_service.readonly_window(scan.get("scan"), references=pending[:128])
                else:
                    window = self.candidate_service.readonly_window(
                        scan.get("scan"), max_records=limit,
                    )
                rows, refs, next_scan, wrapped = window
                read_partial = bool(getattr(window, "partial", False))
                if warnings_out is not None:
                    warnings_out.extend(f"CURATOR_CANDIDATE_READ_PARTIAL:{item['code']}:{item['error_type']}"
                                        for item in getattr(window, "errors", ()))
                references = {row.candidate_id: ref for row, ref in zip(rows, refs)}
            else:
                rows = self.candidate_service.readonly_rows(statuses={"pending_review", "approved"}, limit=0)
                references, next_scan, wrapped = {}, {}, True
            promo = getattr(self, "promotion_service", None) or getattr(self.promotion_callback, "__self__", None)
            lesson_min = int(getattr(promo, "lesson_min_occurrences", getattr(live_cfg, "lesson_min_occurrences", 2)) or 2)
            hot_min = int(getattr(promo, "hot_min_occurrences", getattr(live_cfg, "hot_min_occurrences", 3)) or 3)
            eligible = [
                row
                for row in rows
                if row.status in {"pending_review", "approved"} and row.candidate_id not in scan.get("retry", {})
                and _candidate_structurally_promotable(row)
                and (getattr(row, "status", "") != "approved" or _candidate_repetition_ready(
                    row, lesson_min_occurrences=lesson_min, hot_min_occurrences=hot_min))
                and (projection_is_learnable(row.learning_source) if getattr(row, "learning_source", None)
                     else self._can_backfill_empty_source(row))
            ]
            unknown_sources = set()
            eligible = self._drop_excluded_promotable(eligible, warnings_out=warnings_out, unknown_out=unknown_sources)

            # LLM: 使用同一次实际门槛与宿主来源；sort稳定保各档内原顺序，不把计数就绪当正式授权。
            # 函数用途: 将可立即提交、可学首次审核和可补旧来源分为0/1/2三档。
            def _queue_priority_tier(row):
                if not projection_is_learnable(getattr(row, "learning_source", {})):
                    return 2
                return 0 if _candidate_repetition_ready(
                    row, lesson_min_occurrences=lesson_min, hot_min_occurrences=hot_min) else 1

            eligible.sort(key=lambda row: (_queue_priority_tier(row), row.created_at, row.candidate_id))
            if binding_out is not None:
                from .candidate_models import MemoryScope
                from .promotion import _LONG_TERM_REF_PREFIX, _has_promoted_project_binding

                # pending 是晋升回执状态。旧写者丢账后由正式来源及绑定 CAS 重新确认。
                for row in rows:
                    if row.candidate_id in scan.get("retry", {}):
                        continue
                    # 冷归档仅保留定位字段，重试入口会按 ID 恢复证据并复核资格。
                    if _has_promoted_project_binding(row) or (
                        row.cold_detail_ref and row.status == "promoted" and row.proposed_action != "remove"
                        and row.promotion_ref.startswith(_LONG_TERM_REF_PREFIX)
                        and MemoryScope.from_value(row.scope).scope_type == "project"
                    ):
                        binding_out.append(row.candidate_id)
            if limit > 0:
                remaining = [references[row.candidate_id] for row in eligible[limit:]]
                partial = carry_partial or read_partial or bool(unknown_sources)
                cursor = {"scan": next_scan, "pending": remaining, "active": self._promotion_backlog_enabled(effective_config=live_cfg) and (bool(remaining) or not wrapped or partial),
                          "last_at": scanned_at or utc_now_iso(), **({"partial": True} if partial else {})}
                # 生产调用先尝试原晋升再发布；异常/退出时保留旧页，正式 CAS 负责幂等重验。
                if cursor_out is not None:
                    cursor_out.update(cursor)
                elif lease_id:
                    self.state_store.advance_candidate_scan(lease_id, cursor)
                else:
                    self._candidate_scan_cursor = cursor
                eligible = eligible[:limit]
            return [str(getattr(row, "candidate_id", "") or "") for row in eligible]
        except (BoundedCallExitUnconfirmedError, CuratorLeaseLostError):
            raise
        except Exception as exc:
            from .promotion import _UNCERTAIN_PROMOTION_ERRORS
            if isinstance(exc, _UNCERTAIN_PROMOTION_ERRORS):
                raise
            raise CuratorInputError("CURATOR_CANDIDATE_READ_FAILED") from exc

    def _promotion_backlog_enabled(self, *, effective_config: MemoryCuratorConfig | None = None):
        live_cfg = effective_config or self._effective_config()
        return live_cfg.auto_promotion_policy != "manual_only" and (
            self.promotion_callback is not None or self._promotion_batch_callback is not None)

    @staticmethod
    def _reseed_reservation_fits(current, next_cursor, retry, identifiers, retry_at):
        # false 的 JSON 表示最长，覆盖提交后可能留下的任一类义务。
        reserved = {**retry, **{cid: {"retry_at": retry_at, "binding_only": False} for cid in identifiers}}
        return all(len(json.dumps({**cursor, "active": True, "scan_active": False, "retry": reserved})) <= 32768
                   for cursor in (current, next_cursor))

    def _run_promotion_page(self, context, config, *, read_warnings, new_ids=None):
        if not self._promotion_backlog_enabled(effective_config=config):
            return 0, (), ()
        current = self.state_store.assert_lease(context.lease_id).candidate_scan_cursor
        params = inspect.signature(self._promote_eligible).parameters
        # 旧写者整体替换非空游标；空游标是初次运行，仍走原窗口。
        reseeding = "retry_out" in params and bool(current) and ("retry" not in current or "scan_active" not in current)
        if reseeding and "retry" not in current:
            current = {}
        retry = dict(current.get("retry", {}))
        started = _parse_time(context.started_at)
        retry_at = (started + timedelta(seconds=candidate_scan_cadence(config.interval_seconds))).isoformat(
            timespec="microseconds" if reseeding else "auto",
        )
        due = sorted(
            (cid for cid, item in retry.items() if _parse_time(item["retry_at"]) <= started),
            key=lambda cid: (retry[cid]["retry_at"], cid),
        )[:PROMOTION_BATCH_MAX_COUNT]
        # 持久队列满时先偿还欠账，避免为推进索引丢掉任何原候选。
        free = CANDIDATE_SCAN_MAX_RETRY_ENTRIES - len(retry)
        fresh = [cid for cid in dict.fromkeys(new_ids or ()) if cid not in retry]
        identifiers = fresh[:free]
        scan_active = current.get("scan_active", current.get("active"))
        next_cursor = {}
        recovered_bindings = []
        scan_limit = min(PROMOTION_BATCH_MAX_COUNT, free - len(identifiers))
        if scan_limit and (not current or reseeding or scan_active or new_ids is not None):
            backlog = self._pending_promotable_candidate_ids(
                limit=scan_limit, lease_id=context.lease_id, scanned_at=context.started_at,
                cursor_out=next_cursor, warnings_out=read_warnings, effective_config=config,
                binding_out=recovered_bindings if reseeding else None,
            )
            identifiers.extend(backlog)
        if reseeding and not self._reseed_reservation_fits(
            current, next_cursor, retry, (*identifiers, *due, *recovered_bindings), retry_at,
        ):
            # 完整候选已落库，缩小本页，在原位留下未登记的其余候选以便续扫。
            identifiers = []
            recovered_bindings.clear()
            next_cursor.clear()
            if free:
                identifiers = self._pending_promotable_candidate_ids(
                    limit=1, lease_id=context.lease_id, scanned_at=context.started_at,
                    cursor_out=next_cursor, warnings_out=read_warnings, effective_config=config,
                    binding_out=recovered_bindings,
                )
                if not self._reseed_reservation_fits(
                    current, next_cursor, retry, (*identifiers, *due, *recovered_bindings), retry_at,
                ):
                    identifiers = []
                    recovered_bindings.clear()
                    if retry:
                        next_cursor.clear()
                    else:
                        # 单条也无法写入账本，保留原候选并继续扫后面的义务。
                        read_warnings.append("CURATOR_CANDIDATE_RESEED_CURSOR_TOO_LARGE")
        cursor = next_cursor or {key: value for key, value in current.items() if key not in {"retry", "scan_active"}}
        if not next_cursor and cursor:
            cursor["active"] = bool(scan_active)
        if len(fresh) > free:
            cursor["active"] = True
        if "retry_out" not in params:
            result = self._promote_eligible(list(dict.fromkeys((*identifiers, *due))))
            if cursor:
                self.state_store.advance_candidate_scan(context.lease_id, cursor)
            return result

        ids = list(dict.fromkeys((*identifiers, *due, *recovered_bindings)))
        binding_ids = {cid for cid in due if retry[cid]["binding_only"]}
        binding_ids.update(recovered_bindings)
        retry_out = {}
        if ids:
            # 在正式提交前登记精确 ID，进程中断后可重读终态并只补写尚欠的绑定。
            reserved = {**retry, **{cid: {"retry_at": retry_at, "binding_only": cid in binding_ids} for cid in ids}}
            previous = {**current, "active": bool(scan_active or reserved), "retry": reserved}
            if not reseeding:
                previous["scan_active"] = bool(not current or scan_active)
            self.state_store.advance_candidate_scan(context.lease_id, previous)
        result = self._promote_eligible(
            ids, effective_config=config, retry_out=retry_out, due_ids=[*due, *recovered_bindings], binding_ids=binding_ids,
        )
        for cid in ids:
            retry.pop(cid, None)
        retry.update({cid: {"retry_at": retry_at, "binding_only": binding_only}
                      for cid, binding_only in retry_out.items()})
        if cursor or current or reseeding:
            scan_active = bool(cursor.get("active"))
            cursor.update(active=bool(retry or scan_active or (reseeding and not next_cursor)), retry=retry)
            if not reseeding or (next_cursor and not scan_active):
                cursor["scan_active"] = scan_active
            self.state_store.advance_candidate_scan(context.lease_id, cursor)
        return result

    # LLM: 晋升在同一租约内逐条重查排除；注入批量回调时按原序去重、以完整快照至多32条一批提交，绝不回退逐条执行；
    #   原短提交门的typed未知必须透传保欠账，不能变普通晋升警告。
    # 函数用途: 在显式批次上下文内晋升（批量优先，旧逐条回调兼容），成功后一次治理；未知执行原样透传并保留治理欠账。
    def _promote_eligible(
        self,
        candidate_ids: list[str],
        *,
        effective_config: MemoryCuratorConfig | None = None,
        retry_out: dict[str, bool] | None = None,
        due_ids: list[str] | tuple[str, ...] = (),
        binding_ids: set[str] | frozenset[str] = frozenset(),
    ) -> tuple[int, tuple[str, ...], tuple[dict, ...]]:
        from .promotion import (
            _UNCERTAIN_PROMOTION_ERRORS,
            _has_promoted_project_binding,
            promotion_batch,
        )
        from .promotion_supersede import automatic_promotion_policy

        live_cfg = effective_config or self._effective_config()
        batch_callback = self._promotion_batch_callback
        if live_cfg.auto_promotion_policy == "manual_only" or (
                self.promotion_callback is None and batch_callback is None):
            return 0, (), ()
        promoted = 0
        warnings: list[str] = []
        receipts: list[dict] = []
        retries = {} if retry_out is None else retry_out
        # 中断可能发生在正式提交与回执确认之间，已授权的绑定只按终态快照补写。
        binding_ids = set(binding_ids)
        snapshots = {}
        for cid in due_ids:
            row = self._read_promotion_candidate(cid, cid in binding_ids, warnings, retries)
            if row is None:
                continue
            if _has_promoted_project_binding(row):
                binding_ids.add(cid)
            elif cid in binding_ids or row.status not in {"pending_review", "approved"}:
                continue
            snapshots[cid] = row
        unavailable = set(due_ids) - snapshots.keys()
        candidate_ids = [cid for cid in dict.fromkeys(candidate_ids) if cid not in unavailable]
        if due_ids and not candidate_ids:
            return 0, tuple(dict.fromkeys(warnings)), ()
        binding_only = bool(binding_ids) and all(cid in binding_ids for cid in candidate_ids)
        batch_scope = nullcontext() if binding_only else promotion_batch(
            long_term=getattr(self.formal_memory_source, "long_term", None),
            candidates=self.candidate_service,
        )
        with batch_scope, automatic_promotion_policy(live_cfg.auto_promotion_policy):
            if batch_callback is not None:
                promoted = self._promote_eligible_batches(
                    candidate_ids, batch_callback, warnings, receipts, retries, binding_ids, snapshots,
                )
            else:
                for candidate_id in candidate_ids:
                    binding_only = candidate_id in binding_ids
                    try:
                        if not binding_only:
                            skipped, skip_warnings = self._recheck_exclusion_before_promotion(
                                candidate_id, row=snapshots.get(candidate_id), retries=retries,
                            )
                            warnings.extend(skip_warnings)
                            if skipped:
                                continue
                        result = self.promotion_callback(candidate_id)
                    except (*_UNCERTAIN_PROMOTION_ERRORS, CuratorLeaseLostError):
                        raise
                    except KeyError:
                        continue
                    except Exception:
                        retries[candidate_id] = binding_only
                        warnings.append("CURATOR_AUTO_PROMOTION_FAILED")
                        continue
                    promoted += _append_promotion_receipt(receipts, warnings, candidate_id, result)
        for receipt in receipts:
            cid = receipt["candidate_id"]
            if receipt.get("project_binding_status") == "pending":
                retries[cid] = receipt["status"] == "promoted"
            elif receipt["status"] != "missing" and receipt["reason_code"] in _RETRY_PROMOTION_CODES:
                retries[cid] = cid in binding_ids
        return promoted, tuple(dict.fromkeys(warnings)), tuple(receipts)

    def _read_promotion_candidate(self, candidate_id, binding_only, warnings, retries):
        from .promotion import _UNCERTAIN_PROMOTION_ERRORS

        try:
            return self.candidate_service.get(candidate_id)
        except (*_UNCERTAIN_PROMOTION_ERRORS, CuratorLeaseLostError):
            raise
        except KeyError:
            return None
        except Exception:
            retries[candidate_id] = binding_only
            warnings.append("CURATOR_AUTO_PROMOTION_FAILED")
            return None

    def _promote_eligible_batches(
        self, candidate_ids, batch_callback, warnings, receipts, retries, binding_ids, snapshots,
    ) -> int:
        promoted, chunk = 0, []
        for candidate_id in candidate_ids:
            binding_only = candidate_id in binding_ids
            row = snapshots.get(candidate_id)
            if not binding_only:
                skipped, skip_warnings = self._recheck_exclusion_before_promotion(candidate_id, row=row, retries=retries)
                warnings.extend(skip_warnings)
                if skipped:
                    continue
            if row is None:
                row = self._read_promotion_candidate(candidate_id, binding_only, warnings, retries)
            if row is None:
                continue
            chunk.append(row)
            if len(chunk) == PROMOTION_BATCH_MAX_COUNT:
                promoted += self._promote_candidate_chunk(tuple(chunk), batch_callback, warnings, receipts, retries, binding_ids)
                chunk = []
        if chunk:
            promoted += self._promote_candidate_chunk(tuple(chunk), batch_callback, warnings, receipts, retries, binding_ids)
        return promoted

    def _promote_candidate_chunk(self, chunk, batch_callback, warnings, receipts, retries, binding_ids) -> int:
        from .promotion import _UNCERTAIN_PROMOTION_ERRORS

        try:
            results = tuple(batch_callback(chunk))
            if len(results) != len(chunk):
                raise ValueError("promotion batch result count mismatch")
        except (*_UNCERTAIN_PROMOTION_ERRORS, CuratorLeaseLostError):
            raise
        except Exception:
            retries.update({row.candidate_id: row.candidate_id in binding_ids for row in chunk})
            warnings.append("CURATOR_AUTO_PROMOTION_FAILED")
            return 0
        return sum(_append_promotion_receipt(receipts, warnings, row.candidate_id, result)
                   for row, result in zip(chunk, results, strict=True))

    # LLM: 名单不可读时不晋升（fail-closed）；命中候选补一次标记同步，让后续人工路径也看到排除；
    #   判定只看结构化 refs 与通道绑定，不解析正文（2907）。
    # 函数用途: 晋升前用最新名单复核一条候选，返回 (是否跳过, 警告)。
    def _recheck_exclusion_before_promotion(self, candidate_id: str, *, row=None, retries=None) -> tuple[bool, list[str]]:
        excluded_ids, unreadable = self._learning_exclusions_for_run()
        if unreadable:
            if retries is not None:
                retries[candidate_id] = False
            return True, ["learning_exclusions_unreadable"]
        if not excluded_ids:
            return False, []
        if row is None:
            warnings = []
            row = self._read_promotion_candidate(candidate_id, False, warnings, {} if retries is None else retries)
            if row is None:
                return True, warnings or ["CURATOR_AUTO_PROMOTION_FAILED"]
        from .learning_exclusions import candidate_exclusion_report
        report = candidate_exclusion_report(conversation_store=self.conversation_store, rows=[row],
                                            excluded_conversation_ids=excluded_ids)
        diagnostics = [item["code"] for item in report["errors"]]
        if candidate_id in report["unknown_candidate_ids"]:
            if retries is not None:
                retries[candidate_id] = False
            return True, diagnostics
        if candidate_id not in report["excluded_candidate_ids"]:
            return False, diagnostics
        warnings = [*diagnostics, *self._sync_learning_exclusions(excluded_ids)]
        revision = self._read_exclusions_revision()
        if revision:
            warnings.append(f"learning_exclusions_revision:{revision}")
        return True, warnings

    # LLM: 名单修订号随名单文件持久化（append 有新增时 +1）；提交前记录本次判定基于哪一版名单，
    #   供运行审计回溯。依赖未注入或读取失败按 0（不阻断，判定本身始终用最新名单重读）。
    # 函数用途: 读取名单修订号。
    def _read_exclusions_revision(self) -> int:
        reader = self.learning_exclusions_revision
        if reader is None:
            return 0
        try:
            return int(reader() or 0)
        except Exception:
            return 0


# LLM: 一次触发的运行编排与按组取模型：run 按会话主代理模型分组依次跑完整运行（_run_once 负责恢复、租约和失败记账），
#   _extract_for_route 用本组模型提取并在确定性失败时用 owner 默认模型补跑一次；本组模型此前连续连不上时直接改用默认模型。
#   原来源缺失或运输/物理退出未结原样上抛，不能经普通失败、默认补跑或 lease 退役放回责任；只经 _execute/_commit_failure 等原链
#   读写账本，不直接碰 Daily/Candidate；改动同步 test_curator_thread_model_routing.py 与 test_memory_curator_v2.py。
# 类用途: 提供 Curator 一次触发的分组运行和按组选模型的提取。
class _CuratorRunMixin:
    # LLM: 按宿主会话模型分组逐组运行（租约、提取、事务提交），不从模型正文推测派工或正式批准；
    #   成功且还有组没处理才接着跑下一组，最多 CURATOR_MODEL_GROUP_MAX_COUNT 组；任何一组没成功就停在那组，
    #   已提交的组不会重复落账，那组游标不动、按原规则安全重放。没有路由时只跑一次，与改动前一致。
    # 函数用途: 显式或自动执行 Curator（可能连续处理几组会话）并返回汇总后的无正文运行摘要。
    # 函数用途: 在原请求仍开放时开始策展，保留既有到期调度、按组提取和用户正式确认。
    def run(
        self,
        *,
        reason: str,
        force: bool = False,
        now: datetime | None = None,
        precollected_batch: _PrecollectedBatch | None = None,
        scheduled: bool = False,
        date_replay=None,
    ) -> CuratorRunResult:

        from ..user_space.managed_owner_generation import require_managed_owner_generation

        require_managed_owner_generation("request_admission")
        if self.dependencies.provider_ready and not self.dependencies.provider_ready(now):
            return self._result(status="not_due", reason=reason)
        results: list[CuratorRunResult] = []
        remaining = 1
        while remaining and len(results) < CURATOR_MODEL_GROUP_MAX_COUNT:
            if results:
                check_maintenance_admission()
            options = {"precollected_batch": precollected_batch} if precollected_batch is not None else {}
            result, remaining = self._run_once(
                reason=reason, force=force, now=now, scheduled=scheduled, date_replay=date_replay, **options,
            )
            if date_replay is not None or scheduled and reason == "daily_finalize":
                remaining = 0
            precollected_batch = None
            results.append(result)
            if result.status != "succeeded":
                break
        return combined_run_result(results)

    # LLM: 恢复/领取同锁，普通失败保持原分类；原端口缺失/运输或物理退出未结必须原样上抛，不补无租约失败审计。
    # 函数用途: 原子领取后复核配置；变更则无业务写地释放旧预算租约，否则交待复核批次执行。
    def _run_once(
        self,
        *,
        reason: str,
        force: bool = False,
        now: datetime | None = None,
        precollected_batch: _PrecollectedBatch | None = None,
        scheduled: bool = False,
        date_replay=None,
    ) -> tuple[CuratorRunResult, int]:
        live_cfg = self._effective_config()
        if not live_cfg.enabled and not force:
            return self._result(status="disabled", reason=reason), 0
        config_revision = live_cfg.revision()
        try:
            current = _localized_now(now, self.timezone_name) if scheduled else now
            window = max(0.0, current.timestamp() - live_cfg.interval_seconds) if scheduled else 0.0
            acquired = self.committer.recover_and_acquire(CuratorLeaseRequest(
                reason, config_revision, _lease_seconds(live_cfg), current,
                first_enable_after=window,
                finalize_timezone=self.timezone_name,
                finalize_hour=live_cfg.daily_finalize_hour if scheduled and reason == "daily_finalize" else None,
                finalize_window=live_cfg.interval_seconds,
            ))
        except BoundedCallExitUnconfirmedError:
            raise
        except CuratorStateCorruptError as exc:
            # 崩溃恢复阶段也读 state: 损坏同样隔离留证, 不进无落账的 unleased 路径。
            return self._corrupt_failure(reason, exc), 0
        except Exception as exc:
            return self._unleased_failure(
                reason, "CURATOR_COMMIT_RECOVERY_FAILED", recovery_error=exc,
            ), 0
        if acquired is None:
            return self._result(status="busy", reason=reason), 0
        context = _run_context(reason, *acquired)
        if config_revision != self._effective_config().revision():
            from .curator_lease import release_curator_lease

            release_curator_lease(self.state_store, context.lease_id)
            return self._result(status="not_due", reason=reason), 0
        context.route["_effective_config"] = live_cfg
        if scheduled:
            context.route["scheduled"] = True
        if date_replay is not None:
            if date_replay not in context.state_before.pending_local_dates:
                from .curator_lease import release_curator_lease

                release_curator_lease(self.state_store, context.lease_id)
                return self._result(status="not_due", reason=reason), 0
            context.route["date_replay"] = date_replay
        finalized = acquired[1].get("finalize_date")
        if finalized:
            context.route["finalize_date"] = finalized
            context.route["finalize_work"] = next(
                item for item in context.state_before.pending_local_dates
                if item["date"] == finalized and item["source_range"]["kind"] == "finalize"
            )
        from .curator_lease import curator_lease_interruption_guard

        with curator_lease_interruption_guard(self.state_store, context.lease_id):
            options = {"precollected_batch": precollected_batch} if precollected_batch is not None else {}
            return self._run_leased(context, **options)

    # LLM: 原运输和独立物理退出未结先于普通失败处理；心跳 stop 标记仍读原异常字典，任何未确认都不能经 commit_failure 清租约。
    # 函数用途: 持心跳执行并转交可复用快照；正常收尾才释放，未结时保原对象和持久责任。
    def _run_leased(self, context: _RunContext, *, precollected_batch: _PrecollectedBatch | None = None) -> tuple[CuratorRunResult, int]:
        from .curator_lease import (
            curator_lease_heartbeat,
            lease_exception_metadata,
            release_curator_lease,
            retire_curator_lease,
        )

        def release(result):
            release_curator_lease(self.state_store, context.lease_id)
            return result, int(context.route.get("remaining", 0) or 0)

        def settle(operation, *, deferred_result=None):
            try:
                return commit_transition_gate(operation, owner="memory_curator", watermark=context.lease_id,
                                              curator_closeout=True)
            except BackgroundCommitRefused:
                return deferred_result or (self._result(status="not_due", reason=context.reason), 0)

        def recovery_failure(exc):
            # 回滚未知时保留事务标识；常规失败写入会清租约且改写前镜像。
            retire_curator_lease(self.state_store, context.lease_id)
            _LOGGER.warning(
                "CURATOR_COMMIT_RECOVERY_FAILED error_type=%s effect_outcome=unknown "
                "next_action=retry curator recovery after lease expiration", type(exc).__name__,
            )
            return CuratorRunResult(
                run_id=context.run_id,
                status="failed",
                reason=context.reason,
                provider=str(context.route.get("provider", self.provider_name)),
                model=str(context.route.get("model", self.model_name)),
                failure_code="CURATOR_COMMIT_RECOVERY_FAILED",
                warnings=(_recovery_failure_warning(exc),),
            ), 0

        live_cfg = _context_config(self, context)
        try:
            with curator_lease_heartbeat(self.state_store, context.lease_id, _lease_seconds(live_cfg)):
                options = {"precollected_batch": precollected_batch} if precollected_batch is not None else {}
                result = self._execute(context, **options)
        except BoundedCallExitUnconfirmedError:
            raise
        except BackgroundCommitRefused:
            return settle(lambda: release(self._result(status="not_due", reason=context.reason)))
        except CuratorCommitRecoveryError as exc:
            if lease_exception_metadata(exc).get("lease_heartbeat_stop_error_class"):
                raise
            return settle(lambda error=exc: recovery_failure(error))
        except Exception as exc:
            if lease_exception_metadata(exc).get("lease_heartbeat_stop_error_class"):
                raise
            return settle(lambda error=exc: (self._commit_failure(context, error), 0))
        committed = (result, int(context.route.get("remaining", 0) or 0)) if "committed_cursor" in context.route else None
        return settle(lambda: release(result), deferred_result=committed)

    # LLM: 原端口/运输及物理退出未结只按 canonical 类型原样抛出，不能被 schema 分类赋予默认模型补跑资格；其余分组规则不变。
    #   用本组模型提取并校验；会话自己的模型在提取/校验阶段确定性失败（CURATOR_DEFAULT_FALLBACK_CODES）且不是默认组时，
    #   本次运行内用 owner 默认模型补跑一次：此时还没写任何东西，幂等不受影响；成功后运行记录写实际用的默认模型并加
    #   curator_thread_model_failed:<码>，补跑也失败就按这次运行记一次失败（熔断按运行计，不按尝试计）。每组每次最多补跑一次。
    #   本组模型此前已连续连不上（_transient_fallback 判定）时，这次不再试它，直接用默认模型。
    # 函数用途: 提取并校验当前组，只有原确定性解析失败可补跑默认模型，未结责任不重放。
    def _extract_for_route(self, context: _RunContext, batch: CuratorInputBatch):
        route = context.route
        transient = self._transient_fallback(context, batch)
        if transient is not None:
            return transient
        try:
            return self._extract_with(route.get("backend", self.backend), context, batch)
        except BoundedCallExitUnconfirmedError:
            raise
        except Exception as exc:
            code = _failure_code(exc)
            default = route.get("default")
            if default is None or route.get("is_default", True) or not (code in CURATOR_DEFAULT_FALLBACK_CODES or _is_deterministic_thread_model_rejection(exc)):
                raise
            route["failure_warnings"] = (f"curator_thread_model_failed:{code}",)
        result = self._extract_with(default.backend, context, batch)
        route.update(provider=default.provider, model=default.model,
                     fallback_warnings=(f"curator_thread_model_failed:{code}",))
        return result

    # LLM: 只对非默认组：本组历史（group_breaker_history 按会话自己的模型身份筛）最近连续“阈值”次在同一起始游标上
    #   连接类失败时，这次直接用 owner 默认模型提取（阈值平时 CURATOR_TRANSIENT_FALLBACK_FAILURE_COUNT；上一次推进本组游标的
    #   就是这种默认补跑时降到 CURATOR_TRANSIENT_REPEAT_FALLBACK_FAILURE_COUNT，见 curator_routing.transient_fallback_code）。运行身份
    #   先改成默认模型：成功与失败都记在默认模型名下，默认模型自己的瞬时失败照旧退避、确定性失败照旧按它自己的历史熔断；
    #   本组历史不被它打断，所以默认模型没成功前每次都直接用它。成功与失败记录都带 curator_thread_model_failed:<码>:transient。
    #   读运行账出错按没达到处理（照常试本组模型）。不是按组隔离的熔断，不改退避口径。
    # 函数用途: 本组模型此前连续连不上时改用默认模型提取并返回结果；不需要时返回 None。
    def _transient_fallback(self, context: _RunContext, batch: CuratorInputBatch):
        route = context.route
        default = route.get("default")
        if default is None or route.get("is_default", True) or "threads" not in route:
            return None
        try:
            rows = self.run_log.recent_finished(CURATOR_TRANSIENT_FALLBACK_FAILURE_COUNT * CURATOR_MODEL_GROUP_MAX_COUNT)
        except Exception:
            return None
        view = group_cursor_view(tuple(route["threads"]), bool(route.get("include_audit")))
        history = group_breaker_history(rows, (str(route.get("provider", "")), str(route.get("model", ""))), view)
        cursor = _cursor_payload(context.state_before.per_thread_cursors, context.state_before.last_processed_audit_event_id)
        code = transient_fallback_code(cursor, history, view)
        if not code:
            return None
        warning = transient_fallback_warning(code)
        route.update(provider=default.provider, model=default.model, failure_warnings=(warning,))
        result = self._extract_with(default.backend, context, batch)
        route["fallback_warnings"] = (warning,)
        return result

    # LLM: 提取可能因超时按比例缩批重试，返回的 batch 才是真正喂给模型的输入快照：证据验证、processed 前缀和游标推进
    #   都必须按同一快照计算。会话头绑定必须包住整次提取（后台线程没有前台 ContextVar，bounded_call 会复制这里的值）。
    # 函数用途: 用指定后端提取一次并按同一输入快照校验。
    def _extract_with(self, backend: object, context: _RunContext, batch: CuratorInputBatch):
        live_cfg = _context_config(self, context)
        from ..backends import provider_availability as availability

        key = context.route.get("availability_key") if backend is context.route.get("backend") else ""
        with provider_session_scope((self.owner_id,), context.run_id), availability.one_attempt(key):
            try:
                attempt = extract_with_retries(backend, live_cfg, batch)
            except Exception as exc:
                availability.record_failure(key, availability.failure_kind(exc), exc, time.time())
                raise
        return attempt, validate_extraction(attempt.extraction, attempt.batch, owner_id=self.owner_id,
            tool_verifier=self.dependencies.tool_evidence_verifier)


# LLM: Gateway 维护、CLI、compact、任务完成及生命周期信号共用此唯一后台记忆提取服务，不另建提取链。
# 类用途: 执行一个 owner 的增量 Daily/Candidate 策展闭环。
class MemoryCuratorService(
    _CuratorRunMixin,
    _CuratorExecutionMixin,
    _CuratorExclusionMixin,
    _CuratorPromotionMixin,
    _CuratorLifecycleMixin,
):
    # LLM: 构造只接线既有规范服务并建立事务协调器，不启动线程、守护进程或第二个调度器。
    # 函数用途: 初始化唯一 Curator 服务及其可恢复提交器。
    def __init__(
        self,
        *,
        config: MemoryCuratorConfig,
        dependencies: MemoryCuratorDependencies,
    ) -> None:
        self.config = config
        self.dependencies = dependencies
        self.backend = dependencies.backend
        self.conversation_store = dependencies.conversation_store
        self.audit_dir = Path(dependencies.audit_dir)
        self.state_store = dependencies.state_store
        self.daily_store = dependencies.daily_store
        self.candidate_service = dependencies.candidate_service
        self.run_log = dependencies.run_log
        self.runs_dir = self.run_log.runs_dir
        self.identity = dependencies.identity
        self.provider_name = self.identity.provider or str(
            getattr(self.backend, "name", "") or ""
        )
        self.model_name = self.identity.model
        self.owner_id = self.identity.owner_id.strip()
        self.timezone_name = self.identity.timezone_name.strip()
        self.formal_memory_source = dependencies.formal_memory_source
        self.tool_reference_source = dependencies.tool_reference_source
        self.promotion_callback = dependencies.promotion_callback
        self._promotion_batch_callback = dependencies.promotion_batch_callback
        self.migration_service = dependencies.migration_service
        self.learning_exclusions = dependencies.learning_exclusions
        self.learning_exclusions_revision = dependencies.learning_exclusions_revision
        self.persona = dependencies.persona
        self.daily_index = dependencies.daily_index
        self.config_provider = dependencies.config_provider
        self._init_config = config
        self._init_provider_config: MemoryCuratorConfig | None = None
        self._pinned_init_fields: frozenset[str] = frozenset()
        if callable(self.config_provider):
            try:
                raw_init = self.config_provider()
            except Exception:
                raw_init = None
            if raw_init is not None and not isinstance(raw_init, MemoryCuratorConfig):
                parsed_init = MemoryCuratorConfig.from_agent_config(raw_init)
                self._init_provider_config = parsed_init
                if hasattr(raw_init, "config_sources"):
                    self._pinned_init_fields = frozenset(
                        dst_attr
                        for src_attr, dst_attr in _CONFIG_PROVIDER_ATTR_MAP
                        if hasattr(raw_init, src_attr)
                        and getattr(config, dst_attr) != getattr(parsed_init, dst_attr)
                    )
        self.committer = CuratorBatchCommitter(
            candidate_service=self.candidate_service,
            daily_store=self.daily_store,
            state_store=self.state_store,
            run_log=self.run_log,
        )
        try:
            transactions_dir = self.committer.transactions_dir
            recovery_needed = transactions_dir.is_symlink()
            if not recovery_needed:
                # Path.iterdir 在支持的解释器上可能先读取整目录；这里只探一条。
                with os.scandir(transactions_dir) as entries:
                    recovery_needed = next(entries, None) is not None
            if recovery_needed:
                self.committer.recover_incomplete()
        except Exception as exc:
            _LOGGER.warning(
                "CURATOR_STARTUP_RECOVERY_FAILED: incomplete curator batch recovery failed during service init; "
                "error_type=%s; error=%s; effect_outcome=not_started; "
                "next_action=inspect curator state and run_log files before running memory curation",
                type(exc).__name__,
                exc,
            )

    # LLM: 人工恢复必须同时核对隔离副本完整性与成功审计游标；验证失败拒绝写入，成功后先恢复状态再移除隔离哨兵并如实记录审计是否写成。
    # 函数用途: 从权威成功审计链重建损坏状态，提供 CLI 显式人工恢复入口。
    def recover(self) -> dict[str, object]:
        """人工恢复通道(CLI memory curator recover): 凭权威审计链重建 state 解除隔离。

        审计 seq1477 门槛2: 恢复须结构化/幂等/可审计, 不能由普通文本或「删哨兵」
        单步触发。校验链(全部通过才执行任何写):
          1. 隔离副本存在且 sha256 与哨兵一致(隔离完整性/防篡改)
          2. run_log 存在成功审计 → 恢复点 = 最后一条成功 cursor_after(权威连续
             账本; 损坏 run 被 fail-closed 从不 commit, 不可能越界推进成功链)
          3. 副本可解析时其游标与最后成功审计等值(双向证明); 不等 → 拒绝转人工
        全部通过 → 重建 state(游标=权威点, 清不可信 lease, 保留可解析副本的
        pending/last_* 字段) → 先原子写 state 再删哨兵 → 恢复事件以
        recovered_rollback/recovery 形态落 run_log 审计。
        任一校验失败 → 拒绝执行(refused + 结构化原因), 不伪造自愈成功。
        """
        evidence = self.state_store.corrupt_evidence()
        if evidence is None:
            return {"status": "noop", "reason": "no_quarantine_marker"}
        # 1. 隔离副本完整性: 存在 + hash 与哨兵一致
        quarantine_path = self.state_store.path.parent / str(
            evidence.get("quarantine_path") or ""
        )
        if not quarantine_path.is_file():
            return {
                "status": "refused",
                "reason": "quarantine_copy_missing",
                "evidence": _recover_evidence_summary(evidence),
            }
        if _sha256_file(quarantine_path) != str(evidence.get("original_sha256") or ""):
            return {
                "status": "refused",
                "reason": "quarantine_copy_mismatch",
                "evidence": _recover_evidence_summary(evidence),
            }
        # 2. 权威审计链: 成功记录按时间升序, 恢复点 = 最后一条 cursor_after
        try:
            succeeded = [r for r in self.run_log.list() if r.status == "succeeded"]
        except BoundedCallExitUnconfirmedError:
            raise
        except (RuntimeError, ValueError, OSError):
            return {"status": "refused", "reason": "cursor_audit_chain_invalid", "evidence": _recover_evidence_summary(evidence)}
        if not succeeded:
            return {
                "status": "refused",
                "reason": "no_authoritative_audit",
                "evidence": _recover_evidence_summary(evidence),
            }
        last_success = succeeded[-1]
        authoritative = last_success.cursor_after
        if not isinstance(authoritative, dict) or not authoritative:
            return {
                "status": "refused",
                "reason": "no_authoritative_cursor",
                "evidence": _recover_evidence_summary(evidence),
            }
        # 3. 副本可解析时: 游标与审计链双向等值(未分裂/未越界)
        copy_payload: dict[str, object] | None = None
        try:
            report = read_json_object_report(
                quarantine_path, context="memory_curator.quarantine_copy"
            )
            if not report.load_error:
                copy_payload = report.payload
        except Exception:  # noqa: BLE001 副本解析失败不阻断(走纯审计重建)
            copy_payload = None
        if isinstance(copy_payload, dict):
            copy_cursors = copy_payload.get("per_thread_cursors")
            auth_cursors = authoritative.get("per_thread_cursors")
            if isinstance(copy_cursors, dict) and copy_cursors != auth_cursors:
                return {
                    "status": "refused",
                    "reason": "cursor_mismatch_with_audit",
                    "evidence": _recover_evidence_summary(evidence),
                }
            copy_audit = copy_payload.get("last_processed_audit_event_id")
            auth_audit = authoritative.get("last_audit_event_id")
            if (
                copy_audit is not None
                and str(copy_audit or "") != str(auth_audit or "")
            ):
                return {
                    "status": "refused",
                    "reason": "audit_event_id_mismatch",
                    "evidence": _recover_evidence_summary(evidence),
                }
        # 4. 重建 state: 游标/审计 = 权威链; 副本可解析时保留 pending/last_* 字段
        restored = _recovered_state(copy_payload, authoritative, last_success, succeeded)
        if restored is None:
            return {
                "status": "refused",
                "reason": "restored_state_invalid",
                "evidence": _recover_evidence_summary(evidence),
            }
        # 5. 原子落回 + 删哨兵(最后一步), 然后写恢复审计
        recovered_at = utc_now_iso()
        try:
            self.state_store.restore_after_recovery(
                restored, sentinel_evidence=evidence
            )
        except CuratorStateCorruptError as exc:
            return {
                "status": "refused",
                "reason": str(exc.error_class or "restore_failed"),
                "evidence": _recover_evidence_summary(evidence),
            }
        audit_ok = True
        try:
            self.run_log.append(
                CuratorRunRecord(
                    run_id="memory-curator-recover-" + uuid.uuid4().hex,
                    lease_id="",
                    status="recovered_rollback",
                    phase="recovery",
                    reason="admin",
                    provider=self.provider_name,
                    model=self.model_name,
                    started_at=recovered_at,
                    finished_at=recovered_at,
                    cursor_after=dict(authoritative),
                    recovery={
                        "kind": "manual_from_quarantine",
                        "sentinel_sha256": str(evidence.get("original_sha256") or ""),
                        "quarantine_path": str(evidence.get("quarantine_path") or ""),
                        "error_class": str(evidence.get("error_class") or ""),
                        "restored_from_run_id": last_success.run_id,
                        "restored_at": recovered_at,
                    },
                )
            )
        except Exception:  # noqa: BLE001 审计写失败不阻断已完成的恢复, 如实标注
            audit_ok = False
        return {
            "status": "recovered",
            "reason": "restored_from_authoritative_audit",
            "restored_from_run_id": last_success.run_id,
            "audit_recorded": audit_ok,
            "evidence": _recover_evidence_summary(evidence),
        }

    # LLM: 状态入口只暴露配置和持久健康，不返回提示词、模型响应、正式记忆、候选或用户正文。
    # 函数用途: 为 CLI/doctor 读取 Curator 当前配置与 state。
    def status(self) -> dict[str, object]:
        live_cfg = self._effective_config()
        state = self.state_store.load()
        return {
            "enabled": live_cfg.enabled,
            "provider": self.provider_name,
            "model": self.model_name,
            "config": {
                "interval_seconds": live_cfg.interval_seconds,
                "turn_threshold": live_cfg.turn_threshold,
                "batch_message_limit": live_cfg.batch_message_limit,
                "max_input_chars": live_cfg.max_input_chars,
                "timeout_seconds": live_cfg.timeout_seconds,
                "max_retries": live_cfg.max_retries,
                "daily_finalize_hour": live_cfg.daily_finalize_hour,
                "auto_promotion_policy": live_cfg.auto_promotion_policy,
            },
            "state": state.to_dict(),
        }


# LLM: 提交前绑定宿主Daily、候选、精确游标及无正文告警；拒绝观察仅保留目标约束，不能恢复模型正文。
# cursor advancement, and non-content warnings before transaction construction.
# 类用途: 保存一次验证后、尚未落盘的 Curator 批次。
@dataclass(frozen=True)
class _PreparedOutputs:
    daily_events: tuple[DailyMemoryEvent, ...]
    candidates: tuple[CandidateObservation, ...]
    cursor: CuratorCursorAdvance
    warnings: tuple[str, ...]
    rejected_target_bindings: tuple[dict[str, object], ...] = ()


# LLM: 只读候选账本，用提交同一个合并函数预演：撞上已有观察身份但类型化主题不同的单条候选被剔除，
#   同批拒绝版本约束先进入纯预演；冲突记结构化警告，其余照常整批提交，游标仍按处理声明推进。
#   预演与提交之间若有别处写入造成新冲突，提交仍按原严格语义失败（极少见，由重放熔断兜底）。
# 函数用途: 提交前剔除会让整批失败的观察身份冲突候选。
def _without_identity_conflicts(candidate_service: CandidateService, prepared: _PreparedOutputs) -> _PreparedOutputs:
    if not prepared.candidates:
        return prepared
    kept, dropped = candidate_service.filter_observation_conflicts(prepared.candidates,
        rejected_bindings=prepared.rejected_target_bindings)
    if not dropped:
        return prepared
    _LOGGER.warning("memory curator dropped %d candidate(s) whose observation identity conflicts", dropped)
    warnings = (*prepared.warnings[: RUN_WARNINGS_MAX_COUNT - 1], f"curator_candidate_identity_conflict_dropped:{dropped}")
    return replace(prepared, candidates=kept, warnings=warnings)


# LLM: 组合根注入的路由器只读解析各会话的主代理模型（ConversationThread.model_profile_id），这里只按结果切子批，
#   并把本组的后端、provider/model、会话、是否带审计、剩余组数和兜底警告记进 context.route，供提取、记账和熔断使用。
#   路由器为 None（指定了整理档案、旧调用方）时原样返回，全批用服务实例的 backend，与改动前一致。
# 函数用途: 按会话模型给这一次运行挑出那组会话，返回只含这组的输入。
def _apply_route(
    context: _RunContext,
    batch: CuratorInputBatch,
    router: Callable[[tuple[str, ...]], CuratorModelRouting] | None,
) -> CuratorInputBatch:
    if router is None:
        return batch
    routing = router(tuple(dict.fromkeys(item.thread_id for item in batch.messages)))
    routed = route_batch(batch, routing)
    context.route.update(
        backend=routed.route.backend, provider=routed.route.provider, model=routed.route.model,
        availability_key=routed.route.availability_key,
        default=routing.default, is_default=routed.include_audit, threads=routed.thread_ids,
        include_audit=routed.include_audit, remaining=routed.remaining_groups, warnings=routed.warnings,
    )
    return routed.batch


# LLM: 只读最近的运行账；本次是确定性失败（提交被拒/输出解析失败），且之前紧挨着的几次都在同一起始游标上
#   确定性失败时，state 改记 CURATOR_REPLAY_BREAKER_OPEN（退避一小时，发现层同源），运行账保留真实失败码并加
#   curator_replay_breaker_open:<真实失败码> 警告，打日志告警。读运行账出错时不熔断，按原失败码处理。
# 函数用途: 判断同一批输入的重放是否达到上限，返回写进 state 的失败码与要加的运行账警告。
def _replay_breaker(run_log: CuratorRunLog, context: _RunContext, failure_code: str) -> tuple[str, tuple[str, ...]]:
    if not curator_replay_deterministic(failure_code):
        return failure_code, ()
    route = context.route
    grouped = "threads" in route
    try:
        # 按会话模型分组时多读几条再筛本组历史：别的组夹在中间的运行不打断本组的确定性失败计数。
        count = (CURATOR_REPLAY_BREAKER_FAILURE_COUNT - 1) * (CURATOR_MODEL_GROUP_MAX_COUNT if grouped else 1)
        previous = run_log.recent_finished(count)
    except Exception:
        return failure_code, ()
    cursor = _cursor_payload(context.state_before.per_thread_cursors, context.state_before.last_processed_audit_event_id)
    view = None
    if grouped:
        view = group_cursor_view(tuple(route["threads"]), bool(route.get("include_audit")))
        previous = group_breaker_history(previous, (str(route.get("provider", "")), str(route.get("model", ""))), view)
    if not curator_replay_breaker_tripped(failure_code, cursor, previous, view):
        return failure_code, ()
    _LOGGER.warning("memory curator replay breaker open: the same input failed %d times in a row (%s)",
                    CURATOR_REPLAY_BREAKER_FAILURE_COUNT, failure_code)
    return CURATOR_REPLAY_BREAKER_OPEN, (f"curator_replay_breaker_open:{failure_code}",)


# LLM: 熔断后的每次重放复用超时缩批前缀，按连续失败次数逐次加深；游标只推进成功前缀，舍弃的尾部留在原游标后零丢失。
# 函数用途: 让熔断中的同一批输入以更短前缀重试而不是原样重放整批，并返回是否已到每类一条的下限。
def _breaker_replay_batch(context: _RunContext, batch: CuratorInputBatch) -> tuple[CuratorInputBatch, bool, tuple[str, ...]]:
    state = context.state_before
    if state.last_failure_code != CURATOR_REPLAY_BREAKER_OPEN:
        return batch, False, ()
    shrunk = batch
    for _ in range(max(1, int(state.consecutive_failures or 0) - CURATOR_REPLAY_BREAKER_FAILURE_COUNT + 1)):
        shrunk = shrink_batch_for_timeout(shrunk) or shrunk
    return shrunk, shrink_batch_for_timeout(shrunk) is None, (
        f"curator_replay_breaker_shrunk:messages={len(batch.messages)}->{len(shrunk.messages)},"
        f"audit={len(batch.audit_events)}->{len(shrunk.audit_events)}",)


# LLM: 仅用于下限批仍解析失败：队首消息/审计按既有跳过游标提交，原文仍留在会话与审计账，运行账记准确身份供复核。
# 函数用途: 把下限批改成跳过队首的空批次，返回待提交批次与无正文警告。
def _quarantine_breaker_floor(batch: CuratorInputBatch) -> tuple[CuratorInputBatch, str]:
    head, event = batch.messages[:1], batch.audit_events[:1]
    skipped = {**batch.skipped_message_cursors, **{item.thread_id: item.message_id for item in head}}
    warning = ("curator_replay_breaker_quarantined:"
               + ",".join([*(f"message={item.thread_id}/{item.message_id}" for item in head),
                           *(f"audit={item.event_id}" for item in event)]))[:RUN_WARNING_MAX_CHARS]
    _LOGGER.warning("memory curator quarantined the breaker floor input: %s", warning)
    return replace(batch, messages=(), audit_events=(), skipped_message_cursors=skipped,
                   skipped_audit_cursor=event[0].event_id if event else batch.skipped_audit_cursor), warning


# 审计类输入（审计账、审计会话核对、工具引用）读取错误的上下文前缀；其余增量输入读取错误都归消息类。
_AUDIT_LOAD_ERROR_CONTEXTS = ("memory_curator.audit", "memory_curator.tool_reference")


# LLM: 输入读取失败熔断后原样重放只会每小时同样失败一次、挡住全部新输入。熔断已开、且读取错误只落在审计类或只落在
#   消息类时，本轮只去掉坏的那一类：它的游标不动、原文不跳过，下轮照常重读；健康的那类照常提炼提交。上一轮刚以同一
#   警告隔离成功时继续隔离，不必再失败三次、等熔断一小时。两类都坏时没有可推进的部分，仍按原输入失败处理。
# 函数用途: 判断本轮能否隔离坏的那一类输入，返回隔离后的批次与运行账警告；不能隔离时返回 None。
def _isolate_breaker_load_errors(run_log: CuratorRunLog, context: _RunContext,
                                 batch: CuratorInputBatch) -> tuple[CuratorInputBatch, str] | None:
    audit_errors = sum(str(item.get("context") or "").startswith(_AUDIT_LOAD_ERROR_CONTEXTS) for item in batch.load_errors)
    if 0 < audit_errors < len(batch.load_errors):
        return None
    family = "audit" if audit_errors else "messages"
    warning = f"curator_replay_breaker_isolated:{family}:{_load_error_code(batch.load_errors)}"[:RUN_WARNING_MAX_CHARS]
    breaker_open = context.state_before.last_failure_code == CURATOR_REPLAY_BREAKER_OPEN
    if not breaker_open:
        try:
            previous = run_log.recent_finished(1)
        except Exception:
            return None
        if not previous or previous[0].status != "succeeded" or warning not in previous[0].warnings:
            return None
    _LOGGER.log(logging.WARNING if breaker_open else logging.DEBUG,
                "memory curator kept unreadable %s input at its cursor and continued with the rest: %s", family, warning)
    if family == "audit":
        return replace(batch, audit_events=(), skipped_audit_cursor="", load_errors=()), warning
    return replace(batch, messages=(), skipped_message_cursors={}, load_errors=()), warning


# LLM: 空批次与正常批次共用提交对象和租约释放；被拒目标绑定独立于学习候选，不获得正式晋升资格。
# release their lease without a second path; host-only rejected bindings bypass learning/promotion attribution.
# 函数用途: 将验证后的 extraction 转成宿主持有的提交对象。
def _prepare_outputs(
    context: _RunContext,
    batch: CuratorInputBatch,
    extraction: CuratorExtraction | None,
    *,
    owner: str = "",
) -> _PreparedOutputs:
    state = _date_input_state(context)
    if extraction is None:
        # 空批次也要消费「整段被排除」的消息与 audit 游标，否则同一排除窗口会被反复扫描。
        cursor = CuratorCursorAdvance(
            {**state.per_thread_cursors, **batch.skipped_message_cursors},
            batch.skipped_audit_cursor or state.last_processed_audit_event_id,
            0,
            0,
        )
        return _PreparedOutputs((), (), cursor, ("no_new_experience",))
    cursor = next_cursors(
        state.per_thread_cursors,
        state.last_processed_audit_event_id,
        batch,
        extraction,
    )
    # 模型警告允许最长 500 字、最多 32 条（解析口径），运行账只收 300 字以内、总数 32 条；这里先截短限数并给
    # 宿主警告留一个位置，免得一条长警告让整批记账失败、同一批被反复重放。
    model_warnings = tuple(item[:RUN_WARNING_MAX_CHARS] for item in extraction.warnings)[: RUN_WARNINGS_MAX_COUNT - 1]
    extracted_at = utc_now_iso()
    daily = tuple(
        draft.to_daily_event(curator_run_id=context.run_id, extracted_at=extracted_at)
        for draft in extraction.daily_events
    )
    # 宿主确定性补全漏写的 user_explicit 长期目标，并通过共享权限函数给每条候选赋权；
    # 模型 Schema 不暴露 promotion_mode，正文和 confidence 均不参与权限判断。
    # 先附宿主来源投影再算权限：工作约定的学习资格只由来源门决定。
    candidates = tuple(
        _fill_candidate_promotion_authority(
            _attach_learning_source(item, batch, owner)
        )
        for item in extraction.candidates
    )
    # 按会话模型分组时的宿主警告（档案退回、会话退回默认的原因计数、补跑原因）放在最前，保证进运行记录、不被模型警告挤掉。
    host_warnings = (*context.route.get("warnings", ()), *context.route.get("fallback_warnings", ()))
    return _PreparedOutputs(daily, candidates, cursor, (*host_warnings, *model_warnings)[:RUN_WARNINGS_MAX_COUNT],
                            extraction.rejected_target_bindings)


# LLM: 模型输出规范化后，对消息/tool/artifact及派生task/run/evidence逐条核对资格；不把单一投影扩大到其他引用。
# 函数用途: 给候选附上完整引用集合的宿主来源判定。
def _attach_learning_source(item: object, batch: CuratorInputBatch, owner: str) -> object:
    from .curator_learning_source import candidate_learning_source

    return replace(item, learning_source=candidate_learning_source(item, batch, owner))


# LLM: 只按共享typed策略补默认long_term；工作约定进入唯一长期库候选，绝不到AGENTS，来源资格不等于批准。
# deterministic missing long-term target (working_agreement always goes to the unique long-term
# library, never AGENTS) and never inspects prose or confidence.
# 函数用途: 补全默认长期目标，并调用统一宿主策略设置自主晋升权限。
def _fill_candidate_promotion_authority(item: object) -> object:
    target = str(getattr(item, "promotion_target", "") or "").strip().lower()
    origin = str(getattr(item, "origin", "") or "").strip().lower()
    ctype = str(getattr(item, "candidate_type", "") or "").strip().lower()
    if ctype == "working_agreement" and target in {"", "none", "agents"}:
        # 第 1 期：自动学到的约定进唯一正式库（long_term JSONL），不再指向 AGENTS。
        item = replace(item, promotion_target="long_term")
        target = "long_term"
    if not target and origin == "user_explicit" and ctype in {"long_term_fact", "event"}:
        item = replace(item, promotion_target="long_term")
        target = "long_term"
    return replace(item, promotion_mode=host_promotion_mode(item))


# LLM: 租约恢复元数据只复制宿主生成的租约，不从供应商输出或时间戳推断。
# 函数用途: 构造一次已获取 lease 的运行上下文。
def _run_context(
    reason: str,
    state: MemoryCuratorState,
    lease: dict[str, object],
) -> _RunContext:
    recovery = lease.get("recovery") if isinstance(lease.get("recovery"), dict) else {}
    return _RunContext(
        reason=reason,
        run_id=str(lease["run_id"]),
        lease_id=str(lease["lease_id"]),
        started_at=str(lease["acquired_at"]),
        expires_at=str(lease.get("expires_at") or ""),
        state_before=state,
        recovery=dict(recovery),
    )


# LLM: 成功审计只含计数、游标与恢复 ID；提炼正文只存于 Daily/Candidate 权威。诊断类 warning（名单不可读等）必须写进持久 run audit，
# 不能只出现在内存结果里，否则事后审计看不到原因（mc4-3106）。
# 函数用途: 构造整批事务内的最终成功 run audit。
def _successful_run_record(
    context: _RunContext,
    prepared: _PreparedOutputs,
    *,
    provider: str,
    model: str,
    finished_at: str,
    extra_warnings: tuple[str, ...] = (),
) -> CuratorRunRecord:
    return CuratorRunRecord(
        run_id=context.run_id,
        lease_id=context.lease_id,
        status="succeeded",
        reason=context.reason,
        provider=provider,
        model=model,
        started_at=context.started_at,
        finished_at=finished_at,
        processed_messages=prepared.cursor.processed_messages,
        processed_audit_events=prepared.cursor.processed_audit_events,
        daily_events=len(prepared.daily_events),
        candidates=len(prepared.candidates),
        warnings=(*prepared.warnings, *extra_warnings)[:RUN_WARNINGS_MAX_COUNT],
        cursor_before=_cursor_payload(
            context.state_before.per_thread_cursors,
            context.state_before.last_processed_audit_event_id,
        ),
        cursor_after=_cursor_payload(
            prepared.cursor.per_thread_cursors,
            prepared.cursor.last_audit_event_id,
        ),
        recovery=context.recovery,
    )


# LLM: 恢复时的 state 重建语义复杂(权威链覆盖游标/审计、lease 绝不接管、副本不可解析时计数从
#   审计链累计), 抽成模块级函数让 recover 保持可读; 失败返回 None 由调用方拒绝恢复。
# 函数用途: 由副本与权威链重建恢复后的 MemoryCuratorState; 非法时返回 None。
def _recovered_state(
    copy_payload: dict[str, object] | None,
    authoritative: dict[str, object],
    last_success: CuratorRunRecord,
    succeeded: list[CuratorRunRecord],
) -> MemoryCuratorState | None:
    try:
        if isinstance(copy_payload, dict):
            restored = MemoryCuratorState.from_dict(copy_payload)
        else:
            restored = MemoryCuratorState()
        restored = replace(
            restored,
            last_processed_message_id=str(
                authoritative.get("last_processed_message_id") or ""
            ),
            last_processed_audit_event_id=str(
                authoritative.get("last_audit_event_id") or ""
            ),
            per_thread_cursors=dict(authoritative.get("per_thread_cursors") or {}),
            active_lease={},  # 损坏前 lease 不可信, 绝不接管
            last_failure_at="",
            last_failure_code="",
            last_committed_run_id=last_success.run_id,
        )
        if not isinstance(copy_payload, dict):
            # 副本不可解析(unreadable): 计数从权威审计链累计(恢复点不丢账)。
            restored = replace(
                restored,
                processed_count=sum(
                    int(r.processed_messages or 0) + int(r.processed_audit_events or 0)
                    for r in succeeded
                ),
                candidate_count=sum(int(r.candidates or 0) for r in succeeded),
                daily_event_count=sum(int(r.daily_events or 0) for r in succeeded),
            )
        validate_curator_state(restored)
    except (TypeError, ValueError):
        return None
    return restored


# LLM: 恢复拒绝原因只带结构化证据标识(路径/hash 前缀/分类), 不复制损坏正文。
# 函数用途: 生成恢复校验失败时返回的哨兵证据摘要。
def _recover_evidence_summary(evidence: dict[str, object]) -> dict[str, object]:
    return {
        "quarantine_path": str(evidence.get("quarantine_path") or ""),
        "original_sha256": str(evidence.get("original_sha256") or "")[:16],
        "error_class": str(evidence.get("error_class") or ""),
        "quarantined_at": str(evidence.get("quarantined_at") or ""),
    }


# LLM: 原文件摘要足够完整时派生稳定损坏运行 ID，保证重复隔离审计幂等；摘要不足时生成新 UUID，不伪造已有稳定身份。
# 函数用途: 从隔离元数据生成损坏运行的审计编号。
def _corrupt_run_id(quarantine: dict[str, object]) -> str:
    digest = str(quarantine.get("original_sha256") or "")
    if len(digest) < 16:
        return "memory-curator-corrupt-" + uuid.uuid4().hex
    return "memory-curator-corrupt-" + digest[:16]


# LLM: 失败账保留已领取租约与恢复来源；异常消息经统一脱敏及 200 字符截断后才能持久化，
# 不能保存请求或响应正文，也不能因为诊断改变原失败码、游标与退避规则。
# 缺配置异常仅补档案编号和原因；包装异常根因与解析失败响应形状只并入
# 无正文标量;输出不合格时并入违规码和字段路径（_violation_facts）;键集同步 docs/modules/memory/04-structure.md
# 与 test_curator_failure_attribution.py。
# 函数用途: 构造失败 run audit 的诊断字典(类名、HTTP 状态码、脱敏截断后的异常正文、根因、响应形状)。
def _recovery_failure_warning(exc: BaseException) -> str:
    diagnostic = _failure_diagnostic(exc)
    if "message" in diagnostic:
        diagnostic["message"] = _DIAGNOSTIC_PATH.sub("<path>", str(diagnostic["message"]))
    diagnostic.update(effect_outcome="partial_or_not_started",
                      next_action="inspect_curator_state_and_transaction_then_retry")
    return _failure_diagnostic_warning(diagnostic)


def _failure_diagnostic(exc: BaseException) -> dict[str, object]:
    """提取机器可判定的失败形状：异常类名 + 供应商 HTTP 状态码（能拿到才记）+ 脱敏异常正文。

    正文只取 `str(exc)` 经 redact_sensitive_text 脱敏后的前 200 字,便于事后归因(真机 2026-09-13 起
    只有 error_type=ValueError 时看不出是缺会话头);请求体、响应体、记忆内容仍不进入账本。
    没有状态码/正文就不写对应键,避免伪装成已知。包装异常另记被包住的根因类名/错误号
    (真机 2026-09-27~28 三次 CURATOR_COMMIT_FAILED 只剩 "curator batch commit failed"),
    解析失败另记响应字符数、是否截断、结束原因和输出 token。
    """
    diagnostic: dict[str, object] = {"error_type": type(exc).__name__}
    if isinstance(exc, CuratorInputError):
        diagnostic.update(exc.input_diagnostic)
    if isinstance(exc, ModelNotConfiguredError) and exc.profile_reason:
        diagnostic.update(profile_id=exc.profile_id, profile_reason=exc.profile_reason)
    for attr in ("http_status", "status_code"):
        value = getattr(exc, attr, None)
        try:
            status = int(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if status > 0:
            diagnostic["provider_http_status"] = status
            break
    message = redact_sensitive_text(str(exc or ""))[:200]
    if message:
        diagnostic["message"] = message
    cause = _cause_facts(exc)
    if cause.get("cause_message") and str(cause["cause_message"]) in str(diagnostic.get("message") or ""):
        # 外层 message 已含同一根因文本（模型调用失败常直接沿用根因消息）时不重复记录。
        del cause["cause_message"]
    diagnostic.update(cause)
    diagnostic.update(_violation_facts(exc))
    facts = getattr(exc, "response_facts", None)
    if isinstance(facts, dict):
        diagnostic.update({key: value for key, value in facts.items() if isinstance(value, (bool, int, str))})
    return diagnostic


# 诊断里的路径一律换成 <path>（含 ~ 与盘符开头、至少两段的路径）。
_DIAGNOSTIC_PATH = re.compile(r"(?:~|[A-Za-z]:)?(?:[/\\][^\s'\"()\[\]{}<>,;]+){2,}")


# LLM: 只沿显式 __cause__ 链(raise ... from ...)取最底层根因,最多 8 层,不读隐式 __context__。记根因类名、
#   两个标准库结构化属性:OSError.errno(如磁盘满 28)、JSONDecodeError.pos(出错位置,与 response_chars
#   对照可分辨截断/空响应/中途格式坏)。两者都没有时补安全根因消息 cause_message:先 redact_diagnostic_text
#   脱敏凭据(含裸 Bearer),再把路径换成 <path>,最多 120 字(R-05:只有 cause_type=ValueError 时无法归因)。
# 函数用途: 从包装异常(如 CuratorBatchCommitError)里取出被包住的根因类名、错误号、解析出错位置和脱敏消息。
def _cause_facts(exc: BaseException) -> dict[str, object]:
    root = exc.__cause__
    for _ in range(8):
        if root is None or root.__cause__ is None:
            break
        root = root.__cause__
    if root is None:
        return {}
    facts: dict[str, object] = {"cause_type": type(root).__name__[:60]}
    if isinstance(root, OSError) and isinstance(root.errno, int):
        facts["cause_errno"] = root.errno
    if isinstance(root, json.JSONDecodeError):
        facts["cause_pos"] = root.pos
    if len(facts) == 1:
        # 没有 errno/pos 这类结构化事实时（如裸 ValueError），类名不足以归因，才补脱敏消息。
        message = _DIAGNOSTIC_PATH.sub("<path>", redact_diagnostic_text(str(root) or "")).strip()[:120]
        if message:
            facts["cause_message"] = message
    return facts


# LLM: 只读异常对象上的结构化属性，不解析消息正文：沿显式 __cause__ 链（最多 8 层）找第一个带
#   violation_code（curator_schema.CuratorOutputViolation：输出不合合同）或 detail_code（CuratorEvidenceError：证据不合格）
#   的异常，记 violation_code（≤40 字）和 violation_path（≤80 字，只有 schema 字段名和下标）。两者都是宿主写死或
#   schema 派生的，不含模型正文。2026-10-02 3a 要求：SCHEMA_INVALID 时运行记录能直接看出哪一项不合格。
# 函数用途: 从失败异常里取出“哪一项不合格”的违规码和字段路径。
def _violation_facts(exc: BaseException) -> dict[str, object]:
    chain = [exc]
    while len(chain) < 8 and chain[-1].__cause__ is not None:
        chain.append(chain[-1].__cause__)
    source = next((item for item in chain if getattr(item, "violation_code", "") or getattr(item, "detail_code", "")), None)
    if source is None:
        return {}
    code = str(getattr(source, "violation_code", "") or getattr(source, "detail_code", ""))[:40]
    path = str(getattr(source, "violation_path", "") or "")[:80]
    return {"violation_code": code, **({"violation_path": path} if path else {})}


# LLM: run 账的字段集是**严格 v2 契约**（`from_record` 要求键集合完全一致，历史行必须能读回来），
# 所以诊断不能新增 dataclass 字段——那会让所有既有行校验失败，把失败记账本身变成
# CURATOR_RUN_AUDIT_FAILED（本仓库真机踩过）。改为写进既有 `warnings`（v2 字段、有界、可解析）。
# 单条 warning 上限 300 字符由 curator_run_log._bounded_warnings 把关;超限先只缩短 message,
# 绝不裁 JSON 本体(否则账读不回来)。每个字符 JSON 编码后至少占 1 位,砍掉超出的字符数一次就够。
# 去掉 message 仍超限(类名异常长)时退回最小形状:类名,有违规码/字段路径时也留着(它们最能直接归因,
# 各自有界,类名相应只留 100 字);宁缺诊断,也不能让失败记账本身失败。
# 函数用途: 把失败诊断编码为一条稳定、有界、可解析的 warning 文本，供运维读账定位。
def _failure_diagnostic_warning(diagnostic: dict[str, object]) -> str:
    text = _encode_failure_diagnostic(diagnostic)
    trimmed = diagnostic
    # 超长时先裁外层 message，再裁根因 cause_message；都裁完仍超长才退回最小形状。
    for key in ("message", "cause_message"):
        overflow = len(text) - 300
        value = str(trimmed.get(key) or "")
        if overflow > 0 and value:
            trimmed = {**trimmed, key: value[: max(0, len(value) - overflow)]}
            if not trimmed[key]:
                del trimmed[key]
            text = _encode_failure_diagnostic(trimmed)
    if len(text) > 300:
        violation = {key: diagnostic[key] for key in ("violation_code", "violation_path") if key in diagnostic}
        violation.update({key: diagnostic[key] for key in ("input_error_type", "input_context", "input_error_count") if key in diagnostic})
        limit = 100 if violation else 200
        text = _encode_failure_diagnostic({"error_type": str(diagnostic.get("error_type") or "")[:limit], **violation})
    return text


# LLM: 前缀与 JSON 形态是读账方(测试、运维脚本)按 `=` 切分后 json.loads 的稳定契约,不能改成多段或非 JSON。
# 函数用途: 失败诊断的唯一编码形式(固定前缀 + 紧凑排序 JSON),读账方按 `=` 一次切分即可解析。
def _encode_failure_diagnostic(diagnostic: dict[str, object]) -> str:
    return "failure_diagnostic=" + json.dumps(
        diagnostic, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


# LLM: 失败路径原先只有最后一条异常类名,看不出"打了几次、每次输入多大、每次授权多少秒、实际
# 等了多久、有没有缩批"(真机 2026-09-13 两轮 CURATOR_MODEL_FAILED 就是这样无法归因)。这里把
# extract_with_retries 的逐次尝试形状编码成既有 warnings:每条只含宿主计数器与异常类名,同一
# 键集顺序稳定,便于 grep/解析;绝不写 prompt、schema 或响应正文。warnings 的上限(≤300 字符/
# 条、≤32 条)由 curator_run_log 的 _bounded_warnings 把关,这里先按同样口径硬裁剪,避免单条
# 过长导致整次失败记账变成 CURATOR_RUN_AUDIT_FAILED。
# 函数用途: 把逐次调用形状编码为稳定、有界的 warning 文本元组。
def _attempt_shape_warnings(
    attempts: tuple[CuratorModelAttempt, ...],
) -> tuple[str, ...]:
    warnings: list[str] = []
    for attempt in attempts[:32]:
        text = "curator_model_attempt=" + json.dumps(
            attempt_shape_payload(attempt),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        if len(text) > 300:
            text = text[:300]
        warnings.append(text)
    return tuple(warnings)


# LLM: 失败审计绑定已领取租约和旧游标，不伪造处理推进；仅携带有界尝试形状及已脱敏诊断，正文不进入运行账。
# 函数用途: 构造失败运行记录，并将尝试与诊断编码进既有 warnings 字段。
def _failed_run_record(
    context: _RunContext,
    *,
    provider: str,
    model: str,
    finished_at: str,
    failure_code: str,
    failure_diagnostic: dict[str, object] | None = None,
    attempt_warnings: tuple[str, ...] = (),
) -> CuratorRunRecord:
    return CuratorRunRecord(
        run_id=context.run_id,
        lease_id=context.lease_id,
        status="failed",
        reason=context.reason,
        provider=provider,
        model=model,
        started_at=context.started_at,
        finished_at=finished_at,
        failure_code=failure_code,
        cursor_before=_cursor_payload(
            context.state_before.per_thread_cursors,
            context.state_before.last_processed_audit_event_id,
        ),
        recovery=context.recovery,
        # 注意必须是显式单元素元组：`(X if cond else ())` 只是分组，会让 warnings 变成字符串，
        # 触发 "warnings must be an array" → 失败记账自己变成 CURATOR_RUN_AUDIT_FAILED。
        warnings=(
            *attempt_warnings,
            *(
                (_failure_diagnostic_warning(dict(failure_diagnostic)),)
                if failure_diagnostic
                else ()
            ),
        ),
    )


# LLM: 游标和审计同源；只在 Curator 的整轮提交设置 retain_lease，晋升后的释放不再次累计。
# 函数用途: 构造批次成功 state，同时保留租约给后续自动晋升。
def _success_commit(
    context: _RunContext,
    prepared: _PreparedOutputs,
    *,
    finished_at: str,
    finalize_date: str,
    pending_dates=None,
) -> CuratorSuccessCommit:
    return CuratorSuccessCommit(
        lease_id=context.lease_id,
        run_id=context.run_id,
        reason=context.reason,
        per_thread_cursors=prepared.cursor.per_thread_cursors,
        last_processed_audit_event_id=prepared.cursor.last_audit_event_id,
        processed_messages=prepared.cursor.processed_messages,
        processed_audit_events=prepared.cursor.processed_audit_events,
        candidate_count=len(prepared.candidates),
        daily_event_count=len(prepared.daily_events),
        last_daily_finalize_date=finalize_date,
        committed_at=finished_at,
        retain_lease=True,
        pending_local_dates=pending_dates,
    )


# LLM: 默认仍给运行逻辑完整视图；真实日志投影共用run_log的32线程阈值，版本链负责展开，不构造第二权威。
# 函数用途: 构造严格两字段的前后游标，小规模完整保留，大规模可按本批线程投影。
def _cursor_payload(cursors: dict[str, str], audit_event_id: str, relevant_thread_ids: set[str] | None = None) -> dict[str, object]:
    return project_cursor_payload(cursors, audit_event_id, relevant_thread_ids)


# 正式窗口字符上限：总输入的四分之一，夹在 1000～6000 之间；收集消息时按这个上限先预留。
def _formal_char_budget(config: MemoryCuratorConfig) -> int:
    return min(6_000, max(1_000, config.max_input_chars // 4))


# LLM: 只拼结构化 role=user 的消息预览（宿主已截断），不解析正文语义；超出上限截尾，空批返回空串。
# 函数用途: 用本批用户原话生成正式窗口的相关性检索查询。
def _formal_query(messages) -> str:
    parts: list[str] = []
    size = 0
    for item in messages:
        text = " ".join(str(item.content_preview or "").split()) if item.role == "user" else ""
        if not text:
            continue
        parts.append(text)
        size += len(text) + 1
        if size >= FORMAL_QUERY_MAX_CHARS:
            break
    return " ".join(parts)[:FORMAL_QUERY_MAX_CHARS]


# 函数用途: 把一次正式窗口读取（条目、缺口、已确认消失的置顶）合进批次，不改消息与游标。
def _with_formal_window(batch: CuratorInputBatch, window: FormalMemoryWindow) -> CuratorInputBatch:
    return replace(batch, formal_memories=tuple(window), formal_memory_errors=tuple(window.errors),
                   formal_pin_misses=tuple(window.missing_pins))


# LLM: 优先按异常类型归类稳定失败码；输入和校验错误仅保留既有 CURATOR_ 前缀宿主码，其余回退固定码，不把任意错误正文持久化为分类。
# 供应商调用阶段的 ValueError/TypeError 已由 extract_with_retries 包成 CuratorModelCallError,
# 归 CURATOR_MODEL_FAILED;裸 ValueError 只剩宿主解析/校验失败,仍归 CURATOR_SCHEMA_INVALID。
# ModelNotConfiguredError(owner 没选模型)是永久配置错误,归 CURATOR_MODEL_NOT_CONFIGURED,由退避函数走一小时档,
# 不原地重试;新增错误码须同步 curator_models.curator_failure_retry_seconds 与 owner_wake_discovery。
# 函数用途: 将 Curator 异常分类为恢复和运维使用的错误码。
def _failure_code(exc: BaseException) -> str:
    from .jsonl import MemoryAuthorityCorruptError

    if isinstance(exc, CuratorRepairDeferred):
        return "CURATOR_REPAIR_BUDGET_DEFERRED"
    if isinstance(exc, CuratorModelTimeoutError):
        return "CURATOR_MODEL_TIMEOUT"
    if isinstance(exc, CuratorModelCallError):
        return "CURATOR_MODEL_FAILED"
    if isinstance(exc, ModelNotConfiguredError):
        return CURATOR_MODEL_NOT_CONFIGURED
    if isinstance(exc, CuratorCommitRecoveryError):
        return "CURATOR_COMMIT_RECOVERY_FAILED"
    if isinstance(exc, CuratorBatchCommitError):
        return "CURATOR_COMMIT_FAILED"
    if isinstance(exc, CuratorInputError):
        value = str(exc or "")
        return value if value.startswith("CURATOR_") else "CURATOR_INPUT_INVALID"
    if isinstance(exc, CuratorLeaseLostError):
        return "CURATOR_LEASE_LOST"
    if isinstance(exc, CuratorStateCorruptError):
        return "CURATOR_STATE_CORRUPT"
    if isinstance(exc, CandidateStoreCorruptError):
        return "CURATOR_INPUT_CANDIDATES_CORRUPT"
    if isinstance(exc, MemoryAuthorityCorruptError):
        return "CURATOR_INPUT_AUTHORITY_CORRUPT"
    if isinstance(exc, (ValueError, TypeError, json.JSONDecodeError)):
        value = str(exc or "")
        return value if value.startswith("CURATOR_") else "CURATOR_SCHEMA_INVALID"
    return "CURATOR_MODEL_FAILED"


# LLM: 判定异常是否属于确定性拒绝（配置/能力不兼容或 400/401/403 永久拒绝），供 _extract_for_route 决定是否在本次运行内立即回退默认模型。
# 函数用途: 检查异常链是否包含确定性拒绝错误。
def _is_deterministic_thread_model_rejection(exc: BaseException) -> bool:
    from ..backends.errors import ProviderConfigurationError, ProviderRequestRejectedError

    queue: list[BaseException] = [exc]
    seen: set[int] = set()
    depth = 0
    while queue and depth < 4:
        item = queue.pop(0)
        if id(item) in seen:
            continue
        seen.add(id(item))
        depth += 1
        if isinstance(item, ProviderRequestRejectedError):
            status = getattr(item, "provider_http_status", None)
            if status is None:
                status = getattr(item, "status_code", None)
            if status in {400, 401, 403}:
                return True
        elif isinstance(item, ProviderConfigurationError):
            return True
        cause = getattr(item, "__cause__", None)
        if cause is not None and isinstance(cause, BaseException) and id(cause) not in seen:
            queue.append(cause)
        context = getattr(item, "__context__", None)
        if context is not None and isinstance(context, BaseException) and id(context) not in seen:
            queue.append(context)
    return False


# LLM: 输入读取错误只保留既有稳定码，不把损坏行正文写入状态或运行审计。
# 函数用途: 汇总增量输入读取失败码。
def _load_error_code(errors: tuple[dict[str, object], ...]) -> str:
    for error in errors:
        code = str(error.get("error_code") or "")
        if code:
            return "CURATOR_INPUT_" + code
    return "CURATOR_INPUT_READ_FAILED"


# LLM: 所有触发源共用宿主固定优先序，不按数组时序或自然语言重要性选择待办。
# 函数用途: 选择下一次运行的最高优先级 reason。
def _pending_reason(reasons: list[str]) -> str:
    return next((reason for reason in _REASON_PRIORITY if reason in reasons), "")


# LLM: Interval elapsed共用curator_due纯时间窗；这里仍要求真实batch输入，metadata mtime不能替代采集。
# LLM: 间隔到期还必须有实际未处理消息或审计输入，并使用带时区的持久成功时间。被整窗排除的 audit 窗口只剩 skipped_audit_cursor 作输入证据，也
# 必须算「有输入」：否则游标停摆，只能等每日收尾才越过（mc4-3105）。
# 函数用途: 判断增量输入是否达到时间触发条件。
def _message_scan_warnings(batch: CuratorInputBatch) -> tuple[str, ...]:
    return ("message_scan_partial", *(f"message_scan_partial:{reason}" for reason in batch.message_scan_reasons))


def _message_read_warnings(batch: CuratorInputBatch) -> tuple[str, ...]:
    """坏线程不进模型且消费位置不动；原有界运行账明确提示修复原来源后重试。"""
    return tuple("curator_message_read_isolated=" + json.dumps({
        "thread_id": str(item["thread_id"])[:64],
        "error_type": str(item.get("error_type") or "unknown")[:32],
        "error_code": str(item.get("error_code") or "MESSAGE_SOURCE_UNREADABLE")[:32],
        "effect_outcome": "not_started",
        "next_action": "repair_source_then_retry",
    }, ensure_ascii=False, separators=(",", ":")) for item in batch.isolated_message_errors[:16]) + tuple(
        # 规范线程已沉淀缺失的 audit 事件按排除规则跳过；运行账逐线程记下跳过原因与事件数，不含正文。
        "curator_audit_thread_quarantined=" + json.dumps({
            "thread_id": str(item["thread_id"])[:64],
            "error_code": str(item.get("error_code") or "AUDIT_THREAD_UNAVAILABLE")[:32],
            "scope_resolution": str(item.get("scope_resolution") or "thread_missing")[:32],
            "events": int(item.get("events") or 0),
            "effect_outcome": "skipped",
        }, ensure_ascii=False, separators=(",", ":")) for item in batch.quarantined_audit_threads[:8])


def _has_committable_input(batch: CuratorInputBatch) -> bool:
    # 经宿主核实的排除前缀可以独立提交；不能因为另一来源还在续片就反复重读它。
    return bool(batch.messages or batch.audit_events or batch.skipped_audit_cursor or batch.skipped_message_cursors)


def _interval_due(
    batch: CuratorInputBatch,
    state: MemoryCuratorState,
    now: datetime,
    interval_seconds: int,
) -> bool:
    if not _has_committable_input(batch):
        return False
    return interval_elapsed(state, now, interval_seconds)


# LLM: 收尾日期只由成功的 daily_finalize 事务写入，并取自已领取运行的时钟，不能另读墙钟。
# 函数用途: 按本次 lease 的结构化开始时间生成每日收尾日期，测试/重放不读取另一时钟。
def _first_enable_state(state, current, interval_seconds):
    if (state.first_enable_after or state.last_run_at or state.last_success_at
            or state.per_thread_cursors or state.last_processed_audit_event_id):
        return state
    return replace(state, first_enable_after=max(0.0, current.timestamp() - interval_seconds))


def _date_input_state(context):
    replay = context.route.get("date_replay")
    if replay is None:
        return context.state_before
    cursor = replay["cursor"]
    return replace(context.state_before, per_thread_cursors=cursor["messages"],
                   last_processed_audit_event_id=cursor["audit"],
                   first_enable_after=replay["source_range"].get("first_enable_after", context.state_before.first_enable_after))


def _date_range_work(state, day, batch):
    from .curator_state import new_curator_date_work

    messages = {item.thread_id: item.message_id for item in batch.messages}
    audit = batch.audit_events[-1].event_id if batch.audit_events else ""
    source = {"kind": "input", "messages": messages, "audit": audit,
              "first_enable_after": state.first_enable_after}
    if audit in batch.audit_positions:
        source["audit_endpoint"] = batch.audit_positions[audit]
    return new_curator_date_work(day, source, {
        "messages": {thread: state.per_thread_cursors.get(thread, "") for thread in messages},
        "audit": state.last_processed_audit_event_id if audit else "",
    })


def _settle_date_range(context, cursor, *, audit_endpoint=None):
    replay = context.route["date_replay"]
    source = replay["source_range"]
    original = replay["cursor"]
    advanced = {"messages": {thread: cursor.per_thread_cursors.get(thread, before)
                             for thread, before in original["messages"].items()},
                "audit": cursor.last_audit_event_id if source["audit"] else ""}
    rows = [row for row in context.state_before.pending_local_dates if row != replay]
    if advanced != {"messages": source["messages"], "audit": source["audit"]}:
        if audit_endpoint and "audit_endpoint" not in source:
            source = {**source, "audit_endpoint": audit_endpoint}
        rows.append({**replay, "source_range": source, "cursor": advanced})
    return rows


def _finalize_date(reason: str, timezone_name: str, *, started_at: str) -> str:
    if reason != "daily_finalize":
        return ""
    current = _parse_time(started_at)
    if current is None:
        raise ValueError("curator lease acquired_at is invalid")
    return _localized_now(current, timezone_name).date().isoformat()


# LLM: 原 acquire 继续使用同一提取上界加 90 秒提交/恢复缓冲；可选标注不能延长 lease 或改变此授权。
# 函数用途: 计算一次 Curator lease 时长，预算公式唯一归后台提取模块。
def _lease_seconds(config: MemoryCuratorConfig) -> int:
    return extraction_budget_seconds(config) + 90


# LLM: 只读原 lease 确切时间并冻结单调时钟期限；最多借剩余缓冲的一半，不挤掉原提取上界及另一半提交余量。
# 函数用途: 给可选标注分配当前真实租约内的短期限，坏时间或过期只跳过增强，原提取仍照常运行。
def _annotation_deadline(context: _RunContext, config: MemoryCuratorConfig) -> float:
    started = time.monotonic()
    acquired, expires = _parse_time(context.started_at), _parse_time(context.expires_at)
    if acquired is None or expires is None:
        return started
    now = datetime.now(timezone.utc)
    remaining = min((expires - now).total_seconds(), (expires - acquired).total_seconds())
    spare = max(0.0, remaining - extraction_budget_seconds(config))
    return started + spare / 2


__all__ = [
    "CuratorInputError",
    "CuratorModelCallError",
    "CuratorModelTimeoutError",
    "MemoryCuratorDependencies",
    "MemoryCuratorIdentity",
    "MemoryCuratorService",
    "_is_deterministic_thread_model_rejection",
]


# LLM: 只从原backoff元数据构造同一失败审计；不读写文件、不申请运行或晋升权，缺run_id沿原规则生成一次性ID，字段口径不得变化。
# 函数用途: 组合隔离退避复用的审计记录，实际落盘仍由原短事务和run_log唯一入口负责。
def _quarantine_failure_record(marker, reason, provider, model, finished_at):
    run_id = str(marker.get("run_id") or "").strip()
    if not run_id:
        run_id = "memory-curator-corrupt-" + uuid.uuid4().hex
    record_time = str(marker.get("last_attempt_at") or finished_at)
    return CuratorRunRecord(
        run_id=run_id,
        lease_id="",
        status="failed",
        reason=reason,
        provider=provider,
        model=model,
        started_at=record_time,
        finished_at=record_time,
        failure_code="CURATOR_STATE_QUARANTINE_FAILED",
        warnings=(),
    )
