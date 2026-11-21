# LLM: 每个请求一条端到端墙钟时间线：accepted（受理入队）→ claimed（认领提交）→ admitted（worker 开始执行）
#   → first_model_call → body_end → terminal_visible。
#   只在本进程内存里有界保存（按最久未用淘汰），终态可见时打一行结构化日志并丢弃；同一阶段只记第一次。
#   纯诊断：不写盘、不参与任何调度/收口判定，异常一律吞掉。60-TUI 压测里无法回答“请求卡在哪一段”，这里补齐证据。
# 模块用途: 记录并输出逐请求阶段时间线，供压测与卡顿定位。
from __future__ import annotations

import json
import logging
import threading
import time
from collections import OrderedDict

# 进程内最多同时跟踪的请求时间线条数，超过按最久未用淘汰。
REQUEST_TIMELINE_MAX_ENTRIES = 4096
STAGES = ("accepted", "claimed", "admitted", "first_model_call", "body_end", "terminal_visible")
_TIMELINES: OrderedDict[str, dict[str, float]] = OrderedDict()
_LOCK = threading.Lock()
_LOGGER = logging.getLogger(__name__)


# 函数用途: 记录某请求某阶段的首次墙钟时间；未知阶段或空请求号忽略。
def stamp(request_id: str, stage: str, at: float | None = None) -> None:
    key = str(request_id or "")
    if not key or stage not in STAGES:
        return
    value = time.time() if at is None else float(at)
    with _LOCK:
        timeline = _TIMELINES.get(key)
        if timeline is None:
            timeline = _TIMELINES[key] = {}
        timeline.setdefault(stage, value)
        _TIMELINES.move_to_end(key)
        while len(_TIMELINES) > REQUEST_TIMELINE_MAX_ENTRIES:
            _TIMELINES.popitem(last=False)


# LLM: 只在认领已提交后调用；受理取请求 created_at（缺失退 submitted_at），认领取本次 lease_started_at。
# 函数用途: 从已认领的请求载荷补记 accepted 与 claimed 两个里程碑。
def stamp_claim(request_id: str, payload: dict) -> None:
    for stage, keys in (("accepted", ("created_at", "submitted_at")), ("claimed", ("lease_started_at",))):
        for key in keys:
            try:
                value = float(payload.get(key) or 0)
            except (TypeError, ValueError):
                value = 0.0
            if value > 0:
                stamp(request_id, stage, value)
                break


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
    for earlier, later in zip(STAGES, STAGES[1:]):
        record[f"{earlier}_to_{later}_s"] = (round(timeline[later] - timeline[earlier], 3)
                                             if earlier in timeline and later in timeline else None)
    try:
        _LOGGER.info("GATEWAY_REQUEST_TIMELINE request_id=%s %s", key, json.dumps(record, ensure_ascii=False))
    except Exception:
        pass
    return record
