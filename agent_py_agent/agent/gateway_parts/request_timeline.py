# LLM: 每个请求一条端到端墙钟时间线：accepted（受理入队）→ claimed（认领提交）→ admitted（worker 开始执行）
#   → first_model_call → body_end → terminal_visible。
#   只在本进程内存里有界保存（按最久未用淘汰），终态可见时打一行结构化日志并丢弃；同一阶段只记第一次。
#   纯诊断：不写盘、不参与任何调度/收口判定，异常一律吞掉。60-TUI 压测里无法回答“请求卡在哪一段”，这里补齐证据。
#   R3：同一行另带 context_build_ms（上下文准备分项）、admission_wait_reason（只按派发/准入/车道落盘或实测的结构化事实
#   归类，不从文案推断）与 db_write_ms（本请求认领、阶段记录、完成审计与终态提交的实测持久化耗时）；旧键全部保留。
# 模块用途: 记录并输出逐请求阶段时间线，供压测与卡顿定位。
from __future__ import annotations

import json
import logging
import math
import threading
import time
from collections import OrderedDict

# 进程内最多同时跟踪的请求时间线条数，超过按最久未用淘汰。
REQUEST_TIMELINE_MAX_ENTRIES = 4096
STAGES = ("accepted", "claimed", "admitted", "first_model_call", "body_end", "terminal_visible")
# admission_wait_reason 的全部取值；"none" 表示没有任何派发/准入/车道等待事实。
ADMISSION_WAIT_REASONS = ("none", "session_busy", "lock_contention", "lane_queue")
# 准入层落盘的原因码（request_worker.GatewayAdmission / 会话定序 / 插话预检）到时间线枚举的映射；未登记的原因码按排队计。
_SESSION_BUSY_CODES = frozenset({"conversation_busy", "conversation_pinned"})
_LOCK_CONTENTION_CODES = frozenset({"target_turn_unavailable"})
# 车道让出回队落盘的 deferred_reason（"错误码" 或 "错误码:原因"）按错误码精确映射；未登记的错误码按排队计。
_DEFERRED_SESSION_BUSY_CODES = frozenset({"conversation_busy", "CONVERSATION_LANE_DEFERRED"})
_DEFERRED_LOCK_CONTENTION_CODES = frozenset({"GATEWAY_HISTORY_INDEX_PENDING", "GATEWAY_PROJECTION_READ_DEFERRED"})
# 认领到开工之间实测的记录锁等待达到该毫秒数才算锁争用；更短的等待属于正常加锁开销。
REQUEST_TIMELINE_LOCK_WAIT_MIN_MS = 50.0
# 认领提交窗口（lease_started_at 到认领时间线落点）超过该秒数视为跨进程旧认领，不计入本进程写盘耗时。
_CLAIM_COMMIT_MAX_SECONDS = 600.0
_CONTEXT_BUILD_STEP_KEYS = (
    ("compact_total_ms", "compact_load"),
    ("compact_read_file_ms", "compact_read_file"),
    ("compact_parse_ms", "compact_parse"),
    ("compact_index_query_ms", "compact_index_query"),
    ("history_ms", "history_source"),
    ("artifacts_ms", "artifacts"),
    ("workspace_task_ms", "workspace_task"),
)
_TIMELINES: OrderedDict[str, dict[str, object]] = OrderedDict()
_LOCK = threading.Lock()
_LOGGER = logging.getLogger(__name__)


# 函数用途: 记录某请求某阶段的首次墙钟时间；未知阶段或空请求号忽略。
def stamp(request_id: str, stage: str, at: float | None = None, *, attempt_id: str = "") -> None:
    key = str(request_id or "")
    if not key or stage not in STAGES:
        return
    value = time.time() if at is None else float(at)
    with _LOCK:
        timeline = _TIMELINES.get(key)
        if timeline is None:
            timeline = _TIMELINES[key] = {"execution_attempt_id": attempt_id} if attempt_id else {}
        if attempt_id and timeline.get("execution_attempt_id") != attempt_id:
            return
        timeline.setdefault(stage, value)
        _retain_recent(key)


def _retain_recent(key: str) -> None:
    _TIMELINES.move_to_end(key)
    while len(_TIMELINES) > REQUEST_TIMELINE_MAX_ENTRIES:
        _TIMELINES.popitem(last=False)


def _observed_time(value) -> float | None:
    try:
        value = float(value or 0)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if value > 0 and math.isfinite(value) else None


def stamp_claim(request_id: str, payload: dict) -> None:
    """认领发表后原子切换本代时间线，长存的首领和排队年龄单独保留。"""
    key = str(request_id or "")
    if not key:
        return
    accepted = _observed_time(payload.get("created_at")) or _observed_time(payload.get("submitted_at"))
    claimed = _observed_time(payload.get("lease_started_at"))
    ready = _observed_time(payload.get("attempt_ready_at"))
    attempt_id = payload.get("execution_attempt_id")
    if not isinstance(attempt_id, str) or not attempt_id:
        if accepted is not None:
            stamp(key, "accepted", accepted)
        if claimed is not None:
            stamp(key, "claimed", claimed)
        return
    epoch = payload.get("lease_epoch")
    if type(epoch) is not int or claimed is None:
        return
    with _LOCK:
        previous = _TIMELINES.get(key, {})
        previous_epoch = previous.get("lease_epoch")
        if type(previous_epoch) is int and previous_epoch >= epoch:
            return
        first_claimed = _observed_time(payload.get("first_claimed_at")) or previous.get("first_claimed")
        if first_claimed is None and epoch == 1:
            first_claimed = claimed
        same_attempt = previous.get("execution_attempt_id") == attempt_id
        timeline = dict(previous) if same_attempt else {}
        timeline.update(execution_attempt_id=attempt_id, lease_epoch=epoch, claimed=claimed)
        if accepted is not None:
            timeline["accepted"] = accepted
        if ready is not None:
            timeline["attempt_ready"] = ready
        if first_claimed is not None:
            timeline["first_claimed"] = first_claimed
        facts = _admission_facts(payload)
        if facts:
            timeline["_admission"] = facts
        commit_seconds = time.time() - claimed
        if 0.0 <= commit_seconds <= _CLAIM_COMMIT_MAX_SECONDS:
            # 认领发表在 lease_started_at 之后才回调这里：两点之差是本次搬运+落盘+同步的实测窗口。
            _add_db_write_locked(timeline, "claim", commit_seconds * 1000.0)
        _TIMELINES[key] = timeline
        _retain_recent(key)


# LLM: 只读认领载荷里准入层自己落盘的结构化字段（admission_wait_* 由派发准入拒绝时写入，deferred_reason 由车道让出回队写入），
#   不读文案；没有任何等待事实时返回空字典，旧调用方的时间线内容保持不变。
# 函数用途: 从认领载荷提取准入等待原因、次数与回队让出原因。
def _admission_facts(payload: dict) -> dict[str, object]:
    facts: dict[str, object] = {}
    reason = payload.get("admission_wait_reason")
    count = payload.get("admission_wait_count")
    waited_at = _observed_time(payload.get("admission_wait_at"))
    ready_at = _observed_time(payload.get("attempt_ready_at"))
    # 等待事实跨回队保留在原记录里；只认本代就绪之后记下的那次，旧代的等待不算到本代头上。
    current = waited_at is None or ready_at is None or waited_at >= ready_at
    if isinstance(reason, str) and reason and current and (type(count) is not int or count > 0):
        facts["admission"] = reason
    deferred = payload.get("deferred_reason")
    if isinstance(deferred, str) and deferred:
        facts["deferred"] = deferred
    return facts


# 函数用途: 调用方持 _LOCK，把一段实测持久化耗时累加到时间线的分项账。
def _add_db_write_locked(timeline: dict[str, object], kind: str, ms: float) -> None:
    if not math.isfinite(ms) or ms < 0:
        return
    writes = timeline.get("_db_write")
    if not isinstance(writes, dict):
        writes = timeline["_db_write"] = {}
    writes[kind] = writes.get(kind, 0.0) + ms


# LLM: 只记本进程实测的请求记录持久化（阶段记录/进度/审计等），lock_wait_ms 是同次写前取记录锁的实测等待；
#   attempt_id 不同的旧执行代次不得写进新代时间线。未跟踪的请求不新建条目（避免旁路写入撑大表）。
# 函数用途: 为请求累加一次实测写盘耗时与取锁等待。
def add_db_write(request_id: str, ms: float, *, kind: str = "request_record", attempt_id: str = "",
                 lock_wait_ms: float = 0.0) -> None:
    key = str(request_id or "")
    try:
        ms, lock_wait_ms = float(ms), float(lock_wait_ms)
    except (TypeError, ValueError):
        return
    if not key:
        return
    with _LOCK:
        timeline = _TIMELINES.get(key)
        if timeline is None or (attempt_id and timeline.get("execution_attempt_id") not in (None, attempt_id)):
            return
        _add_db_write_locked(timeline, kind, ms)
        if math.isfinite(lock_wait_ms) and lock_wait_ms > 0:
            timeline["_lock_wait_ms"] = timeline.get("_lock_wait_ms", 0.0) + lock_wait_ms


# LLM: IC-R3-TIMELINE-STEPS：steps 取 conversation_context.context_prep_steps_ms（R3-2 合入前缺省为空），缺失时退回同对象
#   已有的 prep_steps_ms 里同名的分项；压缩细分项（read_file/parse/index_query）缺失时为 None，cache_hit 缺省 False。
#   total_ms 是执行侧实测的整段上下文准备耗时。只记录，不影响执行。
# 函数用途: 记下本请求本代的上下文构建分项耗时。
def note_context_build(request_id: str, conversation_context: object, total_ms: float | None, *,
                       attempt_id: str = "") -> None:
    key = str(request_id or "")
    if not key:
        return
    steps = getattr(conversation_context, "context_prep_steps_ms", None) or {}
    if not isinstance(steps, dict) or not steps:
        legacy = getattr(conversation_context, "prep_steps_ms", None)
        steps = legacy if isinstance(legacy, dict) else {}
    record: dict[str, object] = {"total_ms": _milliseconds(total_ms)}
    for field, step in _CONTEXT_BUILD_STEP_KEYS:
        record[field] = _milliseconds(steps.get(step))
    record["compact_cache_hit"] = bool(getattr(conversation_context, "compact_cache_hit", False))
    with _LOCK:
        timeline = _TIMELINES.get(key)
        if timeline is None or (attempt_id and timeline.get("execution_attempt_id") not in (None, attempt_id)):
            return
        timeline["_context_build"] = record


# LLM: 执行侧把结果交回 worker 提交终态的时刻；终态可见减去它就是终态提交（写终态、搬运、投影）的实测窗口。
# 函数用途: 记下本请求执行结束、交给终态提交的单调墙钟时刻。
def stamp_handoff(request_id: str, *, attempt_id: str = "", at: float | None = None) -> None:
    key = str(request_id or "")
    if not key:
        return
    value = time.time() if at is None else float(at)
    with _LOCK:
        timeline = _TIMELINES.get(key)
        if timeline is None or (attempt_id and timeline.get("execution_attempt_id") not in (None, attempt_id)):
            return
        timeline["_handoff"] = value


def _milliseconds(value) -> float | None:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        return None
    return round(float(value), 3)


# LLM: 优先级按落盘事实的确定性：准入层记录的原因码（覆盖受理到认领的排队）→ 车道让出回队错误码 → 认领到开工间
#   实测的记录锁等待（≥ REQUEST_TIMELINE_LOCK_WAIT_MIN_MS）→ none。只读结构化字段与实测数值，不看文案。
# 函数用途: 把时间线上的等待事实归类为 none/session_busy/lock_contention/lane_queue 之一。
def classify_admission_wait(timeline: dict) -> str:
    facts = timeline.get("_admission") if isinstance(timeline.get("_admission"), dict) else {}
    reason = facts.get("admission")
    if isinstance(reason, str) and reason:
        if reason in _SESSION_BUSY_CODES:
            return "session_busy"
        if reason in _LOCK_CONTENTION_CODES:
            return "lock_contention"
        return "lane_queue"
    deferred = facts.get("deferred")
    if isinstance(deferred, str) and deferred:
        code = deferred.split(":", 1)[0]
        if code in _DEFERRED_SESSION_BUSY_CODES:
            return "session_busy"
        if code in _DEFERRED_LOCK_CONTENTION_CODES:
            return "lock_contention"
        return "lane_queue"
    lock_wait = timeline.get("_lock_wait_ms")
    if type(lock_wait) in (int, float) and lock_wait >= REQUEST_TIMELINE_LOCK_WAIT_MIN_MS:
        return "lock_contention"
    return "none"


# LLM: 终态可见后调用；输出各阶段墙钟与相邻阶段间隔（秒），缺失阶段为 null（例如终态在别的进程提交）。
# 函数用途: 记下 terminal_visible、输出一行时间线日志并丢弃该请求的记录，返回输出内容。
def complete(request_id: str, at: float | None = None) -> dict[str, object] | None:
    key = str(request_id or "")
    if not key:
        return None
    stamp(key, "terminal_visible", at)
    with _LOCK:
        timeline = _TIMELINES.pop(key, None)
    if timeline is None:
        return None
    record: dict[str, object] = {stage: (round(timeline[stage], 3) if stage in timeline else None) for stage in STAGES}
    record["execution_attempt_id"] = timeline.get("execution_attempt_id")
    record["lease_epoch"] = timeline.get("lease_epoch")
    record["first_claimed"] = timeline.get("first_claimed")
    record["attempt_ready"] = timeline.get("attempt_ready")
    record["attempt_ready_to_claimed_s"] = (
        round(timeline["claimed"] - timeline["attempt_ready"], 3)
        if "claimed" in timeline and "attempt_ready" in timeline else None
    )
    record["first_claim_wait_s"] = (
        round(timeline["first_claimed"] - timeline["accepted"], 3)
        if "first_claimed" in timeline and "accepted" in timeline else None
    )
    record["request_age_at_claim_s"] = (
        round(timeline["claimed"] - timeline["accepted"], 3)
        if "claimed" in timeline and "accepted" in timeline else None
    )
    for earlier, later in zip(STAGES, STAGES[1:]):
        record[f"{earlier}_to_{later}_s"] = (round(timeline[later] - timeline[earlier], 3)
                                             if earlier in timeline and later in timeline else None)
    _enrich_record(record, timeline)
    try:
        _LOGGER.info("GATEWAY_REQUEST_TIMELINE request_id=%s %s", key, json.dumps(record, ensure_ascii=False))
    except Exception:
        pass
    return record


# LLM: 只追加新键，不改旧键；db_write_ms 恒为非负数（无实测写入时 0.0），分项另列；终态提交窗口取交回执行结果到终态可见。
# 函数用途: 把上下文分项、等待归类与持久化耗时写进时间线输出记录。
def _enrich_record(record: dict[str, object], timeline: dict) -> None:
    context_build = timeline.get("_context_build")
    record["context_build_ms"] = dict(context_build) if isinstance(context_build, dict) else None
    record["admission_wait_reason"] = classify_admission_wait(timeline)
    facts = timeline.get("_admission") if isinstance(timeline.get("_admission"), dict) else {}
    record["admission_wait_detail"] = facts.get("admission") or facts.get("deferred") or None
    writes = dict(timeline["_db_write"]) if isinstance(timeline.get("_db_write"), dict) else {}
    handoff, visible = timeline.get("_handoff"), timeline.get("terminal_visible")
    if type(handoff) in (int, float) and type(visible) in (int, float) and visible >= handoff:
        writes["terminal"] = writes.get("terminal", 0.0) + (visible - handoff) * 1000.0
    record["db_write_ms"] = round(sum(writes.values()), 3)
    record["db_write_breakdown_ms"] = {kind: round(value, 3) for kind, value in sorted(writes.items())}
    lock_wait = timeline.get("_lock_wait_ms")
    record["record_lock_wait_ms"] = round(lock_wait, 3) if type(lock_wait) in (int, float) else 0.0
