# LLM: 自学习 S3（自动总结 Skill）的服务入口，只在 enable_self_learning 开启时由组合根装配到 agent.skill_learning。
# 原learning FIFO与唯一registry维护共用原来源/短写门；mtime仅CAS，维护不消费新FIFO/调用模型或确认候选。
#   收口侧 enqueue_from_finalize 只写一条有界请求；Gateway 后台记忆整理车道调用 run_pending：非阻塞运行锁、
#   前台同端点模型在忙就顺延、每日上限、无工具结构化调用（复用记忆整理的 backend 与 call_backend_with_timeout）、
#   严格解析、原guard、待用户确认候选、账本、删请求。模型失败最多重试 MAX_REQUEST_ATTEMPT_COUNT 次；输出不合规和闸门拒绝不重试。
#   不给模型注册任何工具。同步检查 core.py 装配、_finalization_service.py、cli/gateway_loops.py 与 test_skill_learning*.py。
# 模块用途: 原作用域消费有界学习队列并轮转候选，未确认候选不阻断后续总结，正式发布仍需用户准确确认。
from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from ..backends.bounded_call import BoundedCallExitUnconfirmedError
from ..backends.provider_headers import provider_session_scope
from ..backends.request_scope import foreground_model_active
from ..common.log_redaction import redact_sensitive_value
from ..common.nofollow_fs import read_text_beneath
from ..common.owner_write_errors import ToolWriteContextUnavailable
from ..memory_store.curator_backend import CuratorModelStillRunningError, call_backend_with_timeout
from ..settings.defaults import (
    DEFAULT_RETENTION_SCAN_SLICE_BYTES,
    DEFAULT_RETENTION_SCAN_SLICE_ENTRIES,
    DEFAULT_RETENTION_SCAN_SLICE_MS,
)
from ..user_space.owner_quota import OwnerQuotaExceeded, OwnerQuotaUnavailable
from .skill_learning_host_feedback import builtin_machine_verifier
from .skill_learning_prompt import (
    DECISION_CREATE,
    DECISION_INEFFECTIVE,
    DECISION_SKIP,
    DESCRIPTION_MAX_CHARS,
    EXISTING_DESCRIPTION_CHARS,
    TAGS_MAX_COUNT,
    WHEN_TO_USE_MAX_CHARS,
    SkillLearningDecision,
    SkillLearningMaterial,
    SkillLearningOutputError,
    parse_skill_learning_decision,
    skill_learning_prompt,
    skill_learning_response_schema,
)
from .skill_learning_publish import PublishRequest, SkillLearningGateError
from .skill_learning_request import (
    bounded_text,
    build_learning_request,
    lesson_candidate_request,
    recalled_memories,
)
from .skill_learning_store import (
    CODE_QUEUE_FULL,
    CODE_REQUEST_CORRUPT,
    CODE_REQUEST_UNREADABLE,
    CODE_STORAGE_LIMIT,
    CODE_USER_REQUEST_INELIGIBLE,
    EVENT_DROPPED,
    EVENT_FAILED,
    EVENT_REJECTED,
    EVENT_SKIPPED,
    MAX_OVERFLOW_REQUESTS,
    MAX_PENDING_REQUESTS,
    MAX_REQUEST_ATTEMPT_COUNT,
    SkillLearningEvent,
    SkillLearningRegistry,
    SkillLearningStore,
    SkillLearningStoreError,
    learning_attempt_token,
    learning_draft_digest,
    lesson_candidate_completion_ref,
    owner_layout_exempt,
    request_key,
    skill_family_fingerprint,
    utc_now,
    verified_learning_draft,
)
from .skill_learning_validation import default_machine_promotion_verifier, verify_machine_candidate
from .skill_snapshot import skill_content_sha256
from .skills import parse_skill_file

if TYPE_CHECKING:
    from ..runtime_db.repository import RuntimeRepository

STATUS_IDLE = "idle"
STATUS_BUSY = "busy"
STATUS_DAILY_LIMIT = "daily_limit"
STATUS_RETRY = "retry"
CODE_MODEL_TIMEOUT = "SKILL_LEARNING_MODEL_TIMEOUT"
CODE_MODEL_FAILED = "SKILL_LEARNING_MODEL_FAILED"
CODE_EVOLUTION_FAILED = "SKILL_LEARNING_EVOLUTION_FAILED"
CODE_MERGE_DEFERRED = "SKILL_LEARNING_MERGE_DEFERRED"
CODE_INEFFECTIVE_RECORDED = "SKILL_LEARNING_INEFFECTIVE_RECORDED"
CODE_INEFFECTIVE_ROLLED_BACK = "SKILL_LEARNING_INEFFECTIVE_ROLLED_BACK"
CODE_INEFFECTIVE_RETIRED = "SKILL_LEARNING_INEFFECTIVE_RETIRED"
CODE_INEFFECTIVE_UNATTRIBUTED = "SKILL_LEARNING_INEFFECTIVE_UNATTRIBUTED"
# 单轮最多更新几条已登记的自主学习 Skill。
UPDATABLE_COUNT = 3
# 中文说明: 触发合并优先提示后每轮最多额外调用一次模型进行合并收敛（次）。
MAX_MERGE_RETRY_COUNT = 1
# 中文说明: 提示词中附带的活跃经验规则摘要最多保留条数（条）。
ACTIVE_LESSONS_PROMPT_COUNT = 12
# 中文说明: 提示词中单条活跃经验规则摘要截断上限（字符）。
ACTIVE_LESSON_SUMMARY_CHARS = 180
# 中文说明: 相似已有技能候选列表中最多展示给模型的候选项条数（条）。
MERGE_CANDIDATES_MAX_COUNT = 3
# 中文说明: 陈旧学习提案定期清扫的超时阈值（秒，7 天）。
DEFAULT_STALE_PROPOSAL_SECONDS = 7 * 86400
# 中文说明: 每轮后台维护清扫 S1/S3 过期或孤儿提案的批量上限（条）。
PROPOSAL_PRUNE_BATCH_COUNT = 64

_LOGGER = logging.getLogger(__name__)


# LLM: 数值来自 AgentConfig 的 self_learning_* 字段（已规范化）；0 的上限表示不限。
# 类用途: 自动总结的触发门槛与预算。
def refresh_skill_learning_config(cfg: object) -> object:
    """复用 owner 实时开关；输入为当前有效配置对象。"""
    raw_path = getattr(cfg, "config_path", None)
    if raw_path is not None and str(raw_path).strip():
        try:
            if Path(raw_path).expanduser().is_file():
                from ..settings.live_switches import refresh_live_switches

                refresh_live_switches(cfg)
        except Exception:  # noqa: BLE001 - 热开关刷新异常不阻断已有内存配置使用。
            _LOGGER.debug("refresh_live_switches skipped during skill learning state read", exc_info=True)
    return cfg


@dataclass(frozen=True)
class SkillLearningSettings:
    min_tool_rounds: int = 6
    daily_limit: int = 20
    global_daily_limit: int = 2000
    max_skills: int = 50
    timeout_seconds: int = 180
    recommended_limit: int = 50
    maintenance_mode: str = "autonomous"
    cool_seconds: int = 604800
    archive_seconds: int = 1296000
    include_background: bool = False
    keep_versions: int = 5
    autonomous_verified: bool = False
    evict_seconds: int = 1296000
    merge_similarity_percent: int = 70
    recommended_explore_percent: int = 20
    maintenance_interval_seconds: int = 10800
    retention_scan_slice_entries: int = DEFAULT_RETENTION_SCAN_SLICE_ENTRIES
    retention_scan_slice_bytes: int = DEFAULT_RETENTION_SCAN_SLICE_BYTES
    retention_scan_slice_ms: int = DEFAULT_RETENTION_SCAN_SLICE_MS

    # LLM: 读不到或类型不对时用默认值，不因配置损坏而关掉整条链。
    # 函数用途: 从 AgentConfig 读取自动总结设置。
    @classmethod
    def from_config(cls, config: object) -> SkillLearningSettings:
        defaults = cls()
        raw_mode = getattr(config, "self_learning_maintenance_mode", defaults.maintenance_mode)
        maintenance_mode = raw_mode if isinstance(raw_mode, str) and raw_mode in {"observe", "autonomous"} else defaults.maintenance_mode
        interval = _config_int(
            config,
            "self_learning_maintenance_interval_seconds",
            _config_int(config, "memory_curator_interval_seconds", defaults.maintenance_interval_seconds),
        )
        enabled = getattr(config, "enable_self_learning", False) is True
        return cls(
            min_tool_rounds=_config_int(config, "self_learning_min_tool_rounds", defaults.min_tool_rounds),
            daily_limit=_config_int(config, "self_learning_daily_limit", defaults.daily_limit),
            global_daily_limit=_config_int(config, "self_learning_global_daily_limit", defaults.global_daily_limit),
            max_skills=_config_int(config, "self_learning_max_skills", defaults.max_skills),
            timeout_seconds=_config_int(config, "self_learning_timeout_seconds", defaults.timeout_seconds),
            recommended_limit=_config_int(config, "self_learning_recommended_limit", defaults.recommended_limit),
            maintenance_mode=maintenance_mode,
            cool_seconds=_config_int(config, "self_learning_cool_seconds", defaults.cool_seconds),
            archive_seconds=_config_int(config, "self_learning_archive_seconds", defaults.archive_seconds),
            include_background=getattr(config, "self_learning_include_background", False) is True,
            keep_versions=_config_int(config, "self_learning_keep_versions", defaults.keep_versions),
            autonomous_verified=enabled or (
                getattr(config, "self_learning_promotion_mode", "") == "autonomous_verified"
                and getattr(config, "enable_self_learning", True) is True
            ),
            evict_seconds=_config_int(config, "self_learning_evict_seconds", defaults.evict_seconds),
            merge_similarity_percent=_config_int(
                config,
                "self_learning_merge_similarity_percent",
                defaults.merge_similarity_percent,
            ),
            recommended_explore_percent=_config_int(
                config,
                "self_learning_recommended_explore_percent",
                defaults.recommended_explore_percent,
            ),
            maintenance_interval_seconds=max(0, interval),
            retention_scan_slice_entries=max(
                1,
                _config_int(config, "self_learning_retention_scan_slice_entries", defaults.retention_scan_slice_entries),
            ),
            retention_scan_slice_bytes=max(
                1,
                _config_int(config, "self_learning_retention_scan_slice_bytes", defaults.retention_scan_slice_bytes),
            ),
            retention_scan_slice_ms=max(
                1,
                _config_int(
                    config,
                    "self_learning_retention_scan_slice_ms",
                    _config_int(config, "retention_scan_slice_ms", defaults.retention_scan_slice_ms),
                ),
            ),
        )


# LLM: backend 与记忆整理共用（owner 选定模型、非流式）；snapshot_provider 返回当前 owner 的 Skill 快照，
#   只读取 entries 的 name/description/source/path/stable_id；guard_config 只用于 guard 的文件数与大小上限。
#   owner_id自绑宿主会话；默认静态verifier由Service绑定原Store先复用准确证明，None也走默认；关闭开关保持候选。
# 类用途: 自动总结在运行期依赖的外部对象。
@dataclass(frozen=True)
class SkillLearningRuntime:
    backend: object
    snapshot_provider: Callable[[], object]
    guard_config: object | None = None
    owner_id: str = "local/main"
    protection_provider: Callable[[],dict] | None = None
    lesson_provider: Callable[[],object] | None = None
    deployment_root: Path | None = None
    promotion_verifier: Callable | None = default_machine_promotion_verifier
    task_completion_host: object | None = field(default=None, repr=False, compare=False)
    backend_provider: Callable[[], object] | None = None
    config_provider: Callable[[], object] | None = None
    usage_runtime_provider: Callable[[], RuntimeRepository | None] | None = None


# LLM: status 取 idle/busy/daily_limit/retry 或账本事件名（published/updated/skipped/rejected/failed/dropped）；
#   调用方只记录，不据此改变调度。
# 类用途: 一次 run_pending 的结构化结果。
@dataclass(frozen=True)
class SkillLearningRunResult:
    status: str
    code: str = ""
    skill_name: str = ""
    request_key: str = ""
    evolution_notices: tuple[dict, ...] = field(default=(), kw_only=True)
    source_errno: int | None = field(default=None, kw_only=True)
    effect_outcome: str = field(default="", kw_only=True)
    reason: str = field(default="", kw_only=True)


# 同时记着的“用户要求总结”标记、以及按会话记着的“最近完成的那次活”各自的上限：超出丢最早的。
_USER_REQUESTED_LIMIT_COUNT = 64
# 用户给的总结重点最多保留的字符数。
FOCUS_LIMIT_CHARS = 500
# 入队结果里算"已经排上"的两种（新排上，或同一请求键早已在队里）。
_QUEUED = frozenset({"queued", "duplicate"})

# LLM: "用户要求总结"的两种落点，只在本进程内（Gateway 重启后找不到就照实说找不到）：
#   - marks：会话任务 id → 重点。这一轮正在做活时打标记，这个任务收尾（可能在后面的运行里，会话任务 id 不变）时取走；
#   - recent：会话线程 id → {request: 这个线程最近一次完成的会话任务的学习材料（按自动总结同一规则备好、再带上那次召回的
#     相关记忆，已截断脱敏），
#     user_requested: 这次活是否已按用户要求入队过}。用户在做完之后的下一句说"总结一下"时当场入队这一份；已按用户要求入队过的
#     不再重复（复审：同一次活不入队两次）。
#   两张表都有上限，超出丢最早的。不写文件、不调模型。
# 类用途: 记住用户要求总结的标记和每个会话最近完成的那次活。
class _UserRequests:
    # LLM: 构造只建两张空表和一把锁。
    # 函数用途: 初始化标记表与最近完成表。
    def __init__(self) -> None:
        self.marks: dict[str, str] = {}
        self.recent: dict[str, dict[str, object]] = {}
        self.lock = threading.Lock()

    # LLM: 见类注释；只改内存。
    # 函数用途: 给一个会话任务记下"收尾时按用户要求总结"。
    def mark(self, task_id: str, focus: str) -> None:
        with self.lock:
            _bounded_put(self.marks, task_id, focus)

    # LLM: 见类注释；取走即删，同一标记只用一次。
    # 函数用途: 取走某个会话任务的标记（没有返回 None）。
    def take_mark(self, task_id: str) -> str | None:
        with self.lock:
            return self.marks.pop(task_id, None) if task_id else None

    # LLM: 见类注释；同一会话后完成的覆盖先完成的。只改内存。
    # 函数用途: 记下某个会话最近完成的那次活的学习请求，以及它是否已按用户要求入队。
    def remember(self, thread_id: str, request: dict[str, object], user_requested: bool) -> None:
        with self.lock:
            _bounded_put(self.recent, thread_id, {"request": request, "user_requested": user_requested})

    # LLM: 取到就把它标成"已按用户要求入队"（调用方随后入队）；已标过的返回 (请求, True)，没有返回 (None, False)。只改内存。
    # 函数用途: 认领某个会话最近完成的那次活，用来按用户要求入队。
    def claim_latest(self, thread_id: str) -> tuple[dict[str, object] | None, bool]:
        with self.lock:
            entry = self.recent.get(thread_id) if thread_id else None
            if entry is None:
                return None, False
            already, entry["user_requested"] = entry["user_requested"], True
            return entry["request"], already

    # LLM: 认领后没能入队（队列满）时调用，让用户过一会儿还能再要一次。只改内存。
    # 函数用途: 撤回对某个会话最近完成那次活的认领。
    def release(self, thread_id: str) -> None:
        with self.lock:
            entry = self.recent.get(thread_id) if thread_id else None
            if entry is not None:
                entry["user_requested"] = False


# LLM: 两种落点共用：同一次运行的用户请求键固定为 "user:" + 原请求键（与自动总结的请求分开，两条路对同一次活键相同）；
#   重置时间与尝试次数，带上 requested_by 与截断脱敏后的重点。纯组装。
# 函数用途: 把一份备好的学习请求改成用户要求的版本。
def _user_request(request: dict[str, object], focus: str) -> dict[str, object]:
    return {**request, "request_key": request_key(f"user:{request['request_key']}"), "created_at": utc_now(), "attempts": 0,
            "requested_by": "user", "user_focus": bounded_text(focus, FOCUS_LIMIT_CHARS)}


def _draft_checkpoint(decision, material):
    target = next((item for item in material.updatable_skills if item['name'] == decision.update_target), None)
    binding = [target['revision'], target['sha256']] if target is not None else None
    draft = json.loads(json.dumps({'decision': asdict(decision), 'binding': binding}, ensure_ascii=False))
    return draft if redact_sensitive_value(draft, code_file=True) == draft else None


# LLM: 有界表：放进去后超过上限就丢最早放进去的。只改内存。
# 函数用途: 往有界表里放一项。
def _bounded_put(table: dict, key: str, value: object) -> None:
    table.pop(key, None)
    table[key] = value
    while len(table) > _USER_REQUESTED_LIMIT_COUNT:
        table.pop(next(iter(table)))


# LLM: 服务不持线程/定时器；FIFO和canonical registry维护共用原短写门，维护分支不消费后来FIFO或确认候选。
# 类用途: 一个 owner 的自动总结 Skill 服务。
class SkillLearningService:
    # LLM: 构造不创建目录、不发请求。
    # 函数用途: 绑定存储、设置与运行期依赖。
    def __init__(self, store: SkillLearningStore, settings: SkillLearningSettings,
                 runtime: SkillLearningRuntime) -> None:
        self.store = store
        self.settings = settings
        self.runtime = runtime
        usage_provider = getattr(runtime, "usage_runtime_provider", None)
        if usage_provider is not None and getattr(store, "_usage_runtime_provider", None) is None:
            store._usage_runtime_provider = usage_provider
        self._user = _UserRequests()
        self._request_read_retry_at: dict[str, float] = {}

    def _validate_lesson_source(self, request: dict[str, object]) -> None:
        """重读同一候选权威记录；确定性失效拒绝，暂时不可读保留请求等待重试。"""
        cid = request.get("candidate_id") or request.get("source_candidate_id")
        if not cid:
            return
        from ..conversation.learning_source import projection_is_learnable
        from ..memory_store.candidates import CandidateService, CandidateStoreCorruptError
        from .skill_proposals import _ACTIVE_SOURCE_STATUSES, CODE_SOURCE_UNREADABLE

        try:
            current = CandidateService(self._lesson_source_path()).get(str(cid), blocking=False)
        except KeyError as exc:
            raise SkillLearningGateError("SKILL_PROPOSAL_SOURCE_MISSING") from exc
        except (OSError, CandidateStoreCorruptError, ValueError) as exc:
            reason = "source_lock_busy" if isinstance(exc, BlockingIOError) else type(exc).__name__
            source_error = exc if isinstance(exc, OSError) else exc.__cause__
            raise SkillLearningStoreError(
                CODE_SOURCE_UNREADABLE,
                f"候选 {cid} 的来源无法读取（{reason}）；请核对原候选存储后重试此键。",
                detail={"candidate_id": str(cid), "reason": reason, "errno": getattr(source_error, "errno", None)},
            ) from exc
        if (
            current.content_redacted_at
            or not current.content
            or current.content_hash != request.get("candidate_content_hash")
            or current.promotion_exclusion
            or not projection_is_learnable(current.learning_source)
            or (
                current.status not in _ACTIVE_SOURCE_STATUSES
                and (current.status, current.review_note) != ("withdrawn", "DELEGATED_TO_SKILL_CARRIER")
            )
        ):
            raise SkillLearningGateError("SKILL_CARRIER_INELIGIBLE")

    def _lesson_source_path(self) -> Path:
        return self.store.skills_root.parent / "memory" / "candidates.jsonl"

    def _lesson_source_stamp(self) -> list:
        root = self._lesson_source_path()
        stamps = []
        for source in (root, root.with_name(root.name + ".manifest.json")):
            try:
                info = source.lstat()
            except FileNotFoundError:
                stamps.append(None)
            except OSError as exc:
                # 同一不可读代次只按维护节拍重验；恢复可遍历后，正常指纹立即唤醒原键。
                stamps.append({"status": "unresolved", "reason": type(exc).__name__,
                               "errno": exc.errno, "effect_outcome": "not_started"})
            else:
                stamps.append([info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns])
        return stamps

    def _quarantine_scan_due(self, live_settings: SkillLearningSettings) -> bool:
        if not (self.store.directory / "requests_quarantine").is_dir():
            return False
        from .skill_learning_maintenance import learning_reconcile_due

        cursor = self.store.quarantine_scan_cursor()
        return (
            not cursor or bool(cursor.get("bucket")) or cursor.get("dirty") is True
            or (
                cursor.get("unresolved") is True
                and (
                    cursor.get("source_stamp") != self._lesson_source_stamp()
                    or learning_reconcile_due(
                        cursor.get("checked_at", 0), time.time(),
                        interval_seconds=live_settings.maintenance_interval_seconds,
                    )
                )
            )
        )

    def _recover_quarantined_sources(self, live_settings: SkillLearningSettings) -> None:
        """每轮只读一个分桶页，让源损坏和热 FIFO 互不阻塞。"""
        from ..common.nofollow_fs import list_names_beneath
        from ..user_space.directory_paging import directory_page
        from .skill_proposals import CODE_SOURCE_UNREADABLE

        if not self._quarantine_scan_due(live_settings):
            return
        cursor = self.store.quarantine_scan_cursor()
        folder = "requests_quarantine"
        buckets = sorted(
            name for name in list_names_beneath(self.store.directory, (folder,))
            if len(name) == 2 and all(ch in "0123456789abcdef" for ch in name)
        )
        remaining = [name for name in buckets if name >= cursor.get("bucket", "")]
        unresolved = bool(cursor.get("bucket") and cursor.get("unresolved"))
        dirty = bool(cursor.get("bucket") and cursor.get("dirty"))
        source_stamp = cursor.get("source_stamp") if cursor.get("bucket") else self._lesson_source_stamp()
        if remaining:
            bucket = remaining[0]
            names, checkpoint, complete = directory_page(
                self.store.directory, (folder, bucket),
                cursor.get("page", {}) if bucket == cursor.get("bucket") else {},
                live_settings.retention_scan_slice_entries, require_dir_fd=False,
            )
            for name in names:
                key = name.removesuffix(".json")
                if len(key) != 16 or key[:2] != bucket or not name.endswith(".json"):
                    continue
                try:
                    row = self.store.quarantined_source(key)
                    if row is None:
                        continue
                    request = row["request"]
                    self._validate_lesson_source(request)
                except SkillLearningGateError as exc:
                    # 原候选已被删除或改版；保留原隔离回执，等待明确恢复原版本。
                    _LOGGER.debug("Quarantined skill source %s: %s", key, exc.code)
                    unresolved = True
                    continue
                except (OSError, SkillLearningStoreError) as exc:
                    unresolved = True
                    if getattr(exc, "code", None) != CODE_SOURCE_UNREADABLE:
                        _LOGGER.warning("Quarantined skill source %s: %s", key, type(exc).__name__)
                    continue
                outcome = self.store.restore_quarantined_source(key)
                unresolved |= outcome not in {"queued", "duplicate", "consumed", "missing"}
            if not complete or len(remaining) > 1:
                self.store.save_quarantine_scan_cursor({
                    "bucket": remaining[1] if complete else bucket,
                    "page": {} if complete else checkpoint,
                    "unresolved": unresolved, "source_stamp": source_stamp, "dirty": dirty,
                })
                return
        self.store.save_quarantine_scan_cursor({
            "unresolved": unresolved, "source_stamp": source_stamp, "checked_at": time.time(), "dirty": dirty,
        })

    # LLM: 每次入口、维护、模型前后与提交前都通过 config_provider 读取最新有效开关与预算，不缓存旧配置。
    # 函数用途: 读取当前是否启用自学习及最新有效配置。
    def _live_state(self) -> tuple[bool, SkillLearningSettings]:
        provider = getattr(self.runtime, "config_provider", None)
        if not callable(provider):
            return True, self.settings
        cfg = provider()
        if cfg is None:
            return False, self.settings
        cfg = refresh_skill_learning_config(cfg)
        enabled = getattr(cfg, "enable_self_learning", True) is True
        return enabled, SkillLearningSettings.from_config(cfg)

    # LLM: 这一轮正在做活（已升格的会话任务）时由 skill_summarize 调用：按会话任务 id 记标记，这个任务收尾时取走。不写文件。
    # 函数用途: 记下"这个会话任务收尾时要按用户要求总结"。
    def request_learning(self, task_id: str, focus: str) -> None:
        self._user.mark(str(task_id), str(focus or ""))

    # LLM: 只在会话任务完成时被收口调用。先按会话任务 id 取走用户标记；按自动总结同一规则（门槛 1 轮）备好这次的请求，再带上
    #   本轮召回的相关记忆，作为用户要求总结时的材料。有标记就按用户要求入队这份材料（不看最少工具轮数，其余结构化条件照旧）；
    #   没有标记就照常按门槛入队自动总结的请求（不带记忆，和原来逐字节一样）。最后（入队抛错也照做）把材料记成这个会话最近完成
    #   的那次活：按用户要求入队成功才记"已入队过"，队列满或入队出错都不记，用户还能再要（复审 3 轮）。不合格返回 ineligible；
    #   热队列满时由Store合并或保存溢出，仅总缓冲满才记dropped/QUEUE_FULL。副作用：写请求与账本、改两张内存表。
    # 函数用途: 收口时按结构化条件登记一次学习请求，返回 queued/duplicate/queue_full/ineligible。
    def enqueue_from_finalize(self, ctx: object) -> str:
        enabled, live_settings = self._live_state()
        if not enabled:
            return "ineligible"
        evidence = getattr(ctx, 'tool_runtime_evidence', {}) or {}
        if evidence.get('asset_evolution_run_id'):
            request = build_learning_request(ctx, 1)
            if request is not None:
                request['asset_evolution_run_id'] = evidence['asset_evolution_run_id']
                request['asset_evolution_only'] = True
                return self._enqueue(request)
        if getattr(ctx, 'source', '') == 'background_main_agent':
            from .task_learning_bridge import enqueue_completed_task_learning

            outcome = enqueue_completed_task_learning(completion=getattr(ctx, 'trusted_task_completion', None),
                                                       host=self.runtime.task_completion_host)
            return {'enqueued': 'queued', 'duplicate': 'duplicate', 'ineligible': 'ineligible',
                    'conflict': 'conflict'}[outcome['status']]
        attrs = getattr(ctx, "task_attributes", None)
        focus = self._user.take_mark(str((attrs if isinstance(attrs, dict) else {}).get("conversation_task_id") or ""))
        prepared = build_learning_request(ctx, 1)
        material = None if prepared is None else {**prepared, "recalled_memories": recalled_memories(ctx)}
        outcome = "failed"
        try:
            if focus is not None:
                outcome = self._enqueue_requested(ctx, material, focus)
            else:
                request = build_learning_request(ctx, live_settings.min_tool_rounds)
                outcome = "ineligible" if request is None else self._enqueue(request)
        finally:
            if material is not None and material.get("thread_id"):
                self._user.remember(str(material["thread_id"]), material, focus is not None and outcome in _QUEUED)
        return outcome

    # LLM: 有用户标记的收尾：材料不合格（比如后台运行）时在自学习账本 events 里留一条丢弃事件（带 run_id，可追溯；复审小问题），
    #   合格就按用户要求入队。有写文件副作用。
    # 函数用途: 按用户要求把收尾的这次活入队。
    def _enqueue_requested(self, ctx: object, material: dict[str, object] | None, focus: str) -> str:
        if material is None:
            self.store.append_event(SkillLearningEvent(event=EVENT_DROPPED, code=CODE_USER_REQUEST_INELIGIBLE,
                                                       run_id=str(getattr(ctx, "run_id", "") or "")))
            return "ineligible"
        return self._enqueue(_user_request(material, focus))

    # LLM: 用户在做完之后的下一句说"总结一下"时由 skill_summarize 调用：认领这个会话最近完成的那次活备好的请求，按用户要求入队
    #   （和"正在做的活"那条路同一个用户请求键，不被自动总结的同一请求去重）。找不到返回 ("nothing_recent", None)；这次活已按
    #   用户要求入队过返回 ("already_requested", 请求)，不再重复。没入队成功（队列满或写入抛错）就撤回认领，抛错照常往外抛
    #   （复审 3 轮）。副作用：写 requests/ 与账本、改内存表。
    # 函数用途: 把这个会话刚做完的那次活交给自学习流水线，返回 (入队结果, 请求)。
    def summarize_recent(self, thread_id: str, focus: str) -> tuple[str, dict[str, object] | None]:
        enabled, _live = self._live_state()
        if not enabled:
            return "nothing_recent", None
        prepared, already = self._user.claim_latest(str(thread_id or ""))
        if prepared is None:
            return "nothing_recent", None
        if already:
            return "already_requested", prepared
        request, outcome = _user_request(prepared, focus), "failed"
        try:
            outcome = self._enqueue(request)
        finally:
            if outcome not in _QUEUED:
                self._user.release(str(thread_id or ""))
        return outcome, request

    # LLM: V2-4 直通S3 FIFO收口：只收经lesson_candidate_eligible与lesson_carrier=='skill'判定的过程性候选；
    #   绝不写入S1弹窗目录，开关关闭或队列/配额满返回结构化deferred等待重放。
    # 函数用途: 接收子代理产出的过程性经验候选并直投S3学习队列，返回标准CarrierEnqueueResult字典。
    def enqueue_lesson_candidates(
        self, candidates: Sequence[object], *, curator_admitted: bool = False,
    ) -> dict[str, list[dict[str, str]]]:
        from .skill_proposals import (
            CODE_SOURCE_UNREADABLE,
            lesson_candidate_eligible,
            lesson_carrier,
        )

        queued: list[dict[str, str]] = []
        refused: list[dict[str, str]] = []
        deferred: list[dict[str, str]] = []
        items = list(candidates or ())
        if not items:
            return {"queued": queued, "refused": refused, "deferred": deferred}
        for candidate in items:
            cid = str(getattr(candidate, "candidate_id", "") or "").strip()
            if not curator_admitted and not lesson_candidate_eligible(candidate):
                refused.append({
                    "candidate_id": cid,
                    "code": "SKILL_CARRIER_INELIGIBLE",
                    "reason": "候选缺少有效来源任务、内容摘要或处于非活跃状态，无法作为可复用技能入队。",
                })
                continue
            if lesson_carrier(candidate) != "skill":
                refused.append({
                    "candidate_id": cid,
                    "code": "SKILL_CARRIER_NOT_SKILL",
                    "reason": "候选属于单句声明式经验而非多步操作流程，请保留在普通经验记忆载体。",
                })
                continue
            enabled, _live = self._live_state()
            if not enabled:
                (refused if curator_admitted else deferred).append({
                    "candidate_id": cid,
                    "code": "SKILL_LEARNING_DISABLED",
                    "reason": "自学习已关闭，过程性技能候选已暂缓保留；重新启用后可安全重放。",
                })
                continue
            request = lesson_candidate_request(candidate)
            rkey = str(request["request_key"])
            try:
                outcome = self._enqueue(request)
            except (OwnerQuotaExceeded, OwnerQuotaUnavailable):
                deferred.append({
                    "candidate_id": cid,
                    "code": "SKILL_LEARNING_STORAGE_LIMIT",
                    "reason": "当前用户学习存储配额不足，过程性候选已保留等待空间释放后重放。",
                })
                continue
            except SkillLearningGateError as exc:
                refused.append({"candidate_id": cid, "code": exc.code, "reason": str(exc)})
                continue
            except SkillLearningStoreError as exc:
                (deferred if exc.code == CODE_SOURCE_UNREADABLE else refused).append({
                    "candidate_id": cid,
                    "code": exc.code,
                    "reason": str(exc),
                })
                continue
            if outcome in _QUEUED or outcome == "consumed":
                queued.append({
                    "candidate_id": cid,
                    "request_key": rkey,
                    "completion_ref": str(request["completion_ref"]),
                    "status": outcome,
                })
            else:
                deferred.append({
                    "candidate_id": cid,
                    "code": CODE_QUEUE_FULL,
                    "reason": "学习请求队列与溢出缓冲均已满，过程性候选已暂缓保留。",
                })
        return {"queued": queued, "refused": refused, "deferred": deferred}

    # LLM: 写原请求；热区合并/溢出由Store记事件，仅热区及缓冲都满时记dropped/QUEUE_FULL。
    # 函数用途: 入队并对最终容量拒绝留可追溯账本。
    def _enqueue(self, request: dict[str, object], *, deadline: float | None = None) -> str:
        self._validate_lesson_source(request)
        if request.get("candidate_id") or request.get("source_candidate_id"):
            restored = self.store.restore_quarantined_source(str(request["request_key"]))
            if restored != "missing":
                return restored
        options = {} if deadline is None else {"deadline": deadline}
        outcome = self.store.enqueue(request, **options)
        if outcome == "queue_full":
            self.store.append_event(_request_event(EVENT_DROPPED, CODE_QUEUE_FULL, request), **options)
        return outcome

    # LLM: 只读O(1)文件名与registry独立维护时钟，不扫描历史明细、不创建目录、不写锁或触发模型。
    # 函数用途: 判断原队列或自主维护是否待处理，发现只作预筛不授执行权。
    def has_pending(self) -> bool:
        enabled, live_settings = self._live_state()
        if not enabled:
            return False
        if self.store.has_requests():
            return True
        return self._has_maintenance_due(live_settings)

    # LLM: 只在自学习开启且自主维护模式到期、游标未收口或存在待接管已确认提案时返回 True。
    # 函数用途: 供后台调度检查是否存在零模型确定性维护工作。
    def has_maintenance_work(self) -> bool:
        enabled, live_settings = self._live_state()
        if not enabled:
            return False
        return self._has_maintenance_due(live_settings)

    def _has_maintenance_due(self, live_settings: SkillLearningSettings) -> bool:
        if self._quarantine_scan_due(live_settings):
            return True
        if live_settings.maintenance_mode != "autonomous":
            return False
        if self._registry_maintenance_due(live_settings):
            return True
        lesson_provider = getattr(self.runtime, "lesson_provider", None)
        if lesson_provider is None:
            return False
        proposals = lesson_provider()
        return proposals is not None and proposals.adoption_due(
            self.store, interval_seconds=live_settings.maintenance_interval_seconds,
        )

    def _registry_maintenance_due(self, live_settings: SkillLearningSettings) -> bool:
        from .skill_learning_maintenance import learning_reconcile_due, pending_third_strike_due

        if self.store.has_publish_intent():
            return True
        if not self.store.registry_path.is_file():
            return False
        try:
            registry = self.store.load_registry()
        except SkillLearningStoreError:
            return True
        return bool(registry.maintenance_cursor) or pending_third_strike_due(registry) or learning_reconcile_due(
            registry.last_maintenance_at, time.time(), interval_seconds=live_settings.maintenance_interval_seconds,
        )

    # LLM: 最早核准确Agent/原执行与同owner源目录，预筛只读FIFO；维护/候选/收尾写入重核短门，模型等待在门外。
    #   maintenance_only只由真实registry来源内部选择，完成原维护即返回，不消费后来FIFO或调用模型；默认False保原预算/人工proposals。
    # 函数用途: 在后台处理最早的一条学习请求。
    def run_pending(self, *, expected_request_path: Path | None = None, maintenance_only: bool = False) -> SkillLearningRunResult:
        from ..user_space.managed_owner_generation import require_managed_owner_generation

        require_managed_owner_generation("request_admission")
        enabled, live_settings = self._live_state()
        if not enabled:
            return SkillLearningRunResult(STATUS_IDLE)
        if expected_request_path is not None:
            try:
                self.store._request_parts(expected_request_path)
            except (ValueError, SkillLearningStoreError):
                return SkillLearningRunResult(STATUS_BUSY)
        try:
            if live_settings.maintenance_mode == "autonomous":
                lesson_provider = getattr(self.runtime, "lesson_provider", None)
                if lesson_provider:
                    _adopt_committed_lessons_isolated(
                        self.store, lesson_provider(),
                        batch_count=live_settings.retention_scan_slice_entries,
                        interval_seconds=live_settings.maintenance_interval_seconds,
                    )
                publication_pending = self.store.has_publish_intent()
                if publication_pending and not self.store.has_requests():
                    self.store.recover_lifecycle(maintenance_mode=live_settings.maintenance_mode)
                    publication_pending = self.store.has_publish_intent()
                has_surface = (
                    self.store.registry_path.is_file()
                    or self.store.learned_root.is_dir()
                    or (self.store.directory / "proposals").is_dir()
                )
                if has_surface and not publication_pending and (
                    not self.store.registry_path.is_file() or self._registry_maintenance_due(live_settings)
                ):
                    from .skill_learning_maintenance import maintain_learning

                    protection_provider = getattr(self.runtime, "protection_provider", None)
                    protection = (
                        protection_provider()
                        if callable(protection_provider)
                        else {"protection_complete": False}
                    )
                    recheck_protection = getattr(protection, "recheck", None)
                    if protection.get("protection_complete") and callable(recheck_protection):
                        try:
                            current = recheck_protection()
                        except (OSError, ValueError, TypeError, KeyError):
                            current = False
                        if not current:
                            protection = {**protection, "protection_complete": False}
                    maintain_learning(
                        self.store,
                        mode=live_settings.maintenance_mode,
                        cool_seconds=live_settings.cool_seconds,
                        archive_seconds=live_settings.archive_seconds,
                        keep_versions=live_settings.keep_versions,
                        max_skills=live_settings.max_skills,
                        evict_seconds=live_settings.evict_seconds,
                        batch_count=live_settings.retention_scan_slice_entries,
                        batch_bytes=live_settings.retention_scan_slice_bytes,
                        batch_ms=live_settings.retention_scan_slice_ms,
                        config_provider=getattr(self.runtime, "config_provider", None),
                        **protection,
                    )
                    _prune_learning_proposals_isolated(
                        self.store,
                        lesson_provider,
                        batch_count=live_settings.retention_scan_slice_entries,
                    )
            if self._quarantine_scan_due(live_settings):
                with self.store.run_lock():
                    self._recover_quarantined_sources(live_settings)
            if maintenance_only or not self.store.has_requests():
                return SkillLearningRunResult(STATUS_IDLE)
            if foreground_model_active(getattr(self.runtime, "backend", None)):
                return SkillLearningRunResult(STATUS_BUSY)
            with self.store.run_lock(), self.store.defer_request_reads(self._request_read_retry_at):
                return self._run_first(expected_request_path=expected_request_path)
        except BlockingIOError:
            return SkillLearningRunResult(STATUS_BUSY)
        except SkillLearningStoreError as exc:
            return SkillLearningRunResult(EVENT_FAILED, exc.code, reason=type(exc).__name__, effect_outcome="unknown")
        except (OwnerQuotaExceeded, OwnerQuotaUnavailable):
            try:
                operation = self.store.load_publish_intent() or {}
            except SkillLearningStoreError:
                operation = {}
            if operation.get("kind") == "publish":
                return SkillLearningRunResult(
                    STATUS_RETRY, CODE_STORAGE_LIMIT, str(operation["skill_name"]),
                    reason="原发布操作已保留，owner 可用容量恢复后将接续登记。",
                )
            return SkillLearningRunResult(EVENT_FAILED, CODE_STORAGE_LIMIT)

    # LLM: 原.run锁内显式回填后按同owner文件名再核FIFO，旧overflow源移动不误判；预算与实际未知原对象传播保持。
    # 函数用途: 在运行锁内处理一条请求。
    def _run_first(self, *, expected_request_path: Path | None = None) -> SkillLearningRunResult:
        enabled, live_settings = self._live_state()
        if not enabled:
            return SkillLearningRunResult(STATUS_IDLE)
        now = time.monotonic()
        for name, retry_at in list(self._request_read_retry_at.items()):
            if retry_at <= now:
                self._request_read_retry_at.pop(name, None)
        pending = self.store.pending_requests(refill=True, include_overflow=True)
        if not pending:
            return SkillLearningRunResult(STATUS_IDLE)
        deferred = None
        for path in pending:
            if path.name in self._request_read_retry_at:
                continue
            if expected_request_path is not None and path.name != expected_request_path.name:
                return SkillLearningRunResult(STATUS_BUSY)
            observed = self.store.inspect_request(path)
            if observed.request is not None:
                request = observed.request
                break
            if observed.status == "missing":
                continue
            key = path.stem.rsplit("-", 1)[-1]
            error = observed.error
            if observed.status == "damaged":
                try:
                    isolated = self.store.isolate_damaged_request(observed)
                except OSError as exc:
                    error = exc
                else:
                    if isolated:
                        event = SkillLearningEvent(EVENT_DROPPED, CODE_REQUEST_CORRUPT, request_key=key)
                        self.store.append_event(event)
                        return SkillLearningRunResult(event.event, event.code, request_key=key)
            result = self._defer_request_read(path, key, error)
            if expected_request_path is not None:
                return result
            if deferred is None:
                deferred = result
        else:
            return deferred or SkillLearningRunResult(STATUS_BUSY)
        if request["stage"] == "publish_ready":
            # 旧 Wave I 队列在读取时已核对草稿及摘要；改写保留原尝试与来源。
            migrated = {**request, "stage": "draft", "merge_target": {"candidates": []}}
            if not self.store.rewrite_request(path, migrated, expected=request):
                return SkillLearningRunResult(STATUS_BUSY, request_key=request["request_key"])
            request = migrated
        from .skill_proposals import CODE_SOURCE_UNREADABLE

        if request.get("candidate_id") or request.get("source_candidate_id"):
            quarantined = self.store.quarantined_source(str(request["request_key"]))
            if quarantined is not None:
                event = replace(
                    _request_event("quarantined", CODE_SOURCE_UNREADABLE, request),
                    effect_outcome=str(quarantined["effect_outcome"]), reason=str(quarantined["reason"]),
                    source_errno=quarantined.get("source_errno"),
                )
                self.store.quarantine_source(path, request, event)
                return SkillLearningRunResult(
                    event.event, event.code, request_key=event.request_key,
                    effect_outcome=event.effect_outcome, reason=event.reason, source_errno=event.source_errno,
                )
        completed = self.store.reconcile_lesson_completion(request)
        if completed is not None:
            self.store.discard_request(path)
            return SkillLearningRunResult(
                str(completed["event"]), str(completed.get("code") or ""),
                str(completed.get("skill_name") or ""), str(request["request_key"]),
                effect_outcome=str(completed.get("effect_outcome") or ""),
            )
        try:
            self._validate_lesson_source(request)
        except SkillLearningGateError as exc:
            return self._finish(path, request, _request_event(EVENT_REJECTED, exc.code, request), record_completion=False)
        except SkillLearningStoreError as exc:
            if exc.code != CODE_SOURCE_UNREADABLE:
                raise
            return self._retry_source_read(path, request, exc)
        if request.get('asset_evolution_run_id'):
            from .asset_evolution import AssetEvolutionService
            from .asset_promotion import bind_promotion_host

            try:
                with bind_promotion_host(getattr(self.runtime, "task_completion_host", None)):
                    result = AssetEvolutionService(
                        self.store.skills_root.parent,
                        maintenance_mode=live_settings.maintenance_mode,
                    ).process(request['asset_evolution_run_id'])
            except (ToolWriteContextUnavailable, BoundedCallExitUnconfirmedError,
                    OwnerQuotaExceeded, OwnerQuotaUnavailable, SkillLearningStoreError):
                raise
            except CuratorModelStillRunningError:
                return SkillLearningRunResult(STATUS_BUSY, request_key=str(request.get('request_key') or ''))
            except (TypeError, ValueError, SyntaxError, RecursionError) as exc:
                # 只给确定性的处理错误记尝试；I/O、中断、撤权和实际未知不消费请求。
                return self._retry_or_drop(path, request, exc, code=CODE_EVOLUTION_FAILED)
            if request.get('asset_evolution_only'):
                finished = self._finish(path, request, _request_event(EVENT_SKIPPED, '', request))
                return replace(finished, evolution_notices=tuple(result.get('notices', [])))
        # 材料故障不能先花模型预算；确定性失败仍沿原 attempts 有界收口。
        try:
            material = _material(self.store, request, _snapshot_entries(self.runtime.snapshot_provider))
        except (OSError, ValueError, TypeError, SyntaxError, RecursionError) as exc:
            return self._retry_or_drop(path, request, exc, code="SKILL_LEARNING_MATERIAL_FAILED")
        try:
            text = ""
            if request['stage'] in (0, 'draft_pending'):
                from .skill_learning_budget import admit_learning_attempt

                if not self._learning_model_ready():
                    return SkillLearningRunResult(STATUS_BUSY, request_key=request['request_key'])
                blocked = admit_learning_attempt(self.store, path, request, root=self.runtime.deployment_root,
                    global_limit=live_settings.global_daily_limit, owner_limit=live_settings.daily_limit)
                if blocked:
                    return SkillLearningRunResult(blocked, request_key=request['request_key'])
                response = self._call_model_guarded(material, run_path=path, run_request=request)
                text = str(getattr(response, "text", "") or "")
            event = self._decide(
                material,
                text,
                live_settings=live_settings,
                run_path=path,
                run_request=request,
            )
        except _RetryRunAbort as abort:
            return abort.result
        except SkillLearningStoreError as exc:
            if exc.code == CODE_SOURCE_UNREADABLE:
                return self._retry_source_read(path, request, exc)
            raise
        except (ToolWriteContextUnavailable, BoundedCallExitUnconfirmedError,
                OwnerQuotaExceeded, OwnerQuotaUnavailable):
            raise
        except (ValueError, TypeError, SyntaxError, RecursionError) as exc:
            return self._retry_or_drop(path, request, exc, code="SKILL_LEARNING_PROCESSING_FAILED")
        if event.event == STATUS_RETRY:
            if event.code == CODE_STORAGE_LIMIT:
                return SkillLearningRunResult(
                    STATUS_RETRY, event.code, event.skill_name, request['request_key'],
                    reason=event.reason,
                )
            attempts = int(request.get("attempts") or 0) + 1
            if attempts < MAX_REQUEST_ATTEMPT_COUNT:
                try:
                    self._save_continuation(path, request, {"attempts": attempts})
                except _RetryRunAbort as abort:
                    return abort.result
                return SkillLearningRunResult(STATUS_RETRY, event.code, event.skill_name, request['request_key'])
            event = replace(event, event=EVENT_REJECTED)
        return self._finish(path, request, event)

    def _defer_request_read(
        self, path: Path, key: str, error: OSError | None,
    ) -> SkillLearningRunResult:
        if len(self._request_read_retry_at) >= MAX_PENDING_REQUESTS + MAX_OVERFLOW_REQUESTS:
            self._request_read_retry_at.pop(next(iter(self._request_read_retry_at)))
        self._request_read_retry_at[path.name] = time.monotonic() + 1.0
        return SkillLearningRunResult(
            STATUS_RETRY, CODE_REQUEST_UNREADABLE, request_key=key,
            reason="原请求已保留，队列将在退避后重试。",
            source_errno=error.errno if error is not None else None,
        )

    def _learning_model_ready(self):
        from ..settings.curator_profile import auxiliary_profile_cooldown_remaining

        backend = self._live_backend()
        profile = self._auxiliary_profile()
        return (backend is not None and not foreground_model_active(backend)
                and not (profile and auxiliary_profile_cooldown_remaining(profile) > 0))

    def _save_continuation(self, path, request, changes, *, model_response: bool = False):
        from .skill_proposals import CODE_SOURCE_UNREADABLE

        source_failure = None
        try:
            self._validate_lesson_source(request)
        except SkillLearningStoreError as exc:
            if not model_response or exc.code != CODE_SOURCE_UNREADABLE:
                raise
            # 已接到模型结果。只保存原草稿检查点，恢复后仍须重核来源才能发布。
            source_failure = exc
        if not self.store.rewrite_request(path, {**request, **changes}, expected=request):
            raise _RetryRunAbort(SkillLearningRunResult(STATUS_BUSY, request_key=request['request_key']))
        request.update(changes)
        if source_failure is not None:
            raise source_failure

    # LLM: 先看 live_cfg，再看 guard_config；第一个带档案字段或配置路径的对象说了算，和记忆整理同用
    #   effective_auxiliary_model_profile（已保存的用户 YAML 优先）。它给出空串就是关闭，不再去问下一个对象。
    # 函数用途: 获取当前生效的辅助模型 profile 名称。
    def _auxiliary_profile(self) -> str:
        from ..settings.curator_profile import effective_auxiliary_model_profile

        config_provider = getattr(self.runtime, "config_provider", None)
        live_cfg = config_provider() if callable(config_provider) else None
        for cfg in (live_cfg, getattr(self.runtime, "guard_config", None)):
            if cfg is not None and (hasattr(cfg, "memory_curator_model_profile")
                                    or str(getattr(cfg, "config_path", "") or "").strip()):
                return effective_auxiliary_model_profile(cfg)
        return ""

    # LLM: 统一保护首次与合并重试的受限模型调用：不确定执行异常原样上抛，正在运行返回忙等待，其余失败按 attempts 退避落盘。
    # 函数用途: 执行一次带冷却计数和异常处理保护的自主学习模型调用。
    def _call_model_guarded(
        self,
        material: SkillLearningMaterial,
        *,
        run_path: Path | None = None,
        run_request: dict[str, object] | None = None,
    ) -> object:
        from ..settings.curator_profile import (
            clear_auxiliary_profile_cooldown,
            record_auxiliary_profile_failure,
        )

        aux_profile = self._auxiliary_profile()
        try:
            response = self._call_model(material)
            if aux_profile:
                clear_auxiliary_profile_cooldown(aux_profile)
            return response
        except (
            ToolWriteContextUnavailable,
            BoundedCallExitUnconfirmedError,
        ):
            raise
        except CuratorModelStillRunningError as exc:
            if run_path is not None:
                req = run_request if run_request is not None else material.request
                raise _RetryRunAbort(
                    SkillLearningRunResult(STATUS_BUSY, request_key=str(req.get("request_key") or ""))
                ) from exc
            raise
        except Exception as exc:  # noqa: BLE001 - 供应商故障只影响这一条请求，按重试合同记账并更新冷却时间。
            if aux_profile:
                record_auxiliary_profile_failure(aux_profile, type(exc).__name__)
            if run_path is not None:
                req = run_request if run_request is not None else material.request
                raise _RetryRunAbort(self._retry_or_drop(run_path, req, exc)) from exc
            raise

    # LLM: 实时解析器优先，显式传入的 backend 只给独立构造兜底；生产组合根不传 backend，后台辅助模型关闭即为 None。
    # 函数用途: 返回这次自学习实际要用的模型后端，未配置或不可用时返回 None。
    def _live_backend(self) -> object | None:
        backend_provider = getattr(self.runtime, "backend_provider", None)
        explicit_backend = getattr(self.runtime, "backend", None)
        backend = (backend_provider() if callable(backend_provider) else explicit_backend) or explicit_backend
        if backend is None or getattr(backend, "name", "") == "unconfigured":
            return None
        return backend

    # LLM: 后台线程没有前台的会话 ContextVar：按 owner_id + 请求键自绑宿主会话（同一请求的重试共用同一会话值、
    #   不冒用前台线程会话），bounded_call 的 copy_context 会把它带进供应商调用线程；退出即复位。
    # 函数用途: 发起无工具结构化总结；仅自主后台模式附带四载体指导，普通/显式总结保持原提示合同。
    def _call_model(self, material: SkillLearningMaterial) -> object:
        _, active_settings = self._live_state()
        session = "skill-learning:" + str(material.request.get("request_key") or "")
        backend = self._live_backend()
        if backend is None:
            raise RuntimeError("SKILL_LEARNING_MODEL_NOT_CONFIGURED")
        with provider_session_scope((self.runtime.owner_id,), session):
            return call_backend_with_timeout(
                backend,
                prompt=skill_learning_prompt(material, include_carrier_guidance=(
                    active_settings.autonomous_verified and material.request.get('requested_by') != 'user')),
                response_schema=skill_learning_response_schema(),
                timeout_seconds=active_settings.timeout_seconds,
            )

    # LLM: 显式总结或目录失败只提案；Verify不占原短门，写入重新核来源，归属/CAS/guard/配额始终保留。
    #   对高相似新建触发至多1次合并优先重试；ineffective走宿主通道B负向记次；提交前重核最新开关。
    # 函数用途: 解析精确候选并按机器验证发布owner learned方法、记录通道B负向或延迟重复新建。
    def _decide(
        self,
        material: SkillLearningMaterial,
        text: str,
        *,
        live_settings: SkillLearningSettings | None = None,
        run_path: Path | None = None,
        run_request: dict[str, object] | None = None,
    ) -> SkillLearningEvent:
        active_settings = live_settings or self.settings
        request = material.request
        progress = run_request if run_request is not None else {}
        updatable = frozenset(str(item.get("name") or "") for item in material.updatable_skills)
        binding = None
        try:
            if progress.get("draft") is not None:
                decision, binding = verified_learning_draft(progress, "draft", "verified_draft_digest")
            else:
                decision = parse_skill_learning_decision(text, updatable)
                draft = _draft_checkpoint(decision, material) if run_path is not None else None
                if draft is not None:
                    self._save_continuation(
                        run_path, progress, {"stage": "draft", "draft": draft,
                                             "verified_draft_digest": learning_draft_digest(draft)},
                        model_response=True,
                    )
                    binding = draft["binding"]
        except SkillLearningOutputError as exc:
            return replace(_request_event(EVENT_REJECTED, exc.code, request), reason=exc.field)
        if decision.decision == DECISION_SKIP:
            return replace(_request_event(EVENT_SKIPPED, "", request), reason=decision.reason)
        if progress.get("stage") == "merge_done":
            decision, binding = verified_learning_draft(progress, "merge_draft", "merge_digest")
        elif progress.get("stage") == "merge_inflight":
            return replace(_request_event(EVENT_REJECTED, CODE_MERGE_DEFERRED, request), skill_name=decision.name,
                           effect_outcome="unknown",
                           reason="原合并调用可能已发出且结果未保存，请核对原请求；本次未重发合并调用。")
        elif (
            decision.decision == DECISION_CREATE
            and request.get("requested_by") != "user"
            and (active_settings.merge_similarity_percent > 0 or progress.get("stage") == "merge_ready")
            and MAX_MERGE_RETRY_COUNT > 0
        ):
            frozen = progress.get("merge_target")
            similar = frozen["candidates"] if frozen else _similar_managed_skills(
                self.store,
                decision,
                threshold_percent=active_settings.merge_similarity_percent,
            )
            if similar:
                material, decision, retry_event = self._retry_merge_first(
                    material,
                    decision,
                    similar,
                    live_settings=active_settings,
                    run_path=run_path,
                    run_request=run_request,
                )
                if retry_event is not None:
                    return retry_event
                if progress.get("stage") == "merge_done":
                    binding = progress["merge_draft"]["binding"]
        if decision.decision == DECISION_SKIP:
            return replace(_request_event(EVENT_SKIPPED, "", request), reason=decision.reason)
        enabled_now, revalidated_settings = self._live_state()
        if not enabled_now:
            return replace(
                _request_event(EVENT_REJECTED, "SKILL_LEARNING_DISABLED", request),
                skill_name=decision.name,
                reason="自学习开关已在后台校验阶段关闭，本次未写入技能。",
            )
        if decision.decision == DECISION_INEFFECTIVE:
            return self._record_ineffective_decision(decision, request, maintenance_mode=revalidated_settings.maintenance_mode)
        if run_path is not None and progress.get("stage") == "draft" and not progress.get("merge_target"):
            # 两个版本都把已冻结的空候选清单视为无需再调用合并模型。
            self._save_continuation(run_path, progress, {"merge_target": {"candidates": []}})
        source = 'user' if request.get('requested_by') == 'user' else 'auto'
        publish_request = {**request, 'requested_by': source} if run_path is not None else request
        if progress.get('attempt_id'):
            publish_request = {**publish_request, 'operation_id': learning_attempt_token(progress)}
            if progress.get('source_attempt_id'):
                publish_request['attempt_id'] = progress['source_attempt_id']
        publish = PublishRequest(
            decision,
            publish_request,
            material.taken_names,
            revalidated_settings.max_skills,
            self.runtime.guard_config,
            expected_revision=binding[0] if binding else next(
                (item["revision"] for item in material.updatable_skills if item["name"] == decision.name), None),
            expected_sha256=binding[1] if binding else next(
                (item["sha256"] for item in material.updatable_skills if item["name"] == decision.name), ""),
            protection_provider=getattr(self.runtime, "protection_provider", None),
            config_provider=getattr(self.runtime, "config_provider", None),
        )
        try:
            from .asset_promotion import bind_promotion_host, propose_or_promote_skill
            verifier = getattr(self.runtime, 'promotion_verifier', None)
            if verifier is None or verifier in (builtin_machine_verifier, default_machine_promotion_verifier):
                verifier = partial(verify_machine_candidate, store=self.store)
            # LLM: 回调仅本次同步使用，Verify结束后重进原来源门，不缓存授权或callable用于恢复。
            # 函数用途: 在准备完成后执行准确来源的短写入。
            def commit(operation):
                self._validate_lesson_source(request)
                return operation()

            with bind_promotion_host(getattr(self.runtime, "task_completion_host", None)):
                event = propose_or_promote_skill(
                    self.store,
                    publish,
                    verifier=verifier,
                    commit=commit,
                    autonomous_verified=(
                        revalidated_settings.autonomous_verified
                        and request.get('requested_by') != 'user'
                        and not request.get('_learning_catalog_unavailable')
                    ),
                )
            if event.event == 'proposed' and request.get('completion_ref') and not lesson_candidate_completion_ref(request):
                from .skill_learning_publish import retain_proposed_business_source

                commit(lambda: retain_proposed_business_source(self.store, publish))
            return event
        except (OwnerQuotaExceeded, OwnerQuotaUnavailable):
            return replace(
                _request_event(STATUS_RETRY, CODE_STORAGE_LIMIT, request),
                skill_name=decision.name,
                reason="草稿和原操作已保留，owner 可用容量恢复后将续跑发布。",
            )
        except SkillLearningGateError as exc:
            rejected = _request_event(EVENT_REJECTED, exc.code, request)
            detail_reason = str(exc.detail.get("next_action") or "").strip() if isinstance(exc.detail, dict) else ""
            return replace(rejected, skill_name=decision.name, reason=detail_reason or decision.reason)

    # LLM: 发现高相似已有自主学习 Skill 时，把候选详情和合并提示注入唯一 1 次同轮重试，仍未收敛则结构化延迟。
    # 函数用途: 执行至多一次的合并优先重试，返回 (可能扩充updatable后的素材, 最终决定, 短路事件或None)。
    def _retry_merge_first(
        self,
        material: SkillLearningMaterial,
        initial_decision: SkillLearningDecision,
        similar: list[dict[str, object]],
        *,
        live_settings: SkillLearningSettings,
        run_path: Path | None = None,
        run_request: dict[str, object] | None = None,
    ) -> tuple[SkillLearningMaterial, SkillLearningDecision, SkillLearningEvent | None]:
        request = material.request
        progress = run_request if run_request is not None else {}
        registry = self.store.load_registry()
        def deferred(reason):
            return material, initial_decision, replace(
                _request_event(EVENT_REJECTED, CODE_MERGE_DEFERRED, request),
                skill_name=initial_decision.name, reason=reason,
            )

        frozen = progress.get("merge_target")
        if frozen:
            updatables = []
            for name, revision, sha in frozen["bindings"]:
                item = _updatable_by_name(self.store, registry, name)
                if item is None or (item["revision"], item["sha256"]) != (revision, sha):
                    return deferred("原合并目标已有变更，请核对原尝试的目标版本后再提交新请求。")
                updatables.append(item)
        else:
            merged = {str(item["name"]): item for item in material.updatable_skills}
            extra = [_updatable_by_name(self.store, registry, str(match["name"])) for match in similar]
            if not any(extra):
                return material, initial_decision, None
            merged.update((str(item["name"]), item) for item in extra if item is not None)
            updatables = list(merged.values())

        enabled, settings = self._live_state()
        if not enabled:
            return material, initial_decision, _request_event(EVENT_REJECTED, "SKILL_LEARNING_DISABLED", request)
        if run_path is not None and not progress.get("draft"):
            return deferred("原草稿无法保存为安全的合并检查点，请核对草稿后重新发起请求。")
        if run_path is not None and not frozen:
            frozen = {"candidates": similar, "threshold_percent": live_settings.merge_similarity_percent,
                      "bindings": [[item["name"], item["revision"], item["sha256"]] for item in updatables]}
            self._save_continuation(run_path, progress, {"stage": "merge_ready", "merge_target": frozen})
        threshold = frozen["threshold_percent"] if frozen else settings.merge_similarity_percent
        retry_material = replace(material, updatable_skills=tuple(updatables), merge_hint={
            "reason": "similar_skill_exists", "threshold_percent": threshold,
            "proposed_name": initial_decision.name, "candidates": similar,
        })
        if not self._learning_model_ready():
            if run_path is not None:
                raise _RetryRunAbort(SkillLearningRunResult(STATUS_BUSY, request_key=progress['request_key']))
            return deferred("辅助模型暂不可用，已延迟合并。")

        if run_path is not None:
            self._save_continuation(run_path, progress, {"stage": "merge_inflight"})
        try:
            response = self._call_model_guarded(retry_material, run_path=run_path, run_request=run_request)
        except _RetryRunAbort as abort:
            if abort.result.status == STATUS_BUSY:
                # 旧调用仍未退出证明本次调用未准入。
                self._save_continuation(run_path, progress, {"stage": "merge_ready"})
            raise
        try:
            decision = parse_skill_learning_decision(str(getattr(response, "text", "") or ""),
                                                    frozenset(item["name"] for item in updatables))
        except SkillLearningOutputError as exc:
            return material, initial_decision, replace(_request_event(EVENT_REJECTED, exc.code, request), reason=exc.field)
        if decision.decision == DECISION_CREATE and _similar_managed_skills(
                self.store, decision, threshold_percent=threshold):
            return deferred("合并后仍请求新建同类技能，已延迟以避免重复。")
        draft = _draft_checkpoint(decision, retry_material) if run_path is not None else None
        if draft is not None:
            self._save_continuation(
                run_path, progress, {"stage": "merge_done", "merge_draft": draft, "merge_digest": learning_draft_digest(draft)},
                model_response=True,
            )
        return retry_material, decision, None

    # LLM: V2-2 通道 B 自动低效记次：须先核验本轮 used_skill_ids 与本版本 SQLite 正文送达回执，拒绝仅 adopted 归因。
    # 函数用途: 为模型在后台识别为 ineffective 的本轮已使用自学 Skill 登记宿主负向记次。
    def _record_ineffective_decision(
        self,
        decision: SkillLearningDecision,
        request: dict[str, object],
        *,
        maintenance_mode: str | None = None,
    ) -> SkillLearningEvent:
        from .skill_learning_maintenance import (
            _HOST_DELIVERY_KEYS_CTX,
            LearningObservationSource,
            observe_learning,
        )
        from .skill_usage_ledger import _learned_skill_name
        from .skill_usage_receipts import (
            candidate_delivery_task_keys,
            has_body_delivery_receipt,
        )

        target_name = decision.target_skill_name
        registry = self.store.load_registry()
        record = registry.skills.get(target_name)
        if record is None:
            return replace(
                _request_event(EVENT_REJECTED, CODE_INEFFECTIVE_UNATTRIBUTED, request),
                skill_name=target_name,
                reason=f"目标自学技能 {target_name} 已不在登记表中，未写入负向记次。",
            )
        req_root = str(request.get("root_task_id") or "").strip()
        req_task = str(request.get("task_id") or "").strip()
        req_id = str(request.get("request_id") or "").strip()
        run_id = str(request.get("run_id") or "").strip()
        rkey = str(request.get("request_key") or "").strip()
        raw_used = request.get("used_skill_ids") or ()
        used_names = (
            {
                _learned_skill_name("skill", str(item or "").strip())
                for item in raw_used
                if str(item or "").strip()
            }
            if isinstance(raw_used, (list, tuple, set))
            else set()
        )
        used_names.discard("")
        maint = record.maintenance if isinstance(record.maintenance, dict) else {}
        if target_name not in used_names or not has_body_delivery_receipt(
            self.store._runtime_repository(),
            incarnation_id=str(maint.get("incarnation_id") or ""),
            activation_id=str(maint.get("activation_id") or ""),
            content_sha256=record.sha256,
            root_task_id=req_root,
            task_id=req_task,
            request_id=req_id,
        ):
            return replace(
                _request_event(EVENT_REJECTED, CODE_INEFFECTIVE_UNATTRIBUTED, request),
                skill_name=target_name,
                reason=f"当前任务缺少自学技能 {target_name} 本版本的真实正文读取记录或送达回执，未写入负向记次。",
            )
        task_id_arg = req_root or req_task or (f"request:{req_id}" if req_id else f"learning:{rkey or target_name}")
        receipt_id = f"learning:{rkey}" if rkey else f"learning:{target_name}:{task_id_arg}"
        delivery_keys = tuple(
            candidate_delivery_task_keys(
                root_task_id=req_root,
                task_id=req_task,
                request_id=req_id,
            )
        )
        source = LearningObservationSource(
            authority="host",
            receipt_id=receipt_id,
            run_id=run_id,
            incarnation_id=str(maint.get("incarnation_id") or ""),
            activation_id=str(maint.get("activation_id") or ""),
        )
        token = _HOST_DELIVERY_KEYS_CTX.set(delivery_keys) if delivery_keys else None
        try:
            obs = observe_learning(
                self.store,
                target_name,
                sha256=record.sha256,
                task_id=task_id_arg,
                outcome="ineffective",
                source=source,
                maintenance_mode=maintenance_mode or self._live_state()[1].maintenance_mode,
            )
        except SkillLearningGateError as exc:
            return replace(
                _request_event(EVENT_REJECTED, exc.code, request),
                skill_name=target_name,
                reason=decision.reason or str(exc),
            )
        except ValueError as exc:
            return replace(
                _request_event(EVENT_REJECTED, CODE_INEFFECTIVE_UNATTRIBUTED, request),
                skill_name=target_name,
                reason=str(exc),
            )
        finally:
            if token is not None:
                _HOST_DELIVERY_KEYS_CTX.reset(token)

        action = str(obs.get("action") or "")
        code = (
            CODE_INEFFECTIVE_ROLLED_BACK if action == "rolled_back"
            else CODE_INEFFECTIVE_RETIRED if action == "retired"
            else CODE_INEFFECTIVE_RECORDED
        )
        return SkillLearningEvent(
            event="ineffective",
            code=code,
            skill_name=target_name,
            version=record.version,
            sha256=str(obs.get("sha256") or record.sha256),
            request_key=rkey,
            run_id=run_id,
            reason=decision.reason,
        )

    def _retry_source_read(self, path: Path, request: dict, exc: SkillLearningStoreError) -> SkillLearningRunResult:
        attempts = int(request.get("source_read_attempts") or 0) + 1
        updated = {**request, "source_read_attempts": attempts}
        key = str(request["request_key"])
        reason = str(exc.detail.get("reason") or type(exc.__cause__).__name__)
        source_errno = exc.detail.get("errno")
        stage = request.get("stage")
        effect = "not_started" if stage == 0 else "unknown" if stage in {"draft_pending", "merge_inflight"} else "committed"
        if attempts < MAX_REQUEST_ATTEMPT_COUNT:
            self.store.rewrite_request(path, updated, expected=request)
            return SkillLearningRunResult(
                STATUS_RETRY, exc.code, request_key=key, effect_outcome=effect, reason=reason, source_errno=source_errno,
            )
        event = replace(
            _request_event("quarantined", exc.code, request),
            reason=reason, effect_outcome=effect, source_errno=source_errno,
        )
        self.store.quarantine_source(path, updated, event)
        self.store.append_event(event)
        return SkillLearningRunResult(event.event, event.code, request_key=key, effect_outcome=effect, reason=reason,
                                      source_errno=source_errno)

    # LLM: 模型或确定性演进失败沿原attempts有界重试；错误码保留载体，短T保护重写与终账，撤权不消费源。
    # 函数用途: 对失败请求持久化进度或可追溯终态，让后续FIFO继续。
    def _retry_or_drop(self, path: Path, request: dict[str, object], exc: Exception, *, code: str = '') -> SkillLearningRunResult:
        code = code or (CODE_MODEL_TIMEOUT if isinstance(exc, TimeoutError) else CODE_MODEL_FAILED)
        attempts = int(request.get("attempts") or 0) + 1
        if attempts < MAX_REQUEST_ATTEMPT_COUNT:
            updated = {**request, "attempts": attempts}
            if request.get("stage") == "draft_pending":
                # 已明确失败的首稿调用才开始新尝试。中断恢复和合并续跑保持原身份。
                if request.get("completion_ref") and not lesson_candidate_completion_ref(request):
                    updated.setdefault("source_attempt_id", request['attempt_id'])
                updated.update(stage=0, attempt_id=uuid.uuid4().hex)
            self.store.rewrite_request(path, updated)
            return SkillLearningRunResult(STATUS_RETRY, code, request_key=str(request.get("request_key") or ""))
        failed = replace(_request_event(EVENT_FAILED, code, request), reason=type(exc).__name__)
        return self._finish(path, request, failed)

    # LLM: 原短T内先账本再删源，原proposals幂等与正式发布确认不变；未知不假称结束。
    # 函数用途: 记账并结束一条请求。
    def _finish(
        self, path: Path, request: dict[str, object], event: SkillLearningEvent, *, record_completion: bool = True,
    ) -> SkillLearningRunResult:
        if record_completion:
            self.store.record_lesson_completion(request, event)
        self.store.append_event(event)
        self.store.discard_request(path)
        return SkillLearningRunResult(event.event, event.code, event.skill_name,
                                      str(request.get("request_key") or event.request_key),
                                      effect_outcome=event.effect_outcome)


# LLM: 此类仅标记宿主快照失败，不作为模型输入或可持久化授权；与成功但空目录区分。
# 类用途: 在总结材料中保留目录重名保护不完整的事实。
class _UnavailableSkillEntries(tuple):
    pass


# LLM: 真实执行未知原样抛；普通目录失败可降为候选，但不能用空taken_names自动发布遮蔽内置/共享方法。
# 函数用途: 读取完整名字保护来源，显式标记普通快照读取失败。
def _snapshot_entries(provider: Callable[[], object]) -> tuple[object, ...]:
    try:
        snapshot = provider()
    except (ToolWriteContextUnavailable, BoundedCallExitUnconfirmedError):
        raise
    except Exception:  # noqa: BLE001 - 快照不可用不能阻断学习，重名检查退回到磁盘与登记表。
        return _UnavailableSkillEntries()
    return tuple(getattr(snapshot, "entries", ()) or ())


# LLM: existing 是全部来源的名字索引（描述截断，全部受管自学 Skill 带 managed 标记以免被 200 条上限截断）；
#   updatable 优先收本轮 skill_search get 读过、登记在册且未被用户改过的自学 Skill，再补跨任务采用证据，最多 UPDATABLE_COUNT 个；
#   active_lessons 提供同主人活跃经验摘要避免与单句经验载体重复。登记表损坏时抛 SkillLearningStoreError。
# 函数用途: 组装一次总结调用的材料。
def _material(store: SkillLearningStore, request: dict[str, object], entries: tuple[object, ...]) -> SkillLearningMaterial:
    if isinstance(entries, _UnavailableSkillEntries):
        request = {**request, '_learning_catalog_unavailable': True}
    registry = store.load_registry()
    managed_names = set(registry.skills)
    existing_items: list[dict[str, object]] = []
    for entry in entries:
        name = str(getattr(entry, "name", "") or "")
        source = str(getattr(entry, "source", "") or "")
        row: dict[str, object] = {
            "name": name,
            "source": source,
            "description": str(getattr(entry, "description", "") or "")[:EXISTING_DESCRIPTION_CHARS],
        }
        if source == "owner" and name in managed_names:
            row["managed"] = True
        existing_items.append(row)
    existing = tuple(existing_items)
    turn_used = {str(item) for item in (request.get("used_skill_ids") or [])}
    evidence_used: set[str] = set()
    for name, record in registry.skills.items():
        evidence = [row for row in record.maintenance.get('observations', []) if row.get('sha256') == record.sha256]
        if len({row.get('subject') for row in evidence}) >= 2:
            evidence_used.add('owner:' + name)

    def _entry_matches(entry: object, keys: set[str]) -> bool:
        return (
            getattr(entry, "stable_id", "") in keys
            or (getattr(entry, "source", "") == "owner" and getattr(entry, "name", "") in keys)
            or f"owner:{getattr(entry, 'name', '')}" in keys
        )

    ordered: dict[str, dict[str, object]] = {}
    for bucket in (turn_used, evidence_used):
        for entry in entries:
            if not _entry_matches(entry, bucket):
                continue
            item = _updatable(store, registry, entry)
            if item is not None:
                ordered.setdefault(str(item["name"]), item)
                if len(ordered) >= UPDATABLE_COUNT:
                    break
        if len(ordered) >= UPDATABLE_COUNT:
            break
    updatable = tuple(ordered.values())[:UPDATABLE_COUNT]
    taken = frozenset(str(item["name"]) for item in existing if item["name"])
    lessons = _active_lessons_context(store)
    return SkillLearningMaterial(request, existing, updatable, taken, active_lessons=lessons)


# LLM: 任何一项所有权条件不满足都返回 None；返回的是模型可整篇替换的字段（不含 frontmatter 原文）。
# 函数用途: 把一个快照条目转成可更新的自学 Skill 材料。
def _updatable(store: SkillLearningStore, registry: SkillLearningRegistry, entry: object) -> dict[str, object] | None:
    name = str(getattr(entry, "name", "") or "")
    record = registry.skills.get(name)
    path = store.skill_path(name)
    if record is None or getattr(entry, "source", "") != "owner" or not path.is_file():
        return None
    if Path(str(getattr(entry, "path", "") or "")).resolve() != path.resolve():
        return None
    try:
        text = path.read_text(encoding="utf-8")
        if skill_content_sha256(text) != record.sha256:
            return None
        card = parse_skill_file(path, source="owner", require_frontmatter=True)
    except (OSError, ValueError) as exc:
        _LOGGER.warning("跳过不可读 Skill 更新材料 name=%s error=%s", name, type(exc).__name__)
        return None
    return {"name": name, "version": record.version, "revision": record.revision, "sha256": record.sha256,
            "evidence": record.maintenance.get("observations", [])[-10:], "description": card.description,
            "when_to_use": card.when_to_use, "tags": list(card.tags), "body": _body_of(text)}


# LLM: 无快照条目时直接按受管登记与磁盘文件组装可更新详情，用于高相似合并优先重试。
# 函数用途: 按技能名读取可更新的自学 Skill 材料。
def _updatable_by_name(store: SkillLearningStore, registry: SkillLearningRegistry, name: str) -> dict[str, object] | None:
    record = registry.skills.get(name)
    if record is None or owner_layout_exempt(record) or record.maintenance.get("state") == "archived":
        return None
    try:
        text = read_text_beneath(store.skills_root, store.skill_path(name, record=record).relative_to(store.skills_root).parts)
        if text is None or skill_content_sha256(text) != record.sha256:
            return None
        path = store.skill_path(name)
        if not path.is_file():
            return None
        card = parse_skill_file(path, source="owner", require_frontmatter=True)
    except (OSError, ValueError) as exc:
        _LOGGER.warning("跳过不可读 Skill 合并材料 name=%s error=%s", name, type(exc).__name__)
        return None
    return {
        "name": name,
        "version": record.version,
        "revision": record.revision,
        "sha256": record.sha256,
        "evidence": record.maintenance.get("observations", [])[-10:],
        "description": card.description,
        "when_to_use": card.when_to_use,
        "tags": list(card.tags),
        "body": _body_of(text),
    }


# LLM: 仅在 owner lessons 目录已存在时只读读取活跃经验规则摘要，绝不创建目录或阻塞学习主链路。
# 函数用途: 读取当前 owner 的活跃经验规则摘要以提示词去重。
def _active_lessons_context(store: SkillLearningStore) -> tuple[dict[str, object], ...]:
    owner_home = store.skills_root.parent
    lessons_dir = owner_home / "memory" / "lessons"
    if not lessons_dir.is_dir() or lessons_dir.is_symlink():
        return ()
    try:
        from ..memory_store.lessons import LessonRepository

        repo = LessonRepository(lessons_dir, owner_home / "memory" / "routing_index.md")
        records = [item for item in repo.list() if getattr(item, "status", "active") == "active"]
    except Exception:  # noqa: BLE001 - 经验索引损坏或不可读时不阻断技能总结。
        return ()
    records.sort(key=lambda item: (-int(getattr(item, "occurrence_count", 0) or 0), str(getattr(item, "lesson_id", ""))))
    out: list[dict[str, object]] = []
    for rec in records[:ACTIVE_LESSONS_PROMPT_COUNT]:
        out.append({
            "lesson_id": str(rec.lesson_id),
            "subject_key": str(rec.subject_key),
            "summary": bounded_text(rec.content, ACTIVE_LESSON_SUMMARY_CHARS),
            "scope_type": str((rec.scope or {}).get("scope_type") or ""),
        })
    return tuple(out)


class _RetryRunAbort(Exception):
    """内部控制流异常：把合并重试阶段触发的忙等待/退避结果透传回 _run_first。"""

    def __init__(self, result: SkillLearningRunResult) -> None:
        super().__init__(result.status)
        self.result = result


# LLM: 与 skill_learning_store.skill_family_fingerprint 保持一致去 frontmatter 与标题行，防止纯标题空正文算出伪指纹。
# 函数用途: 判断技能正文在去除 frontmatter 与标题行后是否包含至少一个词元。
def _skill_family_has_tokens(body: str) -> bool:
    stripped = re.sub(r"\A---\n.*?\n---\n", "", body or "", flags=re.S)
    stripped = re.sub(r"^#{1,6}[^\n]*", "", stripped, flags=re.M)
    return bool(re.findall(r"[\w]+", stripped.casefold()))


# LLM: 严格遵循 frozen algorithms.merge / merge_tokenizer，只在有界规范化元数据（name/description/when_to_use/tags）上分词，绝不混入正文。
# 函数用途: 计算用于合并相似度 Jaccard 比对的纯元数据词元集合。
def _metadata_similarity_tokens(
    name: str,
    description: str,
    when_to_use: str,
    tags: object,
    tokenize_fn: Callable[[str], list[str]],
) -> set[str]:
    norm_name = " ".join(str(name or "").split())[:64]
    norm_desc = " ".join(str(description or "").split())[:DESCRIPTION_MAX_CHARS]
    norm_when = " ".join(str(when_to_use or "").split())[:WHEN_TO_USE_MAX_CHARS]
    raw_tags = tags if isinstance(tags, (list, tuple)) else ()
    norm_tags = [" ".join(str(tag or "").split())[:64] for tag in list(raw_tags)[:TAGS_MAX_COUNT]]
    joined = " ".join(part for part in (norm_name, norm_desc, norm_when, *norm_tags) if part)
    return set(tokenize_fn(joined)) if joined else set()


# LLM: 复用 router.tokenize 纯元数据 Jaccard（整数交叉乘法）与非空词元正文 task_family_fingerprint；仅比对未归档受管自学 Skill。
# 函数用途: 检索与新建候选相似度达到阈值的既有自学 Skill，按相似度降序截断返回。
def _similar_managed_skills(
    store: SkillLearningStore,
    decision: SkillLearningDecision,
    *,
    threshold_percent: int,
) -> list[dict[str, object]]:
    if threshold_percent <= 0:
        return []
    from .asset_promotion import task_family_fingerprint
    from .router import tokenize

    registry = store.load_registry()
    try:
        managed = store.managed_records(registry, include_archived=False)
    except SkillLearningStoreError:
        managed = {
            name: rec
            for name, rec in registry.skills.items()
            if not owner_layout_exempt(rec) and rec.maintenance.get("state") != "archived"
        }
    if not managed:
        return []
    ca = decision.candidate_asset if isinstance(decision.candidate_asset, dict) else {}
    cand_kind = str(ca.get("kind") or "skill")
    if cand_kind in {"script", "workflow"}:
        cand_fp = task_family_fingerprint(cand_kind, ca)
    else:
        cand_fp = skill_family_fingerprint(decision.body) if _skill_family_has_tokens(decision.body) else ""
    cand_tokens = _metadata_similarity_tokens(
        decision.name,
        decision.description,
        decision.when_to_use,
        decision.tags,
        tokenize,
    )
    matches: list[dict[str, object]] = []
    for rec_name, rec in sorted(managed.items()):
        if rec_name == decision.name:
            continue
        try:
            path = store.skill_path(rec_name, record=rec)
            text = read_text_beneath(store.skills_root, path.relative_to(store.skills_root).parts)
            if text is None or not path.is_file():
                continue
            card = parse_skill_file(path, source="owner", require_frontmatter=True)
        except (OSError, ValueError) as exc:
            _LOGGER.warning("跳过不可读 Skill 相似材料 name=%s error=%s", rec_name, type(exc).__name__)
            continue
        body_text = _body_of(text)
        rec_fp = (
            (str(rec.maintenance.get("task_family_fingerprint") or "") or skill_family_fingerprint(body_text))
            if _skill_family_has_tokens(body_text)
            else ""
        )
        if cand_fp and rec_fp and cand_fp == rec_fp and cand_kind == "skill":
            matched = True
            sim_pct = 100
        else:
            rec_tokens = _metadata_similarity_tokens(
                rec_name,
                card.description,
                card.when_to_use,
                card.tags,
                tokenize,
            )
            union = cand_tokens | rec_tokens
            if not union:
                matched = False
                sim_pct = 0
            else:
                inter_count = len(cand_tokens & rec_tokens)
                union_count = len(union)
                matched = (100 * inter_count) >= (int(threshold_percent) * union_count)
                sim_pct = (100 * inter_count) // union_count
        if matched:
            matches.append({
                "name": rec_name,
                "similarity_percent": int(sim_pct),
                "description": card.description[:EXISTING_DESCRIPTION_CHARS],
                "when_to_use": card.when_to_use,
            })
    matches.sort(key=lambda item: (-int(item["similarity_percent"]), str(item["name"])))
    return matches[:MERGE_CANDIDATES_MAX_COUNT]


def _adopt_committed_lessons_isolated(
    store: SkillLearningStore, proposal_service: object, *, batch_count: int = 0, interval_seconds: int = 0,
) -> None:
    from .skill_proposal_index import ProposalIndexUnavailable
    from .skill_proposals import SkillProposalError

    if proposal_service is None:
        return
    try:
        proposal_service.adopt_pending_committed(
            store, batch_count=batch_count, interval_seconds=interval_seconds,
        )
    except (ProposalIndexUnavailable, SkillProposalError, OSError, ValueError, SkillLearningStoreError) as exc:
        _LOGGER.warning("Committed lesson proposal adoption deferred: %s", getattr(exc, "code", type(exc).__name__))


# LLM: 维护末尾有界清理 S3 陈旧提案与 S1 孤儿提案；单条损坏只记告警，绝不回滚或阻断主维护与 FIFO。
# 函数用途: 有界清扫已归档或过期的 S1/S3 提案文件。
def _prune_learning_proposals_isolated(
    store: SkillLearningStore,
    lesson_provider: Callable[[], object] | None,
    *,
    batch_count: int,
) -> None:
    from .skill_learning_proposals import prune_learning_proposals
    from .skill_proposals import SkillProposalError

    bounded = min(PROPOSAL_PRUNE_BATCH_COUNT, max(1, int(batch_count)))
    if (store.directory / "proposals").is_dir():
        try:
            prune_learning_proposals(store, stale_seconds=DEFAULT_STALE_PROPOSAL_SECONDS, batch_count=bounded)
        except Exception:  # noqa: BLE001 - 提案清理异常不得中断技能维护与请求队列。
            _LOGGER.warning("Failed to prune stale S3 proposals", exc_info=True)
    if callable(lesson_provider):
        try:
            svc = lesson_provider()
        except Exception:  # noqa: BLE001
            svc = None
        if svc is not None and callable(getattr(svc, "prune_orphaned", None)):
            directory = getattr(svc, "directory", None)
            if not isinstance(directory, Path) or directory.is_dir():
                try:
                    svc.prune_orphaned(batch_count=bounded)
                except SkillProposalError as exc:
                    _LOGGER.warning("SkillProposalError during prune_orphaned: %s", exc.code)


# LLM: 自学 Skill 由本模块的渲染器写出，frontmatter 形状固定（首行 ---，下一个 --- 行结束）。
# 函数用途: 取出 SKILL.md 的正文部分。
def _body_of(text: str) -> str:
    lines = text.split("\n")
    closing = next((index for index, line in enumerate(lines[1:], 1) if line.strip() == "---"), 0)
    return "\n".join(lines[closing + 1:]).strip() if lines and lines[0].strip() == "---" else text.strip()


# LLM: 请求类事件只带 request_key/run_id；需要 reason 或 skill_name 的调用方用 dataclasses.replace 补上。
# 函数用途: 生成与某条请求绑定的账本事件。
def _request_event(kind: str, code: str, request: dict[str, object]) -> SkillLearningEvent:
    return SkillLearningEvent(
        event=kind,
        code=code,
        request_key=str(request.get("request_key") or ""),
        run_id=str(request.get("run_id") or ""),
    )


# LLM: 配置已由规范化层保证是整数；这里只防御测试桩或旧对象缺字段。
# 函数用途: 读取一个整数配置并在异常时返回默认值。
def _config_int(config: object, key: str, default: int) -> int:
    try:
        return int(getattr(config, key, default))
    except (TypeError, ValueError):
        return default


__all__ = [
    "CODE_EVOLUTION_FAILED",
    "CODE_INEFFECTIVE_RECORDED",
    "CODE_INEFFECTIVE_RETIRED",
    "CODE_INEFFECTIVE_ROLLED_BACK",
    "CODE_INEFFECTIVE_UNATTRIBUTED",
    "CODE_MERGE_DEFERRED",
    "CODE_MODEL_FAILED",
    "CODE_MODEL_TIMEOUT",
    "FOCUS_LIMIT_CHARS",
    "STATUS_BUSY",
    "STATUS_DAILY_LIMIT",
    "STATUS_IDLE",
    "STATUS_RETRY",
    "SkillLearningRunResult",
    "SkillLearningRuntime",
    "SkillLearningService",
    "SkillLearningSettings",
]
