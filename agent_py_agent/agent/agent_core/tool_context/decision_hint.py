"""决策提示共用的取消传播与阶段准入。"""
from __future__ import annotations

from ...common.cancellation import ToolCancelled, bind_cancellation_token


def run_decision_hint(record, advise, check_interrupted) -> str:
    token = getattr(getattr(record, "params", None), "cancellation_token", None)
    try:
        with bind_cancellation_token(token):
            return advise()
    except (InterruptedError, ToolCancelled):
        raise
    except Exception:
        with bind_cancellation_token(token):
            check_interrupted()
        return ""


def verified_decision_stage(agent, record, point, reason, begin, *, reach):
    # 未通过资格检查时不生成操作身份，也不打开决策阶段。
    stage = None if reason else begin()
    reason = reason or reach.stage_miss_reason(stage, point, record.call.run_id)
    if reason:
        reach.note_decision_reach(agent, point, reason)
        return None
    return stage
