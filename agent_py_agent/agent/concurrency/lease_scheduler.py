# LLM: 1.6：进程内唯一的租约续期调度——一条到期堆线程（只按到期顺序投递，不做 I/O）+ 一个有界守护续约池
#   （做可能阻塞的续约写）。Gateway 请求租约心跳与会话认领续约共用它；60-TUI 实测每个在途请求一条
#   gateway-lease-* 线程、每个回合的认领续约另占池线程，3.14t 下线程数与 mimalloc 堆随在途数线性上涨。
#   续约任务都带持久租约/围栏，进程退出时可被放弃，因此续约池用守护线程且不登记解释器退出等待表。
# 模块用途: 提供共享的租约到期堆与有界续约池。
from __future__ import annotations

from .daemon_executor import DurableDaemonThreadPoolExecutor, SharedDeferredCalls

# 续约池最多同时执行的阻塞续约个数（所有请求租约与会话认领共用）。
LEASE_RENEW_WORKER_COUNT = 8
LEASE_TICKS = SharedDeferredCalls("lease-scheduler")
LEASE_RENEWS = DurableDaemonThreadPoolExecutor(max_workers=LEASE_RENEW_WORKER_COUNT, thread_name_prefix="lease-renew")

__all__ = ["LEASE_RENEWS", "LEASE_RENEW_WORKER_COUNT", "LEASE_TICKS"]
