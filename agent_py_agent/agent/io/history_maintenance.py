"""会话历史和日志回填共用原修复池。回填一次只占一个工位，空闲连接清退独立运行。"""

from ..concurrency.daemon_executor import DurableDaemonThreadPoolExecutor

# 沿用会话历史修复的进程并行上限和空闲退役规则。
HISTORY_REPAIR_PARALLELISM = 4
HISTORY_REPAIR_WORKERS = DurableDaemonThreadPoolExecutor(
    max_workers=HISTORY_REPAIR_PARALLELISM, thread_name_prefix="history-repair",
)
