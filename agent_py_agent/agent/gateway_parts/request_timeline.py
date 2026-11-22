# LLM: 每个请求一条端到端墙钟时间线：accepted（受理入队）→ claimed（认领提交）→ admitted（worker 开始执行）
#   → first_model_call → body_end → terminal_visible。
#   只在本进程内存里有界保存（按最久未用淘汰），终态可见时打一行结构化日志并丢弃；同一阶段只记第一次。
#   纯诊断：不写盘、不参与任何调度/收口判定，异常一律吞掉。60-TUI 压测里无法回答“请求卡在哪一段”，这里补齐证据。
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
        _TIMELINES[key] = timeline
        _retain_recent(key)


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
    try:
        _LOGGER.info("GATEWAY_REQUEST_TIMELINE request_id=%s %s", key, json.dumps(record, ensure_ascii=False))
    except Exception:
        pass
    return record
