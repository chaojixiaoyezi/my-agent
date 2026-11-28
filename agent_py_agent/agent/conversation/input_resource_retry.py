"""为原资源锁的可中断重试计算受模型请求剩余时间约束的截止点。"""
import time

from ..backends.request_scope import provider_request_timeout

# 同一次输入安全点的总等待预算，provider剩余时间只能进一步缩短。
INPUT_RESOURCE_RETRY_BUDGET_SECONDS = 5.0
# 事务退出后的资源忙检查间隔，等待仍可被原停止信号立即打断。
INPUT_RESOURCE_RETRY_INTERVAL_SECONDS = 0.05


def input_resource_deadline():
    started = time.monotonic()
    try:
        remaining = provider_request_timeout(INPUT_RESOURCE_RETRY_BUDGET_SECONDS)
    except TimeoutError:
        remaining = 0.0
    return started + min(INPUT_RESOURCE_RETRY_BUDGET_SECONDS, max(0.0, remaining))
