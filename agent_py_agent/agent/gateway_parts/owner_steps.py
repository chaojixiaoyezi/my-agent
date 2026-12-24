"""共享后台循环替某个用户做的文件调用都在这里跑：他的目录不响应，只占住一条线程，不占住大家的循环。"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from functools import partial
from queue import Empty, SimpleQueue
from time import monotonic

from ..io.sqlite_scope import sqlite_connection_scope
from ..runtime_db.recovery_guard import sqlite_wakeup
from .loop_threads import start_gateway_loop_thread

# 等这么久还没回来，就把线程留给这个用户，循环换一条新的接着服务别人。
# measured: 12-22 本机 1,142 个用户，一步平时不到 0.25 秒；5 秒内回来的慢盘不必换线程。
OWNER_STEP_PATIENCE_SECONDS = 5.0
# 已经有人没回来时，再碰到下一个只等这么久。
# measured: 12-22 一块网络盘上有 50 个用户一起不响应时，每人等 5 秒循环要停 4 分钟，每人 1 秒不到 1 分钟。
OWNER_STEP_NEXT_PATIENCE_SECONDS = 1.0
# 等过一个慢用户多久，就隔这么多倍的时间再等下一个慢用户。
# measured: 12-22 目录正常时一步 0.02 秒，隔 0.1 秒就轮到下一个；慢用户再多，合起来也只占循环六分之一的时间。
_SLOW_OWNERS_REST_COUNT = 5
# 这么久没再轮到的慢用户不再记着（他已经离开，或者没有事做了）。
# measured: 12-22 闲置用户最多 10 秒规划一次，整理记忆 60 秒看一次；留十倍。
_SLOW_OWNER_FORGET_SECONDS = 600.0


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
        with self, sqlite_wakeup():
            # 这一步里反复读写他的库只开一次，做完就关。
            self.value = self._context.run(sqlite_connection_scope(True)(self._work))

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
        self._late, self._returned = set(), SimpleQueue()
        # 目录又有回应、但还没证明跟得上的用户，和各自最早什么时候再轮到。轮到时等满时间，不然别人的目录一直不响应，他就一直做不完一步。
        self._slow, self._slow_due = {}, 0.0

    def late(self, key) -> bool:
        while not self._returned.empty():
            back, now = self._returned.get(), monotonic()
            self._late.discard(back)
            self._slow = {name: due for name, due in self._slow.items() if now - due < _SLOW_OWNER_FORGET_SECONDS}
            self._slow[back] = now
        return key in self._late

    def run(self, key, work):
        if _STEP.get() is not None:
            return work()
        late, slow, began = self.late(key), key in self._slow, monotonic()
        if late or (slow and began < max(self._slow_due, self._slow[key])):
            raise OwnerStepLate(key)
        if self._line is None:
            self._line = _Line()
        step = _Step(work)
        self._line.steps.put(step)
        patience = OWNER_STEP_PATIENCE_SECONDS if slow or not self._late else OWNER_STEP_NEXT_PATIENCE_SECONDS
        try:
            self._line.back.get(timeout=patience)
        except Empty:
            step.take_back()
            # done 最后才写：先看它，看到已经做完，refused 就不会再变。
            if not step.done or step.refused:
                self._hand_over(key)
                raise OwnerStepLate(key) from None
            self._line.back.get()
        finally:
            took = monotonic() - began
            if slow:
                # 所有慢用户轮流：刚等过的排到最后，同一个人的几件事也不能老是第一件占着。
                rest = took * _SLOW_OWNERS_REST_COUNT
                self._slow_due = began + took + rest
                self._slow[key] = began + took + rest * len(self._slow)
        if took < OWNER_STEP_NEXT_PATIENCE_SECONDS:
            self._slow.pop(key, None)
        return step.outcome()

    def _hand_over(self, key):
        line, self._line = self._line, None
        self._late.add(key)
        # 迟到的一步作废，回来以后从头再做：它的结果是目录不响应之前的，不能再用。先报到再收尾，收尾要动别人的目录。
        line.steps.put(_Step(partial(self._returned.put, key)))
        if self._on_handover is not None:
            line.steps.put(_Step(self._on_handover(line.thread)))
        line.steps.put(None)

    def close(self):
        if self._line is not None:
            self._line.steps.put(None)
            self._line = None
