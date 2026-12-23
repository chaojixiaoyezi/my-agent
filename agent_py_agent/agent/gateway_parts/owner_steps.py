"""共享后台循环替某个用户做的文件调用都在这里跑：他的目录不响应，只占住一条线程，不占住大家的循环。"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from queue import Empty, SimpleQueue

from .loop_threads import start_gateway_loop_thread

# 等这么久还没回来，就把线程留给这个用户，循环换一条新的接着服务别人。
# measured: 12-22 本机 1,142 个用户，一步平时不到 0.25 秒；5 秒内回来的慢盘不必换线程。
OWNER_STEP_PATIENCE_SECONDS = 5.0
# 已经有人没回来时，再碰到下一个只等这么久。
# measured: 12-22 一块网络盘上有 50 个用户一起不响应时，每人等 5 秒循环要停 4 分钟，每人 1 秒不到 1 分钟。
OWNER_STEP_NEXT_PATIENCE_SECONDS = 1.0


class OwnerStepLate(Exception):
    """这个用户的上一步还没回来。跳过他，以后再问；回来以后会从头再做一次。"""


class OwnerStepOver(BaseException):
    """循环已经不等这一步了，它不能再改循环的表。不是业务错误，业务里的 except Exception 接不住。"""


class _Step:
    """循环交给线程的一件事。它和循环轮流改循环的表：每次改表占一个号，先占先得；循环占到之后，它什么都不能再改。"""

    def __init__(self, work):
        self._work, self._context = work, copy_context()
        self.done, self.refused, self.value, self.error = False, False, None, None
        self._claims, self._changes = {}, 0

    def __enter__(self):
        self._context.run(_STEP.set, self)

    def __exit__(self, _kind, error, _trace):
        self.error, self.done = error, True
        return True  # 错误由等它的循环抛出。

    def perform(self):
        with self:
            self.value = self._context.run(self._work)

    def outcome(self):
        if self.error is not None:
            raise self.error
        return self.value

    def begin_change(self):
        if self._claims.setdefault(self._changes, "step") != "step":
            self.refused = True
            raise OwnerStepOver

    def end_change(self):
        self._changes += 1

    def take_back(self):
        while self._claims.setdefault(self._changes, "loop") != "loop":
            pass  # 它正在改表；改表时不读写文件，几微秒就完。


_STEP: ContextVar[_Step | None] = ContextVar("gateway_owner_step", default=None)


@contextmanager
def changing_loop_tables():
    """一步里凡是改循环的表，都包在这里面，里面不能有文件读写，也不能再套一层。不在一步里时照常执行。"""
    step = _STEP.get()
    if step is None:
        yield
        return
    step.begin_change()
    try:
        yield
    finally:
        step.end_change()


class _Line:
    """按顺序做事的一条守护线程；收到 None 就退出。"""

    def __init__(self):
        self.steps, self.back = SimpleQueue(), SimpleQueue()
        self.thread = start_gateway_loop_thread("gateway-owner-step", self._serve)

    def _serve(self):
        while self._perform_next():
            pass

    def _perform_next(self) -> bool:
        step = self.steps.get()
        if step is None:
            return False
        step.perform()
        self.back.put(step)
        return True


class OwnerSteps:
    """只由后台循环的线程使用。同一时刻最多一步在等；没回来的每一步各占一条线程，回来后那条线程自己收尾退出。"""

    def __init__(self, on_handover=None):
        # 换线程时调用，参数是旧线程，返回留给旧线程做的收尾（例如关掉只有它能关的连接）。
        self._on_handover = on_handover
        self._line = None
        self._late = {}

    def late(self, key) -> bool:
        step = self._late.get(key)
        return step is not None and not step.done

    def run(self, key, work):
        if _STEP.get() is not None:
            return work()
        # 迟到的一步回来了就从头再做：它的结果是目录不响应之前的，不能再用。
        self._late = {name: step for name, step in self._late.items() if not step.done}
        if key in self._late:
            raise OwnerStepLate(key)
        if self._line is None:
            self._line = _Line()
        step = _Step(work)
        self._line.steps.put(step)
        try:
            self._line.back.get(timeout=OWNER_STEP_NEXT_PATIENCE_SECONDS if self._late else OWNER_STEP_PATIENCE_SECONDS)
        except Empty:
            step.take_back()
            if step.refused or not step.done:
                self._hand_over(key, step)
                raise OwnerStepLate(key) from None
            self._line.back.get()
        return step.outcome()

    def _hand_over(self, key, step):
        line, self._line = self._line, None
        self._late[key] = step
        if self._on_handover is not None:
            line.steps.put(_Step(self._on_handover(line.thread)))
        line.steps.put(None)

    def close(self):
        if self._line is not None:
            self._line.steps.put(None)
            self._line = None
