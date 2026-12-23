"""共享后台循环替某个用户做的文件调用都在这里跑：他的目录不响应，只占住一条线程，不占住大家的循环。"""
from __future__ import annotations

from concurrent.futures import wait
from contextvars import ContextVar, copy_context

from ..concurrency.daemon_executor import DurableDaemonThreadPoolExecutor

# 等这么久还没回来，就把线程留给这个用户，循环换一条新的接着服务别人。
# measured: 12-22 本机 1,142 个用户，一步平时不到 0.25 秒；5 秒内回来的慢盘不必换线程。
OWNER_STEP_PATIENCE_SECONDS = 5.0
# 已经有人没回来时，再碰到下一个只等这么久。
# measured: 12-22 一块网络盘上有 50 个用户一起不响应时，每人等 5 秒循环要停 4 分钟，每人 1 秒不到 1 分钟。
OWNER_STEP_NEXT_PATIENCE_SECONDS = 1.0
# 两拍之间线程闲着不退：它拿着各用户的规划连接，退了就得全部重开。
# measured: 12-22 循环空闲时最长每 60 秒复查一次用户。
_LINE_IDLE_SECONDS = 600.0

_IN_STEP: ContextVar[bool] = ContextVar("gateway_owner_step", default=False)


class OwnerStepLate(Exception):
    """这个用户的上一步还没回来。跳过他，以后再问；做完的结果会留着，下次问同一步时交还。"""


class OwnerSteps:
    """只由后台循环的线程使用。同一时刻最多一步在等；没回来的每一步各占一条线程，回来后那条线程自己收尾退出。"""

    def __init__(self, on_handover=None):
        # 换线程时调用，返回留给旧线程做的收尾（例如关掉只有它能关的连接）。
        self._on_handover = on_handover
        self._line = None
        self._late = {}

    def late(self, key) -> bool:
        step = self._late.get(key)
        return step is not None and not step.done()

    def run(self, key, work):
        if _IN_STEP.get():
            return work()
        step = self._late.get(key)
        if step is not None:
            if not step.done():
                raise OwnerStepLate(key)
            del self._late[key]
            return step.result()
        if self._line is None:
            self._line = DurableDaemonThreadPoolExecutor(
                max_workers=1, thread_name_prefix="gateway-owner-step", idle_timeout_seconds=_LINE_IDLE_SECONDS)
        context = copy_context()
        context.run(_IN_STEP.set, True)
        step = self._line.submit(context.run, work)
        wait((step,), OWNER_STEP_NEXT_PATIENCE_SECONDS if self._late else OWNER_STEP_PATIENCE_SECONDS)
        if step.done():
            return step.result()
        self._hand_over(key, step)
        raise OwnerStepLate(key)

    def _hand_over(self, key, step):
        line, self._line = self._line, None
        # 早已回来、没人再问的结果不留。
        self._late = {name: old for name, old in self._late.items() if not old.done()}
        self._late[key] = step
        if self._on_handover is not None:
            line.submit(self._on_handover())
        line.shutdown(wait=False)

    def close(self):
        if self._line is not None:
            self._line.shutdown(wait=False)
            self._line = None
