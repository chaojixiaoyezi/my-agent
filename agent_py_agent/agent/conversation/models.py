
# LLM: 本模块定义 canonical 会话状态；v10 模型选择三字段全缺时迁移为未知，部分或坏事实拒绝，不能伪造旧手动事件。
# Compact提交命令可只推进原检查点head；局部摘要不成为ConversationThread的全线程投影，不新增持久任务摘要表。
# 可选一次能力选择仅由 TaskLink.to_dict/from_dict 保存；缺失不回填，坏 marker 不阻断主任务，其它身份/pins仍严格校验。
# 模块用途: 保存会话、消息、任务继任、目录绑定及分叉谱系；旧记录不推导继任或执行授权。
from __future__ import annotations

import hashlib
import logging
import math
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any

from ..backends.reasoning_control import normalize_reasoning_level
from ..common.fast_dataclass import fast_frozen, fast_replace, slot_setter
from ..settings.decision_settings_schema import empty_decision_settings
from .business_contracts import BusinessExecutionContext
from .capability_selection_state import (
    CAPABILITY_SELECTION_INVALID,
    CAPABILITY_SELECTION_KEY,
    InvalidTaskCapabilitySelection,
    TaskCapabilitySelection,
    decode_capability_selection,
)

SCHEMA_VERSION = "conversation_thread.v10"
# 线程记录里只给界面和宿主用、不进模型上下文的字段：状态条遥测与待送达的宿主提示。拼上下文包的地方都按它剔除。
MODEL_HIDDEN_THREAD_FIELDS = ("model_context_usage", "model_metrics", "pending_host_notices", "conversation_methods", "loaded_tool_names", "metadata", "business_context",
    # 全线程最后用户指针是宿主续跑/CAS事实，可能指向兄弟任务；不能越过已筛选历史进入模型。
    "last_user_message_id", "last_user_request_id",
    # 已中断标记只是状态查询跳过停放链接的宿主提示；活动集原样进入模型，标记变化不改变上下文字节。
    "interrupted_task_ids")
_MODEL_SELECTION_FIELDS = (
    "model_selection_revision", "model_selection_source", "model_selection_last_explicit_revision",
)


# LLM: 原 v10 及更早记录只能在三字段全缺时归一为未知；出现部分新字段不得当旧数据重置，未知来源也不得猜测。
# 函数用途: 读取原线程中的模型选择事实，保留缺失历史与坏数据的区别，不写文件。
def _model_selection_fields(data: dict[str, Any]) -> dict[str, Any]:
    present = set(_MODEL_SELECTION_FIELDS).intersection(data)
    if not present:
        return dict(zip(_MODEL_SELECTION_FIELDS, (0, "unknown", 0)))
    if len(present) != len(_MODEL_SELECTION_FIELDS):
        raise ValueError("会话模型选择事实不完整，原记录未修改。")
    return {key: data[key] for key in _MODEL_SELECTION_FIELDS}


# LLM: 来源是有限的宿主状态而非模型标签；显式版本只记录已发生覆盖，不构成永久 pin，自动采用仍由原宿主负责。
# 函数用途: 拒绝无效计数及互相矛盾的选择事实，供反序列化和原子更新共用。
def _validate_model_selection_fields(revision: int, source: str, last_explicit: int) -> None:
    if (type(revision) is not int or type(last_explicit) is not int or revision < 0
            or not 0 <= last_explicit <= revision or type(source) is not str
            or source not in {"unknown", "default", "inherited", "explicit", "automatic"}):
        raise ValueError("会话模型选择事实无效，原记录未修改。")
    if ((source == "unknown" and (revision or last_explicit)) or (source != "unknown" and not revision)
            or (source == "explicit" and last_explicit != revision)
            or (source == "automatic" and last_explicit == revision)
            or (source in {"default", "inherited"} and (revision != 1 or last_explicit))):
        raise ValueError("会话模型选择版本与来源冲突，原记录未修改。")

THREAD_TASK_LINK_ACTIVE_STATUS = "active"
THREAD_TASK_LINK_INACTIVE_STATUSES = frozenset(
    {
        "abandoned",
        "cancelled",
        "channel_error",
        "completed",
        "done",
        "failed",
        "superseded",
        "taken_over",
        "timeout",
    }
)
# interrupted remains selectable for an explicit user resume, but no runner may
# treat it as implicit authority to restart an old task tree.
THREAD_TASK_LINK_NON_RESURRECTABLE_STATUSES = frozenset(
    {*THREAD_TASK_LINK_INACTIVE_STATUSES, "interrupted"}
)
# 本版调度首次建立监控运行任务链接时写入的归属标记（ThreadTaskLink.pack_origin），之后不改；只有带它的
# 已结算记录才打包进本户月段。旧版写的链接没有它，旧版重写时也会丢掉它，这些记录永远留散件。
TASK_LINK_PACK_ORIGIN = "monitor_run.v1"

# Runtime lifecycle events that belong in the active root turn's structured
# input queue. The scheduler and tool-loop safe-point gate share this authority.
SUBAGENT_LIFECYCLE_WAKE_REASONS = frozenset(
    {
        "subagent_runner_finished",
        "subagent_capability_request_open",
        "subagent_capability_granted",
        "subagent_activity_notice",
    }
)

# 会话间派活唤醒的权威 reason：由 create_session_task 写进唤醒信封，目标会话据此开一轮。
#   值与 agent_core.runtime.turn_trigger.TURN_TRIGGER_SESSION_TASK 相同；改名前先全局搜索两处。
SESSION_TASK_WAKE_REASON = "session_task"
# 会话间消息的唤醒原因；与派活区分，消息唤醒靠投递回执是否已不可逆消费（submitted/consumed/rejected）判定内容是否已被消费。
SESSION_MESSAGE_WAKE_REASON = "session_message"

# Audit findings and capacity notices are independently delivered events from a
# detached named workload.  They remain in the owner-visible transcript and in
# the Audit ledgers, but they are not prior replies authored by the foreground
# conversation agent.  Prompt/compact projections use this typed metadata
# boundary instead of inspecting message prose.
AUDIT_BACKGROUND_TRANSCRIPT_REASONS = frozenset(
    {
        "audit_capacity_alert",
        "audit_finding",
    }
)


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


@dataclass(frozen=True)
class ChannelBinding:
    channel: str
    channel_conversation_id: str
    channel_user_id: str
    canonical_user_id: str
    thread_id: str
    last_active_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ChannelBinding:
        return cls(
            channel=str(data.get("channel") or ""),
            channel_conversation_id=str(data.get("channel_conversation_id") or ""),
            channel_user_id=str(data.get("channel_user_id") or ""),
            canonical_user_id=str(data.get("canonical_user_id") or ""),
            thread_id=str(data.get("thread_id") or ""),
            last_active_at=float(data.get("last_active_at") or 0.0),
        )


@dataclass(frozen=True)
class MessageLogEntry:
    message_id: str
    thread_id: str
    role: str
    content: str
    channel: str = "internal"
    channel_message_id: str = ""
    created_at: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MessageLogEntry:
        # 时间是展示事实；有完整原消息身份才可降为既有未知值0，顺序仍沿canonical偏移。
        raw_created_at = data.get("created_at")
        try:
            created_at = float(raw_created_at or 0.0)
            if not math.isfinite(created_at):
                raise ValueError("message timestamp must be finite")
        except (TypeError, ValueError, OverflowError):
            if (not all(isinstance(data.get(key), str) and data[key].strip()
                        for key in ("message_id", "thread_id", "role"))
                    or not isinstance(data.get("content"), str)):
                raise ValueError("CONVERSATION_MESSAGE_IDENTITY_INVALID: invalid timestamp cannot be recovered without message_id/thread_id/role and explicit content") from None
            created_at = 0.0
            logging.getLogger(__name__).warning(
                "CONVERSATION_MESSAGE_TIMESTAMP_INVALID message_id=%s field=created_at actual_type=%s "
                "fallback=unknown side_effects=not_started next_action=核对原记录时间；原消息身份和正文保持",
                data["message_id"], type(raw_created_at).__name__,
            )
        metadata = data.get("metadata")
        return cls(
            message_id=str(data.get("message_id") or ""),
            thread_id=str(data.get("thread_id") or ""),
            role=str(data.get("role") or ""),
            content=str(data.get("content") or ""),
            channel=str(data.get("channel") or "internal"),
            channel_message_id=str(data.get("channel_message_id") or ""),
            created_at=created_at,
            metadata=metadata if isinstance(metadata, dict) else {},
        )


# 上一条用户消息预览最多保留的字符数：只够做一次补充词面查询，不复制长正文。
PREVIOUS_USER_TURN_PREVIEW_MAX_CHARS = 300


# LLM: 宿主在冻结历史来源的同一遍选择里记下的紧邻上一条用户消息：只有有界预览和身份，不是历史权威，
#   不进 provider 消息、不持久化；召回使用前按 owner/request/actor 复核，对不上就不用。
# 类用途: 把上一轮用户原话的有界预览及其冻结身份交给本轮自动召回做第二路词面查询。
@dataclass(frozen=True)
class PreviousUserTurn:
    preview: str
    owner_id: str
    thread_id: str
    request_id: str
    actor_id: str = ""
    message_id: str = ""


# LLM: This immutable projection is the only provider-facing seed for completed conversation
# history. It carries already-bounded raw turns (or one frozen read-only source of them) plus one
# committed Compact summary; runtime adapters may change role encoding but must not re-window the
# transcript, and a source is resolved only at the native/text preparation boundary.
# 类用途: 把已经由会话层裁定好的摘要和完整历史（具体消息或只读来源）交给模型运行时，避免再拼成每轮变化的大段字符串。
@dataclass(frozen=True)
class ConversationHistorySeed:
    compact_summary: str = ""
    compact_generation: int = 0
    messages: tuple[tuple[str, str], ...] = ()
    canonical_messages: tuple[dict[str, Any], ...] = ()
    # LLM: 只读来源（history_seed.ConversationHistorySource）与上面两个具体字段严格二选一；
    # 只在原 native/text 准备边界解析，不能与具体内容同时成为权威。
    # 字段用途: 让宿主延后物化已裁决的完整历史。
    source: Any = None
    # LLM: 仅供本轮召回的旁路事实，不参与种子相等比较、不进 provider 历史；只有前台 Gateway 宿主会填写。
    # 字段用途: 携带宿主冻结的上一条用户消息预览（PreviousUserTurn），没有时为 None。
    previous_user_turn: PreviousUserTurn | None = field(default=None, compare=False, repr=False)

    # LLM: 互斥在构造时校验，发现同时携带来源与具体内容即拒绝，避免两份权威。
    # 函数用途: 保证种子要么是具体历史、要么是只读来源。
    def __post_init__(self) -> None:
        if self.source is not None and (self.messages or self.canonical_messages):
            raise ValueError("conversation history seed source and concrete messages are exclusive")


def is_audit_background_transcript_entry(entry: MessageLogEntry) -> bool:
    """Return whether one visible transcript row belongs to detached Audit delivery."""

    metadata = entry.metadata if isinstance(entry.metadata, dict) else {}
    return (
        entry.role == "assistant"
        and bool(str(metadata.get("task_id") or "").strip())
        and str(metadata.get("reason") or "").strip().lower()
        in AUDIT_BACKGROUND_TRANSCRIPT_REASONS
        and bool(str(metadata.get("background_delivery_reason") or "").strip())
    )


# LLM: 任务链接是同 owner/thread 的唯一关联；pins 固定版本，一次选择 marker 只记领取/结果摘要，均不复制安装权限。
# 序列化必须用 to_dict：缺 marker 不写键，坏 marker 保留原值并只禁用增强；同步 TaskStore CAS、晋升与 Goal 新建入口。
# 类用途: 保存任务归属、原根输入位置、生命周期及版本；原引用快照或SessionTask引用只从此关联定位。
@dataclass(frozen=True)
class ThreadTaskLink:
    thread_id: str
    task_id: str
    goal: str
    status: str = "active"
    created_at: float = 0.0
    task_path: str = ""
    work_kind: str = ""
    work_name: str = ""
    duration_seconds: int | None = None
    expires_at: float | None = None
    cancellation_scope: str = "foreground"
    # A detached named task continues from one exact point in the shared
    # conversation ledger.  This is a fork boundary, not a second transcript or
    # compact store: later ordinary messages stay in the same thread but are not
    # silently reinterpreted as instructions for the detached task.
    context_anchor_message_id: str = ""
    # ``goal`` is the effective Audit objective.  Prepare turns write only the
    # pending field; one explicit structured publish advances the revision.
    pending_prompt: str = ""
    pending_updated_at: float = 0.0
    # Exact Gateway turn that most recently appended pending prepare text.
    # This prevents a stale/recovered turn from consuming a newer user's
    # pending revision and permits a successful call to be amended only by the
    # same still-running prepare turn.
    pending_prepare_request_id: str = ""
    # Exact user-authored prompt from the most recently published prepare turn.
    # ``goal`` may also contain model-validated operational notes for workers;
    # user-facing status must not present that derived prose as the user's words.
    effective_user_prompt: str = ""
    effective_revision: int = 0
    effective_updated_at: float = 0.0
    effective_prepare_request_id: str = ""
    effective_evidence_refs: tuple[str, ...] = ()
    # Open-world transport facts verified during prepare.  Business meaning
    # remains in ``goal``; these rows only let the runtime hand one exact
    # source to one worker without asking another model turn to rewrite it.
    effective_source_bindings: tuple[dict[str, Any], ...] = ()
    # One named Audit keeps one durable task/workspace identity across runs.
    # Every explicit start increments this host-owned epoch so a later run gets
    # fresh worker attempts, leases, deadlines and traceable run facts. Source
    # cursors/checkpoints and append-only evidence remain on the stable named
    # Audit source identity, so already-ACKed history is not replayed.
    run_epoch: int = 0
    # Exact ordinary-language body of the current explicit start command.
    # It is run-scoped execution context, not published source configuration:
    # on conflict the prepared ``goal`` remains authoritative.
    run_prompt: str = ""
    # 能力包首次读取时固定的版本；只保存在当前任务链接，不能从会话摘要或名称推断。
    skill_snapshot_refs: tuple[dict[str, str], ...] = ()
    # 子代理完成触发的续跑回合把「最终回复在哪个消息」的结构化指向追加在这里（唯一权威位置）。
    # 只存 turn/message id、字符数、交付时间与交付原因，不存正文；管理员视图与取数侧只做投影。
    continuation_refs: tuple[dict[str, Any], ...] = ()
    # 解析续跑关联失败/冲突时的固定原因诊断；与 continuation_refs 互斥出现，供管理员排查。
    continuation_diagnostics: tuple[dict[str, Any], ...] = ()
    capability_selection: TaskCapabilitySelection | None = None
    # 仅用于无损回写坏 marker；诊断只暴露固定代码，不能记录、展示或执行 raw 内容。
    capability_selection_corruption: InvalidTaskCapabilitySelection | None = field(default=None, repr=False)
    # 原主根的宿主专有身份，只由 bind 的 typed keyword 写入；旧缺失不从 attributes/当前发言人补。
    host_channel_actor: dict[str, str] | None = None
    # 原根输入的位置仅由宿主typed keyword冻结；delegate指向SessionTask，不复制引用到子孙attrs。
    host_message_context: dict[str, Any] | None = None
    # 输入依赖只存准确 ID 投影；状态、期限和结果仍由 SessionTaskStore 原输入记录负责。
    input_dependency_refs: tuple[str, ...] = ()
    # 宿主只在同线程、同工作区换代时填写；旧记录缺失时为空，不根据任务ID形状猜测。
    superseded_by_task_id: str = ""
    # 宿主技术截断的一份有界续跑回执；不保存正文或派生执行权限。
    cutoff_continuation: dict[str, Any] | None = None
    # 原用户请求的宿主出处；正常收口只冻结出处，不生成续跑回执。
    host_user_origin: dict[str, str] | None = None
    # 打包归属：只由调度首次建链写 TASK_LINK_PACK_ORIGIN；空值不写键，旧记录字节不变。
    pack_origin: str = ""

    # LLM: None 完全省略选择键，保持旧序列化字节；损坏 marker 原值保留，不能因更新状态/pins 丢弃证据或重建 pending。
    #   续跑字段同理：空集合完全省略键，旧档案经普通状态更新重写后字节不变。
    # 函数用途: 生成任务JSON，空继任及缺失宿主字段省略，保留已有继任和输入绑定供恢复校验。
    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        selection = payload.pop("capability_selection")
        if self.cutoff_continuation is None:
            payload.pop("cutoff_continuation")
        if self.host_user_origin is None:
            payload.pop("host_user_origin")
        if not self.pack_origin:
            payload.pop("pack_origin")
        corruption = payload.pop("capability_selection_corruption")
        refs = payload.pop("continuation_refs")
        diagnostics = payload.pop("continuation_diagnostics")
        input_refs = payload.pop("input_dependency_refs")
        if not self.superseded_by_task_id:
            payload.pop("superseded_by_task_id")
        if input_refs:
            payload["input_dependency_refs"] = list(input_refs)
        if payload.get("host_channel_actor") is None:
            payload.pop("host_channel_actor", None)
        if payload.get("host_message_context") is None:
            payload.pop("host_message_context", None)
        if corruption is not None:
            payload[CAPABILITY_SELECTION_KEY] = corruption["raw"]
        elif selection is not None:
            payload[CAPABILITY_SELECTION_KEY] = self.capability_selection.to_dict()
        if refs:
            payload["continuation_refs"] = [dict(item) for item in refs]
        if diagnostics:
            payload["continuation_diagnostics"] = [dict(item) for item in diagnostics]
        return payload

    # LLM: 只提供 bounded 代码，原坏值不进入日志/模型；缺键与坏键必须区分且两者都不能作为待领取资格。
    # 函数用途: 返回选择增强的非阻断诊断，不改变原任务的读取错误合同。
    @property
    def capability_selection_warning_codes(self) -> tuple[str, ...]:
        return (CAPABILITY_SELECTION_INVALID,) if self.capability_selection_corruption is not None else ()

    # LLM: pins 损坏仍严格拒绝；选择 marker 单独降为只跳过增强的诊断，旧缺键绝不补 pending，其余未知字段沿旧行为忽略。
    # 函数用途: 恢复任务、继任及原输入位置；旧记录继任为空，不从模型属性补值。
    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ThreadTaskLink:
        selection, corruption = decode_capability_selection(data)
        return cls(
            thread_id=str(data.get("thread_id") or ""),
            task_id=str(data.get("task_id") or ""),
            goal=str(data.get("goal") or ""),
            status=str(data.get("status") or "active"),
            created_at=float(data.get("created_at") or 0.0),
            task_path=str(data.get("task_path") or ""),
            work_kind=str(data.get("work_kind") or ""),
            work_name=str(data.get("work_name") or ""),
            duration_seconds=(
                max(1, int(data["duration_seconds"]))
                if data.get("duration_seconds") is not None
                else None
            ),
            expires_at=(
                float(data["expires_at"])
                if data.get("expires_at") is not None
                else None
            ),
            cancellation_scope=str(data.get("cancellation_scope") or "foreground"),
            host_channel_actor=data.get("host_channel_actor"),
            host_message_context=data.get("host_message_context"),
            input_dependency_refs=tuple(str(item) for item in data.get("input_dependency_refs", []) if isinstance(item, str) and item),
            superseded_by_task_id=data.get("superseded_by_task_id", ""),
            context_anchor_message_id=str(
                data.get("context_anchor_message_id") or ""
            ),
            pending_prompt=str(data.get("pending_prompt") or ""),
            pending_updated_at=float(data.get("pending_updated_at") or 0.0),
            pending_prepare_request_id=str(
                data.get("pending_prepare_request_id") or ""
            ),
            effective_user_prompt=str(data.get("effective_user_prompt") or ""),
            effective_revision=max(0, int(data.get("effective_revision") or 0)),
            effective_updated_at=float(data.get("effective_updated_at") or 0.0),
            effective_prepare_request_id=str(
                data.get("effective_prepare_request_id") or ""
            ),
            effective_evidence_refs=tuple(
                str(item)
                for item in (data.get("effective_evidence_refs") or [])
                if str(item)
            ),
            effective_source_bindings=tuple(
                dict(item)
                for item in (data.get("effective_source_bindings") or [])
                if isinstance(item, dict)
            ),
            run_epoch=max(0, int(data.get("run_epoch") or 0)),
            run_prompt=str(data.get("run_prompt") or ""),
            skill_snapshot_refs=tuple(_task_skill_refs(data.get("skill_snapshot_refs", []))),
            continuation_refs=tuple(
                dict(item)
                for item in (data.get("continuation_refs") or [])
                if isinstance(item, dict)
            ),
            cutoff_continuation=data.get("cutoff_continuation"),
            host_user_origin=data.get("host_user_origin"),
            pack_origin=str(data.get("pack_origin") or ""),
            continuation_diagnostics=tuple(
                dict(item)
                for item in (data.get("continuation_diagnostics") or [])
                if isinstance(item, dict)
            ),
            capability_selection=selection,
            capability_selection_corruption=corruption,
        )


# LLM: 旧任务无字段时是空集合；新字段损坏必须暴露，不可过滤坏行后继续换用当前包。
# 函数用途: 严格读回原任务保存的能力引用，不创建安装或授权事实。
def _task_skill_refs(value: object) -> list[dict[str, str]]:
    from ..capability.task_references import normalize_skill_reference

    if not isinstance(value, (list, tuple)):
        raise ValueError("SKILL_TASK_REFERENCES_INVALID")
    return [normalize_skill_reference(row) for row in value]


def thread_task_run_started_at(link: object, *, fallback: float = 0.0) -> float:
    """Return the typed start edge of the current finite named-work run.

    ``created_at`` is the durable identity's creation time and may precede an
    Audit run by many prepare turns.  Activation atomically writes the run's
    ``duration_seconds`` and ``expires_at``; their difference is therefore the
    authoritative start edge without adding a second lifecycle clock.  Legacy
    links without those facts retain their historical fallback behavior.
    """
    try:
        expires_at = float(getattr(link, "expires_at", 0.0) or 0.0)
        duration = int(getattr(link, "duration_seconds", 0) or 0)
    except (TypeError, ValueError):
        return max(0.0, float(fallback or 0.0))
    if expires_at > 0 and duration > 0:
        return max(0.0, expires_at - duration)
    return max(0.0, float(fallback or 0.0))


@dataclass(frozen=True)
class ProgressPolicy:
    policy_id: str
    thread_id: str
    task_id: str
    interval_seconds: int
    next_due_at: float
    route_channel: str = "internal"
    route_target: str = ""
    enabled: bool = True
    last_report_at: float = 0.0
    report_on_blocked: bool = True
    report_on_completion: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ProgressPolicy:
        metadata = data.get("metadata")
        return cls(
            policy_id=str(data.get("policy_id") or ""),
            thread_id=str(data.get("thread_id") or ""),
            task_id=str(data.get("task_id") or ""),
            interval_seconds=max(0, int(data.get("interval_seconds") or 0)),
            next_due_at=float(data.get("next_due_at") or 0.0),
            route_channel=str(data.get("route_channel") or "internal"),
            route_target=str(data.get("route_target") or ""),
            enabled=bool(data.get("enabled", True)),
            last_report_at=float(data.get("last_report_at") or 0.0),
            report_on_blocked=bool(data.get("report_on_blocked", True)),
            report_on_completion=bool(data.get("report_on_completion", True)),
            metadata=metadata if isinstance(metadata, dict) else {},
        )


# LLM: This immutable command carries one already-validated compact candidate into the store;
# ConversationThread remains the persisted authority after the command is applied. A scoped
# checkpoint advances the same head/CAS while preserving the full-thread summary and cursor.
# 类用途: 把摘要、checkpoint 和精确游标作为一个整体交给存储层，避免一串参数彼此错配。
@dataclass(frozen=True)
class ConversationCompactCommit:
    summary: str
    operation_evidence: dict[str, object]
    checkpoint_id: str
    compacted_through_message_id: str
    compacted_through_byte_offset: int
    source_messages: int
    source_tool_pairs: int
    publish_thread_view: bool = True


# LLM: 仅恢复现有provider上下文/用量/指标对象，不改变来源权威或补造选择事件；非对象保持原空值语义。
# 函数用途: 集中读取会话的三个provider诊断字段，让会话恢复入口保持可读。
def _thread_provider_fields(data):
    keys = ("provider_context_observation", "model_context_usage", "model_metrics")
    return {key: data[key] if isinstance(data.get(key), dict) else {} for key in keys}


# LLM: ConversationThread 是历史、压缩点、模型引用与选择版本、决策覆盖及上下文投影的唯一持久权威；
# 选择版本不能代替连接版本或授权；方法账本只经 capability.method_carry 使用，不进入摘要与模型线程投影。
# 类用途: 保存模型设置、压缩点、目录与分叉来源；工作区修订只约束目录切换，不替代授权。
@fast_frozen
@dataclass(frozen=True, slots=True)
class ConversationThread:
    thread_id: str
    canonical_user_id: str
    owner_id: str = ""
    owner_home: str = ""
    # LLM: 仅存 owner 配置引用，不保存密钥；空串表示旧记录尚未首次冻结，不是每轮跟随用户默认。
    # 字段用途: 固定当前会话的模型，多个窗口打开同一会话共享，不同会话互不改变。
    model_profile_id: str = ""
    # LLM: 三字段共同描述已记录选择；旧数据为 0/unknown/0，不从现有 profile 反推历史操作。
    # 字段用途: 用稳定版本识别迟到建议，最近显式版本只表示覆盖事实，不锁定未来工作片。
    model_selection_revision: int = field(default=0, kw_only=True)
    model_selection_source: str = field(default="unknown", kw_only=True)
    model_selection_last_explicit_revision: int = field(default=0, kw_only=True)
    # LLM: 只由原线程选择版本事务打时间；旧记录未知为 None，不使用 thread.updated_at 推断选择时刻。
    # 字段用途: 区分保存选择与实际采用的时间，普通会话更新不改变它。
    model_selection_selected_at: float | None = field(default=None, kw_only=True)
    # LLM: 覆盖信封只存字段及 revision，不复制默认值、凭据或阶段计时；旧记录显式迁移为空覆盖。
    # 字段用途: 保存本会话临时决策偏好，删除字段即可恢复 owner/部署配置的继承。
    decision_settings: dict[str, Any] = field(default_factory=empty_decision_settings)
    title: str = ""
    status: str = "active"
    summary: str = ""
    # 与已有消息追加后的线程更新同次发布；新用户输入使旧技术续跑代次失效。
    last_user_message_id: str = ""
    last_user_request_id: str = ""
    compacted_through_message_id: str = ""
    compacted_through_byte_offset: int = 0
    compact_generation: int = 0
    compact_updated_at: float = 0.0
    compact_source_messages: int = 0
    compact_source_tool_pairs: int = 0
    compact_checkpoint_id: str = ""
    compact_consecutive_failures: int = 0
    compact_failure_updated_at: float = 0.0
    compact_failure_code: str = ""
    # LLM: 随图摘要（vision_summary）typed 失败时写成当前 compact_generation；压缩成功推进代次即失效并重置为 -1。
    # 字段用途: 让同一代次的下一次压缩改走归档引用，不用会被无关失败覆盖的 compact_failure_code。
    compact_vision_failed_generation: int = -1
    # LLM: This numeric-only observation calibrates the next reconstructed provider slice. It is
    # valid only for the recorded compact generation and stable request-surface fingerprint;
    # every committed history rewrite clears it atomically with the compact cursor.
    # 字段用途: 保存上次模型真实看到的输入量，避免后台唤醒后丢失校准而反复提前压缩。
    provider_context_observation: dict[str, Any] = field(default_factory=dict)
    # LLM: 最近 preflight 的纯数字显示记录，不是计费或校准权威；Compact 与此字段在同一原子提交清代。
    # 字段用途: 让主/子代理空闲和重新打开后仍能展示最后一次调用前的上下文。
    model_context_usage: dict[str, Any] = field(default_factory=dict)
    # LLM: 只读数值投影不进入模型上下文；累计费用仍从用量账本读取，压缩不得清除此显示副本。
    # 字段用途: 保留当前代理最近一帧模型统计，重连和子代理切页也能查看。
    model_metrics: dict[str, Any] = field(default_factory=dict)
    # LLM: LLM summary prose cannot be the authority for whether a compacted
    # assistant turn actually executed a side effect.  This bounded public
    # ledger is advanced atomically with the compact cursor and injected beside
    # the summary on later turns.
    # 字段用途: 保存已压缩历史中的结构化操作核验证据；不从摘要或聊天正文反向推断。
    compact_operation_evidence: dict[str, Any] = field(default_factory=dict)
    verbose_level: str = "off"
    # LLM: 智能程度用户八档（auto/off/low/medium/high/xhigh/max/ultra）；空串表示本会话未设置、回落全局默认。
    #   主会话由 /effort 写入，子代理线程在创建时写入；换算与控制方式见 backends/reasoning_control.py。
    # 字段用途: 保存本会话的推理强度设置，多个窗口打开同一会话共享。
    reasoning_effort: str = ""
    # LLM: 待送达的宿主提示（conversation/host_notices.HostNotice.to_dict），由同一会话下一次前台回复按编号取走；
    #   不进入模型上下文（MODEL_HIDDEN_THREAD_FIELDS），同一来源只留最新一条，最多 HOST_NOTICE_LIMIT_COUNT 条。
    # 字段用途: 暂存要在下一条回复顶部告诉用户的宿主提示（如智能程度检测结论）。
    pending_host_notices: tuple[dict[str, object], ...] = ()
    # LLM: 唯一会话方法账本，读写和校验归 capability.method_carry；隐藏且空时不写，保留旧线程序列化字节。
    # 字段用途: 暂存主会话成功读过的包和 skill 身份、资料路径与压缩代次，不存正文或权限。
    conversation_methods: tuple[dict[str, object], ...] = field(default=(), metadata={"omit_empty": True})
    # LLM: 名称仅用于Schema展示；工具授权仍取本次快照，空字段省略以兼容旧线程。
    # 字段用途: 保存本线程累计发现的工具，压缩摘要不承载此状态。
    loaded_tool_names: tuple[str, ...] = field(default=(), metadata={"omit_empty": True})
    created_at: float = 0.0
    updated_at: float = 0.0
    channel_bindings: tuple[ChannelBinding, ...] = ()
    task_ids: tuple[str, ...] = ()
    task_history_version: int = 0
    active_task_ids: tuple[str, ...] = ()
    # LLM: active_task_ids 里链接已核为 interrupted 的有序子集，只由 TaskStore 在线程锁内随链接维护（停放先写链接再标记，
    #   重开先摘标记再写链接）；读者一律与 active_task_ids 取交集，活动集成员与保留/命名/退役语义不变。
    # 字段用途: 让状态查询不必逐条核读大量已停放链接；空时不写 JSON，保持旧记录字节。
    interrupted_task_ids: tuple[str, ...] = field(default=(), kw_only=True, metadata={"omit_empty": True})
    workspace_task_id: str = ""
    # The trusted client cwd is thread state. workspace_task_id is the latest task projection for
    # status/navigation; only an exact bound request, Goal, or active link may turn it into cwd.
    cwd: str = ""
    # LLM: 缺省继承原cwd，fork字段仅描述来源，不绑定原运行；目录CAS独立于模型/Compact代次。
    # 字段用途: 让目录多会话可筛选，并记录主会话分支来源。
    workspace_root: str = field(default="", kw_only=True)
    forked_from_thread_id: str = field(default="", kw_only=True)
    forked_from_message_id: str = field(default="", kw_only=True)
    fork_lineage_depth: int = field(default=0, kw_only=True)
    revision: int = field(default=1, kw_only=True)
    runtime_workspace_roots: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)
    # LLM: 宿主来源投影（learning_source 模块的 8 字段格式）：线程创建时写入；旧记录缺省为空
    #   表示未知（不可学），不按消息 role 或正文回填；后台/调度/派活回合由消息级事实覆盖。
    # 字段用途: 保存本会话的默认学习来源；空值不写 JSON，保持旧记录字节稳定。
    learning_source: dict[str, Any] = field(
        default_factory=dict, kw_only=True, metadata={"omit_empty": True}
    )
    # 完整任务上下文仍归 canonical SessionTask；仅让宿主携带已核验投影，不落线程 JSON/模型上下文。
    business_context: BusinessExecutionContext | None = field(
        default=None, kw_only=True, repr=False, compare=False, metadata={"host_only": True}
    )

    # LLM: 构造与 replace 同源验证选择事实；选择时间缺失保持未知，非有限数或错误类型不得混入诊断。
    # 函数用途: 拒绝坏模型/目录版本，旧线程目录从cwd补齐；不读写文件或推断授权。
    def __post_init__(self) -> None:
        if self.business_context is not None and not isinstance(self.business_context, BusinessExecutionContext):
            raise TypeError("business_context 必须是宿主 BusinessExecutionContext 或 None")
        if not self.workspace_root and self.cwd:
            _set_thread_workspace_root(self, self.cwd)
        if type(self.revision) is not int or self.revision < 1:
            raise ValueError("会话工作区修订无效")
        if type(self.fork_lineage_depth) is not int or self.fork_lineage_depth < 0:
            raise ValueError("会话分叉深度无效")
        _validate_model_selection_fields(
            self.model_selection_revision, self.model_selection_source, self.model_selection_last_explicit_revision,
        )
        if self.model_selection_revision and not self.model_profile_id:
            raise ValueError("已知模型选择缺少模型引用，原记录未修改。")
        stamp = self.model_selection_selected_at
        if stamp is not None and (type(stamp) not in (int, float) or not math.isfinite(stamp) or stamp < 0):
            raise ValueError("会话模型选择时间无效，原记录未修改。")

    # LLM: 原 v10 同次序列化选择事实、设置和历史/Compact/校准投影；不另写事件账或模型秘密，须同步旧记录迁移测试。
    # 函数用途: 将线程和目录/分叉来源写成JSON；空方法账本省略，不改旧摘要或指纹字段。
    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["schema_version"] = SCHEMA_VERSION
        payload.pop("business_context", None)
        payload["channel_bindings"] = [item.to_dict() for item in self.channel_bindings]
        payload["task_ids"] = list(self.task_ids)
        payload["active_task_ids"] = list(self.active_task_ids)
        payload["interrupted_task_ids"] = list(self.interrupted_task_ids)
        # 只把相同摘要存为同一线程头内的内容引用；逻辑证据与 checkpoint 账本不变。
        evidence = payload["compact_operation_evidence"]
        if evidence.get("summary") == self.summary:
            summary_bytes = self.summary.encode("utf-8")
            if len(summary_bytes) > 1024:
                evidence["summary"] = {"$thread_summary_sha256": hashlib.sha256(summary_bytes).hexdigest()}
        for key, value in (
            ("conversation_methods", self.conversation_methods),
            ("loaded_tool_names", self.loaded_tool_names),
            ("learning_source", self.learning_source),
            ("interrupted_task_ids", self.interrupted_task_ids),
            ("last_user_message_id", self.last_user_message_id),
            ("last_user_request_id", self.last_user_request_id),
        ):
            if not value:
                payload.pop(key, None)
        return payload

    # LLM: 原 v10 及更早记录三选择字段全缺才归一为未知；坏/部分字段和未知 thread 版本拒绝，不补造手动事件。
    # 函数用途: 读取新旧会话，目录缺栏只继承原cwd，分叉缺栏保持未分叉；方法仍经原模块校验。
    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ConversationThread:
        from ..capability.method_carry import methods_from
        from ..settings.decision_settings_schema import thread_decision_settings
        from .tool_discovery import normalized_loaded_tools

        decision_settings = thread_decision_settings(data)
        bindings = data.get("channel_bindings")
        active_task_ids = data.get("active_task_ids")
        task_ids = data.get("task_ids")
        metadata = data.get("metadata")
        summary = str(data.get("summary") or "")
        raw_evidence = data.get("compact_operation_evidence")
        evidence = dict(raw_evidence) if isinstance(raw_evidence, dict) else {}
        reference = evidence.get("summary")
        if isinstance(reference, dict) and "$thread_summary_sha256" in reference:
            expected = {"$thread_summary_sha256": hashlib.sha256(summary.encode("utf-8")).hexdigest()}
            if reference != expected:
                raise ValueError("compact evidence summary reference does not match thread summary")
            evidence["summary"] = summary
        return cls(
            thread_id=str(data.get("thread_id") or ""),
            canonical_user_id=str(data.get("canonical_user_id") or ""),
            owner_id=str(data.get("owner_id") or ""),
            owner_home=str(data.get("owner_home") or ""),
            model_profile_id=str(data.get("model_profile_id") or ""),
            last_user_message_id=str(data.get("last_user_message_id") or ""),
            last_user_request_id=str(data.get("last_user_request_id") or ""),
            **_model_selection_fields(data),
            model_selection_selected_at=data.get("model_selection_selected_at"),
            decision_settings=decision_settings,
            title=str(data.get("title") or ""),
            status=str(data.get("status") or "active"),
            summary=summary,
            compacted_through_message_id=str(
                data.get("compacted_through_message_id") or ""
            ),
            compacted_through_byte_offset=max(
                0,
                int(data.get("compacted_through_byte_offset") or 0),
            ),
            compact_generation=max(0, int(data.get("compact_generation") or 0)),
            compact_updated_at=float(data.get("compact_updated_at") or 0.0),
            compact_source_messages=max(0, int(data.get("compact_source_messages") or 0)),
            compact_source_tool_pairs=max(
                0,
                int(data.get("compact_source_tool_pairs") or 0),
            ),
            compact_checkpoint_id=str(data.get("compact_checkpoint_id") or ""),
            compact_consecutive_failures=max(
                0,
                int(data.get("compact_consecutive_failures") or 0),
            ),
            compact_failure_updated_at=float(
                data.get("compact_failure_updated_at") or 0.0
            ),
            compact_failure_code=str(data.get("compact_failure_code") or ""),
            compact_vision_failed_generation=(
                int(data["compact_vision_failed_generation"])
                if isinstance(data.get("compact_vision_failed_generation"), int) else -1
            ),
            **_thread_provider_fields(data),
            compact_operation_evidence=evidence,
            verbose_level=_verbose_level(data.get("verbose_level")),
            reasoning_effort=normalize_reasoning_level(data.get("reasoning_effort")),
            pending_host_notices=_pending_host_notices(data.get("pending_host_notices")),
            conversation_methods=methods_from(data.get("conversation_methods")),
            loaded_tool_names=normalized_loaded_tools(data.get("loaded_tool_names")),
            created_at=float(data.get("created_at") or 0.0),
            updated_at=float(data.get("updated_at") or 0.0),
            channel_bindings=tuple(
                ChannelBinding.from_dict(item)
                for item in (bindings if isinstance(bindings, list) else [])
                if isinstance(item, dict)
            ),
            # 旧数据只有 active_task_ids；首次读取时把它同时视为历史索引，
            # 后续写回便自然升级，不需要破坏性迁移。
            task_ids=tuple(
                str(item)
                for item in (
                    task_ids
                    if isinstance(task_ids, list)
                    else active_task_ids
                    if isinstance(active_task_ids, list)
                    else []
                )
            ),
            task_history_version=1 if data.get("task_history_version") == 1 else 0,
            active_task_ids=tuple(
                str(item) for item in (active_task_ids if isinstance(active_task_ids, list) else [])
            ),
            interrupted_task_ids=_interrupted_task_ids(data.get("interrupted_task_ids")),
            workspace_task_id=str(data.get("workspace_task_id") or ""),
            cwd=str(data.get("cwd") or ""),
            workspace_root=str(data.get("workspace_root") or data.get("cwd") or ""),
            forked_from_thread_id=str(data.get("forked_from_thread_id") or ""),
            forked_from_message_id=str(data.get("forked_from_message_id") or ""),
            fork_lineage_depth=data.get("fork_lineage_depth", 0),
            revision=data.get("revision", 1),
            runtime_workspace_roots=_runtime_workspace_roots(
                data.get("runtime_workspace_roots")
            ),
            metadata=metadata if isinstance(metadata, dict) else {},
            # 旧记录没有 learning_source 键时为空 dict（未知来源），不回填用户默认。
            learning_source=(
                data.get("learning_source")
                if isinstance(data.get("learning_source"), dict)
                else {}
            ),
        )


# LLM: 用户活动独立于updated_at；同一请求只算一次，不管先单独登记还是随用户消息一起登记。
# 函数用途: 给会话记上一次真实用户发言的时间和单调代次，供闲置压缩提交核验。
def with_user_activity(thread: ConversationThread, request_id: str, current: float) -> ConversationThread:
    metadata = dict(thread.metadata or {})
    if request_id and metadata.get("last_user_activity_request_id") == request_id:
        return thread
    generation = metadata.get("user_activity_generation", 0)
    generation = generation if type(generation) is int and generation >= 0 else 0
    metadata.update(last_user_activity_at=current, user_activity_generation=generation + 1,
                    last_user_activity_request_id=request_id)
    return fast_replace(thread, metadata=metadata, updated_at=max(thread.updated_at, current))


# LLM: 旧记录没有这个键时为空；只接受非空字符串列表，形状不符整体按空处理（状态查询回落为逐条核读），不从活动集推断。
# 函数用途: 读取线程记录里的已中断任务标记。
def _interrupted_task_ids(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        return ()
    return tuple(value)


# LLM: 旧记录没有这个字段时为空；只保留四个键都是字符串的条目，可选的 details 是字典时原样带上（没有就不出现这个键），
#   内容的清洗与校验归 conversation/host_notices。
# 函数用途: 读取线程记录里的待送达宿主提示。
def _pending_host_notices(value: object) -> tuple[dict[str, object], ...]:
    rows = value if isinstance(value, (list, tuple)) else ()
    keys = ("notice_id", "source", "code", "text")
    return tuple({**{key: row[key] for key in keys}, **_notice_details(row)} for row in rows
                 if isinstance(row, dict) and all(isinstance(row.get(key), str) for key in keys))


# 函数用途: 取提示条目的 details（字典时原样返回为 {"details": ...}，否则为空）。
def _notice_details(row: dict) -> dict[str, object]:
    details = row.get("details")
    return {"details": dict(details)} if isinstance(details, dict) and details else {}


def _verbose_level(value: object) -> str:
    level = str(value or "off").strip().lower()
    return level if level in {"off", "on", "full", "stream"} else "off"


# LLM: JSON reads produce lists while in-process atomic updates may return tuples before a reload;
# both forms represent the same immutable thread root set and must round-trip identically.
# 函数用途: 将会话工作区根字段规范化成去空的不可变字符串元组。
def _runtime_workspace_roots(value: object) -> tuple[str, ...]:
    items = value if isinstance(value, (list, tuple)) else ()
    return tuple(str(item) for item in items if str(item or "").strip())


_set_thread_workspace_root = slot_setter(ConversationThread, "workspace_root")


# LLM: 一次后台答复的权威落账事实。canonical 记录 (persisted) 与外部送达 (delivery_status)
# 是两条独立事实：外发失败不得抹掉 owner 的会话记录，会话记录也不得冒领外部送达。
# 唤醒确认、重投和排障只读这里的结构化字段，不得从正文或渠道名反推。
# 类用途: 记录一条后台回复最终落在哪里，以及下次唤醒是否还需要只重投这份正文。
@dataclass(frozen=True)
class BackgroundDeliveryCommit:
    content: str
    delivery_status: str
    # canonical thread 是否留下了这条回复；保证答复可查，但不等于外部送达。
    persisted: bool
    # canonical 提交产生的消息 ID；空表示没有本地记录。重投与排障的正文引用。
    message_id: str = ""
    # external_delivery(外发成功) / canonical_record(本地权威记录) /
    # outbox_pending(已冻结待重投) / suppressed(投递层判定为内部协议) / none(无可交付正文)
    commit_kind: str = "none"
    # 该路线能否以本地权威会话作为交付面（决定审计回执能否记在 canonical 主体上）。
    transcript_route: bool = False
    # 未送达的正文是否已冻结在本条唤醒上，供下次 tick 只重投、不重跑业务。
    outbox_frozen: bool = False
    # 回复已交付，但答应转告的人或加急结果还没写进监控账；唤醒不能结案，由冻结重投补写，不再发一遍。
    monitor_owed: bool = False


# LLM: One background slice report separates delivery receipt from exact durable task lifecycle;
# scheduler callers must never equate a model response with completion while task_status is active.
# 类用途: 汇总后台主代理一片工作的回复、工具统计、投递结果和结构化任务状态。
@dataclass(frozen=True)
class BackgroundMainAgentReport:
    thread_id: str
    task_id: str
    reason: str
    response: str
    route_channel: str
    route_target: str
    created_at: float
    # 本轮工具调用的结构化统计(§6-B4 无进展退避的判据来源:零成功调用=无进展轮)。
    tool_call_count: int = 0
    tool_success_count: int = 0
    # 宿主按真实回合结束原因授予续跑资格；仅有 Goal active 或一段回复都不能绕过错误/审批/未知副作用。
    goal_continuation_allowed: bool = False
    # 只统计 ToolRuntimePolicy 明示为 mutating/dangerous 的成功调用；只读成功不能
    # 伪装成任务推进并持续清空后台退避。
    material_progress_count: int = 0
    goal_tool_progress: dict[str, object] | None = None
    # 后台主代理可以内部推进但不必把每个子任务的碎片回复写进普通聊天。
    delivery_status: str = "sent"
    delivery_reason: str = ""
    # A durable wake remains pending until its required side effect has a
    # committed receipt. Ordinary background turns keep the default.
    wake_handled: bool = True
    # The exact conversation task link is the scheduler's completion authority. A model slice may
    # return while this remains active because durable child/lifecycle work will continue later.
    task_status: str = ""
    # 这片回复最终落在哪里(见 BackgroundDeliveryCommit)。日志和排障读这两个字段，
    # 不再出现“投递状态缺失、正文引用为空”的盲区。
    commit_kind: str = "none"
    message_id: str = ""
    # 路线归属：local(本地会话就是读取面) / external(声明过外发、欠一次真实外送) /
    # undeclared(部署没声明过该通道，永不外发)。排障时用它区分“没发”与“不该发”。
    route_ownership: str = ""
    # 这片执行的结构化结束状态与原因（AgentRunResult.runtime_status / runtime_reason），定时执行收口据此选择
    # 结算码（如工具结果无法确认）；只读结构化值，不解析回复正文。冻结重投没有新执行：Goal 续跑片从冻结载荷还原
    # 原片的值（连同三项计数），其它冻结重投保持空。
    runtime_status: str = ""
    runtime_reason: str = ""
    # 这片执行的结构化回合结束原因（turn_end：completed/blocked/max-tokens/aborted/error/interrupted），取自显示快照；
    #   Goal 续跑片的冻结重投从冻结载荷还原，其它冻结重投保持空。续跑资格被扣下时只用它给用户写宿主提示，不参与续跑判定。
    turn_end_reason: str = ""
    # False 只出现在旧冻结载荷的重投报告上：没有可信的原片计数，Goal 续跑判定跳过本片计数（不按 0 次成功记空片）。
    goal_slice_facts_known: bool = True


# LLM: One immutable event preserves the model-call summary produced by one
# finalized turn under its exact owner-scoped thread. It contains counters only,
# never prompts, responses, provider credentials, or lifecycle decisions.
# 类用途: 把主代理、后台续作和子代理每一轮的真实模型用量追加到所属会话账本。
@dataclass(frozen=True)
class ThreadModelUsageEvent:
    event_id: str
    thread_id: str
    request_id: str
    run_id: str
    task_id: str
    source: str
    model_calls: dict[str, Any]
    created_at: float = 0.0

    # LLM: Serialization keeps the schema marker beside every append-only row
    # so future migrations never infer record shape from its directory name.
    # 函数用途: 将一次会话模型用量事件转换成可持久化字典。
    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "thread_model_usage_event.v1",
            "event_id": self.event_id,
            "thread_id": self.thread_id,
            "request_id": self.request_id,
            "run_id": self.run_id,
            "task_id": self.task_id,
            "source": self.source,
            "model_calls": dict(self.model_calls),
            "created_at": self.created_at,
        }

    # LLM: Usage rows fail closed on unknown schema or missing identity; a
    # corrupt row must never be treated as zero spend.
    # 函数用途: 从持久化字典恢复一次模型用量事件并校验关键字段。
    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ThreadModelUsageEvent:
        model_calls = data.get("model_calls")
        event = cls(
            event_id=str(data.get("event_id") or "").strip(),
            thread_id=str(data.get("thread_id") or "").strip(),
            request_id=str(data.get("request_id") or "").strip(),
            run_id=str(data.get("run_id") or "").strip(),
            task_id=str(data.get("task_id") or "").strip(),
            source=str(data.get("source") or "").strip(),
            model_calls=dict(model_calls) if isinstance(model_calls, dict) else {},
            created_at=float(data.get("created_at") or 0.0),
        )
        if (
            str(data.get("schema_version") or "") != "thread_model_usage_event.v1"
            or not event.event_id
            or not event.thread_id
            or not event.request_id
            or event.model_calls.get("schema") != "model_call_summary.v1"
        ):
            raise ValueError("thread model usage event is invalid")
        return event


@dataclass(frozen=True)
class ObservationEvent:
    observation_id: str
    thread_id: str
    event_type: str
    summary: str
    urgency: str = "normal"
    severity: str = ""
    source_agent_id: str = ""
    parent_agent_id: str = ""
    root_task_id: str = ""
    evidence_refs: tuple[str, ...] = ()
    requires_main_agent: bool = False
    requires_llm_report: bool = False
    observed_at: float = 0.0
    handled_at: float = 0.0
    wake_signal_id: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["evidence_refs"] = list(self.evidence_refs)
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ObservationEvent:
        metadata = data.get("metadata")
        refs = data.get("evidence_refs")
        return cls(
            observation_id=str(data.get("observation_id") or ""),
            thread_id=str(data.get("thread_id") or ""),
            event_type=str(data.get("event_type") or ""),
            summary=str(data.get("summary") or ""),
            urgency=str(data.get("urgency") or "normal"),
            severity=str(data.get("severity") or ""),
            source_agent_id=str(data.get("source_agent_id") or ""),
            parent_agent_id=str(data.get("parent_agent_id") or ""),
            root_task_id=str(data.get("root_task_id") or ""),
            evidence_refs=tuple(str(item) for item in (refs if isinstance(refs, list) else [])),
            requires_main_agent=bool(data.get("requires_main_agent", False)),
            requires_llm_report=bool(data.get("requires_llm_report", False)),
            observed_at=float(data.get("observed_at") or 0.0),
            handled_at=float(data.get("handled_at") or 0.0),
            wake_signal_id=str(data.get("wake_signal_id") or ""),
            metadata=metadata if isinstance(metadata, dict) else {},
        )


@fast_frozen
@dataclass(frozen=True, slots=True)
class WakeSignal:
    wake_signal_id: str
    thread_id: str
    observation_id: str = ""
    urgency: str = "urgent"
    severity: str = ""
    reason: str = ""
    source_agent_id: str = ""
    parent_agent_id: str = ""
    root_task_id: str = ""
    summary: str = ""
    evidence_refs: tuple[str, ...] = ()
    created_at: float = 0.0
    handled_at: float = 0.0
    status: str = "pending"
    dedupe_key: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["evidence_refs"] = list(self.evidence_refs)
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WakeSignal:
        metadata = data.get("metadata")
        refs = data.get("evidence_refs")
        return cls(
            wake_signal_id=str(data.get("wake_signal_id") or ""),
            thread_id=str(data.get("thread_id") or ""),
            observation_id=str(data.get("observation_id") or ""),
            urgency=str(data.get("urgency") or "urgent"),
            severity=str(data.get("severity") or ""),
            reason=str(data.get("reason") or ""),
            source_agent_id=str(data.get("source_agent_id") or ""),
            parent_agent_id=str(data.get("parent_agent_id") or ""),
            root_task_id=str(data.get("root_task_id") or ""),
            summary=str(data.get("summary") or ""),
            evidence_refs=tuple(str(item) for item in (refs if isinstance(refs, list) else [])),
            created_at=float(data.get("created_at") or 0.0),
            handled_at=float(data.get("handled_at") or 0.0),
            status=str(data.get("status") or "pending"),
            dedupe_key=str(data.get("dedupe_key") or ""),
            metadata=metadata if isinstance(metadata, dict) else {},
        )


__all__ = [
    "BackgroundMainAgentReport",
    "ChannelBinding",
    "ConversationThread",
    "ThreadModelUsageEvent",
    "GUIDANCE_TARGET_TYPES",
    "GuidanceEntry",
    "MessageLogEntry",
    "ObservationEvent",
    "ProgressPolicy",
    "SCHEMA_VERSION",
    "SUBAGENT_LIFECYCLE_WAKE_REASONS",
    "SESSION_MESSAGE_WAKE_REASON",
    "SESSION_TASK_WAKE_REASON",
    "ThreadTaskLink",
    "ThreadGoal",
    "THREAD_GOAL_OBJECTIVE_MAX_CHARS",
    "THREAD_GOAL_STATUSES",
    "THREAD_TASK_LINK_ACTIVE_STATUS",
    "THREAD_TASK_LINK_INACTIVE_STATUSES",
    "THREAD_TASK_LINK_NON_RESURRECTABLE_STATUSES",
    "WakeSignal",
    "new_id",
    "normalize_guidance_target_type",
]


# ---------------------------------------------------------------------------
# Guidance model (lightweight — imported by guidance_tool to avoid circular deps)
# ---------------------------------------------------------------------------

GUIDANCE_TARGET_TYPES = frozenset({"agent_run", "thread", "task", "case", "request"})


@dataclass(frozen=True)
class GuidanceEntry:
    guidance_id: str
    target_type: str
    target_id: str
    message: str
    sender: str = ""
    priority: str = "normal"
    delivery: str = "next_turn"
    created_at: float = 0.0
    delivered_at: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GuidanceEntry:
        metadata = data.get("metadata")
        return cls(
            guidance_id=str(data.get("guidance_id") or ""),
            target_type=str(data.get("target_type") or ""),
            target_id=str(data.get("target_id") or ""),
            message=str(data.get("message") or ""),
            sender=str(data.get("sender") or ""),
            priority=str(data.get("priority") or "normal"),
            delivery=str(data.get("delivery") or "next_turn"),
            created_at=float(data.get("created_at") or 0.0),
            delivered_at=float(data.get("delivered_at") or 0.0),
            metadata=metadata if isinstance(metadata, dict) else {},
        )


def normalize_guidance_target_type(value: object) -> str:
    text = str(value or "").strip()
    return text if text in GUIDANCE_TARGET_TYPES else ""


THREAD_GOAL_STATUSES = frozenset(
    {"active", "paused", "blocked", "usage_limited", "budget_limited", "complete"}
)
# 会话目标正文最多 4000 字符：限制单目标描述长度。
THREAD_GOAL_OBJECTIVE_MAX_CHARS = 4000


# LLM: A thread goal is a persistent execution overlay on one existing conversation, never a second chat/session.
# 类用途: 保存 `/goal` 的目标、状态和对应任务引用，支持自动续跑、暂停、恢复和完成。
@dataclass(frozen=True)
class ThreadGoal:
    goal_id: str
    thread_id: str
    objective: str
    task_id: str
    name: str = ""
    status: str = "active"
    token_budget: int | None = None
    duration_seconds: int | None = None
    tokens_used: int = 0
    time_used_seconds: int = 0
    created_at: float = 0.0
    updated_at: float = 0.0
    revision: int = 1
    metadata: dict[str, Any] = field(default_factory=dict)
    transition: dict[str, Any] = field(default_factory=dict)

    # LLM: Goal records cross process boundaries as plain JSON with no model-derived status aliases.
    # 函数用途: 把目标状态转换成持久化字典。
    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    # LLM: 白名单投影唯一 Goal 记录；metadata_only 不读取名字、目标正文或私有 metadata，保持默认展示兼容。
    # 函数用途: 展示目标状态与用量；纯元数据诊断只提供编号、版本、时间和预算，不输出任务内容。
    def public_dict(self, *, metadata_only: bool = False) -> dict[str, Any]:
        payload = {
            "goalId": self.goal_id,
            "threadId": self.thread_id,
            "status": self.status,
            "tokensUsed": self.tokens_used,
            "timeUsedSeconds": self.time_used_seconds,
            "createdAt": int(self.created_at),
            "updatedAt": int(self.updated_at),
            "revision": self.revision,
        }
        if not metadata_only:
            payload["objective"] = self.objective
            if self.name:
                payload["name"] = self.name
        else:
            payload["taskId"] = self.task_id
        if self.token_budget is not None:
            payload["tokenBudget"] = self.token_budget
        if self.duration_seconds is not None:
            payload["durationSeconds"] = self.duration_seconds
        if self.transition:
            from .goal_transition import public_goal_transition

            payload["transition"] = public_goal_transition(self.transition)
        return payload

    # LLM: Unknown statuses remain visible for fail-closed validation in the store; they are not silently normalized.
    # 函数用途: 从目标 JSON 恢复强类型记录。
    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ThreadGoal:
        metadata = data.get("metadata")
        from .goal_transition import public_goal_transition

        return cls(
            goal_id=str(data.get("goal_id") or ""),
            transition=public_goal_transition(data.get("transition")),
            thread_id=str(data.get("thread_id") or ""),
            objective=str(data.get("objective") or ""),
            task_id=str(data.get("task_id") or ""),
            name=str(data.get("name") or ""),
            status=str(data.get("status") or "active"),
            token_budget=(
                int(data["token_budget"])
                if data.get("token_budget") is not None
                else None
            ),
            duration_seconds=(
                max(1, int(data["duration_seconds"]))
                if data.get("duration_seconds") is not None
                else None
            ),
            tokens_used=max(0, int(data.get("tokens_used") or 0)),
            time_used_seconds=max(0, int(data.get("time_used_seconds") or 0)),
            created_at=float(data.get("created_at") or 0.0),
            updated_at=float(data.get("updated_at") or 0.0),
            revision=max(1, int(data.get("revision") or 1)),
            metadata=metadata if isinstance(metadata, dict) else {},
        )
