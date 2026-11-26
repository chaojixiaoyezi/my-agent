# LLM: S7-1 起进程内后台派工经受管公平池，启动回执 status 是 started（立即开工）或 queued（进了池的 owner 公平队列，
#   空出工位后按序开跑）；两者都是已接纳（acceptance_status="accepted"）。下游判断"本批是否已接纳"一律用本谓词，
#   原始 status 照旧透传给模型和调用方，不把 queued 改写成 started（T7-01）。
# 模块用途: 判定后台派工启动回执是否已被接纳。
from __future__ import annotations

# 后台派工启动回执里表示已接纳的状态：started 立即开工，queued 已进受管公平队列。
AUTO_START_ACCEPTED_STATUSES = frozenset({"started", "queued"})


# 函数用途: 判断一次自动启动回执是否已被接纳（立即开工或已进受管队列）。
def auto_start_accepted(result: object) -> bool:
    return isinstance(result, dict) and str(result.get("status") or "") in AUTO_START_ACCEPTED_STATUSES
