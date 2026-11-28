from __future__ import annotations

# LLM: runner租约沿原attempt取消；Thread出生/退出出处由common唯一实现保存，未确认只留同异常/Context；Count0原顺序和1秒预算不变。
# 模块用途: 为子代理续租、传递精确停止和观察长等待，复用原心跳，不叠加后台计时器。
import logging
import os
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import Context, copy_context
from dataclasses import dataclass
from typing import Any

from ...common.runner_thread_origin import (
    _capture_runner_thread,
    _finish_original_runner_thread,
    runner_thread_error_origin,
    runner_thread_exit_unconfirmed,
)
from ...runtime_db.operations import RuntimeConflictError
from ...runtime_errors import runtime_error_report
from ...subagents.models import (
    SUBAGENT_RECOVERY_CLOSED_STATUSES,
    TaskStatus,
)


# LLM: 租约绑定原准确attempt；可选transport只运输同canonical child来源，不是新租约或权限，activity只读，新轮不接旧心跳。
# 类用途: 声明子代理心跳间隔和附带检查，不负责超时杀进程或重新派工。
@dataclass(frozen=True)
class RunnerSessionPoolLease:
    manager: Any
    run_id: str
    worker_id: str = ""
    interval_seconds: float = 5.0
    activity_observer: Callable[[], None] | None = None
    attempt_id: str = ""
    launch_id: str = ""
    request_transport: object | None = None


# LLM: 首次canonical fence拒绝不得执行；正MP启动ACK异常也在T外stop/join原Thread，确认后才写session完成/失败，未知同对象上抛；Count0原序。
# 函数用途: 为已取得执行权的 worker 发布会话并续租，失效工作不得借租约继续启动。
@contextmanager
def runner_session_lease(lease: RunnerSessionPoolLease) -> Iterator[dict[str, object]]:
    """Record a durable runner session and keep heartbeats fresh while it runs."""
    session = _new_runner_session(lease)
    stop_event = threading.Event()
    if not _record_runner_session(lease, session, status="running", require_persisted=True):
        raise RuntimeConflictError("执行轮会话发布已失效")
    # S4-1i：进程内租约不再每租约起一条心跳线程，改由共享到期堆定时、常驻心跳池执行；child 运输路径保留原线程与出处证明。
    if lease.request_transport is None:
        heartbeat, origin = _HeartbeatTicker(lease, session), None
    else:
        heartbeat = threading.Thread(target=_heartbeat_loop, args=(lease, session, stop_event),
            name=f"runner-session-{lease.run_id}", daemon=True)
        origin = _capture_runner_thread(heartbeat, "child_runner_heartbeat_stop", lease.run_id, lease.attempt_id)
    if origin is None:
        heartbeat.start()
    primary = None
    try:
        if origin is not None:
            heartbeat.start()
        yield session
    except BaseException as exc:
        primary = exc
        if origin is None:
            # S4-1i：进程内路径先停心跳（在途一拍最多等原 1 秒预算）再写终态：终态写入在负载下可能慢过一个间隔，
            #   原先“先写终态、后停心跳”时这期间到期或在途的一拍会把 running 存在终态之后。
            heartbeat.stop(1.0)
            _raise_transport_unknown(exc)
            _record_runner_session(lease, session, status="failed", error=runtime_error_report(exc, context="runner_session.failed"))
        raise
    else:
        if origin is None:
            heartbeat.stop(1.0)
            _record_runner_session(lease, session, status="completed")
    finally:
        if origin is None:
            # 上面已停；这里只兜底（终态写入抛错等），已停时立即返回，不再追加等待。
            heartbeat.stop(0.0)
        else:
            _finish_original_runner_thread(origin, stop_event.set, primary)
            if primary is None:
                _record_runner_session(lease, session, status="completed")
            else:
                _raise_transport_unknown(primary)
                _record_runner_session(lease, session, status="failed", error=runtime_error_report(primary, context="runner_session.failed"))


# LLM: session保原准确attempt，真实child额外记录同一原进程出生供保守判活，不用TTL证明退出；Count0原payload保持。
# 函数用途: 生成一份可追溯到本轮执行的心跳记录。
def _new_runner_session(lease: RunnerSessionPoolLease) -> dict[str, object]:
    from ...subagents.process_control import PROCESS_EPOCH, running_in_dispatch_subprocess
    from ...tooling.process_registry import capture_process_birth_token

    now = time.time()
    session = {
        "schema_version": "runner_session_pool.v1",
        "session_id": f"runsess-{lease.run_id}-{int(now * 1000)}-{os.getpid()}",
        "run_id": lease.run_id,
        "attempt_id": lease.attempt_id,
        "launch_id": lease.launch_id,
        "worker_id": lease.worker_id or f"pid:{os.getpid()}",
        "worker_pid": os.getpid(),
        "worker_birth_token": capture_process_birth_token(os.getpid()),
        # 记会话的进程实例身份:宿主已死回收据此判同代/异代——异代(重启换进程)记的
        # worker_pid 属旧进程不可信,只认心跳过期即回收(见 process_control.PROCESS_EPOCH)。
        "process_epoch": PROCESS_EPOCH,
        # in-process runner(网关进程内线程)才随网关存亡、适用 epoch 换代回收;独立派工子进程
        # 不随网关重启死,仍走 pid-liveness(保留 GC 抖动豁免)。
        "in_process": not running_in_dispatch_subprocess(),
        "started_at": now,
        "heartbeat_at": now,
        # 心跳节拍进会话事实:耐久判活(runner_session_liveness)按 6×interval 算新鲜窗。
        "interval_seconds": max(0.2, float(lease.interval_seconds or 5.0)),
        "ended_at": 0.0,
        "status": "starting",
    }
    if lease.request_transport is not None:
        from ...gateway_parts.daemon_metadata import process_host_id
        from ...gateway_parts.multiprocess_executor_identity import process_birth

        session["worker_process"] = {"host_id": process_host_id(), "pid": os.getpid(), "start_time": process_birth(os.getpid())}
    return session


# LLM: 同一心跳读取持久取消事实并在 worker 所在进程中转精确中断；自然收口不发中断，暂时读取错误仍可重试。
# 函数用途: 续租、诊断长等待，并让独立进程收到针对原执行轮的停止，不额外创建轮询器。
def _heartbeat_loop(lease: RunnerSessionPoolLease, session: dict[str, object], stop_event: threading.Event) -> None:
    interval = max(0.2, float(lease.interval_seconds or 5.0))
    while not stop_event.wait(interval):
        if _heartbeat_tick(lease, session):
            return


# LLM: S4-1i 从原循环体原样抽出，child 线程循环与进程内节拍共用：持久停止已中转则心跳就此结束；窄写被拒跳过本拍观察
#   （控制可能在上次读取与本次窄写之间关闭权限，拒绝心跳不能让跨进程取消传递一起退出）；观察失败只记日志。
# 函数用途: 执行一拍心跳，返回 True 表示该租约的心跳到此结束。
def _heartbeat_tick(lease: RunnerSessionPoolLease, session: dict[str, object]) -> bool:
    if _relay_runner_stop(lease):
        return True
    if not _record_runner_session(lease, session, status="running"):
        return False
    if lease.activity_observer is not None:
        try:
            lease.activity_observer()
        except Exception:
            logging.getLogger(__name__).warning("runner activity observation failed (run_id=%s)", lease.run_id, exc_info=True)
    return False


# 进程内 runner 心跳池的工位上限（个）：每拍只做短 store 读写，慢 store 各占一个工位，池按需长到此数后排队。
_RUNNER_HEARTBEAT_WORKERS_COUNT = 64
_HEARTBEAT_POOL = None
_HEARTBEAT_POOL_LOCK = threading.Lock()


# LLM: 进程级常驻池（resident_core），首次有进程内租约时才建；不与到期堆共线程，慢的一拍不拖住别的租约或别的期限。
# 函数用途: 返回进程内 runner 心跳拍的共享执行池。
def _heartbeat_pool():
    global _HEARTBEAT_POOL
    pool = _HEARTBEAT_POOL
    if pool is None:
        from ...concurrency.daemon_executor import DurableDaemonThreadPoolExecutor

        with _HEARTBEAT_POOL_LOCK:
            if _HEARTBEAT_POOL is None:
                _HEARTBEAT_POOL = DurableDaemonThreadPoolExecutor(
                    max_workers=_RUNNER_HEARTBEAT_WORKERS_COUNT, thread_name_prefix="runner-heartbeat",
                    resident_core=True)
            pool = _HEARTBEAT_POOL
    return pool


# LLM: fork 出的子进程没有父进程的池线程；丢掉池引用让子进程首次用到时新建。
# 函数用途: fork 后在子进程里重置心跳池。
def _reset_heartbeat_pool_after_fork() -> None:
    global _HEARTBEAT_POOL
    _HEARTBEAT_POOL = None


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_heartbeat_pool_after_fork)


# LLM: S4-1i 进程内租约的心跳：周期、每拍内容、停止语义与原心跳线程相同——上一拍结束后再过一个间隔到期；到期回调只在共享
#   到期堆线程上把一拍交给心跳池；同一租约的拍串行；停止后不再开始新拍，在途一拍最多等 timeout（原 join 的 1 秒预算）；
#   租约收尾先停心跳再写终态（见 runner_session_lease）；
#   意外异常记日志后心跳结束（同原线程因异常退出）。每拍在原线程出生时会得到的上下文里运行（3.14t 为租约开始时调用方上下文的副本，
#   3.12 为空上下文），按拍向前复制，同一 Context 对象不会被两个线程同时进入。
# 类用途: 不占专属线程地为一个进程内 runner 租约续租、中转持久停止并观察长等待。
class _HeartbeatTicker:
    # LLM: 构造无副作用；出生上下文在租约开始的调用线程里取，与原 Thread.start 的取法一致。
    # 函数用途: 记下租约、会话与出生上下文；不起线程、不排期。
    def __init__(self, lease: RunnerSessionPoolLease, session: dict[str, object]) -> None:
        self._lease, self._session = lease, session
        self._interval = max(0.2, float(lease.interval_seconds or 5.0))
        self._context = copy_context() if getattr(sys.flags, "thread_inherit_context", False) else Context()
        self._lock = threading.Lock()
        self._stopped = False
        self._running = False
        self._idle = threading.Event()
        self._idle.set()
        self._call = None

    # LLM: 只排期不执行；原线程启动后先等一个间隔才跑第一拍，这里同样一个间隔后才到期。
    # 函数用途: 排第一拍。
    def start(self) -> None:
        self._arm()

    # LLM: 定时对象在空上下文里建，到期堆线程不带调用方变量；已停止则不排期，停止与排期竞态由 DeferredCall 的取消兜住。
    # 函数用途: 把下一拍放进共享到期堆。
    def _arm(self) -> None:
        from ...concurrency.daemon_executor import RUNTIME_DEADLINES, DeferredCall

        call = Context().run(DeferredCall, self._due)
        with self._lock:
            if self._stopped:
                return
            self._call = call
        RUNTIME_DEADLINES.start(call, self._interval)

    # LLM: 运行在共享到期堆线程上，只做提交不做 I/O；提交失败（起不了工位）记日志并按下一个间隔重排，不在到期堆线程上同步跑拍。
    # 函数用途: 到期时把一拍交给心跳池。
    def _due(self) -> None:
        with self._lock:
            if self._stopped:
                return
            self._call = None
            self._running = True
            self._idle.clear()
        try:
            _heartbeat_pool().submit(self._tick)
        except Exception:
            with self._lock:
                self._running = False
                self._idle.set()
            logging.getLogger(__name__).warning("runner heartbeat submit failed (run_id=%s)", self._lease.run_id, exc_info=True)
            self._arm()

    # LLM: 池内执行一拍；开始前已停止则跳过；结束后先放行停止等待，再按需排下一拍（停止会挡住排期）。
    # 函数用途: 在租约的出生上下文里执行一拍心跳并排下一拍。
    def _tick(self) -> None:
        finished = True
        try:
            with self._lock:
                if self._stopped:
                    return
                context = self._context = self._context.copy()
            finished = context.run(_heartbeat_tick, self._lease, self._session)
        except BaseException:
            logging.getLogger(__name__).warning("runner heartbeat tick failed (run_id=%s)", self._lease.run_id, exc_info=True)
        finally:
            with self._lock:
                self._running = False
                self._idle.set()
        if not finished:
            self._arm()

    # LLM: 先撤下未到期的一拍，再最多等 timeout 让已交池或在跑的一拍结束；不 join 线程、不抛错，与原 stop+join(1.0) 等价。
    # 函数用途: 停止本租约的心跳。
    def stop(self, timeout: float) -> None:
        with self._lock:
            self._stopped = True
            call, self._call = self._call, None
            running = self._running
        if call is not None:
            call.cancel()
        if running:
            self._idle.wait(timeout)


# runner 停止事实读取被推迟（容量准入拒绝、恢复待办等 RuntimeDatabaseDeferred）时，两条告警之间的最短间隔（秒）：
#   推迟是下一拍会自然重试的暂态，期间只计数，下一条告警带上合并的次数，不再每拍每个 runner 打一整段 traceback。
_RUNNER_STOP_DEFERRED_LOG_INTERVAL_SECONDS = 60.0
_RUNNER_STOP_DEFERRED_LOG_LOCK = threading.Lock()
# 进程内推迟告警的节流状态：下一条可打印的单调时刻、此前被合并的次数（只在上面的锁内读写）。
_RUNNER_STOP_DEFERRED_LOG = {"next_at": 0.0, "merged": 0}


# LLM: 60TUI-W1：推迟不是停止（读失败不当停止的口径不变），也不是缺陷；按进程节流成一行摘要（原因码 + 合并次数），
#   不带 traceback。日志在锁外写，锁内只做计数，不让慢日志拖住别的心跳线程。
# 函数用途: 记一次 runner 停止事实读取被推迟。
def _note_runner_stop_deferred(lease: RunnerSessionPoolLease, error: BaseException) -> None:
    now = time.monotonic()
    with _RUNNER_STOP_DEFERRED_LOG_LOCK:
        if now < _RUNNER_STOP_DEFERRED_LOG["next_at"]:
            _RUNNER_STOP_DEFERRED_LOG["merged"] += 1
            return
        merged = _RUNNER_STOP_DEFERRED_LOG["merged"]
        _RUNNER_STOP_DEFERRED_LOG.update(next_at=now + _RUNNER_STOP_DEFERRED_LOG_INTERVAL_SECONDS, merged=0)
    logging.getLogger(__name__).warning(
        "runner 停止状态读取暂缓，下一拍重试 (run_id=%s reason=%s merged=%d)",
        lease.run_id, getattr(error, "reason", "") or type(error).__name__, merged,
    )


# LLM: 持久权威已关闭才中断同进程命名 token；不会向共享 PID 发信号，缺 token 留给注册后的同一状态复核。
#   60TUI-W1：RuntimeDatabaseDeferred（准入拒绝等）按节流摘要记，其它读取失败仍逐次带 traceback；两者都不当停止。
# 函数用途: 将其它进程提交的停止转换为本 worker 的模型/工具协作中断。
def _relay_runner_stop(lease: RunnerSessionPoolLease) -> bool:
    from ...concurrency.interrupt import interrupt_by_name
    from ...runtime_db.recovery_guard import RuntimeDatabaseDeferred
    from ...subagents.runner_control import runner_attempt_cancelled

    try:
        if not runner_attempt_cancelled(lease.manager, lease.run_id, lease.attempt_id):
            return False
    except RuntimeDatabaseDeferred as deferred:
        _note_runner_stop_deferred(lease, deferred)
        return False
    except Exception:
        logging.getLogger(__name__).warning("runner 停止状态读取未确认 (run_id=%s)", lease.run_id, exc_info=True)
        return False
    interrupt_by_name(f"subagent-runner-attempt:{lease.run_id}:{lease.attempt_id}")
    return True


# LLM: 实际child设施线程没有隐式ContextVar，必须沿原transport重入同source；不从字段补scope，首次发布/旧代/普通瞬时错误语义保持。
# 函数用途: 写一拍 runner-session 状态，并告诉心跳线程该执行轮是否仍有资格继续。
def _record_runner_session(
    lease: RunnerSessionPoolLease,
    session: dict[str, object],
    *,
    status: str,
    error: dict[str, object] | None = None,
    require_persisted: bool = False,
) -> bool:
    if lease.request_transport is not None:
        from ...gateway_parts.multiprocess_subagent_execution import child_worker_scope

        with child_worker_scope(lease.request_transport, lease.request_transport.worker_agent):
            return _record_runner_session_unscoped(lease, session, status=status, error=error, require_persisted=require_persisted)
    return _record_runner_session_unscoped(lease, session, status=status, error=error, require_persisted=require_persisted)


# LLM: 调用方已安装真实child短写端口；正文保存、canonical窄心跳及普通重试完全保main，运输未结原样穿越，不新建租约账。
#   最终 completed/failed 写入前，若精确控制回执欠本执行轮的清理证明，先由本进程（原宿主）把正向清理与句柄结束同次落盘；
#   证明写失败时不写最终会话，句柄保留给普通重试。无回执时零新增 I/O。
# 函数用途: 按原协议写一拍runner状态，不能把关闭scope后的写失败变成已完成。
def _record_runner_session_unscoped(lease, session, *, status, error=None, require_persisted=False):
    from ...subagents.task_control import (
        confirm_task_control_cleanup,
        task_control_cleanup_pending_for,
    )

    try:
        task = lease.manager.load(lease.run_id)
        if status in {"completed", "failed"} and task_control_cleanup_pending_for(task, lease.attempt_id):
            confirm_task_control_cleanup(
                lease.manager, lease.run_id, attempt_id=lease.attempt_id, session=session, runner_status=status,
            )
        if _runner_session_update_is_stale_for_terminal_task(task, status, session=session):
            return False
        now = time.time()
        current = dict(session)
        current["status"] = status
        current["heartbeat_at"] = now
        if status in {"completed", "failed"}:
            current["ended_at"] = now
        if error is not None:
            current["error"] = error
        attrs = dict(getattr(task, "attributes", {}) or {})
        sessions = list(attrs.get("runner_session_history") or [])
        previous = attrs.get("runner_session")
        if isinstance(previous, dict) and previous.get("session_id") != current.get("session_id"):
            sessions.append(previous)
        attrs["runner_session"] = current
        attrs["runner_session_history"] = sessions[-10:]
        task.attributes = attrs
        task.heartbeat_at = now
        task.updated_at = now
        narrow_writer = getattr(type(lease.manager), "save_runner_session", None)
        if callable(narrow_writer):
            if lease.manager.save_runner_session(lease.run_id, current, now=now) is False:
                return False
        else:
            # Compatibility for embedders/test doubles with the historical
            # load/save manager surface only.
            lease.manager.save(task)
        return True
    except Exception as failure:
        _raise_transport_unknown(failure)
        if require_persisted:
            raise
        # 容忍:这是周期性 heartbeat,在后台线程里跑;单次 load/save 失败不能传播——
        # 否则会打死 heartbeat 线程/整轮 run,下一拍会重试。但不再无声:记日志可查
        # "session 元数据为何没更新"(续跑断链排障入口)。
        logging.getLogger(__name__).warning(
            "runner session metadata save failed (run_id=%s status=%s)",
            lease.run_id,
            status,
            exc_info=True,
        )
        return True


# LLM: Once the canonical task is recovery-closed, an old heartbeat cannot keep its runner
# session alive. DONE accepts only the worker's final completed receipt; cancelled/abandoned/
# taken-over tasks keep the terminal session written by their lifecycle controller.
# 函数用途: 判断当前 runner-session 更新是否来自已经失效的旧执行轮。
def _runner_session_update_is_stale_for_terminal_task(
    task: object,
    requested_status: str,
    *, session=None,
) -> bool:
    status = str(getattr(task, "status", "") or "").strip().upper()
    if status not in SUBAGENT_RECOVERY_CLOSED_STATUSES:
        return False
    if status == TaskStatus.CANCELLED.value and requested_status in {'completed', 'failed'} and session is not None:
        from ...subagents.runner_session_liveness import runner_session_matches_stop

        if runner_session_matches_stop(task, session):
            return False
    return not (
        status == TaskStatus.DONE.value
        and str(requested_status or "").strip().lower() == "completed"
    )


__all__ = ["RunnerSessionPoolLease", "runner_session_lease"]


# LLM: 实际canonical四类或原runner native锚点同对象穿越；字段/code/文本都不授unknown或重试权，最终仍核原claim。
# LLM: 原审批pure/native异常链只保同一个外层错误；不从wrapper授清理/执行权，同码文本不升级，不签终态。
# 函数用途: 保原子代理未结异常，避免普通runner失败覆盖退休责任。
def _raise_transport_unknown(error):
    from ...backends.bounded_call import BoundedCallExitUnconfirmedError
    from ...common.request_execution_ports import (
        RequestExecutionContextUnavailable,
        RequestExecutionOutcomeUncertainError,
    )
    from ...common.tool_write_context import ToolWriteContextUnavailable
    from ...conversation.agent_tool_approval import find_approval_retirement_error

    if find_approval_retirement_error(error) is not None:
        raise error
    if runner_thread_exit_unconfirmed(error):
        raise error
    if isinstance(error, (RequestExecutionContextUnavailable, RequestExecutionOutcomeUncertainError,
                          BoundedCallExitUnconfirmedError, ToolWriteContextUnavailable)):
        raise error
