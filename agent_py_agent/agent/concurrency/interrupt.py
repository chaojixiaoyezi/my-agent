# LLM: per-thread 协作中断；可选精确句柄在 worker 启动前保留取消事实，且跟踪清理直到真实退出。
#   契约:①中断按线程隔离——同进程多 agent 并发时,取消一个会话不影响其他
#   会话正在跑的工具(gateway 场景的关键);②中断状态仍在安全点轮询，
#   但阻塞传输可以注册幂等关闭回调，不强杀线程;③register_
#   interruptible 的 finally 必清标志+注销名字——线程池 ident 会复用,脏标志
#   会让下一个任务莫名"被中断";标志同时记住立旗时的线程对象,线程已退出或 ident
#   换了主人即视为过期,给已退出线程立旗直接落空(关闭竞态里晚到的立旗不再残留);④这里只覆盖进程内线程，独立 runner 的原
#   session 心跳读取持久取消事实，再在其宿主内转交精确 attempt 的中断。
#   改动时同步检查 round_execution 轮询点、background/dispatch worker 注册、
#   subagents/cancellation.py 接线与 tests/test_thread_interrupt.py。
# 模块用途: 统一线程停止与阻塞连接关闭；原观察身份固定且有界核物理退出，当前引用丢失或启动未知继续保留。
from __future__ import annotations

import _thread
import dis
import math
import os
import sys
import threading
import time
import weakref
from collections import OrderedDict, deque
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import Context, ContextVar, copy_context
from dataclasses import dataclass, field
from typing import Protocol

from .wake_event import WakeableEvent


@dataclass(frozen=True)
class _NamedRegistration:
    identity: str = ""
    background: bool = False


_lock = threading.Lock()
# ident → 立旗时仍存活的那个线程对象（弱引用）；只按 ident 记会把旧停止误投给复用该 ident 的新线程。
_interrupted_threads: dict[int, weakref.ReferenceType[threading.Thread]] = {}
# 只记已提交的停止；淘汰后由持久围栏重新裁决，绝不缓存“可发送”。
_MAX_STOPPED_NAME_ENTRIES = 16_384
_stopped_names: OrderedDict[str, None] = OrderedDict()
_named_threads: dict[str, set[int]] = {}
_named_thread_entries: dict[str, dict[int, list[_NamedRegistration]]] = {}
_named_continuations: dict[str, dict[InterruptHandle, int]] = {}
_named_continuation_entries: dict[str, dict[InterruptHandle, list[_NamedRegistration]]] = {}
_CONTINUATION_INTERRUPT: ContextVar[InterruptHandle | None] = ContextVar("continuation_interrupt", default=None)
# 收尾取消域：值是进入屏蔽的线程 ident，只在该线程生效。3.14t 的新线程默认继承上下文，不能把屏蔽带进别的线程。
_INTERRUPT_SHIELD: ContextVar[int | None] = ContextVar("interrupt_shield", default=None)
_interrupt_callbacks: dict[int, list[_InterruptCallback]] = {}
_thread_handles: dict[int, InterruptHandle] = {}
_thread_wakeups: dict[int, set[threading.Event]] = {}

# 会话运行时 cancels the turn token immediately, gives cooperative cleanup 100 ms,
# then aborts the task handle. Transport close hooks are advisory cleanup too:
# a slow socket close must never make an IM/CLI stop wait for the provider timeout.
# 优雅中断等待的秒数；慢 socket 关闭不能拖住 IM/CLI 的停止响应（上限保护）。
_GRACEFUL_INTERRUPT_TIMEOUT_SECONDS = 0.1
# 同时在跑的停止回调批上限（个）：慢的 socket 关闭各占一个工位，池按需长到此数，满了才排队；调用方仍只等上面的时限。
_INTERRUPT_CLEANUP_WORKERS_COUNT = 64

# 只冻结解释器原启动代码及所有权容器，不安装 hook 或维护另一张线程登记表。
_NATIVE_THREAD_TYPE = threading.Thread
_NATIVE_THREAD_START = threading.Thread.start
_NATIVE_THREAD_START_CODE = getattr(_NATIVE_THREAD_START, '__code__', None)
_NATIVE_THREAD_OWNERSHIP = tuple(getattr(threading, name, None)
                                 for name in ('_active_limbo_lock', '_limbo', '_active'))


# LLM: 仅识别 CPython 随包 Thread.start 内直接调用 C spawn 的字节码位置；实现未知时不签发未启动证明。
# 函数用途: 区分原生创建拒绝与后续等待启动确认失败，不读取异常文案或修改运行时。
def _native_spawn_site():
    code = _NATIVE_THREAD_START_CODE
    if (sys.implementation.name != 'cpython' or code is None
            or getattr(_NATIVE_THREAD_START, '__module__', None) != 'threading'
            or code.co_filename != threading.__file__):
        return None
    instructions = iter(dis.get_instructions(code))
    for instruction in instructions:
        if instruction.opname == 'LOAD_GLOBAL' and instruction.argval in ('_start_new_thread', '_start_joinable_thread'):
            native = getattr(_thread, instruction.argval[1:], None)
            if native is None:
                return None
            for call in instructions:
                if call.opname in ('CALL', 'CALL_KW'):
                    return instruction.argval, native, call.offset
    return None


_NATIVE_SPAWN_SITE = _native_spawn_site()


# LLM: 只冻结同一 Thread 的出生前引用，不建立新登记或生命周期；观察字段被一起替换也不能重签原物理身份。
# 类用途: 为 worker 与 cleanup 的退出观察保存不可变原 Thread、通知和原生句柄身份。
@dataclass(frozen=True)
class _ThreadExitIdentity:
    thread: threading.Thread
    started: threading.Event
    native_attribute: str | None
    native_handle: object


class WorkObservation(Protocol):
    """在同一个绝对期限内核实原执行责任。"""

    @property
    def attempted(self) -> bool: ...

    def start(self) -> None: ...

    def proven_not_started(self) -> bool: ...

    def exited(self) -> bool: ...

    def wait_until(self, deadline: float) -> bool: ...


# LLM: 此对象只保存同一原 Thread 的出生/内核引用，不另建登记表；有界调用 worker 用它核物理退出，通知不是退出证明。
#   S4-1i 起取消句柄清理改走共享池，以池级返回回执代替本观察。
# 类用途: 区分从未尝试启动、出生未知和原物理线程已退出，供有界调用核实原 worker。
class _ThreadExitObservation:
    # LLM: 原身份一经构造不能换新，已尝试不能改回未尝试；仅保护同一观察对象的事实，不创建生命周期或登记。
    # 函数用途: 拒绝普通字段写入替换原引用或倒退启动事实，保留可见字段供身份核验。
    def __setattr__(self, name, value):
        previous = self.__dict__.get(name)
        if name in ("_identity", "_tstate_lock_origin", "_nonstart_identity") and previous is not None and value is not previous:
            raise AttributeError("原线程观察身份不能替换")
        if name == "_start_attempted" and previous is True and value is not True:
            raise AttributeError("原线程启动尝试不能撤销")
        object.__setattr__(self, name, value)

    # LLM: 必须在 start 前冻结原 Thread/_started/可用的原生 handle；未启动证明另绑定同一原身份，不从无出生记录推断。
    # 函数用途: 给一个准确线程保存只用于退出核验的原引用。
    def __init__(self, thread: threading.Thread) -> None:
        self.thread = thread
        self.started = thread._started
        self._start_attempted = False
        self._nonstart_identity = None
        self._tstate_lock = None
        self._tstate_lock_origin = None
        handle_type = getattr(_thread, "_ThreadHandle", None)
        self._native_attribute = next((name for name in ("_os_thread_handle", "_handle")
                                      if handle_type is not None and type(getattr(thread, name, None)) is handle_type), None)
        self._native_handle = getattr(thread, self._native_attribute) if self._native_attribute is not None else None
        self._identity = _ThreadExitIdentity(thread, self.started, self._native_attribute, self._native_handle)

    # LLM: 只读原构造时的 Thread，不让当前可见 thread 字段替换改变等待归属。
    # 函数用途: 给所属 Call/InterruptHandle 核对最初拥有的准确线程。
    @property
    def original_thread(self) -> threading.Thread:
        return self._identity.thread

    # LLM: 启动尝试是单向事实，外部不能把已尝试对象改回未尝试来释放责任。
    # 函数用途: 只读本观察对象是否已真正进入原 start 入口。
    @property
    def attempted(self) -> bool:
        return self._start_attempted

    # LLM: 尝试事实先于原 start；只在真实 C spawn 拒绝且原 limbo/active 无所有权时签发非启动事实，ACK 未知继续保留。
    # 函数用途: 启动一次原线程，区分可证明未创建与尚不能确认的启动失败。
    def start(self) -> None:
        self._start_attempted = True
        start = self._identity.thread.start
        try:
            start()
        except BaseException as error:
            self._note_native_nonstart(start, error)
            raise
        finally:
            self.note_running()

    # LLM: 必须来自冻结原 start 内 C spawn CALL 的原生异常叶帧；替换方法/Mock/低层 Python 包装器和 ACK 异常均未知。
    # 函数用途: 在原运行时所有权锁下核实本次拒绝确实没有留下原线程。
    def _note_native_nonstart(self, start, error) -> None:
        site = _NATIVE_SPAWN_SITE
        if (site is None or not isinstance(error, Exception)
                or type(self.original_thread) is not _NATIVE_THREAD_TYPE
                or getattr(start, '__self__', None) is not self.original_thread
                or getattr(start, '__func__', None) is not _NATIVE_THREAD_START
                or _NATIVE_THREAD_START.__code__ is not _NATIVE_THREAD_START_CODE
                or getattr(threading, site[0], None) is not site[1]):
            return
        traceback = error.__traceback__
        while traceback is not None and traceback.tb_next is not None:
            traceback = traceback.tb_next
        if (traceback is not None and traceback.tb_frame.f_code is _NATIVE_THREAD_START_CODE
                and traceback.tb_lasti == site[2]):
            self._native_unowned(record_nonstart=True)

    # LLM: 原 CPython 所有权容器必须未替换；核验与可选签发在同一运行时锁内完成，默认只读，单一空值不构成证明。
    # 函数用途: 排除仍在 limbo、active、已经出生或身份漂移的原线程，必要时原子保存非启动事实。
    def _native_unowned(self, *, record_nonstart=False) -> bool:
        lock, limbo, active = _NATIVE_THREAD_OWNERSHIP
        if lock is None or type(limbo) is not dict or type(active) is not dict:
            return False
        with lock:
            if any(getattr(threading, name, None) is not original for name, original in zip(
                    ('_active_limbo_lock', '_limbo', '_active'), _NATIVE_THREAD_OWNERSHIP, strict=True)):
                return False
            thread = self.original_thread
            unowned = (self._same_identity() and thread not in limbo
                    and not any(owner is thread for owner in active.values())
                    and not self.started.is_set() and thread.ident is None
                    and self._tstate_lock_origin is None and getattr(thread, '_tstate_lock', None) is None)
            if unowned and record_nonstart:
                self._nonstart_identity = self._identity
            return unowned

    # LLM: 只消费本次原生拒绝保存的原身份事实；无事实、所有权重新出现或引用变化均不能清理尝试未知的 worker。
    # 函数用途: 只读判断原线程是否已被明确证明没有启动。
    def proven_not_started(self) -> bool:
        return self._nonstart_identity is self._identity and self._native_unowned()

    # LLM: 旧版原 tstate 锁出生后只冻结一次；worker入口和start收尾采同一原锁，可见字段替换不重签，Event不是退出证明。
    # 函数用途: 保存原线程实际出生时的退出锁，后续 Thread.join 清空字段仍能核实原锁已释放。
    def note_running(self) -> None:
        lock = getattr(self._identity.thread, "_tstate_lock", None)
        if self._tstate_lock_origin is None and type(lock) is _thread.LockType:
            self._tstate_lock_origin = self._tstate_lock = lock

    # LLM: 同一原身份的原生非启动证明可结清；其余只认原生 done/原 tstate 释放，ACK 未知和引用替换仍保留。
    # 函数用途: 无等待观察原线程是否已退出，不回收调用或执行回调。
    def exited(self) -> bool:
        if not self._same_identity():
            return False
        if not self.attempted:
            return True
        if self.proven_not_started():
            return True
        if not self.started.is_set() or self.thread.ident is None:
            return False
        if self._native_handle is not None:
            return self._native_handle.is_done()
        if self._tstate_lock is not None:
            current = getattr(self.thread, "_tstate_lock", None)
            if current is not None and current is not self._tstate_lock:
                return False
            return not self._tstate_lock.locked()
        return not self.thread.is_alive()

    # LLM: 原绝对期限适用于 ACK 和真正 join 总和；锁外等待，不接受结果通知、无界 wait 或额外宽限。
    # 函数用途: 在剩余预算内等原线程物理退出；未知出生、引用变化或到期均返回 False。
    def wait_until(self, deadline: float) -> bool:
        if self.exited():
            return True
        if not self._same_identity():
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        if not self.started.is_set():
            self.started.wait(min(remaining, threading.TIMEOUT_MAX))
        if self.exited():
            return True
        if not self._same_identity() or not self.started.is_set() or self.thread.ident is None:
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            self.thread.join(min(remaining, threading.TIMEOUT_MAX))
        except Exception:
            return False
        return self.exited()

    # LLM: 可见字段与原 Thread 字段都须匹配不可变原身份；同时更换 thread/通知也不能洗掉责任，空 ident 不证明退出。
    # 函数用途: 在观察和等待前后核对出生前冻结的准确身份。
    def _same_identity(self) -> bool:
        original = self._identity
        return (self.thread is original.thread and self.started is original.started
                and self._tstate_lock is self._tstate_lock_origin
                and self._native_attribute == original.native_attribute
                and self._native_handle is original.native_handle
                and getattr(original.thread, "_started", None) is original.started
                and (original.native_attribute is None
                     or getattr(original.thread, original.native_attribute, None) is original.native_handle))


# LLM: 每次回调注册独立计数，精确句柄只安排一次；不能按 callable 相等判断不同注册是否同一资源。
# 类用途: 保存当前关闭动作及是否已交给受跟踪清理线程。
@dataclass(eq=False)
class _InterruptCallback:
    callback: Callable[[], object]
    scheduled: bool = False


# LLM: S4-1i：每个句柄最多一份，首次清理前绑定一次，字段只在 _lock 下改。active=已交共享池、作业尚未在锁内决定返回；
#   unreturned=已提交但执行器尚未落定其 Future 的作业数（作业可调用对象返回后由完成回调扣减，作业代码不碰它），
#   returned 在其归零时置位：取代原“清理线程物理退出”，作为“本句柄的作业帧已全部离开线程栈”的证明——前一作业的收尾帧
#   与后一作业重叠时也要等两者都返回。start_failed=提交失败，永不重试、回调不跑。
# 类用途: 记录一个取消句柄的清理作业状态：出生上下文、在途标志、提交失败与池级返回回执。
@dataclass(eq=False)
class _CleanupRun:
    context: Context
    active: bool = False
    start_failed: bool = False
    unreturned: int = 0
    returned: threading.Event = field(default_factory=threading.Event)


# LLM: 与原 Thread.start 给新线程的上下文一致：3.14t（thread_inherit_context）为调用方上下文的副本，3.12 为空上下文。
# 函数用途: 生成清理作业的出生上下文，保持换成共享池后回调看到的 ContextVar 与原清理线程相同。
def _thread_birth_context() -> Context:
    return copy_context() if getattr(sys.flags, "thread_inherit_context", False) else Context()


# LLM: 句柄独占一次执行，绑定/取消沿原锁；清理作业交进程级常驻池按句柄串行执行，句柄不再独占线程；有界等待只认池级返回回执。
# 类用途: 准备准确取消身份，停止请求立即返回；宿主可在原期限内核实本句柄的清理已结束且回调已全部返回。
class InterruptHandle:
    # LLM: 清理记录首次清理前只绑定一次，不能以当前可见字段覆盖已持有的原清理责任。
    # 函数用途: 封住原清理记录引用的替换，原有取消/线程字段写入保持原语义。
    def __setattr__(self, name, value):
        if (name == "_cleanup_run_origin" and self.__dict__.get(name) is not None
                and value is not self.__dict__[name]):
            raise AttributeError("原清理记录身份不能替换")
        object.__setattr__(self, name, value)

    # LLM: 构造无线程副作用；清理记录只在首次清理时绑定一次，可见字段丢失/替换仍持原对象，不另建登记。
    # 函数用途: 建立尚未认领的取消句柄及清理状态。
    def __init__(self) -> None:
        self._cancelled = threading.Event()
        self._cleanup_done = threading.Event()
        self._cleanup_done.set()
        self._claimed = False
        self._bound = False
        self._closed = False
        self._tid: int | None = None
        self._pending: deque[_InterruptCallback] = deque()
        self._waiters: set[threading.Event] = set()
        self._continuation_callbacks: list[_InterruptCallback] = []
        self._cleanup_attempted = False
        self._cleanup_run: _CleanupRun | None = None
        self._cleanup_run_origin: _CleanupRun | None = None

    # LLM: 认领必须在 worker 启动前，已取消或已用句柄不能成为另一次调用的身份；不清理已有取消事实。
    # 函数用途: 为通用有界调用保留一次性取消身份。
    def claim(self) -> None:
        with _lock:
            if self._claimed or self._closed:
                raise ValueError("取消句柄已经用于另一次调用")
            if self._cancelled.is_set():
                raise InterruptedError("当前调用已被取消")
            self._claimed = True

    # LLM: 此入口只标记本句柄和已绑定线程；关闭回调异步且每次注册只执行一次，不等待清理。
    # 函数用途: 立即取消准确 worker，包括尚未完成线程注册的调用。
    def cancel(self) -> None:
        with _lock:
            self._cancelled.set()
            for wake in self._waiters:
                wake.set()
            for callback in self._continuation_callbacks:
                self._enqueue_locked(callback)
            if self._tid is not None and _thread_handles.get(self._tid) is self:
                _flag_locked(self._tid)
                for wake in _thread_wakeups.get(self._tid, ()):
                    wake.set()
                for item in _interrupt_callbacks.get(self._tid, ()):
                    self._enqueue_locked(item)
        self._start_cleanup()

    # LLM: 只读准确句柄的不可撤销取消事实，不从父线程状态或异常文案推断。
    # 函数用途: 供启动、等待和结果消费安全点拒绝已取消调用。
    @property
    def cancelled(self) -> bool:
        return self._cancelled.is_set()

    # LLM: 完成 Event 只是作业内的终态通知，不能单独证明回调已返回；可见记录被替换、提交失败或池级回执未到都继续占用。
    # 函数用途: 告诉资源登记表当前是否仍需持有原清理责任，不进行等待或回收。
    @property
    def cleanup_pending(self) -> bool:
        with _lock:
            return self._cleanup_pending_locked()

    # LLM: 锁下只读原队列/终态通知与首次绑定的清理记录；可见记录缺失/替换、作业在途或仍有作业未经执行器落定均不得认定结束。
    # 函数用途: 共用清理责任判定，让无等待查询和有界等待保持同一口径。
    def _cleanup_pending_locked(self) -> bool:
        run = self._cleanup_run_origin
        if self._pending or not self._cleanup_done.is_set() or self._cleanup_run is not run:
            return True
        return run is not None and (run.active or run.unreturned > 0)

    # LLM: 锁外先等终态通知、再等本句柄全部作业的池级返回回执，共用同一绝对期限；可见记录替换或提交失败立即 False，不建线程或表。
    # 函数用途: 为宿主 drain 有界等待本句柄清理真正结束，不把作业内的完成 Event 当成回调已返回的证明。
    def wait_cleanup_until(self, deadline: float) -> bool:
        try:
            valid = type(deadline) in (int, float) and math.isfinite(deadline)
        except OverflowError:
            valid = False
        if not valid:
            raise ValueError("清理等待需要有限绝对期限")
        with _lock:
            if not self._cleanup_pending_locked():
                return True
            run = self._cleanup_run_origin
            if run is None or self._cleanup_run is not run or run.start_failed:
                return False
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not self._cleanup_done.wait(min(remaining, threading.TIMEOUT_MAX)):
            return False
        remaining = deadline - time.monotonic()
        if not run.returned.is_set() and (
                remaining <= 0 or not run.returned.wait(min(remaining, threading.TIMEOUT_MAX))):
            return False
        with _lock:
            return not self._cleanup_pending_locked()

    # LLM: 仅 worker 未启动时可关闭未绑定句柄；不能用 caller 超时提前关闭仍在运行的注册。
    # 函数用途: 回收启动失败或发送前取消的句柄生命周期，不等待清理。
    def close_unstarted(self) -> None:
        with _lock:
            if not self._bound:
                self._mark_closed_locked()

    # LLM: 调用方持本模块锁。关闭后不再有新注册；无在途作业且队列已空时由这里直接收为终态，否则由在途或随后提交的作业收尾。
    # 函数用途: 记下句柄已关闭，必要时置清理终态通知。
    def _mark_closed_locked(self) -> None:
        self._closed = True
        run = self._cleanup_run_origin
        if run is not None and not run.active and not run.start_failed and not self._pending:
            self._cleanup_done.set()

    # LLM: 调用方持本模块锁；每个注册只入队一次，由随后的 _start_cleanup 交给共享池，不在锁内执行用户回调。
    # 函数用途: 把一个当前连接的关闭动作加入准确句柄的清理队列。
    def _enqueue_locked(self, item: _InterruptCallback) -> None:
        if not item.scheduled:
            item.scheduled = True
            self._pending.append(item)

    # LLM: 同一句柄任一时刻至多一个在途作业，回执在提交前于锁内建好；终态后或提交失败后不再续派，提交失败不重试、不同步跑回调。
    # 函数用途: 有待处理关闭动作且没有在途作业时，把本句柄的一次清理作业交给共享常驻池。
    def _start_cleanup(self) -> None:
        with _lock:
            run = self._cleanup_run_origin
            if not self._pending or (run is not None and (
                    run.active or run.start_failed or self._cleanup_done.is_set())):
                return
            if run is None:
                run = _CleanupRun(_thread_birth_context())
                self._cleanup_attempted = True
                self._cleanup_done.clear()
                self._cleanup_run = self._cleanup_run_origin = run
            run.active = True
            run.unreturned += 1
            run.returned.clear()
        try:
            future = _handle_cleanups().submit(self._run_cleanup_job, run)
        except BaseException as error:
            with _lock:
                run.active = False
                run.start_failed = True
            if not isinstance(error, Exception):
                raise
            return
        future.add_done_callback(lambda _future: self._note_job_returned(run))

    # LLM: 只由执行器在作业 Future 落定后回调（或提交线程在已落定时就地回调），此时作业帧已返回；不在锁内跑用户代码。
    # 函数用途: 记下一个清理作业已返回，全部返回时置池级返回回执。
    def _note_job_returned(self, run: _CleanupRun) -> None:
        with _lock:
            run.unreturned -= 1
            if run.unreturned == 0:
                run.returned.set()

    # LLM: 池内入口；上下文沿上一作业的副本往前复制，同一 Context 对象不会被两个线程同时进入。返回后由执行器落定 Future 再置回执。
    # 函数用途: 在原清理线程等价的上下文里执行一次本句柄的清理作业。
    def _run_cleanup_job(self, run: _CleanupRun) -> None:
        with _lock:
            context = run.context = run.context.copy()
        context.run(self._drain_cleanup, run)

    # LLM: 按入队顺序串行执行，回调在锁外运行；队列空时在锁内决定返回（已关闭则置终态通知）。异常退出同原清理线程死亡：置终态、不再续派。
    # 函数用途: 执行本句柄当前排队的关闭动作直到队列为空。
    def _drain_cleanup(self, run: _CleanupRun) -> None:
        settled = False
        try:
            while True:
                with _lock:
                    item = self._pending.popleft() if self._pending else None
                    if item is None:
                        run.active = False
                        if self._closed:
                            self._cleanup_done.set()
                        settled = True
                        return
                _run_interrupt_callbacks((item.callback,))
        finally:
            if not settled:
                with _lock:
                    run.active = False
                    self._cleanup_done.set()


@contextmanager
def continuation_interrupt_scope(handle: InterruptHandle | None) -> Iterator[None]:
    """将中断绑定到执行片的上下文，挂起期间不占用执行线程。"""
    token = _CONTINUATION_INTERRUPT.set(handle)
    try:
        yield
    finally:
        _CONTINUATION_INTERRUPT.reset(token)


# LLM: 续接片结束时关闭句柄；无在途清理作业且队列已空时直接收为清理终态，否则由作业收尾，不等待。
# 函数用途: 关闭续接片的取消句柄。
def close_continuation_interrupt(handle: InterruptHandle) -> None:
    with _lock:
        handle._mark_closed_locked()


# LLM: S1-3 收尾取消域。只隔离业务取消，不改任何真实中断状态：立旗、句柄取消与命名登记照常记账，退出后 is_interrupted()
#   恢复真实值。域内四个观察点一致：is_interrupted 为 False；回调与唤醒不登记（既不立即触发，也收不到之后的中断）；
#   延续句柄与取消令牌解绑为 None，域内 copy_context 出去的 worker 也看不到业务取消。只用于有硬期限的结算片段
#   （gateway_terminal_cleanup_scope 的 2 s），期限仍是唯一上界；显式传入的句柄属于调用方自己的取消身份，不受影响。
# 函数用途: 让当前线程的一段收尾在独立取消上下文里运行，可嵌套，退出时按令牌复位。
@contextmanager
def interrupt_shield() -> Iterator[None]:
    from ..common.cancellation import bind_cancellation_token

    token = _INTERRUPT_SHIELD.set(threading.get_ident())
    try:
        with continuation_interrupt_scope(None), bind_cancellation_token(None):
            yield
    finally:
        _INTERRUPT_SHIELD.reset(token)


# 函数用途: 判断当前线程是否处在自己进入的收尾取消域里。
def _shielded() -> bool:
    owner = _INTERRUPT_SHIELD.get()
    return owner is not None and owner == threading.get_ident()


# LLM: 原线程控制保持，绑定精确句柄时取消沿句柄转交；所有关闭动作都在 registry 锁外执行。
#   目标线程已退出时立旗直接落空，不留下会被 ident 复用继承的脏标志。
# 函数用途: 给某线程立/撤中断旗，立旗时关闭当前阻塞连接。
def set_interrupt(active: bool, thread_id: int | None = None) -> None:
    tid = thread_id if thread_id is not None else threading.current_thread().ident
    if tid is None:
        return
    callbacks: tuple[Callable[[], object], ...] = ()
    handle = None
    with _lock:
        if active:
            if not _flag_locked(tid):
                return
            for wake in _thread_wakeups.get(tid, ()):
                wake.set()
            handle = _thread_handles.get(tid)
            callbacks = tuple(item.callback for item in _interrupt_callbacks.get(tid, ())) if handle is None else ()
        else:
            _interrupted_threads.pop(tid, None)
    if handle is not None:
        handle.cancel()
    _run_interrupt_callbacks_bounded(callbacks)


# LLM: 精确句柄的取消不可由普通清旗撤销；没有句柄时仍按原线程标志判断。常见未中断路径不取全局锁：两张表只在
#   _lock 下写，dict.get/in 与 Event.is_set 的无锁读是原子的；句柄取消不可撤销，读到即真；本线程 ident 在立旗表里
#   有任何记录（含 ident 复用留下的旧旗）时回到锁内，按原规则核对立旗线程身份并清除过期旗。
# 函数用途: 在工具或传输安全点查询当前执行的停止事实。
def is_interrupted() -> bool:
    if _INTERRUPT_SHIELD.get() is not None and _shielded():
        return False
    continuation = _CONTINUATION_INTERRUPT.get()
    if continuation is not None and continuation.cancelled:
        return True
    tid = threading.current_thread().ident
    handle = _thread_handles.get(tid)
    if handle is not None and handle.cancelled:
        return True
    if tid not in _interrupted_threads:
        return False
    with _lock:
        handle = _thread_handles.get(tid)
        return _is_flagged_locked(tid) or (handle is not None and handle.cancelled)


# LLM: Retry/backoff waits share the same cancellation token semantics as
# blocking transports: /stop wakes the wait immediately instead of waiting for
# the complete backoff interval.
# 函数用途: 可中断地等待一段时间；当前任务收到停止信号就立刻抛出中断。
def wait_interruptibly(timeout_seconds: float | None, *, wake_on_cancel: bool = False,
                       completed: WakeableEvent | None = None) -> None:
    from ..common.cancellation import raise_if_cancelled, register_cancellation_callback

    timeout = None if completed is not None and timeout_seconds is None else max(0.0, float(timeout_seconds or 0.0))
    if is_interrupted():
        raise InterruptedError("当前任务已被用户停止")
    if timeout == 0:
        return
    wake = threading.Event()
    cancel = register_cancellation_callback(wake.set) if wake_on_cancel else nullcontext()
    with register_interrupt_callback(wake.set), cancel, ExitStack() as subscriptions:
        if completed is not None:
            subscriptions.callback(completed.subscribe_wake(wake.set))
        if is_interrupted():
            raise InterruptedError("当前任务已被用户停止")
        wake.wait(timeout)
        if is_interrupted():
            raise InterruptedError("当前任务已被用户停止")
        if wake_on_cancel:
            raise_if_cancelled()


def _recipient_matches_locked(
    entries: list[_NamedRegistration],
    holder: object,
    named_map: dict,
    *,
    expected_identities: frozenset[str] | None,
    exclude_background: bool,
    attempt_name_prefix: str,
) -> bool:
    if not any(
        (not exclude_background or not item.background)
        and (expected_identities is None or not item.identity or item.identity in expected_identities)
        for item in entries
    ):
        return False
    if exclude_background:
        for other_name, holders in named_map.items():
            if holders and other_name.startswith("conversation-claim:") and holder in holders:
                return False
    if attempt_name_prefix and expected_identities is not None:
        prefix_len = len(attempt_name_prefix)
        for other_name, holders in named_map.items():
            if (
                holders
                and other_name.startswith(attempt_name_prefix)
                and holder in holders
                and other_name[prefix_len:] not in expected_identities
            ):
                return False
    return True


def _pop_named_registration(by_holder: dict, name: str, holder: object, entry: _NamedRegistration | None) -> bool:
    """移除指定登记条目，返回该 holder 在此 name 下是否仍有其它活动登记。"""
    holder_map = by_holder.get(name)
    if holder_map is None:
        return False
    entries = holder_map.get(holder)
    if entries:
        if entry is not None:
            for idx in range(len(entries) - 1, -1, -1):
                if entries[idx] == entry:
                    entries.pop(idx)
                    break
            else:
                entries.pop()
        else:
            entries.pop()
    remaining = bool(entries)
    if not remaining:
        holder_map.pop(holder, None)
        if not holder_map:
            by_holder.pop(name, None)
    return remaining


def _remember_stopped_locked(name: str) -> None:
    _stopped_names[name] = None
    if len(_stopped_names) > _MAX_STOPPED_NAME_ENTRIES:
        _stopped_names.popitem(last=False)


def remember_stopped_name(name: str, *, notify: bool = False) -> None:
    """提交方同锁记停并选中原接收者；查到持久停止的读者只补记，不取消外层线程。"""
    if notify:
        interrupt_by_name(name, remember_stop=True)
    else:
        with _lock:
            _remember_stopped_locked(name)


def _check_registration_locked(name: str) -> None:
    if name in _stopped_names:
        raise InterruptedError("原执行轮已被停止，模型请求未发送。")


# LLM: 命名控制仍覆盖全部匹配线程，精确句柄仅转交自身；锁外调度关闭，重复控制不新增句柄清理作业。
# 函数用途: 按任务名停止所有匹配的执行线程，并收回它们正在等待的模型连接。
def interrupt_by_name(
    name: str,
    *,
    expected_identities: frozenset[str] | None = None,
    exclude_background: bool = False,
    attempt_name_prefix: str = "",
    remember_stop: bool = False,
) -> bool:
    callbacks: list[Callable[[], object]] = []
    handles: set[InterruptHandle] = set()
    filtering = expected_identities is not None or exclude_background or bool(attempt_name_prefix)
    with _lock:
        if remember_stop:
            _remember_stopped_locked(name)
        raw_tids = tuple(_named_threads.get(name) or ())
        raw_handles = tuple(_named_continuations.get(name, ()))
        if not raw_tids and not raw_handles:
            return False
        if filtering:
            thread_entries_by_tid = _named_thread_entries.get(name, {})
            tids = tuple(
                tid
                for tid in raw_tids
                if _recipient_matches_locked(
                    thread_entries_by_tid.get(tid, ()),
                    tid,
                    _named_threads,
                    expected_identities=expected_identities,
                    exclude_background=exclude_background,
                    attempt_name_prefix=attempt_name_prefix,
                )
            )
            cont_entries_by_handle = _named_continuation_entries.get(name, {})
            for cont in raw_handles:
                if _recipient_matches_locked(
                    cont_entries_by_handle.get(cont, ()),
                    cont,
                    _named_continuations,
                    expected_identities=expected_identities,
                    exclude_background=exclude_background,
                    attempt_name_prefix=attempt_name_prefix,
                ):
                    handles.add(cont)
        else:
            tids = raw_tids
            handles.update(raw_handles)
        if not tids and not handles:
            return False
        for tid in tids:
            _flag_locked(tid)
        for tid in tids:
            for wake in _thread_wakeups.get(tid, ()):
                wake.set()
            handle = _thread_handles.get(tid)
            if handle is not None:
                handles.add(handle)
            else:
                callbacks.extend(item.callback for item in _interrupt_callbacks.get(tid, ()))
    for handle in handles:
        handle.cancel()
    _run_interrupt_callbacks_bounded(tuple(callbacks))
    return True


# LLM: Control routing may inspect whether an exact execution token is live, without sending an
# interrupt as a probe or inferring activity from a durable task/checklist record.
# 函数用途: 只读判断某个命名运行轮是否已登记，供 `/stop` 精确定位当前执行。
def is_interruptible_registered(name: str) -> bool:
    with _lock:
        return bool(_named_threads.get(str(name or "")) or _named_continuations.get(str(name or "")))


# 函数用途: 只读返回当前仍挂有 subagent-runner-attempt:<run_id>:<attempt_id> 中断名的 run_id 集合，复杂度 O(活跃登记数)。
def registered_runner_attempt_run_ids() -> frozenset[str]:
    prefix = "subagent-runner-attempt:"
    run_ids: set[str] = set()
    with _lock:
        for mapping in (_named_threads, _named_continuations):
            for name, holders in mapping.items():
                if holders and name.startswith(prefix):
                    rest = name[len(prefix):]
                    run_id, sep, _attempt = rest.partition(":")
                    if sep and run_id:
                        run_ids.add(run_id)
    return frozenset(run_ids)


# 函数用途: 只读返回指定 run_id 当前仍登记在中断表中的 runner attempt_id 集合。
def registered_runner_attempts_for_run(run_id: str) -> frozenset[str]:
    key = str(run_id or "")
    if not key:
        return frozenset()
    prefix = f"subagent-runner-attempt:{key}:"
    attempts: set[str] = set()
    with _lock:
        for mapping in (_named_threads, _named_continuations):
            for name, holders in mapping.items():
                if holders and name.startswith(prefix):
                    attempt_id = name[len(prefix):]
                    if attempt_id:
                        attempts.add(attempt_id)
    return frozenset(attempts)


# LLM: 可选句柄必须先绑定并继承早到取消；退出注销精确关联，清理线程未结束的事实仍归原句柄。
# 函数用途: 登记一次 worker 的名字及可选准确身份，退出清理线程投影以免 ident 复用污染下一任务。
@contextmanager
def register_interruptible(
    name: str,
    *,
    handle: InterruptHandle | None = None,
    identity: str = "",
    background: bool = False,
) -> Iterator[None]:
    entry = _NamedRegistration(identity=str(identity or ""), background=bool(background))
    continuation = _CONTINUATION_INTERRUPT.get() if handle is None else None
    if continuation is not None:
        with _lock:
            _check_registration_locked(name)
            active = _named_continuations.setdefault(name, {})
            active[continuation] = active.get(continuation, 0) + 1
            _named_continuation_entries.setdefault(name, {}).setdefault(continuation, []).append(entry)
        try:
            yield
        finally:
            with _lock:
                _pop_named_registration(_named_continuation_entries, name, continuation, entry)
                active[continuation] -= 1
                if not active[continuation]:
                    del active[continuation]
                if not active:
                    del _named_continuations[name]
        return
    tid = threading.current_thread().ident
    _register_named(name, tid, handle, entry=entry)
    try:
        yield
    finally:
        _unregister_named(name, tid, handle, entry=entry)


# LLM: 等待唤醒只置 Event，不排在慢清理后；普通清旗不能覆盖句柄取消，显式句柄不改变父线程停止旗。
# 函数用途: 给有界等待登记即时取消唤醒，避免用户取消被慢 close 回调拖住。
@contextmanager
def register_interrupt_wakeup(wake: threading.Event, *, handle: InterruptHandle | None = None) -> Iterator[None]:
    if handle is None and _shielded():
        yield
        return
    tid = threading.get_ident()
    if handle is None and tid not in _thread_handles:
        handle = _CONTINUATION_INTERRUPT.get()
    with _lock:
        waiters = handle._waiters if handle is not None else _thread_wakeups.setdefault(tid, set())
        waiters.add(wake)
        current = handle if handle is not None else _thread_handles.get(tid)
        cancelled = (handle is None and _is_flagged_locked(tid)) or (current is not None and current.cancelled)
        if cancelled:
            wake.set()
    try:
        yield
    finally:
        with _lock:
            waiters.discard(wake)
            if handle is None and not waiters:
                _thread_wakeups.pop(tid, None)


# LLM: 回调按注册记录唯一调度；精确句柄的早到取消异步清理晚注册资源，普通线程保留既有同步补通知行为。
# 函数用途: 让模型 HTTP 流等阻塞操作在收到同一任务的停止信号时主动关闭，而不是等完整超时。
@contextmanager
def register_interrupt_callback(callback: Callable[[], object]) -> Iterator[None]:
    if _shielded():
        yield
        return
    tid = threading.current_thread().ident
    continuation = _CONTINUATION_INTERRUPT.get() if tid not in _thread_handles else None
    if continuation is not None:
        item = _InterruptCallback(callback)
        with _lock:
            continuation._continuation_callbacks.append(item)
            cancelled = continuation.cancelled
            if cancelled:
                continuation._enqueue_locked(item)
        if cancelled:
            continuation._start_cleanup()
        try:
            yield
        finally:
            with _lock:
                continuation._continuation_callbacks.remove(item)
        return
    if tid is None:
        yield
        return
    call_now = False
    item = _InterruptCallback(callback)
    with _lock:
        _interrupt_callbacks.setdefault(tid, []).append(item)
        handle = _thread_handles.get(tid)
        call_now = _is_flagged_locked(tid) or (handle is not None and handle.cancelled)
        if call_now and handle is not None:
            handle._enqueue_locked(item)
    if call_now:
        if handle is not None:
            handle._start_cleanup()
        else:
            _run_interrupt_callbacks((callback,))
    try:
        yield
    finally:
        with _lock:
            callbacks = _interrupt_callbacks.get(tid)
            if callbacks is not None:
                try:
                    callbacks.remove(item)
                except ValueError:
                    pass
                if not callbacks:
                    _interrupt_callbacks.pop(tid, None)


# LLM: Abort hooks are advisory cleanup and cannot make the control endpoint fail.
# 函数用途: 安全调用阻塞资源的关闭动作；某个关闭失败时仍继续通知其他资源。
def _run_interrupt_callbacks(callbacks: tuple[Callable[[], object], ...]) -> None:
    for callback in callbacks:
        try:
            callback()
        except Exception:
            continue


# S4-1：停止回调改由常驻守护池执行，不再每次停止新建线程（负载下约占全部线程创建的 9.5%）；空闲工位按池的空闲超时退役。
_INTERRUPT_CLEANUPS = None
_INTERRUPT_CLEANUPS_LOCK = threading.Lock()
# S4-1i：取消句柄的清理作业池（与上面的回调批池分开，作业永不等待自己所在的池）；原每个被取消句柄一条清理线程。
_HANDLE_CLEANUPS = None


# LLM: 进程级共享池，首次真有句柄清理时才建；慢关闭各占一个工位，池按需长到上限后排队，句柄仍保持待清理。
# 函数用途: 返回取消句柄清理作业的共享执行池。
def _handle_cleanups():
    global _HANDLE_CLEANUPS
    pool = _HANDLE_CLEANUPS
    if pool is None:
        from .daemon_executor import DurableDaemonThreadPoolExecutor

        with _INTERRUPT_CLEANUPS_LOCK:
            if _HANDLE_CLEANUPS is None:
                _HANDLE_CLEANUPS = DurableDaemonThreadPoolExecutor(
                    max_workers=_INTERRUPT_CLEANUP_WORKERS_COUNT, thread_name_prefix="interrupt-handle-cleanup")
            pool = _HANDLE_CLEANUPS
    return pool


# LLM: fork 出的子进程没有父进程的池线程；丢掉池引用让子进程首次用到时新建，不碰父进程对象的锁或线程。
# 函数用途: fork 后在子进程里重置取消句柄清理池。
def _reset_handle_cleanups_after_fork() -> None:
    global _HANDLE_CLEANUPS
    _HANDLE_CLEANUPS = None


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_handle_cleanups_after_fork)


# 函数用途: 首次用到时建停止回调池（本模块在进程早期就被导入，池延后到真有停止时才建）。
def _interrupt_cleanups():
    global _INTERRUPT_CLEANUPS
    pool = _INTERRUPT_CLEANUPS
    if pool is None:
        from .daemon_executor import DurableDaemonThreadPoolExecutor

        with _INTERRUPT_CLEANUPS_LOCK:
            if _INTERRUPT_CLEANUPS is None:
                _INTERRUPT_CLEANUPS = DurableDaemonThreadPoolExecutor(
                    max_workers=_INTERRUPT_CLEANUP_WORKERS_COUNT, thread_name_prefix="interrupt-cleanup")
            pool = _INTERRUPT_CLEANUPS
    return pool


def _run_interrupt_callbacks_bounded(callbacks: tuple[Callable[[], object], ...]) -> None:
    """Start transport cleanup now but never block a stop caller beyond 100 ms."""

    if not callbacks:
        return
    completed = threading.Event()

    def run() -> None:
        try:
            _run_interrupt_callbacks(callbacks)
        finally:
            completed.set()

    # 在调用方上下文的副本里运行（与 3.14t 上新建线程继承上下文一致）；工位自身上下文为空，回调设置的变量不留给下一批。
    _interrupt_cleanups().submit(copy_context().run, run)
    completed.wait(_GRACEFUL_INTERRUPT_TIMEOUT_SECONDS)


# LLM: 名字与精确句柄在同一锁下绑定；句柄不可二次注册，既有取消事实必须投影到新 worker。
# 函数用途: 登记当前线程，同时封住取消早于线程启动的竞态。
def _register_named(
    name: str,
    tid: int | None,
    handle: InterruptHandle | None = None,
    *,
    entry: _NamedRegistration | None = None,
) -> None:
    if tid is None:
        return
    reg = _NamedRegistration() if entry is None else entry
    with _lock:
        _check_registration_locked(name)
        if handle is not None:
            if handle._bound or handle._closed or tid in _thread_handles:
                raise ValueError("取消句柄不能重复绑定执行线程")
            handle._bound = handle._claimed = True
            handle._tid = tid
            _thread_handles[tid] = handle
            if handle.cancelled:
                _flag_locked(tid)
        _named_threads.setdefault(name, set()).add(tid)
        _named_thread_entries.setdefault(name, {}).setdefault(tid, []).append(reg)


# LLM: 精确句柄在 worker 注册结束时关闭，清理队列和句柄仍保留；线程投影与普通嵌套名称按原规则清理。
# 函数用途: 注销当前执行并关闭其句柄让清理收尾，避免线程 ID 重用导致误取消。
def _unregister_named(
    name: str,
    tid: int | None,
    handle: InterruptHandle | None = None,
    *,
    entry: _NamedRegistration | None = None,
) -> None:
    if tid is None:
        return
    with _lock:
        if handle is not None and _thread_handles.get(tid) is handle:
            _thread_handles.pop(tid, None)
            handle._tid = None
            handle._mark_closed_locked()
        remaining = _pop_named_registration(_named_thread_entries, name, tid, entry)
        tids = _named_threads.get(name)
        if tids is not None and not remaining:
            tids.discard(tid)
            if not tids:
                _named_threads.pop(name, None)
        if not any(tid in registered for registered in _named_threads.values()):
            _interrupted_threads.pop(tid, None)
            _interrupt_callbacks.pop(tid, None)
            _thread_wakeups.pop(tid, None)


# LLM: 只给仍存活且 ident 对应的线程立旗并记住线程对象；目标已退出时清掉旧记录且不立旗。调用方持 _lock。
# 函数用途: 把一个线程标记为已中断，返回是否真的立了旗。
def _flag_locked(tid: int) -> bool:
    thread = _live_thread(tid)
    if thread is None:
        _interrupted_threads.pop(tid, None)
        return False
    _interrupted_threads[tid] = weakref.ref(thread)
    return True


# LLM: 只认立旗时的那个线程对象：线程已死或 ident 已换主人都视为过期并清除，复用 ident 的新线程不继承旧停止。调用方持 _lock。
# 函数用途: 判断某个线程 ident 当前是否处于中断状态。
def _is_flagged_locked(tid: int | None) -> bool:
    ref = _interrupted_threads.get(tid) if tid is not None else None
    if ref is None:
        return False
    thread = ref()
    if thread is not None and thread.is_alive() and _live_thread(tid) is thread:
        return True
    _interrupted_threads.pop(tid, None)
    return False


# LLM: 当前线程直接取 current_thread，其余 ident 在存活线程表里找；找不到即视为已退出，不读私有字段。
# 函数用途: 返回 ident 对应的存活线程对象，没有则返回 None。
def _live_thread(tid: int) -> threading.Thread | None:
    current = threading.current_thread()
    if current.ident == tid:
        return current
    return next((thread for thread in threading.enumerate() if thread.ident == tid), None)


__all__ = [
    "WorkObservation",
    "InterruptHandle",
    "interrupt_by_name",
    "is_interruptible_registered",
    "registered_runner_attempt_run_ids",
    "registered_runner_attempts_for_run",
    "is_interrupted",
    "close_continuation_interrupt",
    "continuation_interrupt_scope",
    "interrupt_shield",
    "register_interrupt_callback",
    "register_interruptible",
    "register_interrupt_wakeup",
    "set_interrupt",
    "wait_interruptibly",
]
