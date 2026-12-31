# LLM: bg-owner宿主停止复用准确claim中断与原job观察，共用原两秒预算；未退/未结交cleanup保持incomplete。
# LLM: 原审批清理债务的真实异常链保同outer交原Future；普通无债错误保持原终态路径，查链不替代canonical核收。

# LLM: 单Gateway的请求、后台和维护车道编排；Agent仅用于类型注解，不得因管理模块传递导入而加载core，执行权仍归原队列/会话层。
#   单owner规划阶段跨拍复用SQLite物理连接；离开规划即解除Context，不跨提交和后台模型车道。
# 模块用途: 连接请求处理、公平调度、维护和心跳；冷owner预检委托记忆公开读口，不解析内部state。

from __future__ import annotations

import errno
import hashlib
import heapq
import json
import logging
import math
import os
import random
import sqlite3
import stat as stat_mode
import sys
import threading
import time
import weakref
from collections import OrderedDict, deque
from collections.abc import Callable
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from itertools import islice
from operator import attrgetter
from pathlib import Path
from time import thread_time as _thread_time
from time import time_ns as _calendar_time_ns
from typing import TYPE_CHECKING, TypeVar

from ..agent.attempt.netns_egress import (
    NetnsEgressConfig,
    NetnsEgressConfigError,
    _resolve_lease_dir,
    default_netns_manager,
)
from ..agent.common import hot_json, step_looks
from ..agent.common.capacity_profile import capacity_floor, derived_at_least
from ..agent.common.fast_dataclass import fast_frozen, fast_replace
from ..agent.common.fast_time import utc_now_iso
from ..agent.common.keyed_heap import KeyedHeap
from ..agent.concurrency import DurableDaemonThreadPoolExecutor
from ..agent.concurrency.daemon_executor import gateway_worker_idle_timeout, job_result
from ..agent.concurrency.wake_event import WakeableEvent
from ..agent.contracts.diagnostics import redact_diagnostic_text
from ..agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from ..agent.conversation.background_shutdown import (
    BackgroundAdmissionClosed,
    BackgroundCommitRefused,
    BackgroundShutdown,
    commit_transition_gate,
)
from ..agent.conversation.killed_turns import resume_killed_background_turns
from ..agent.conversation.observation_index import ObservationIndexIncomplete
from ..agent.delivery import DeliveryService
from ..agent.gateway_parts import (
    GatewayInboxScanGate,
    GatewayPaths,
    hang_diagnostics,
    write_json_file,
)
from ..agent.gateway_parts.input_delivery_service import (
    raise_if_input_reconcile_unsettled,
    reconcile_gateway_input_receipts,
)
from ..agent.gateway_parts.io import (
    gateway_lock_sidecar_dirs,
    read_json_file_report,
    sweep_orphan_lock_name,
    update_json_file_atomic,
    write_json_file_atomic,
)
from ..agent.gateway_parts.lease_service import (
    GATEWAY_HEARTBEAT_INTERVAL_SECONDS as _REQUEST_LEASE_INTERVAL_SECONDS,
)
from ..agent.gateway_parts.loop_health import (
    collect_segment_stages,
    evaluate_background_main_stall,
    evaluate_dispatcher_stall,
    format_cursor_diagnostics,
    format_segment_stages,
    loop_health,
)
from ..agent.gateway_parts.loop_threads import start_gateway_loop_thread
from ..agent.gateway_parts.owner_steps import (
    OWNER_STEP_NEXT_PATIENCE_SECONDS,
    OwnerStepLate,
    OwnerSteps,
    changing_loop_tables,
)
from ..agent.gateway_parts.queue_service import GatewayClaim
from ..agent.gateway_parts.recovery import (
    ProcessingRecoveryScan,
    recover_gateway_processing_slice,
    repair_gateway_terminal_projections,
)
from ..agent.gateway_parts.request_worker import (
    AdmissionLimits,
    GatewayClaimContinuations,
    admission,
    dispatch_pending_requests,
    terminalize_unhandled_claimed_gateway_request,
)
from ..agent.gateway_parts.restart_service import RESTART_DRAIN_HOLD_REASON, restart_draining
from ..agent.io.sqlite_scope import sqlite_connection_scope, sqlite_lane_read_scope
from ..agent.local_storage.owner_read_index import schedule_changes_pending, take_schedule_changes
from ..agent.observability import gc_pause_meter
from ..agent.observability.concurrency_metrics import background_tick_inflight
from ..agent.owner_activity_index import (
    ORPHAN_JOURNAL_PAGE,
    OrphanJournalReader,
    OwnerActivityIndex,
    next_hint_revision,
    orphan_changes,
    register_gateway_root_for_home,
)
from ..agent.owner_scoped_pool import (
    ActiveOwnerRegistry,
    OwnerScopedAgentPool,
    discovery_record_scope,
    shared_active_owner_registry,
)
from ..agent.owner_wake_discovery import (
    SCHEDULER_WARM_LEAD_SECONDS,
    OwnerWakeCursor,
    _owner_has_orphaned_subagent_run,
    bind_owner_activity_index,
    discover_owner_home_page,
    discover_wake_pending_owner_page,
    owner_home_list_stamp,
    owner_needs_orphan_probe,
    owner_schedule_still_empty,
    owner_wake_schedule,
    record_discovery_page,
    scheduler_warm_candidate,
)
from ..agent.path_access_policy import real_path
from ..agent.runtime_db.recovery_guard import sqlite_wakeup
from ..agent.runtime_errors import DataCorruptionError, runtime_error_report
from ..agent.scheduler import SchedulerDueIndex
from ..agent.scheduler.timer_service import TimerService, WallClockWatch
from ..agent.settings.config import AgentConfig
from ..agent.settings.thread_model_selection import (
    thread_model_fingerprint,
    thread_model_is_configured,
)
from ..agent.user_space import storage_control
from ..agent.user_space.owner_maintenance import (
    OwnerMaintenanceResult,
    owner_maintenance_due,
    owner_maintenance_target,
    owner_retention_maintenance_at,
    pin_maintenance_scope,
    run_owner_retention_if_due,
)
from ..agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    owner_identity_from_config,
    owner_identity_from_owner_id,
    resolve_owner_home,
    resolve_owner_home_location,
)
from ..agent.user_space.storage_lane_proof import (
    OWNER_STORAGE_REVISIT_SECONDS as _OWNER_STORAGE_REVISIT_SECONDS,
)
from ..agent.user_space.storage_lanes import STORAGE_LANE_SLICE_BYTES, STORAGE_LANE_SLICE_MS
from .gateway_lane_retry import (
    BackgroundLaneRetry,
    LaneRetrySnapshot,
    is_scheduler_store_contention,
)
from .gateway_loop_backoff import (
    GATEWAY_IDLE_BACKOFF_CAP_SECONDS,
    GATEWAY_IDLE_BACKOFF_JITTER_PERCENT,
    IdleBackoff,
    LaneContinue,
    LaneIdle,
    LoopErrorBackoff,
)
from .gateway_planner_ready import OwnerReadiness, OwnerSchedulers
from .models import GATEWAY_HEARTBEAT_INTERVAL_SECONDS, GatewayRunContext

if TYPE_CHECKING:
    from ..agent.core import SimpleAgent

# 参数减量第 3 批 B 组（2026-09-27）：后台车道的三个节奏不再是配置项（原 gateway_request_poll_interval /
# background_main_error_backoff_seconds / background_owner_wake_rescan_seconds），值不变；心跳节奏见 lease_service。
GATEWAY_REQUEST_POLL_INTERVAL_SECONDS = 0.2  # request worker 空闲时多久检查一次 pending
# owner 池上限的兜底个数：字段默认已是 auto（S5-A），缺配置时取该键的现值（auto 的下限）。
_OWNER_POOL_DEFAULT_COUNT = capacity_floor("owner_agent_pool_max_agents")
# gw-ready 探针执行池的现值上限（个线程），也是 §2.2 派生 clamp(C/2, 4, 32) 的下限（S5-5）。
GATEWAY_READY_WORKERS_FLOOR_COUNT = 4
# 后台主代理车道出错后冷却 30 秒再重试，避免崩溃循环空转
BACKGROUND_MAIN_ERROR_BACKOFF_SECONDS = 30.0  # 后台普通宿主异常按 owner/thread 冷却多久再重试
# owner 唤醒发现整轮磁盘扫描结束后休眠 120 秒再扫下一轮
BACKGROUND_OWNER_WAKE_RESCAN_SECONDS = 120.0  # 磁盘级 owner 唤醒发现整轮扫完后休眠多久
# 启动后暂缓非紧急后台维护的交互保护窗口秒数，不延迟撤销或恢复。
STARTUP_GRACE_WINDOW_SECONDS = 180.0
# 每拍后台维护最多冷构造的策展器数量，热实例不占此额度。
_COLD_CURATOR_BUILDS_PER_TICK_COUNT = 2
# 每拍后台同步调度器最多冷构造的硬 owner Agent 数量，热实例不占此额度。
_COLD_OWNER_BUILDS_PER_TICK_COUNT = 2
# 后台同步每拍等待冷 owner 预热的上限秒数：快构建本拍即接上调度器；慢构建留在预热池，规划线程只让出这一小段，
# 预热在途时主循环按分片节拍续拍，完成的预热在下一拍接上。
_COLD_OWNER_WARMUP_WAIT_SECONDS = 0.05
# 调度车道在后台会话池里的车道编号（不是会话线程）；同一 owner 至多一条在途，结果由规划线程收割合并。
_SCHEDULER_LANE_ID = "scheduler-tick"
# 一条调度车道背靠背推进调度拍分片的墙钟上限秒数；每片仍受 STORAGE_LANE_SLICE_MS 与阶段退避约束。
_SCHEDULER_LANE_BUDGET_SECONDS = 1.0
# 冷构建或孤儿检查完成后尽快退役空闲工位，在跑的任务仍占原容量。
_OWNER_WORKER_IDLE_SECONDS = 0.25
# 派发段或后台维护单拍超过该阈值时输出慢执行告警日志，只做观测不改行为。
_DISPATCH_SEGMENT_SLOW_LOG_SECONDS = 1.0
# 一次失败最多等一秒再读同一页；新唤醒提示也不跳过磁盘错误冷却。
_OWNER_DISCOVERY_FAILURE_RETRY_SECONDS = 1.0
# 本地写和停止由事件打断；无信号文件由原节拍的固定目录戳兜底，库文件族仍按旧封顶核验。
_RECOVERY_IDLE_AUDIT_SECONDS = 3 * GATEWAY_IDLE_BACKOFF_CAP_SECONDS
_RECOVERY_OBSERVE_SECONDS = GATEWAY_IDLE_BACKOFF_CAP_SECONDS * (1 - GATEWAY_IDLE_BACKOFF_JITTER_PERCENT / 100)
# 后台主循环每拍规划就绪会话（逐 owner 的 prepare/ready 查询）的时间预算秒数；用尽后下一拍从 owner 游标处继续。
_THREAD_PLAN_STAGE_BUDGET_SECONDS = 0.25
# Gateway 派发循环单次同步的所有者数量上限。
_OWNER_SYNC_SLICE_COUNT = 16
_OWNER_DISCOVERY_EXECUTOR = None
_OWNER_DISCOVERY_EXECUTOR_LOCK = threading.Lock()


# LLM: 进程内一个常驻守护工人串行做只读的待唤醒 owner 发现（逐 owner 判事实要读盘）；不登记退出等待，卡住不拖重启。
# 函数用途: 取（或建）owner 发现专用的单线程守护执行器。
def _owner_discovery_executor():
    global _OWNER_DISCOVERY_EXECUTOR
    with _OWNER_DISCOVERY_EXECUTOR_LOCK:
        if _OWNER_DISCOVERY_EXECUTOR is None:
            _OWNER_DISCOVERY_EXECUTOR = DurableDaemonThreadPoolExecutor(
                max_workers=1, thread_name_prefix="gateway-owner-discovery")
        return _OWNER_DISCOVERY_EXECUTOR


_BACKGROUND_TICK_PHASES = ("seed", "collect", "retire", "sync", "watch", "curators", "submit")


# LLM: 只节流非紧急维护，不用于取消、fencing、权限撤销、租约或未知结果恢复。
# 函数用途: 检查本 controller 是否仍在启动交互保护窗口。
def _startup_grace_active(controller) -> bool:
    started = getattr(controller, "_startup_started_at", None)
    return started is not None and time.monotonic() - started < STARTUP_GRACE_WINDOW_SECONDS


# LLM: 不构造冷owner，复用原repo死亡证明/CAS；每repo失败只报warning，不阻断其它owner或retention。
# 函数用途: 维护首拍及周期清理基础和已加载 owner 的运行欠账。
def _cleanup_loaded_runtime_safety(agent) -> None:
    pool = getattr(agent, "_owner_pool", None)
    if type(pool) is OwnerScopedAgentPool:
        with pool.maintenance_agents() as agents:
            _cleanup_runtime_repositories([agent, *agents])
    else:
        _cleanup_runtime_repositories([agent, *(pool.active_agents() if pool is not None else [])])


def _check_what_the_last_process_left(agent) -> None:
    """领旧唤醒之前做一次，做不成就抛出，由规划退避后再来：被强杀的后台一步先逐项核对，再做通用清理（清理会把超过一天的直接结清）。"""
    # absent: 只有调度面的宿主没有执行账，也就没有留下的执行。
    recover = getattr(getattr(getattr(agent, "subagents", None), "runtime_db", None), "recover_stale_attempts", None)
    if callable(recover):
        recover()
        resume_killed_background_turns(agent)


def _cleanup_runtime_repositories(agents):
    from ..agent.runtime_db.maintenance import runtime_settlement_due
    from ..agent.runtime_db.repository import (
        _ORPHAN_CREATED_AUTO_MIN_AGE_SECONDS,
        RuntimeRepository,
    )
    from ..agent.user_space.owner_maintenance import runtime_cleanup_idle

    seen = set()
    for item in agents:
        repo = getattr(getattr(item, "subagents", None), "runtime_db", None)
        cleanup = getattr(repo, "cleanup_stale_runtime", None)
        if callable(cleanup) and id(repo) not in seen:
            seen.add(id(repo))
            try:
                if runtime_cleanup_idle(repo):
                    continue
                with sqlite_connection_scope(True):
                    # 先核对再清理：清理会把超过一天的直接结清，接着做的那一步就不知道做过什么了。
                    if repo.recover_stale_attempts():
                        resume_killed_background_turns(item)
                    if type(repo) is not RuntimeRepository or runtime_settlement_due(repo, _ORPHAN_CREATED_AUTO_MIN_AGE_SECONDS):
                        cleanup()
            except Exception as exc:
                logging.getLogger(__name__).warning("owner runtime cleanup failed: %s", type(exc).__name__)


# LLM: CLI只解析可信owner归属并传宿主配置；三态/urgent和状态文件解释归memory_api，解析失败保unknown。
# 函数用途: 将Gateway候选身份适配到记忆领域只读预检，不创建冷owner Agent。
def _cold_curator_precheck(supervisor, owner) -> tuple[str, bool]:
    from ..agent.memory_api import cold_owner_curator_precheck

    try:
        base = supervisor._base_agent
        home = resolve_owner_home(base.home_paths.root, owner).home_dir
        curator = getattr(base, "memory_curator", None)
        return cold_owner_curator_precheck(home, config=base.config,
            curator_config_provider=getattr(curator, "_effective_config", None) or (lambda: getattr(curator, "config", None)))
    except (OSError, ValueError, TypeError, AttributeError):
        return "unknown", False


# LLM: GatewayRunContext 拥有唯一长生命周期基础代理组合根，基础所有者控制器及请求车道均须复用它；所有者隔离仍由OwnerScopedAgentPool负责。
# 函数用途: 取得 Gateway 启动时已经初始化好的基础智能体，禁止后台线程再次加载配置并构造整套智能体。
def _gateway_agent_from_context(context: GatewayRunContext) -> SimpleAgent:
    agent = getattr(context, "agent", None)
    if agent is None:
        raise RuntimeError("GatewayRunContext 缺少已初始化的 agent")
    return agent


# LLM: 派发线程主体。tick 里任何 Exception（含错误打印本身失败）都由 _guarded_dispatch_tick 接住，线程只随 stop_event
#   退出；派发者构造/关闭失败与 BaseException 逃逸都经 _record_request_loop_exit 留下结构化退出事实（loop_health +
#   打印），Exception 按原语义吞掉返回，BaseException 原样上抛。2026-09-28 生产事故：磁盘写满时 print 抛
#   OSError 逃出 tick 的 except 块，while 外没有兜底，派发线程静默退出，pending 堆了一下午没人处理。改动须同步
#   test_gateway_dispatcher_resilience.py。
def _gateway_request_loop(context: GatewayRunContext, paths: GatewayPaths, stop_event: threading.Event) -> None:
    """请求处理循环:单派发者扫描 pending,按两层限流(每用户小坑+全局大坑)认领,
    交给按需扩张的执行线程池跑(池上限=全局大坑)。取代原「N 个 worker 线程各自扫描」
    的单层总闸——那个 N 就是旧的全局总 10。"""
    try:
        hang_diagnostics.install(paths.root, register_signal=False)
    except Exception as exc:
        _print_gateway_loop_error("gateway.diagnostics.prepare", "dispatcher", exc)
    loop_health.mark_started()
    stage = "gateway_request_pool.initialize"
    try:
        dispatcher = _RequestDispatcher(context, paths)
        bind_blockers = getattr(stop_event, "bind_foreground_blockers", None)
        if callable(bind_blockers):
            bind_blockers(dispatcher.foreground_drain_blockers)
        bind_escalation = getattr(stop_event, "bind_drain_escalation", None)
        if callable(bind_escalation):
            bind_escalation(dispatcher.escalate_drain)
        # 清扫线程寿命跟派发循环绑定：派发循环无论正常停止还是异常退出，都只停清扫线程，不替别的循环置全局停止。
        sweeper_stop = threading.Event()
        sweeper_thread = _start_lock_sidecar_sweeper(context, paths, sweeper_stop)
        # 维护车道随派发循环起停：启动后终态投影、输入对账和历史修复等维护段不再占派发线程。
        lanes = _start_dispatcher_maintenance_lanes(dispatcher)
        stage = "gateway_request_loop.run"
        try:
            try:
                _run_request_dispatch(dispatcher, stop_event)
            finally:
                sweeper_stop.set()
                deadline = getattr(stop_event, "update_deadline", None)
                if lanes is not None:
                    lanes.stop(_update_join_wait(deadline, _MAINTENANCE_LANE_JOIN_SECONDS))
                if sweeper_thread is not None:
                    sweeper_thread.join(timeout=_update_join_wait(deadline, 2.0))
        except BaseException:
            # 仍需收原执行责任；排空出错不覆盖派发首因。
            try:
                dispatcher.shutdown(cancel_active=True)
            except BaseException as shutdown_error:
                _print_gateway_loop_error("gateway_request_pool.shutdown_after_dispatch_error", "dispatcher",
                                          shutdown_error)
            raise
        stage = "gateway_request_pool.shutdown"
        if getattr(stop_event, "cancel_active", False):
            dispatcher.shutdown(cancel_active=True)
        else:
            dispatcher.shutdown()
    except Exception as exc:
        _record_request_loop_exit(context, stage, exc)
        return
    except BaseException as exc:
        _record_request_loop_exit(context, stage, exc)
        raise
    finally:
        startup = getattr(context, "startup_recovery", None)
        if startup is not None:
            startup.scan.close()
    _record_request_loop_exit(context, stage, None)


# LLM: 主循环每拍走守卫版 tick：派发到东西就立刻下一拍，空闲按轮询间隔等，连续出错按 LoopErrorBackoff 退避
#   （0.2 秒翻倍封顶 30 秒，成功清零），避免持续出错时每 0.2 秒打一条日志把磁盘再写满。关闭执行池由调用方做。
# 函数用途: 跑派发主循环直到 stop_event 置位。
@sqlite_lane_read_scope()
def _run_request_dispatch(dispatcher: _RequestDispatcher, stop_event: threading.Event) -> None:
    from ..agent.backends.provider_backoff import register_provider_backoff_recovery_waker
    from ..agent.gateway_parts.request_event_hub import hub_for_paths, subscribe_dispatch_ready

    paths = getattr(dispatcher, "paths", None)
    hub = hub_for_paths(paths)
    scan_gate = getattr(dispatcher, "_scan_gate", None)
    ready = None
    claims = getattr(scan_gate, "claims", None)
    with ExitStack() as subscriptions:
        signal = hub.signal(("dispatch",)) if hub is not None else None
        if signal is not None:
            subscriptions.callback(signal.close)
        if paths is not None and scan_gate is not None:
            if signal is None:
                ready = threading.Event()
                wake = ready.set
            else:
                wake = signal.wake

            if claims is not None:
                claims.wake = wake

            def published() -> None:
                scan_gate.mark_ready_index_changed()
                wake()

            subscriptions.callback(subscribe_dispatch_ready(paths, published))
            subscriptions.callback(register_provider_backoff_recovery_waker(published))
            subscribe_stop = getattr(stop_event, "subscribe_dispatch_stop", None)
            if ready is not None and callable(subscribe_stop):
                subscriptions.callback(subscribe_stop(wake))
        while not stop_event.is_set():
            if ready is not None:
                # 扫描前消耗旧通知；扫中或扫后发布会留给下一拍。
                ready.clear()
                if stop_event.is_set():
                    break
            wait_seconds = _guarded_dispatch_tick(dispatcher)
            if wait_seconds <= 0:
                continue
            if signal is not None:
                interval = hub.fallback_poll_seconds or wait_seconds
                if claims is not None and (
                    scan_gate._scan_required or (claims.page_submitted and not claims.page_read_started)
                ):
                    interval = min(interval, wait_seconds)
                if dispatcher.backoff.consecutive_failures:
                    # T5A-30：出错时仍按退避等待，兜底间隔只作下限；否则持续故障（如磁盘满）每个兜底间隔就重试一次。
                    stop_event.wait(max(interval, wait_seconds))
                else:
                    signal.wait(interval, stop_event)
            elif ready is not None and not dispatcher.backoff.consecutive_failures:
                ready.wait(wait_seconds)
            else:
                stop_event.wait(wait_seconds)


# LLM: tick 外层守卫：接住从 tick 逃逸的任何 Exception（段外代码抛），次数记入 loop_health，打印按 dispatcher.backoff 限流
#   （同种错误第 1 次打、之后每 10 次打 1 次），打印本身不会再抛。返回下一拍该等多久：派发到东西 0；整拍空闲且派发段没失败
#   → 轮询间隔并清零退避；逃逸异常或派发段失败且没派发 → max(轮询间隔, 退避)。后台修复段（恢复/终态投影/输入回执调和）
#   的失败不在这里退避，它们只推迟各自的下次到期，派发轮询保持 0.2 秒。每次 tick 起止都记账本。
#   看门狗只包本次tick，finally撤销；不把worker里的长用户回合或退避等待误当派发挂起。
# 函数用途: 跑一次派发 tick，返回下一拍前要等的秒数。
# LLM: 同步派发每次返回都读完了一页；驻留派发的读页和认领在池上异步完成，只有真正收取了一页（或派发线程的目录取样
#   证明无变化）才记扫描时刻，并把未收取读页与最老未完成认领的单调起点交给卡死检测（page_read_wedged/claim_wedged）。
# 函数用途: 派发段返回后登记扫描时刻与派发管线在途起点。
def _note_dispatch_progress(scan_gate, *, completed: bool) -> None:
    claims = getattr(scan_gate, "claims", None)
    if claims is None:
        if completed:
            loop_health.note_dispatch_scan()
        return
    if claims.scanned:
        loop_health.note_dispatch_scan()
    loop_health.note_dispatch_pipeline(claims.page_submitted, claims.page_read_started, claims.claim_started)


@sqlite_wakeup()
def _guarded_dispatch_tick(dispatcher: _RequestDispatcher) -> float:
    loop_health.mark_tick_started()
    site = _LoopSite("dispatcher", "gateway_request_dispatch.tick", "dispatcher", GATEWAY_REQUEST_POLL_INTERVAL_SECONDS)
    try:
        dispatched = dispatcher.tick()
    except Exception as exc:
        _note_loop_tick_error(site, exc, dispatcher.backoff)
        loop_health.mark_tick_finished(0)
        return _wait_after_loop_error(dispatcher.backoff, site.interval)
    loop_health.mark_tick_finished(dispatched)
    if dispatched > 0:
        return 0.0
    if dispatcher.tick_failed:
        return _wait_after_loop_error(dispatcher.backoff, site.interval)
    dispatcher.backoff.record_success()
    return site.interval


# LLM: 一个后台循环的错误落点：loop 是 loop_health 里的计数键，context 是错误报告上下文，worker_id 是打印里的执行者，
#   interval 是该循环的正常节奏（只在 _run_loop_with_backoff / 守卫里用）。冻结，只当参数包，不含状态。
# 类用途: 描述"哪个循环、哪一段、以谁的名义打印、正常间隔多久"。
@fast_frozen
@dataclass(frozen=True, slots=True)
class _LoopSite:
    loop: str
    context: str
    worker_id: str
    interval: float = 0.0


# LLM: 出错后的等待：连续出错按 LoopErrorBackoff 翻倍封顶 30 秒，但永远不比循环自己的正常间隔更快——退避只能放慢，不能把
#   60 秒一次的维护循环变成 0.2 秒重试。
# 函数用途: 算出错后下一拍前要等的秒数。
def _wait_after_loop_error(backoff: LoopErrorBackoff, interval: float) -> float:
    return max(float(interval), backoff.delay())


# LLM: 所有后台循环共用的出错记账：loop_health 按 loop id 记每一次，backoff 决定这次打不打印，打印本身不会抛。
# 函数用途: 记一次被守卫接住的异常，并按限流决定是否打印。
def _note_loop_tick_error(site: _LoopSite, exc: BaseException, backoff: LoopErrorBackoff) -> None:
    from ..agent.user_space.owner_quota import OwnerQuotaUnavailable

    if isinstance(exc, OwnerQuotaUnavailable):
        backoff.record_storage_wait(site.context)
        return
    loop_health.note_loop_error(site.loop, site.context, exc)
    if backoff.record_failure(f"{site.context}:{type(exc).__name__}"):
        _print_gateway_loop_error(site.context, site.worker_id, exc)


_SegmentResult = TypeVar("_SegmentResult")


# 派发维护段的落点：计数都在 loop "dispatcher" 下，打印各以自己的 worker_id 出现。
_DISPATCH_SEGMENT_SITE = _LoopSite("dispatcher", "gateway_request_dispatch.iteration", "dispatcher")
_RECOVERY_SITE = _LoopSite("dispatcher", "gateway_request_recovery.iteration", "recovery")
# S1-3 延期终态收尾的定向结清：跑在恢复车道上，退避独立于全量恢复扫描。
_DEFERRED_CLOSEOUT_SITE = _LoopSite("dispatcher", "gateway_deferred_closeout.iteration", "recovery")
# 停止关口收原代冻结的待证义务，单条失败沿原收敛退避。
_STOP_CONVERGENCE_SITE = _LoopSite("dispatcher", "gateway_stop_convergence.iteration", "stop")
_CLOSING_SITE = _LoopSite("dispatcher", "gateway_closing_deadline.iteration", "closing-deadline")
_PROJECTION_SITE = _LoopSite("dispatcher", "gateway_terminal_projection.iteration", "terminal-projector")
_HISTORY_REPAIR_SITE = _LoopSite("dispatcher", "gateway_history_repairs.tick", "history-repair")
_CANDIDATE_REPAIR_SITE = _LoopSite("dispatcher", "candidate_index_repair.tick", "history-repair")
_RECONCILE_SITE = _LoopSite("dispatcher", "gateway_input_reconcile.iteration", "input-reconciler")
_READY_INDEX_SITE = _LoopSite("ready-index", "gateway_ready_index.reconcile", "ready-index")
# 平台目录描述符能力在模块装入时已确定，不按目录重新查共享集合。
_SCANDIR_BY_FD = os.scandir in os.supports_fd
# 锁 sidecar 清扫节拍：孤儿锁宽限 24 小时（gateway_parts.io._ORPHAN_LOCK_MIN_AGE_SECONDS），每小时扫一遍目录就够，不必跟着秒级 tick 跑。
_LOCK_SIDECAR_CLEANUP_INTERVAL_SECONDS = 3600.0
# 独立清扫线程每片的墙钟预算：到点即让出，清扫永远不在派发线程上跑，也不长时间独占磁盘元数据 I/O。
_LOCK_SIDECAR_SLICE_SECONDS = 0.25
# 独立清扫线程每片最多处理的锁名条数；与墙钟预算先到先停。
_LOCK_SIDECAR_SLICE_ENTRIES = 256
# 独立清扫线程两片之间的停顿：给派发与业务 I/O 留余量；整轮扫完后按小时节拍等下一轮。
_LOCK_SIDECAR_SLICE_PAUSE_SECONDS = 0.5
_LOCK_SIDECAR_CLEANUP_SITE = _LoopSite(
    "lock-sidecar-sweep", "gateway_lock_sidecar_cleanup.iteration", "lock-sidecar-cleanup",
    _LOCK_SIDECAR_SLICE_PAUSE_SECONDS,
)
# T4-08：上限须大于轮转里的 owner 数（否则每轮都有 owner 变成首访、整轮证明凑不齐，空载退避从不生效），取 5,000 owner
#   目标的 3 倍余量，每条约数百字节、满表约数 MB；超过上限的部署回到 S4-5c 之前的平常节拍。
# S4-5c：读视图维护记住的 owner 投影标记条数上限；超过即整表清空，下一轮各 owner 重新取证（只会更晚进入空载，不会更早）。
_GATEWAY_VIEW_MARKS_MAX_COUNT = 16384
# 控制操作回执退役段：每个维护轮都跑一片（预算取自已加载配置），上一片 budget_exhausted 时下一轮沿原游标续扫，
# 不能挂在小时级 sidecar 节拍里，否则每小时最多退役一片，忙碌 gateway 的 control_operations/ 无界增长。
_CONTROL_RETENTION_SITE = _LoopSite("dispatcher", "gateway_control_operation_retention.iteration", "control-retention")
_NETNS_CLEANUP_SITE = _LoopSite("dispatcher", "gateway_netns_cleanup.iteration", "netns-cleanup")
# T4-16：本进程有停放连接时控制回执退役车道空载等待的上限秒数；外部恢复要等该车道扫到才关停放连接（SH 挡着 EX）。
GATEWAY_PARKED_RECOVERY_SWEEP_SECONDS = 2.0
# 未领取工作就耗尽时限时最多等四个普通节拍，避免将暂不可证的空页延后到完整空载上限。
_EMPTY_DEADLINE_RETRY_CAP_SECONDS = 3.0
# 派发循环停止后等待维护车道退出的总秒数；超时未退的车道是守护线程，其后续提交仍受后台关停门约束。
_MAINTENANCE_LANE_JOIN_SECONDS = 2.0
# 未到宽限的孤儿锁候选到龄时提前开下一轮清扫，但两轮之间至少隔这么多秒，避免候选接连到龄时整目录反复重扫。
_LOCK_SIDECAR_REVISIT_MIN_GAP_SECONDS = 60.0
# 清扫游标落盘的最长间隔秒数：同一目录内至多这么久写一次，换目录、整轮结束与线程退出时立即写，重启后从游标续扫。
_LOCK_SIDECAR_CURSOR_PERSIST_SECONDS = 10.0
# 进程连接/FD 预算清点日志的最短间隔秒数；清点逐个 fstat 全部 FD，只能低频做。
_CONNECTION_BUDGET_LOG_INTERVAL_SECONDS = 60
# 预算日志里按连接数列出的库条数上限，其余只计入库总数。
_CONNECTION_BUDGET_LOG_TOP_DB_COUNT = 8


# LLM: 单一 tick 的后台循环（维护、调度器到期、孤儿恢复）统一节奏：成功等 interval 并清零退避，出错记账、限流打印、
#   等 max(interval, 退避)；异常绝不逃出，循环只随 stop_event 退出。新增后台循环必须走这里，不要自己 while+sleep。
# 函数用途: 按统一的退避/限流节奏跑一个后台循环直到 stop_event 置位。
def _run_loop_with_backoff(
    stop_event: threading.Event, tick: Callable[[], object], site: _LoopSite, *,
    success_wait: Callable[[], float] | None = None,
) -> None:
    def delay(_result: object) -> float:
        return site.interval if success_wait is None else success_wait()

    _run_periodic_ticks(stop_event, tick, site, delay)


def _run_periodic_ticks(
    stop_event: threading.Event, tick: Callable[[], object], site: _LoopSite,
    success_wait: Callable[[object], float], *,
    error_wait: Callable[[LoopErrorBackoff], float] | None = None,
    skip_zero_success_wait: bool = False,
) -> None:
    """常驻循环共用错误记账；各车道保留成功节拍和失败等待策略。"""
    backoff = LoopErrorBackoff()
    while not stop_event.is_set():
        try:
            with sqlite_wakeup():
                result = tick()
        except Exception as exc:
            _note_loop_tick_error(site, exc, backoff)
            delay = (
                _wait_after_loop_error(backoff, site.interval)
                if error_wait is None else error_wait(backoff)
            )
        else:
            backoff.record_success()
            delay = success_wait(result)
            if skip_zero_success_wait and not delay:
                continue
        stop_event.wait(delay)


# LLM: 非正常退出记入 loop_health（/status 与心跳可见）和容错诊断输出；正常停止只更新健康账本。
# 函数用途: 派发线程退出时记录结构化事实，stage 说明退在构造、运行还是关闭阶段。
def _record_request_loop_exit(context: GatewayRunContext, stage: str, error: BaseException | None) -> None:
    if (diagnostics := getattr(context, "exec_diagnostics", None)) is not None:
        diagnostics.watch = None
    loop_health.mark_exited(error, stage)
    if error is None:
        return
    _print_gateway_loop_error(stage, "dispatcher", error)


def _commit_gateway_background(control, operation, *, owner, watermark=None):
    with control.commit_scope() if control is not None else nullcontext():
        return commit_transition_gate(operation, owner=owner, watermark=watermark)


# 仅作变动提示：目录缺失可辨别，未知类型或读错不能证明安静。
def _maintenance_directory_stamp(path):
    try:
        info = path.lstat()
        if not stat_mode.S_ISDIR(info.st_mode):
            return None
    except FileNotFoundError:
        return ()
    except OSError:
        return None
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns


_ROWS_STAMP = ("rows",)


# 函数用途: 这个文件夹里的东西已经由库保管：旧文件夹里不会再多出什么，不用反复去看它。
def _kept_in_rows(directory) -> bool:
    from ..agent.user_space import kept_files

    return kept_files.will_use_kept(directory / "probe.json")


# 函数用途: 恢复车道比对“这个文件夹变过没有”的戳；东西都在库里时是固定值，看不出来的是 None。
def _recovery_folder_stamp(directory):
    return _ROWS_STAMP if _kept_in_rows(directory) else _maintenance_directory_stamp(directory)


# LLM: 锁 sidecar 清扫只在独立线程跑，绝不占派发线程（60-TUI 实测整轮同步清扫让派发停了 775 秒）。枚举本身也分片：每个登记
#   目录用 scandir 迭代器跨片续读，每片枚举的条目数（锁与非锁条目都算）和墙钟都有上限，不再一次列全目录再排序。续扫游标
#   （目录序号、已读条数、本轮最早到龄时刻、下一轮墙钟时刻）落在 projection_state/lock_sidecar_sweep.json，重启后跳过已读条数
#   接着扫；跳过也计入条数和墙钟预算，目录顺序跨重启不保证稳定，漏看的名字由下一轮补上。单名判定仍是原合同：数据文件缺失、超 24 小时
#   宽限、非阻塞拿锁并核 inode 后才删；未到宽限的孤儿候选记下到龄时刻，下一轮在最早到龄时开始（不早于最小间隔、不晚于小时节拍）。
#   游标只是进度提示，不是删除权威。后台提交被拒（重启/交接中）时本片不做任何事，也不写游标。
# 类用途: 以有界分片增量清扫 Gateway 锁目录里的孤儿 sidecar，并持久化清扫游标。
class _LockSidecarSweeper:
    # 函数用途: 绑定 Gateway 目录与后台关停门；游标在第一片前从磁盘载入。
    def __init__(self, paths: GatewayPaths, control=None) -> None:
        self.paths = paths
        self._control = control
        self._state_path = paths.root / "projection_state" / "lock_sidecar_sweep.json"
        self._loaded = False
        self._dirs: tuple[str, ...] = ()
        self._dir_index = 0
        self._position = 0
        self._skip = 0
        self._entries = None
        self._earliest_eligible_at: float | None = None
        self._next_pass_at = 0.0
        self._persisted_at = 0.0
        self._probe_at = 0.0
        self._probe_index = 0
        # 两个集合只接受既有九个目录之一。空目录转为非空最多抽看一个名字，不重扫热目录。
        self._empty = {}
        self._retry_dirs = OrderedDict()
        self._scan_stamp = None
        self._expedited = False
        self.removed_total = 0
        self.passes_completed = 0

    # 函数用途: 跑一片有界清扫；返回本轮是否还有剩余工作（True 表示下一片应尽快继续）。now 为墙钟秒，测试可注入。
    def tick(self, *, now: float | None = None) -> bool:
        current = time.time() if now is None else float(now)
        if not self._loaded:
            self._load_cursor()
        if not self._dirs and current < self._next_pass_at:
            retry_due = self._retry_dirs and next(iter(self._retry_dirs.values())) <= current
            if not retry_due and (not self._empty or current < self._probe_at):
                return False
        try:
            return bool(_commit_gateway_background(self._control, lambda: self._step(current), owner="local/main",
                                                   watermark=_LOCK_SIDECAR_CLEANUP_SITE.context))
        except BackgroundCommitRefused:
            return False

    def _probe_empty(self, current):
        # 只消费一次由完整空扫描建立的证明。变化时只取首名，非锁或其他名字留给小时巡检。
        self._probe_at = current + 2.0
        from ..agent.common.nofollow_fs import open_verified_nofollow_directory

        directories = gateway_lock_sidecar_dirs(self.paths)
        if not directories:
            return
        directory = directories[self._probe_index % len(directories)]
        self._probe_index = (self._probe_index + 1) % len(directories)
        if directory not in self._empty:
            return
        stamp = _maintenance_directory_stamp(directory)
        if stamp == self._empty[directory]:
            return
        previous = self._empty.pop(directory)
        if not stamp or stamp[:2] != previous[:2] or not _SCANDIR_BY_FD:
            return
        try:
            descriptor = open_verified_nofollow_directory(directory)
            try:
                info = os.fstat(descriptor)
                if (info.st_dev, info.st_ino) != stamp[:2]:
                    return
                with os.scandir(descriptor) as entries:
                    entry = next(entries, None)
            finally:
                os.close(descriptor)
        except OSError:
            return
        if entry is None or not entry.name.endswith(".lock"):
            return
        removed, eligible_at = sweep_orphan_lock_name(directory, entry.name, current=current)
        self.removed_total += int(removed)
        if eligible_at is not None:
            due = max(current + _LOCK_SIDECAR_REVISIT_MIN_GAP_SECONDS, eligible_at)
            if due < self._next_pass_at:
                self._next_pass_at = due
                self._persist_cursor()

    def _retry_directory(self, directory, current):
        self._retry_dirs[directory] = current + _LOCK_SIDECAR_REVISIT_MIN_GAP_SECONDS
        self._retry_dirs.move_to_end(directory)

    # 函数用途: 在后台提交门内开新一轮（如需）、推进一片，整轮扫完时排定下一轮并落盘游标。
    def _step(self, current: float) -> bool:
        if not self._dirs:
            self._expedited = current < self._next_pass_at
            if self._expedited:
                if not self._retry_dirs or next(iter(self._retry_dirs.values())) > current:
                    self._expedited = False
                    self._probe_empty(current)
                    return False
                directories = (self._retry_dirs.popitem(last=False)[0],)
            else:
                self._retry_dirs.clear()
                directories = gateway_lock_sidecar_dirs(self.paths)
            self._dirs = tuple(str(directory) for directory in directories)
            self._dir_index = self._position = self._skip = 0
            self._earliest_eligible_at = None
        self._slice(current)
        if self._dir_index < len(self._dirs):
            return True
        self.passes_completed += int(not self._expedited)
        gap = _LOCK_SIDECAR_CLEANUP_INTERVAL_SECONDS
        if self._earliest_eligible_at is not None:
            gap = min(gap, max(_LOCK_SIDECAR_REVISIT_MIN_GAP_SECONDS, self._earliest_eligible_at - current))
        self._next_pass_at = min(self._next_pass_at, current + gap) if self._expedited else current + gap
        self._expedited = False
        self._dirs, self._dir_index, self._position, self._skip = (), 0, 0, 0
        self._earliest_eligible_at = None
        self._persist_cursor()
        return False

    # LLM: 重启续扫跳过的条目也占预算。空目录证明要求打开前与读完后戳一致。
    # 函数用途: 在条数与墙钟预算内沿当前目录迭代器推进清扫，跨目录续扫，按节拍落盘游标。
    def _slice(self, current: float) -> None:
        started = time.monotonic()
        deadline = started + _LOCK_SIDECAR_SLICE_SECONDS
        budget = _LOCK_SIDECAR_SLICE_ENTRIES
        while self._dir_index < len(self._dirs) and budget > 0 and time.monotonic() < deadline:
            directory = Path(self._dirs[self._dir_index])
            if self._entries is None:
                self._empty.pop(directory, None)
                self._scan_stamp = _maintenance_directory_stamp(directory)
                try:
                    self._entries = self._open_scan(directory)
                except OSError:
                    self._retry_directory(directory, current)
                    self._finish_directory()
                    continue
            try:
                entry = next(self._entries, None) if self._entries is not None else None
            except OSError:
                self._retry_directory(directory, current)
                self._finish_directory()
                continue
            if entry is None:
                if (self._entries is not None and self._position == 0 and self._skip == 0
                        and self._scan_stamp and _maintenance_directory_stamp(directory) == self._scan_stamp):
                    self._empty[directory] = self._scan_stamp
                self._finish_directory()
                continue
            self._position += 1
            budget -= 1
            if self._skip > 0:
                self._skip -= 1
                continue
            removed, eligible_at = sweep_orphan_lock_name(directory, entry.name, current=current)
            self.removed_total += int(removed)
            if eligible_at is not None and (self._earliest_eligible_at is None
                                            or eligible_at < self._earliest_eligible_at):
                self._earliest_eligible_at = eligible_at
        if time.monotonic() - self._persisted_at >= _LOCK_SIDECAR_CURSOR_PERSIST_SECONDS:
            self._persist_cursor()
        elapsed = time.monotonic() - started
        if elapsed >= _DISPATCH_SEGMENT_SLOW_LOG_SECONDS:
            logging.getLogger(__name__).warning(
                "GATEWAY_LOCK_SIDECAR_SLICE_SLOW elapsed_ms=%d directory_index=%d cursor=%d",
                round(elapsed * 1000), self._dir_index, self._position,
            )

    # 函数用途: 缺失视为空；其他读错只重试本目录。
    @staticmethod
    def _open_scan(directory: Path):
        try:
            return os.scandir(directory)
        except FileNotFoundError:
            return None

    # 函数用途: 关闭当前目录的迭代器并转到下一个目录，立即落盘游标。
    def _finish_directory(self) -> None:
        self._close_entries()
        self._dir_index += 1
        self._position = self._skip = 0
        self._persist_cursor()

    # 函数用途: 关闭仍打开的目录迭代器。
    def _close_entries(self) -> None:
        entries, self._entries = self._entries, None
        if entries is not None:
            try:
                entries.close()
            except OSError:
                pass

    # LLM: 写失败只记日志，内存游标照常推进；已读条数含尚未跳完的部分，中途停也不会把已扫过的条目算成没扫。
    # 函数用途: 原子写入清扫游标。
    def _persist_cursor(self) -> None:
        self._persisted_at = time.monotonic()
        if self._expedited:
            # 单目录重试无独立落盘游标，重启后按常规轮次复查。
            return
        try:
            write_json_file_atomic(self._state_path, {
                "schema_version": "gateway_lock_sidecar_sweep_cursor.v1",
                "dirs": list(self._dirs),
                "dir_index": self._dir_index,
                "position": self._position + self._skip,
                "earliest_eligible_at": self._earliest_eligible_at,
                "next_pass_at": self._next_pass_at,
                "updated_at": time.time(),
            })
        except Exception as exc:  # noqa: BLE001 游标只是进度提示，写失败不能打断清扫
            logging.getLogger(__name__).warning("GATEWAY_LOCK_SIDECAR_CURSOR_WRITE_FAILED error=%s", type(exc).__name__)

    # LLM: 登记目录变了、字段类型不对或读失败都从头开一轮；下一轮时刻只在是有限数时沿用。
    # 函数用途: 载入上次落盘的清扫游标。
    def _load_cursor(self) -> None:
        self._loaded = True
        try:
            report = read_json_file_report(self._state_path, context="gateway.lock_sidecar_sweep.cursor")
            state = report.payload if report.load_error is None else {}
        except Exception as exc:  # noqa: BLE001 坏游标按无游标处理，清扫照常从头开始
            logging.getLogger(__name__).warning("GATEWAY_LOCK_SIDECAR_CURSOR_READ_FAILED error=%s", type(exc).__name__)
            state = {}
        state = state if isinstance(state, dict) else {}
        self._next_pass_at = self._finite(state.get("next_pass_at")) or 0.0
        dirs = tuple(str(directory) for directory in gateway_lock_sidecar_dirs(self.paths))
        dir_index, position = state.get("dir_index"), state.get("position")
        if (state.get("dirs") == list(dirs) and type(dir_index) is int and 0 <= dir_index < len(dirs)
                and type(position) is int and position >= 0):
            self._dirs, self._dir_index, self._position, self._skip = dirs, dir_index, 0, position
            self._earliest_eligible_at = self._finite(state.get("earliest_eligible_at"))

    # 函数用途: 把游标里的时刻字段转成有限浮点数，不合法返回 None。
    @staticmethod
    def _finite(value) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        number = float(value)
        return number if math.isfinite(number) else None

    # 函数用途: 清扫线程退出时关闭目录迭代器并在后台提交门内落盘游标，下次启动从这里续扫。
    def close(self) -> None:
        self._close_entries()
        if not self._loaded:
            return
        try:
            _commit_gateway_background(self._control, self._persist_cursor, owner="local/main",
                                       watermark=_LOCK_SIDECAR_CLEANUP_SITE.context)
        except Exception as exc:  # noqa: BLE001 退出路径只记日志（含提交被拒），不抛出守护线程
            logging.getLogger(__name__).info("GATEWAY_LOCK_SIDECAR_CURSOR_CLOSE_SKIPPED error=%s", type(exc).__name__)


class _GatewayHistoryWaitSweep:
    """独立维护片只复查持久等待的依赖；证明满足后由原请求事务重新发布。"""

    def __init__(self, on_ready=None):
        self._after = ""
        self._next_at = 0.0
        self.more_signals = False
        self._on_ready = on_ready

    def _recheck(self, paths, agent, path, payload):
        from ..agent.gateway_parts.recovery import rearm_history_preparation
        from ..agent.gateway_parts.request_context import waiting_history_preparation_proof

        if payload.get("id") != path.stem or payload.get("cancel_requested"):
            return
        proof = waiting_history_preparation_proof(paths, payload, agent=agent, pending_path=path)
        if proof.get("status") in {"ready", "failed"}:
            published = rearm_history_preparation(paths, path, episode_id=proof.get("episode_id"), proof=proof)
            if published and proof["status"] == "ready" and self._on_ready is not None:
                self._on_ready(path, payload)
            return published

    def step(self, paths, agent):
        if agent is None:
            return
        from ..agent.gateway_parts.io import read_json_snapshot
        from ..agent.gateway_parts.request_context import (
            HISTORY_WAIT_SIGNAL_PAGE,
            history_wait_signals_pending,
            take_history_wait_signal,
        )
        from ..agent.gateway_parts.request_ready_index import waiting_history_page

        # 完成提示不等冷启动对账周期。每条先复读原件，再走相同 owner / 修订核验和等待代次 CAS。
        budget_end = time.monotonic() + 0.05
        retry = []
        for _ in range(HISTORY_WAIT_SIGNAL_PAGE):
            signal = take_history_wait_signal(paths.inbox)
            if signal is None:
                break
            path, retried = signal
            snapshot = read_json_snapshot(path, trusted_root=paths.root, context="gateway.history_preparation.wake")
            busy = snapshot.lock_busy or snapshot.transient
            if not busy and not snapshot.load_error:
                busy = self._recheck(paths, agent, path, snapshot.payload) is False
            if busy and not retried:
                retry.append(path)
            if time.monotonic() >= budget_end:
                break
        self.more_signals = history_wait_signals_pending(paths.inbox, retry=retry)
        if time.monotonic() < self._next_at:
            return
        candidates, next_page = waiting_history_page(paths.inbox, after=self._after)
        for index, (path, payload) in enumerate(candidates):
            if index and time.monotonic() >= budget_end:
                next_page = self._after
                break
            # 推进已观察的候选，即使单个请求的规范证明读取失败，下一轮仍可轮转。
            self._after = path.name
            self._recheck(paths, agent, path, payload)
        self._after = next_page
        self._next_at = time.monotonic() + (0.5 if self._after else random.uniform(3.0, 5.0))

    # 提示由修复车道主动唤醒，空载等待仍不能越过冷启动对账时刻。
    # 函数用途: 返回下次复查距今还有几秒（已到点返回 0）。
    def due_seconds(self) -> float:
        return max(0.0, self._next_at - time.monotonic())


class _CandidateIndexRepairs:
    """在已有历史车道公平跑一片。只有索引末写消费本代 owner 的原提交门。"""

    def __init__(self, home, config, control):
        self.home, self.config, self.control = home, config, control
        self.backoff = LoopErrorBackoff()
        self.retry_at = 0.0

    def step(self, stop_event=None):
        from ..agent.user_space.owner_maintenance import advance_requested_candidate_index

        remaining = self.retry_at - time.monotonic()
        if remaining > 0:
            return remaining

        def commit(owner_id, operation):
            if stop_event is not None and stop_event.is_set():
                raise BackgroundCommitRefused(owner_id, _CANDIDATE_REPAIR_SITE.context)
            return commit_transition_gate(operation, owner=owner_id, watermark=_CANDIDATE_REPAIR_SITE.context)

        def report_corruption(error):
            cause = error.__cause__ or error
            diagnostic = DataCorruptionError(str(error))
            diagnostic.__cause__ = error
            diagnostic._gateway_segment_detail = {
                'error_code': 'CANDIDATE_INDEX_MAINTENANCE_FAILED', 'error_type': type(error).__name__,
                'cause_type': type(cause).__name__,
                'side_effects': 'projection_only',
                'next_action': '核查并修复候选正文或私有索引，然后重新读取候选列表以触发补建。',
            }
            if isinstance(cause, json.JSONDecodeError):
                diagnostic._gateway_segment_detail.update(line=cause.lineno, column=cause.colno)
            _note_loop_tick_error(_CANDIDATE_REPAIR_SITE, diagnostic, self.backoff)

        def advance():
            return advance_requested_candidate_index(self.home, self.config, commit, on_corrupt=report_corruption)

        try:
            if stop_event is not None and stop_event.is_set():
                raise BackgroundCommitRefused('local/main', _CANDIDATE_REPAIR_SITE.context)
            pending = _commit_gateway_background(
                self.control, advance, owner='local/main', watermark=_CANDIDATE_REPAIR_SITE.context,
            )
        except BackgroundCommitRefused:
            raise
        except Exception as exc:
            _note_loop_tick_error(_CANDIDATE_REPAIR_SITE, exc, self.backoff)
            delay = max(_LOCK_SIDECAR_SLICE_PAUSE_SECONDS, self.backoff.delay())
            self.retry_at = time.monotonic() + delay
            return delay
        self.backoff.record_success()
        return _LOCK_SIDECAR_SLICE_PAUSE_SECONDS if pending else None


def _dispatcher_candidate_home(dispatcher):
    home = getattr(getattr(dispatcher, 'bootstrap_agent', None), 'home_paths', None)
    return home if getattr(home, 'root', None) is not None else None


class _GatewayViewMaintenance:
    """在既有后台车道按基础、活跃与磁盘 owner 轮转，只推进一组有界投影片。"""

    # LLM: S4-5c：owner 轮转的空载退避状态只在本线程读写；读视图维护与锁清扫仍按 0.5 s 节拍，不受影响。
    # 函数用途: 绑定 Gateway 上下文与目录，建空的轮转与空载证明状态。
    def __init__(self, context, paths):
        self.paths = paths
        self.agent = getattr(context, "agent", None)
        self.home = getattr(self.agent, "home_paths", None)
        self.config = getattr(self.agent, "config", None)
        self.control = getattr(context, "background_shutdown", None)
        self.ready = getattr(context, "cold_start_ready_event", None)
        self._next_tick = time.monotonic() + random.uniform(0.0, _LOCK_SIDECAR_SLICE_PAUSE_SECONDS)
        self._turn = 0
        self._discovered = deque()
        self._cursor = None
        # S4-5c：owner 轮转的下次可跑时刻、空载退避档位、连续证明无事的轮转步数与轮转长度估计。
        self._owner_next = 0.0
        self._owner_idle = IdleBackoff()
        self._settled_ticks = 0
        self._active_cycle = 0
        self._discovered_cycle: int | None = None
        self._discovered_seen = 0
        # 只缓存身份，不保留连接或授权。人员目录变动时再走原有的分页发现。
        self._cold_order: list[OwnerIdentity] = []
        self._cold_stamp = None
        self._cold_position: int | None = None
        self._cold_wal = False
        self._missing_roots: OrderedDict[OwnerIdentity, Path] = OrderedDict()
        self._view_marks: OrderedDict[Path, tuple] = OrderedDict()
        # 写穿的名单不必接收入站提示。另有放稳的主库和日志指纹时，连冷访也不必开库。
        self._kept_lists: OrderedDict[OwnerIdentity, tuple | None] = OrderedDict()
        self._owner_retry: OrderedDict[OwnerIdentity, float] = OrderedDict()
        self._retry_first = True
        self._failed_roots = deque(maxlen=_GATEWAY_VIEW_MARKS_MAX_COUNT)
        self._failure_turn = True
        self._base_due = True
        self._base_identity = None
        if self.home is not None and getattr(self.home, "owner_home_dir", None) is not None:
            try:
                self._base_identity = owner_identity_from_owner_id(
                    self.home.owner_home_dir.relative_to(self.home.owners_dir).as_posix())
            except (AttributeError, ValueError):
                pass
        self._owner_wake = threading.Event()

    # LLM: S4-5c：只登记本进程定位投影发布失败的唤醒（成功发布是写穿的，不需要维护）；注销函数可重复调用。
    # 函数用途: 登记 owner 轮转的唤醒钩子，返回注销函数。
    def register_wakers(self):
        from ..agent.conversation.session_list_index import register_list_publish_failure_waker

        return register_list_publish_failure_waker(self._owner_wake.set, failed_roots=self._failed_roots)

    def _failed_owner(self):
        # 仅将本宿主规范前缀转为身份。下游按身份重新解析和准入，不使用写者传来的目录访问数据。
        if not self._failed_roots:
            return None
        root = self._failed_roots.popleft()
        try:
            parts = root.relative_to(self.home.owners_dir).parts
            count = 2 if parts[0] == "local" else 4
            return owner_identity_from_owner_id("/".join(parts[:count]))
        except (AttributeError, IndexError, ValueError):
            return None

    def _take_hint(self):
        # 活跃与到期重试轮流取首项，既不遍历登记表也不让热点阻塞修复。
        retry_due = self._owner_retry and next(iter(self._owner_retry.values())) <= time.monotonic()
        if not retry_due or not self._retry_first:
            registry = shared_active_owner_registry(self.agent)
            identity = registry.take_view_activity()
            while identity is not None and identity in self._kept_lists:
                identity = registry.take_view_activity()
            if identity is not None:
                self._retry_first = True
                return identity
        if retry_due:
            self._retry_first = False
            return self._owner_retry.popitem(last=False)[0]
        return None

    def _visit(self, identity, stop_event):
        self._owner_retry.pop(identity, None)
        settled = False
        try:
            settled = self._refresh_owner(identity, stop_event)
            return settled
        finally:
            # 首访虽不能算无事，已从同一代库核实完成的名单也没有待续的页。
            if not settled and self._kept_lists.get(identity) is None and not stop_event.is_set():
                self._owner_retry[identity] = time.monotonic() + _LOCK_SIDECAR_SLICE_PAUSE_SECONDS
                if len(self._owner_retry) > _GATEWAY_VIEW_MARKS_MAX_COUNT:
                    self._owner_retry.popitem(last=False)

    # 函数用途: 按 0.5 s 节拍推进读视图维护，并在到期时推进一步 owner 轮转。
    def tick(self, stop_event):
        if stop_event.is_set() or (self.ready is not None and not self.ready.is_set()):
            return
        now = time.monotonic()
        if now < self._next_tick:
            return
        self._next_tick = now + _LOCK_SIDECAR_SLICE_PAUSE_SECONDS
        from ..agent.gateway_parts.read_views import maintain_gateway_read_views

        try:
            _commit_gateway_background(
                self.control, lambda: maintain_gateway_read_views(self.paths),
                owner="local/main", watermark="gateway_read_views",
            )
        except BackgroundCommitRefused:
            return
        except Exception as exc:
            _print_gateway_loop_error("gateway_read_views.refresh", "gateway", exc)
        if stop_event.is_set():
            return
        if self.home is None:
            return
        woke = self._owner_wake.is_set()
        if woke:
            self._owner_wake.clear()
            self._owner_pause(False)
        if self._failure_turn and self._failed_roots:
            identity = self._failed_owner()
            if identity is not None:
                self._failure_turn = False
                self._owner_pause(False)
                self._kept_lists.pop(identity, None)
                self._visit(identity, stop_event)
                self._owner_next = now + _LOCK_SIDECAR_SLICE_PAUSE_SECONDS
                return
        self._failure_turn = True
        if not woke and now < self._owner_next:
            # 整轮退避只限冷盘审计；失败、未完成与入站提示不必等待下一轮。
            identity = self._take_hint()
            if identity is not None and not self._visit(identity, stop_event):
                self._owner_pause(False)
                self._owner_next = now + _LOCK_SIDECAR_SLICE_PAUSE_SECONDS
            return
        try:
            settled = self._tick_owner(stop_event)
        except Exception as exc:
            settled = False
            _print_gateway_loop_error("gateway_read_views.tick", "owner", exc)
        pause = self._owner_pause(settled is True)
        if self._cold_position is None and self._owner_idle.idle_streak:
            # 已证明整轮无事，后续外部变更复查每五秒至多一步；同进程发布失败仍立即唤醒。
            pause = max(5.0, pause)
        self._owner_next = time.monotonic() + pause

    # LLM: S4-5c：空载按整轮证明——连续证明无事的步数达到一整轮（3 × max(活跃轮长, 磁盘发现轮长)，磁盘发现至少绕回过一次）
    #   才停顿一次；停顿按 IdleBackoff 从 0.5 s 倍增到 30 s 封顶，停顿后逐步复查节拍另由 tick 限流。任何一步没证明（有活、失败、
    #   提交被拒、首访）都清零证明与退避档位，回到基础节拍。
    # 函数用途: 记一步 owner 轮转的证明结果，返回下一步之前额外停顿的秒数（0 表示下一拍照常）。
    def _owner_pause(self, settled: bool) -> float:
        if not settled:
            self._settled_ticks = 0
            self._owner_idle.reset()
            return 0.0
        self._settled_ticks += 1
        rotation = 3 * max(1, self._active_cycle, self._discovered_cycle or 0)
        if self._cold_position is not None:
            rotation = len(self._cold_order)
            if self._cold_position != rotation:
                return 0.0
        if self._discovered_cycle is None or self._settled_ticks < rotation:
            return 0.0
        self._settled_ticks = 0
        cadence = _LOCK_SIDECAR_SLICE_PAUSE_SECONDS
        if self._cold_position is None:
            return self._owner_idle.next_wait(LaneIdle(cadence))
        # 原来每人三拍。主库、写前日志各用一轮，各留半拍余量给整轮退避。
        return self._owner_idle.next_wait(LaneIdle(cadence, due_seconds=max(5.0, rotation * cadence / 2)))

    # 函数用途: 一轮看主库，下一轮看写前日志。两轮之间只核对共用人员目录，不逐户重走路径。
    def _next_cold_owner(self):
        if self._cold_position == len(self._cold_order):
            if self._cold_stamp != owner_home_list_stamp(self.home.owners_dir, starting=False):
                self._cold_position = self._discovered_cycle = None
                self._cold_order.clear()
                self._base_due = True
                self._owner_pause(False)
                return None
            self._cold_position = 0
            self._cold_wal = not self._cold_wal
        identity = self._cold_order[self._cold_position]
        self._cold_position += 1
        return identity

    # 函数用途: 第一页之前记下人员目录，避免把枚举中途才出现的目录戳当作起点。
    def _begin_owner_list(self):
        self._cold_stamp = owner_home_list_stamp(self.home.owners_dir, starting=True)
        self._cold_order.clear()
        if getattr(self.agent, "conversation_store", None) is not None:
            if self._base_identity is None:
                self._cold_stamp = None
            else:
                self._cold_order.append(self._base_identity)

    # 函数用途: 只在原分页从头走到底、覆盖完整且没有超容量时复用这一轮。
    def _remember_page(self, page):
        if self._cold_stamp is None:
            return
        if page.incomplete or len(self._cold_order) + len(page.targets) > _GATEWAY_VIEW_MARKS_MAX_COUNT:
            self._cold_stamp = None
            self._cold_order.clear()
            return
        self._cold_order.extend(target.identity for target in page.targets if target.identity != self._base_identity
                                or getattr(self.agent, "conversation_store", None) is None)

    # LLM: 一次只取一个活跃提示，磁盘发现绕回时记录整轮长度。无对象才可空转，未完的准备页不能作证。
    # 函数用途: 按基础、活跃、磁盘三路轮转推进一步 owner 读视图维护，返回本步是否无事。
    def _tick_owner(self, stop_event) -> bool:
        turn = self._turn
        self._turn = (turn + 1) % 3
        if self._cold_position is not None:
            if turn == 1:
                hint = self._take_hint()
                if hint is not None:
                    return self._visit(hint, stop_event)
            identity = self._next_cold_owner()
            if identity is not None:
                return self._visit(identity, stop_event)
        if turn == 0:
            # 基础库和发现库同样每轮冷访一次，未完成则走相同重试车道。
            if self._base_due:
                self._base_due = False
                store = getattr(self.agent, "conversation_store", None)
                if store is not None:
                    if self._base_identity is not None:
                        return self._visit(self._base_identity, stop_event)
                    return self._refresh_store(store, self.home.owner_id, stop_event)
            return True
        if turn == 1:
            identity = self._take_hint()
            self._active_cycle = int(identity is not None)
        else:
            if not self._discovered:
                if self._cursor is None:
                    self._begin_owner_list()
                page = discover_owner_home_page(
                    self.home.owners_dir, limit=_OWNER_MAINTENANCE_PAGE_OWNERS_COUNT, after_cursor=self._cursor,
                )
                self._remember_page(page)
                self._cursor = page.next_cursor
                self._discovered.extend(target.identity for target in page.targets)
                self._discovered_seen += len(page.targets)
                if page.next_cursor is None:
                    self._base_due = True
                    self._discovered_cycle, self._discovered_seen = self._discovered_seen, 0
                elif not page.targets:
                    return False
            identity = self._discovered.popleft() if self._discovered else None
            if (not self._discovered and self._cursor is None and self._cold_order
                    and self._cold_stamp is not None
                    and self._cold_stamp == owner_home_list_stamp(self.home.owners_dir, starting=False)):
                self._cold_position = 0
                self._cold_wal = False
                self._settled_ticks = 0
            if identity == self._base_identity and getattr(self.agent, "conversation_store", None) is not None:
                return True
        if identity is not None:
            return self._visit(identity, stop_event)
        return True

    # LLM: S4-5c：会话库根不是本 owner 下的真实目录时原本就不维护，算无事；解析、准入或刷新抛错算有活（不是空载）。
    # 函数用途: 解析一个 owner 的会话库并推进其读视图片，返回本步是否证明无事。
    def _refresh_owner(self, identity, stop_event) -> bool:
        from ..agent.gateway_parts.owner_conversation_store import (
            owner_conversation_store_from_config,
        )
        from ..agent.user_space.managed_owner_generation import require_managed_owner_generation

        try:
            require_managed_owner_generation("request_admission")
            base_store = getattr(self.agent, "conversation_store", None)
            proof = self._kept_lists.pop(identity, None)
            if proof is not None and not stop_event.is_set():
                root, database, version = proof
                same_store = identity != self._base_identity or base_store is None or base_store.storage.root == root
                if same_store and root in self._view_marks and self._list_version_matches(database, version):
                    self._kept_lists[identity] = proof
                    self._view_marks.move_to_end(root)
                    return True
            if identity == self._base_identity and base_store is not None:
                return self._refresh_store(base_store, self.home.owner_id, stop_event, identity=identity)
            missing = self._missing_roots.get(identity)
            if missing is not None and self._cold_position is not None:
                try:
                    missing.lstat()
                except FileNotFoundError:  # absent: 此户还没有会话目录，出现时仍经原入口核对
                    return True
                self._missing_roots.pop(identity)
            owner = resolve_owner_home_location(self.home.root, identity)
            # 冷读入口以 owner home 为固定工作区；不使用基础 owner 的路径覆盖。
            store = owner_conversation_store_from_config(None, owner)
            root = store.storage.root
            try:
                directory = root.lstat()
            except FileNotFoundError:  # absent: 空户只记缺失的会话目录，不占用已写穿名单的席位
                if root.is_relative_to(owner.owner_home_dir):
                    self._missing_roots[identity] = root
                    if len(self._missing_roots) > _GATEWAY_VIEW_MARKS_MAX_COUNT:
                        self._missing_roots.popitem(last=False)
                return True
            self._missing_roots.pop(identity, None)
            if stat_mode.S_ISDIR(directory.st_mode) and real_path(root) == root and root.is_relative_to(owner.owner_home_dir):
                return self._refresh_store(store, identity.owner_id, stop_event, identity=identity)
            return True
        except Exception as exc:
            _print_gateway_loop_error("gateway_read_views.owner", identity.owner_id, exc)
            return False

    # 函数用途: 发现期间两份文件都查，名单齐全后每轮只查一份，空日志出现和消失不算写入。
    def _list_version_matches(self, database, version):
        if self._cold_position is None:
            return _runtime_file_version(database) == version
        return _runtime_file_stamp(database, wal=self._cold_wal) == version[int(self._cold_wal)]

    # 函数用途: 从原名单的持久完成标记核实冷库。旧名单、未收完的删除标记和缺页仍交给原维护片。
    @staticmethod
    def _finished_view(store, owner_root):
        from ..agent.user_space import kept_files

        target = kept_files.resolve_kept_dir_ref(store.storage.session_tasks_dir)
        if target is None or target.root != owner_root or target.family.scope != "user":
            return NotImplemented
        with kept_files.readonly_snapshot(owner_root) as conn:
            if conn is None:
                return NotImplemented
            try:
                # 只核对该名单对应的正文类，别的类即使计数损坏也不影响此页。
                row = conn.execute("SELECT enabled,changes FROM kept_families WHERE family=?",
                                   (target.family.name,)).fetchone()
                if row is None or row[0] == 0:
                    return NotImplemented
                if row[0] != 1 or type(row[1]) is not int or row[1] < 0:
                    raise ValueError(f"名单状态损坏 root={owner_root} family={target.family.name} "
                                     f"enabled={row[0]!r} changes={row[1]!r}，请修复该类的启用标记和非负整数计数")
                index = store.session_tasks._list_index()
                # 维护先于第一条任务时可以已有完整空页，但还没有写者安装的名单标记。
                if index._has_older_list():
                    return NotImplemented
                finished = index._rt_finished_page()
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode != sqlite3.SQLITE_ERROR:
                    raise
                # 正文已入库不代表名单的表、列也齐全。记录诊断后让正常维护片核实和安装，忙锁仍然让步。
                _print_gateway_loop_error("gateway_read_views.owner_probe", str(owner_root), exc)
                return NotImplemented
            if finished is None:
                return NotImplemented
            # 退出只读快照后仍由 active_dir 接管回退期间写入的旧件。让它复用本次已见的启用标记。
            if kept_files.open_transaction(kept_files.db_path_for_root(owner_root, "user")) is None:
                kept_files._mark_family_cached(owner_root, target.family)
            return finished

    # LLM: S4-5c：空载证明 = 本步实际跑过的每一片都返回 coverage=complete 的结果，且 (coverage, generation,
    #   publication_position) 与上次访问同一 owner 时相同、没被要求停止。片失败、提交被拒、忙锁（原本就被吞掉）记 None，
    #   一律算有活；首访没有上次标记也算有活。只读结果，不改刷新片本身。
    # 函数用途: 推进会话库当前登记的读视图片，返回本步是否证明该 owner 无事可做。
    def _refresh_store(self, store, owner, stop_event, *, identity=None) -> bool:
        import sqlite3

        from ..agent.gateway_parts.owner_conversation_store import refresh_owner_conversation_views
        from ..agent.user_space import kept_files

        results: list[object] = []

        def run_slice(operation):
            try:
                results.append(_commit_gateway_background(
                    self.control, operation, owner=owner, watermark="gateway_owner_read_view",
                ))
                return
            except (BackgroundCommitRefused, BlockingIOError):
                pass
            except sqlite3.OperationalError as exc:
                if (getattr(exc, "sqlite_errorcode", 0) & 255) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    _print_gateway_loop_error("gateway_read_views.owner_index", owner, exc)
            except Exception as exc:
                _print_gateway_loop_error("gateway_read_views.owner_index", owner, exc)
            results.append(None)

        proof = None
        if identity is not None and not stop_event.is_set():
            target = kept_files.resolve_kept_dir_ref(store.storage.session_tasks_dir)
            if target is not None:
                database = kept_files.db_path_for_root(target.root, "user")
                version = _runtime_file_version(database)
                if version[0] is not None:
                    stable = _runtime_version_settled(version)
                    run_slice(lambda: self._finished_view(store, target.root))
                    if results == [NotImplemented]:
                        results.clear()
                    elif stable:
                        proof = store.storage.root, database, version
        if not results:
            refresh_owner_conversation_views(store, config=self.config, run_slice=run_slice,
                                             stop_requested=stop_event.is_set)
        marks = tuple((result.get("coverage"), result.get("generation"), result.get("publication_position"))
                      if isinstance(result, dict) else None for result in results)
        # 标记属于实际库根。同名 owner 仍各自取证，超容量时只淘汰最久未访问的库。
        root = store.storage.root
        previous = self._view_marks.pop(root, None)
        self._view_marks[root] = marks
        if len(self._view_marks) > _GATEWAY_VIEW_MARKS_MAX_COUNT:
            self._view_marks.popitem(last=False)
        complete = (bool(marks) and not stop_event.is_set()
                    and all(mark is not None and mark[0] == "complete" for mark in marks))
        settled = complete and previous == marks
        if identity is not None:
            # 任务和名单在同一个事务里写进库，他再说话名单也不会落后，不用每句话都来看一趟；轮转照旧会来，发布失败也照旧马上叫醒。
            self._kept_lists.pop(identity, None)
            if complete and (settled or proof is not None) and kept_files.active_dir(store.storage.session_tasks_dir) is not None:
                # 接管回退遗留的旧件可能写库。只保留读快照之前就稳定、接管以后也没动的那一代。
                if proof is not None and _runtime_file_version(database) != version:
                    return False
                self._kept_lists[identity] = proof
                if len(self._kept_lists) > _GATEWAY_VIEW_MARKS_MAX_COUNT:
                    self._kept_lists.popitem(last=False)
        return settled


# 函数用途: 清扫与读视图刷新共用原后台线程，各自失败不会中断另一维护段。
def _run_lock_sidecar_sweeper(stop_event: threading.Event, sweeper: _LockSidecarSweeper,
                             views: _GatewayViewMaintenance) -> None:
    def tick():
        views.tick(stop_event)
        if not stop_event.is_set():
            sweeper.tick()

    unregister = None
    try:
        # S4-5c：本进程定位投影发布失败时唤醒 owner 轮转；登记失败只降级为封顶复查。
        try:
            unregister = views.register_wakers()
        except Exception as exc:
            _print_gateway_loop_error("gateway_read_views.wakers", "gateway", exc)
        _run_loop_with_backoff(stop_event, tick, _LOCK_SIDECAR_CLEANUP_SITE)
    finally:
        if unregister is not None:
            unregister()
        sweeper.close()


# LLM: 清扫线程与派发线程共用同一停止事件，随网关停止退出；初始化失败只打印，不影响派发。
# 函数用途: 启动独立的锁 sidecar 增量清扫线程并返回线程对象。
def _start_lock_sidecar_sweeper(context, paths: GatewayPaths, stop_event: threading.Event) -> threading.Thread | None:
    try:
        sweeper = _LockSidecarSweeper(paths, getattr(context, "background_shutdown", None))
    except Exception as exc:
        _print_gateway_loop_error("gateway_lock_sidecar_cleanup.initialize", "lock-sidecar-cleanup", exc)
        return None
    views = _GatewayViewMaintenance(context, paths)
    return start_gateway_loop_thread("gateway-lock-sidecar-sweep", _run_lock_sidecar_sweeper, (stop_event, sweeper, views))


def _maintain_gateway_history_repairs() -> None:
    from ..agent.gateway_parts.request_context import (
        gateway_history_repairs_due,
        maintain_gateway_history_repairs,
    )

    if gateway_history_repairs_due():
        maintain_gateway_history_repairs(limit=_OWNER_MAINTENANCE_PAGE_OWNERS_COUNT)


# LLM: 60-TUI 0.1：closing 催收、控制回执退役、恢复、终态投影与输入对账原先串行跑在派发线程上，任何一段被锁、慢盘或积压
#   拖住，派发就停在那一段里。生产派发循环给每段起一个车道线程：仍走 _run_segment 的记账、退避、慢日志与后台提交门，下次到期
#   从本段实际结束时刻起算，一段卡住只拖它自己；车道运行期间派发 tick 不再执行任何维护段。跳过构造器的测试替身没有车道，
#   直接调 tick 的用例不启动车道，维护段仍在 tick 内按原顺序内联。
# 类用途: 派发者维护段的独立车道：启动后接管维护段，随派发循环停止有界回收。
class _DispatcherMaintenanceLanes:
    # LLM: S5-2a：停止事件可订阅唤醒，车道在事件中心信号上等待时停止即醒，不再每 20 ms 轮询它。
    # 函数用途: 绑定派发者；车道线程在 start 时才创建。
    def __init__(self, dispatcher: _RequestDispatcher) -> None:
        self._dispatcher = dispatcher
        self._stop = WakeableEvent()
        self._threads: tuple[threading.Thread, ...] = ()
        self._history_wake = threading.Event()
        self._ready_wake = threading.Event()
        self._recovery_wake = threading.Event()
        self._stop_proof_wake = threading.Event()
        self._netns_manager = None
        self._netns_recover_first = True
        # 同一车道的 hub、直接写提示和停止共用一位；hub 超限时直接提示仍有效。
        self._reconcile_wake = threading.Event()
        self._projection_wake = threading.Event()
        self._ready_thread: threading.Thread | None = None
        self._ready_hint_gate = threading.Lock()
        self._ready_hints: dict[str, None] = {}
        self._projection_targets: dict[str, None] = {}
        self._projection_targets_overflow = False
        self._projection_external_wake = False
        self._reconcile_targets: dict[str, None] = {}
        self._reconcile_targets_overflow = False
        self._reconcile_inbox_needed = False
        self._reconcile_external_wake = False
        self._projection_step_woken = False
        self._projection_step_audit_due = False
        self._projection_step_full_checked = False
        self._reconcile_step_woken = False
        self._reconcile_step_audit_due = False
        self._reconcile_step_full_checked = False
        # S4-5d：就绪索引车道正处在超过平常节拍的空载退避等待中（目录变化提示只在此时唤醒它，负载下节拍与原来一致）。
        self._ready_backed_off = False
        # T4-01：本步开始之后到来的目录变化提示（与 _ready_backed_off 同在 _ready_hint_gate 下读写）；步后据此不进退避。
        self._ready_inbox_hint = False
        self.running = False

    # 函数用途: 为每个维护段启动一个车道线程；任一线程起不来就撤回已起的车道并上抛，维护段留在 tick 内联执行。
    def start(self) -> None:
        dispatcher = self._dispatcher
        lanes = (
            (_CLOSING_SITE, self._stop_and_closing_step),
            (_CONTROL_RETENTION_SITE, dispatcher._retention_lane_step),
            (_RECOVERY_SITE, dispatcher._recovery_lane_step),
            (_PROJECTION_SITE, self._projection_step),
            (_RECONCILE_SITE, self._reconcile_step),
            (_HISTORY_REPAIR_SITE, dispatcher._history_repair_lane_step),
            (_READY_INDEX_SITE, self._repair_ready_slice),
        )
        if sys.platform.startswith("linux") and _dispatcher_candidate_home(dispatcher) is not None:
            try:
                self._netns_manager = default_netns_manager()
            except NetnsEgressConfigError as exc:
                _print_gateway_loop_error("gateway_netns_cleanup.initialize", "netns-cleanup", exc)
            else:
                self._netns_manager.set_gateway_maintenance(True)
                lanes += ((_NETNS_CLEANUP_SITE, self._netns_cleanup_step),)
        started: list[threading.Thread] = []
        self.running = True
        try:
            for site, step in lanes:
                thread = start_gateway_loop_thread(f"gateway-lane-{site.worker_id}", self._run, (site, step))
                started.append(thread)
                if site is _READY_INDEX_SITE:
                    self._ready_thread = thread
        except BaseException:
            self._threads = tuple(started)
            self.stop(_MAINTENANCE_LANE_JOIN_SECONDS)
            self.running = False
            raise
        self._threads = tuple(started)
        dispatcher._scan_gate.note_ready_stale = self._note_ready_stale
        dispatcher._scan_gate.note_inbox_changed = self._note_inbox_changed
        dispatcher._scan_gate.ready_reconcile_in_background = True

    # LLM: S4-5d：派发侧看到待派发目录有增删时调用；只在就绪索引车道空载退避（等待超过平常节拍）时唤醒它，平常节拍下
    #   不加步，负载下就绪索引库的写锁争用与原来一致。
    #   T4-01：派发侧记过这次扫描后不会再报同一变化，所以提示不能丢：先在小锁下记下提示、读退避标志。车道在退避中就唤醒；
    #   车道正在跑步，步后看到提示就按平常节拍再跑一步、不进退避（_ready_wait_after_step）。两边在同一把锁下，没有空隙。
    # 函数用途: 把待派发目录变化转成就绪索引车道的唤醒（退避中）或步后不退避的提示（步内）。
    def _note_inbox_changed(self) -> None:
        with self._ready_hint_gate:
            self._ready_inbox_hint = True
            backed_off = self._ready_backed_off
        if backed_off:
            self._ready_wake.set()

    # LLM: T4-01：步后计算就绪索引车道的等待。步内到来过目录变化提示且本要退避时，改按平常节拍等待并清空空载档位；
    #   之后在同一把锁下发布是否处于退避中。提示方要么在此之前记下提示（这里看到、不退避），要么在此之后（看到退避标志、
    #   直接唤醒等待），不会漏。
    # 函数用途: 返回就绪索引车道步后的等待秒数，并发布退避标志。
    def _ready_wait_after_step(self, wait: float, cadence: float, poll: float, idle: IdleBackoff) -> float:
        steady = max(poll, cadence)
        with self._ready_hint_gate:
            hinted, self._ready_inbox_hint = self._ready_inbox_hint, False
            if hinted and wait > steady:
                wait = steady
                idle.reset()
            self._ready_backed_off = wait > steady
        return wait

    def _recovery_directories(self, site):
        paths = self._dispatcher.paths
        return ((paths.terminal,) if site is _PROJECTION_SITE else
                (paths.root / "input_receipts", paths.inbox, paths.processing, paths.terminal))

    def _recovery_idle_stamp(self, site):
        """只看固定目录的身份与代次，不开库，不枚举回执、请求或 owner。"""
        try:
            stamps = tuple(_recovery_folder_stamp(path) for path in self._recovery_directories(site))
            return None if None in stamps else stamps
        except (AttributeError, TypeError, ValueError):
            return None

    def _recovery_database_stamp(self, site):
        """只在长等待前后看固定库文件族；观测失败时退回旧的复查上界。"""
        from ..agent.gateway_parts.inbox_fairness import _ledger
        from ..agent.gateway_parts.recovery_pending_index import (
            RecoveryPendingIndex,
            database_files_stamp,
        )
        from ..agent.user_space import kept_files

        paths = self._dispatcher.paths
        try:
            if (changes := kept_files.change_tokens(self._recovery_directories(site))) is not None:
                return changes  # 别的进程写进来的行，也会让这几类记录的改动计数往前走
            databases = [RecoveryPendingIndex(paths.root).path]
            if site is _RECONCILE_SITE:
                databases.append(_ledger(paths))
            markers = []
            for path in databases:
                try:
                    path.lstat()
                except FileNotFoundError:
                    markers.append(None)
                else:
                    stamp = database_files_stamp(path)
                    if stamp is None or stamp[-1]:
                        return None
                    markers.append(stamp)
            return tuple(markers)
        except Exception:
            return None  # 跨进程提示失效不能中止兜底车道。

    def _note_external_recovery_wake(self, site) -> None:
        from ..agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex

        root = getattr(getattr(self._dispatcher, "paths", None), "root", None)
        kind = "terminal" if site is _PROJECTION_SITE else "receipt"
        if root is not None:
            RecoveryPendingIndex(root).invalidate_external_directory(kind)
        with self._ready_hint_gate:
            if site is _PROJECTION_SITE:
                self._projection_external_wake = True
            else:
                self._reconcile_external_wake = True
                self._reconcile_inbox_needed = True

    def _wait_recovery_lane(self, site, wait, database, wake, before):
        now = time.monotonic()
        deadline, audit = now + wait, now + _RECOVERY_OBSERVE_SECONDS
        while not self._stop.is_set():
            if wake.wait(min(0.75, deadline - now, audit - now)):
                return True
            now = time.monotonic()
            if self._stop.is_set():
                return False
            if wait > 0.75 and (before is None or self._recovery_idle_stamp(site) != before):
                self._note_external_recovery_wake(site)
                return True
            if now >= deadline:
                return False
            if now >= audit:
                if database is None:
                    return False
                if self._recovery_database_stamp(site) != database:
                    self._note_external_recovery_wake(site)
                    return True
                audit = now + _RECOVERY_OBSERVE_SECONDS
        return False

    def _stop_and_closing_step(self):
        dispatcher = self._dispatcher
        schedule = getattr(dispatcher, '_schedule_stop_proofs', None)
        wait = schedule(self._stop_proof_wake) if schedule is not None else None
        closing = dispatcher._closing_lane_step()
        if wait is None:
            return closing
        if isinstance(closing, LaneIdle):
            return LaneIdle(closing, wait)
        return min(closing, wait)

    def _note_ready_stale(self, names: tuple[str, ...]) -> None:
        with self._ready_hint_gate:
            for name in names:
                if len(self._ready_hints) >= 128:
                    break
                self._ready_hints[name] = None
        self._ready_wake.set()

    def _projection_step(self) -> float:
        from ..agent.gateway_parts.recovery_pending_index import is_terminal_projection_publishing

        root = self._dispatcher.paths.root
        publishing_in_progress = False
        with self._ready_hint_gate:
            external_wake = self._projection_external_wake
            self._projection_external_wake = False
            overflow = self._projection_targets_overflow
            self._projection_targets_overflow = False
            if overflow:
                self._projection_targets.clear()
                targets: tuple[str, ...] = ()
                has_more = False
            else:
                ready: list[str] = []
                deferred_publishing = False
                for rid in tuple(self._projection_targets):
                    if is_terminal_projection_publishing(root, rid):
                        deferred_publishing = True
                        continue
                    if len(ready) < 16:
                        ready.append(rid)
                        self._projection_targets.pop(rid, None)
                targets = tuple(ready)
                has_more = bool(self._projection_targets)
                publishing_in_progress = deferred_publishing and not targets
        wait = self._dispatcher._projection_lane_step(
            woken=self._projection_step_woken,
            target_ids=targets,
            periodic_audit=self._projection_step_audit_due,
            has_more_targets=has_more,
            overflow=overflow,
            external_wake=external_wake,
            publishing_in_progress=publishing_in_progress,
        )
        self._projection_step_full_checked = bool(self._dispatcher.__dict__.get("_projection_last_full_checked", False))
        return wait

    def _reconcile_step(self) -> float:
        config = getattr(getattr(self._dispatcher, "bootstrap_agent", None), "config", None)
        page_limit = max(1, min(64, int(getattr(config, "retention_scan_slice_entries", AgentConfig.retention_scan_slice_entries))))
        with self._ready_hint_gate:
            external_wake = self._reconcile_external_wake
            self._reconcile_external_wake = False
            overflow = self._reconcile_targets_overflow
            self._reconcile_targets_overflow = False
            if overflow:
                self._reconcile_targets.clear()
                targets: tuple[str, ...] = ()
                has_more = False
            else:
                targets = tuple(self._reconcile_targets)[:page_limit]
                for rid in targets:
                    self._reconcile_targets.pop(rid, None)
                has_more = bool(self._reconcile_targets)
            inbox_needed = self._reconcile_inbox_needed
            self._reconcile_inbox_needed = False
        if not self._reconcile_step_woken and not inbox_needed and self._dispatcher.__dict__.get("_inbox_recheck_wait") is not None:
            inbox_needed = True
        wait = self._dispatcher._reconcile_lane_step(
            woken=self._reconcile_step_woken,
            target_ids=targets,
            inbox_needed=inbox_needed,
            periodic_audit=self._reconcile_step_audit_due,
            has_more_targets=has_more,
            overflow=overflow,
            external_wake=external_wake,
        )
        self._reconcile_step_full_checked = bool(self._dispatcher.__dict__.get("_reconcile_last_full_checked", False))
        return wait

    def _repair_ready_slice(self) -> float:
        with self._ready_hint_gate:
            names = tuple(self._ready_hints)
            self._ready_hints.clear()
        return self._dispatcher._ready_index_lane_step(names)

    def _netns_cleanup_step(self) -> float:
        home = _dispatcher_candidate_home(self._dispatcher)
        config = self._dispatcher.bootstrap_agent.config
        cfg = NetnsEgressConfig.from_agent_config(config)
        max_entries = getattr(config, "retention_scan_slice_entries", AgentConfig.retention_scan_slice_entries)
        slice_ms = getattr(config, "retention_scan_slice_ms", AgentConfig.retention_scan_slice_ms)
        interval = getattr(config, "owner_maintenance_scan_interval_seconds",
                           AgentConfig.owner_maintenance_scan_interval_seconds)
        deadline = time.monotonic() + slice_ms / 1000
        lease_dir = _resolve_lease_dir(cfg, host_root=home.root)
        # 热账恢复和死宿主接手共享预算，轮转首项避免任一类持续争用时饿死另一类。
        recover_first = self._netns_recover_first
        self._netns_recover_first = not recover_first
        if recover_first:
            recovery = self._netns_manager.recover_pending(lease_dir, max_entries=max_entries, deadline=deadline)
        self._netns_manager.retry_pending(max_entries=max_entries, deadline=deadline)
        if not recover_first:
            recovery = self._netns_manager.recover_pending(lease_dir, max_entries=max_entries, deadline=deadline)
        if recovery["more"]:
            return LaneContinue(GATEWAY_REQUEST_POLL_INTERVAL_SECONDS)
        return float(interval or AgentConfig.owner_maintenance_scan_interval_seconds)

    # LLM: 段内失败已由 _run_segment 记账并折算成本段推迟秒数；这里只兜段外代码（到期判断等）逃逸的异常与后台提交被拒，
    #   两步之间至少隔一个派发轮询间隔，绝不空转。
    #   S4-5：步返回 LaneIdle（本域证明无脏、无到期）时按本车道的空载退避倍增等待，封顶且不越过域给的下一笔到期；
    #   返回 LaneContinue（分片续扫的一轮还没扫完、也没发现新活）时按其节拍续扫且保留空载档位；
    #   返回普通秒数（有活或证明不了）、段失败、后台提交被拒、或等待被事件提前唤醒，都回到平常节拍。
    #   S4-5d：就绪索引车道另登记本进程脏行唤醒钩子（register_ready_dirty_waker），退出时注销；等待超过平常节拍时
    #   置 _ready_backed_off，让派发侧的目录变化提示只在退避中唤醒它。
    # 函数用途: 车道主体：跑一步、按返回的秒数等待，直到车道停止。
    @sqlite_lane_read_scope()
    def _run(self, site: _LoopSite, step: Callable[[], float]) -> None:
        from ..agent.gateway_parts.request_event_hub import hub_for_paths

        history = site is _HISTORY_REPAIR_SITE
        recovery = site is _RECOVERY_SITE
        unregister = None
        if history:
            from ..agent.gateway_parts.request_context import register_history_repair_waker

            with ExitStack() as hooks:
                hooks.callback(register_history_repair_waker(self._history_wake.set))
                home = _dispatcher_candidate_home(self._dispatcher)
                if home is not None:
                    from ..agent.user_space.owner_maintenance import register_candidate_repair_waker

                    hooks.callback(register_candidate_repair_waker(home.root, self._history_wake.set))
                unregister = hooks.pop_all().close
        elif recovery:
            from ..agent.gateway_parts.terminal_closeout_due import register_deferred_closeout_waker

            unregister = register_deferred_closeout_waker(self._dispatcher.paths, self._recovery_wake.set)
        elif site is _CLOSING_SITE:
            from ..agent.gateway_parts.stop_convergence import register_stop_obligation_waker

            unregister = register_stop_obligation_waker(self._dispatcher.paths, self._stop_proof_wake.set)
        elif site is _READY_INDEX_SITE and getattr(self._dispatcher.paths, "inbox", None) is not None:
            # S4-5d：本进程就绪索引留下脏行（确认失败、搬运没登记上）时立即唤醒本车道。
            from ..agent.gateway_parts.request_ready_index import register_ready_dirty_waker

            unregister = register_ready_dirty_waker(self._dispatcher.paths.inbox, self._ready_wake.set)
        topic = "terminal" if site is _PROJECTION_SITE else "input" if site is _RECONCILE_SITE else None
        wake = (self._history_wake if history else self._ready_wake if site is _READY_INDEX_SITE
                else self._stop_proof_wake if site is _CLOSING_SITE
                else self._netns_manager.cleanup_wake if site is _NETNS_CLEANUP_SITE
                else self._recovery_wake if recovery
                else self._projection_wake if site is _PROJECTION_SITE
                else self._reconcile_wake if site is _RECONCILE_SITE else None)
        if topic is not None:
            from ..agent.gateway_parts.recovery_pending_index import (
                register_recovery_change_waker,
                register_recovery_target_waker,
            )
            from ..agent.gateway_parts.request_event_hub import subscribe_request_wake

            def _note_projection_target(request_id: str) -> None:
                with self._ready_hint_gate:
                    if request_id not in self._projection_targets:
                        if len(self._projection_targets) >= 128:
                            self._projection_targets_overflow = True
                        else:
                            self._projection_targets[request_id] = None
                wake.set()

            def _note_reconcile_target(request_id: str) -> None:
                with self._ready_hint_gate:
                    if request_id not in self._reconcile_targets:
                        if len(self._reconcile_targets) >= 128:
                            self._reconcile_targets_overflow = True
                        else:
                            self._reconcile_targets[request_id] = None
                wake.set()

            def _note_reconcile_inbox() -> None:
                with self._ready_hint_gate:
                    self._reconcile_inbox_needed = True
                wake.set()

            # 写前登记携带精确 request_id 唤醒对应车道；hub 满额、关闭或未开启都不影响。
            paths = self._dispatcher.paths
            with ExitStack() as hooks:
                hooks.callback(self._stop.subscribe_wake(wake.set))
                if site is _PROJECTION_SITE:
                    hooks.callback(register_recovery_target_waker(paths.root, "terminal", _note_projection_target))
                else:
                    hooks.callback(register_recovery_target_waker(paths.root, "receipt", _note_reconcile_target))
                    hooks.callback(register_recovery_change_waker(paths.root, "terminal", wake.set))
                    hooks.callback(subscribe_request_wake(paths, "", _note_reconcile_inbox, kinds=("inbox_return",)))
                hub = hub_for_paths(paths)
                if hub is not None:
                    hooks.callback(hub.subscribe((topic,), wake_event=wake).close)
                unregister = hooks.pop_all().close
        backoff = LoopErrorBackoff()
        idle = IdleBackoff(cap_seconds=_RECOVERY_IDLE_AUDIT_SECONDS) if site is _RECONCILE_SITE else IdleBackoff()
        audit_interval = _RECOVERY_IDLE_AUDIT_SECONDS
        next_audit_at = time.monotonic() + audit_interval
        observe = woken = audit_due = baseline_checked = False
        baseline_dir = baseline_db = None
        poll = GATEWAY_REQUEST_POLL_INTERVAL_SECONDS
        try:
            while not self._stop.is_set():
                # 读前才消费旧提示。超时返回后到达的提示也须撤销旧的安静证明；步内的提示留给下一步。
                if wake is not None and (topic is None or wake.is_set()):
                    wake.clear()
                    if topic is not None:
                        woken = True
                if topic is not None:
                    current_dir = self._recovery_idle_stamp(site)
                    already_external = (
                        self._projection_external_wake if site is _PROJECTION_SITE else self._reconcile_external_wake
                    )
                    if baseline_checked and not already_external and (
                        baseline_dir is None or current_dir is None or current_dir != baseline_dir
                    ):
                        self._note_external_recovery_wake(site)
                        woken = True
                else:
                    current_dir = None
                # 记录都在库里时提示总在提交之后才来，这一步就看得到全部；没有欠账就回到原来的空档，不从头再密集看一遍。
                if woken and (current_dir is None or set(current_dir) != {_ROWS_STAMP}):
                    idle.reset()
                    if site is _PROJECTION_SITE:
                        note_woken = getattr(self._dispatcher, "_note_projection_woken", None)
                        if note_woken is not None:
                            note_woken()
                    elif site is _RECONCILE_SITE:
                        self._dispatcher.__dict__.pop("_receipt_rotation", None)
                if site is _READY_INDEX_SITE:
                    # T4-01：本步会读到此刻之前的目录变化；只有本步开始之后到来的提示才需要留到步后。
                    with self._ready_hint_gate:
                        self._ready_inbox_hint = False
                earliest = time.monotonic() + poll
                if topic is not None and time.monotonic() >= next_audit_at:
                    audit_due = True
                pre_dir = current_dir
                if site is _PROJECTION_SITE:
                    self._projection_step_woken = woken
                    self._projection_step_audit_due = audit_due
                    self._projection_step_full_checked = True
                elif site is _RECONCILE_SITE:
                    self._reconcile_step_woken = woken
                    self._reconcile_step_audit_due = audit_due
                    self._reconcile_step_full_checked = True
                try:
                    with sqlite_wakeup():
                        pre_db = (
                            self._recovery_database_stamp(site)
                            if topic is not None and (
                                baseline_db is None or observe or woken or audit_due or not baseline_checked)
                            else None
                        )
                        wait = step()
                except BackgroundCommitRefused:
                    wait = poll
                except Exception as exc:
                    _note_loop_tick_error(site, exc, backoff)
                    wait = _wait_after_loop_error(backoff, poll)
                else:
                    backoff.record_success()
                    full_checked = (
                        self._projection_step_full_checked if site is _PROJECTION_SITE else self._reconcile_step_full_checked
                    )
                    if topic is not None and full_checked:
                        next_audit_at = time.monotonic() + audit_interval
                        audit_due = False
                        baseline_checked = True
                        post_dir = self._recovery_idle_stamp(site)
                        baseline_dir = pre_dir if (pre_dir is not None and post_dir == pre_dir) else None
                        post_db = self._recovery_database_stamp(site) if pre_db is not None else None
                        baseline_db = pre_db if (pre_db is not None and post_db == pre_db) else None
                cadence = float(wait)
                if isinstance(wait, LaneIdle):
                    wait = idle.next_wait(wait)
                elif not isinstance(wait, LaneContinue):
                    idle.reset()
                wait = max(poll, float(wait))
                if site is _READY_INDEX_SITE:
                    wait = self._ready_wait_after_step(wait, cadence, poll, idle)
                deferred_ready = (
                    site is _READY_INDEX_SITE
                    and getattr(self._dispatcher, "_ready_index_waiting_on_contention", False)
                )
                if deferred_ready:
                    # 争用推迟后必须真正等完短暂退避窗口，避免 _ready_wake 立刻零毫秒唤醒再次撞锁。
                    woken = False
                    self._stop.wait(wait)
                elif topic is not None:
                    wait = min(wait, max(0.0, next_audit_at - time.monotonic()))
                    woken = self._wait_recovery_lane(site, wait, baseline_db, wake, baseline_dir)
                    observe = not woken and wait >= _RECOVERY_OBSERVE_SECONDS / 2
                    audit_due = time.monotonic() >= next_audit_at
                elif wake is not None:
                    woken = wake.wait(wait)
                else:
                    woken = self._stop.wait(wait)
                if site is _READY_INDEX_SITE:
                    self._ready_backed_off = False
                # 通知可提前于周期对账。持续通知仍须给前台留出最小片间隙。
                self._stop.wait(max(0.0, earliest - time.monotonic()))
        finally:
            if unregister is not None:
                unregister()
            if site is _NETNS_CLEANUP_SITE:
                self._netns_manager.close_recovery_cursor()

    # 函数用途: 通知全部车道停止并在总预算内等待退出；仍卡在段内的守护线程，其后续提交仍受后台关停门约束。
    def stop(self, timeout: float) -> None:
        self._stop.set()
        self._stop_proof_wake.set()
        self._history_wake.set()
        self._ready_wake.set()
        self._recovery_wake.set()
        self._reconcile_wake.set()
        self._projection_wake.set()
        if self._netns_manager is not None:
            self._netns_manager.cleanup_wake.set()
        deadline = time.monotonic() + max(0.0, float(timeout))
        for thread in self._threads:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        if self._netns_manager is not None:
            self._netns_manager.set_gateway_maintenance(False)
        if self._ready_thread is not None and not self._ready_thread.is_alive():
            scan_gate = self._dispatcher._scan_gate
            scan_gate.ready_reconcile_in_background = False
            scan_gate.note_ready_stale = None
            scan_gate.note_inbox_changed = None


# LLM: 只有真实构造器建好的派发者带车道；替身没有 maintenance_lanes 属性，维护段继续内联。车道起不来只打印，派发照常。
# 函数用途: 启动派发者的维护车道并返回车道对象，未启动时返回 None。
def _start_dispatcher_maintenance_lanes(dispatcher) -> _DispatcherMaintenanceLanes | None:
    lanes = getattr(dispatcher, "maintenance_lanes", None)
    if lanes is None:
        return None
    try:
        lanes.start()
    except Exception as exc:
        _print_gateway_loop_error("gateway_maintenance_lanes.start", "dispatcher", exc)
        return None
    return lanes


def _runnable_gateway_worker_limits(
    limits: AdmissionLimits,
    config: object | None = None,
) -> tuple[int, int]:
    """按可用 CPU、HTTP 请求并发与原准入额度派生 gw-exec 短业务片容量，空席由多个 owner 轮转借用。"""
    process_cpu_count = getattr(os, "process_cpu_count", None)
    available = process_cpu_count() if process_cpu_count is not None else None
    if available is None and hasattr(os, "sched_getaffinity"):
        try:
            available = len(os.sched_getaffinity(0))
        except OSError:
            available = None
    cpus = max(1, available or os.cpu_count() or 1)
    http_workers = 0
    if config is not None:
        raw_http = getattr(config, "gateway_http_max_request_workers", 0)
        try:
            parsed_http = int(raw_http)
        except (TypeError, ValueError):
            parsed_http = 0
        if parsed_http > 0:
            http_workers = parsed_http
    # gw-exec 执行片承载工具 I/O、SQLite 等待与模型续接，按 I/O 并发需求扩展上限，
    # 再由 DurableDaemonThreadPoolExecutor 回收空闲线程。
    target = max(2, cpus * 8, limits.user_inflight, http_workers)
    running = min(limits.global_inflight, target)
    return running, min(limits.user_inflight, running)


def _report_processing_recovery_failures(load_errors: list[dict]) -> None:
    """输出有限的恢复诊断，锁忙由原游标延后处理。"""
    error_count = 0
    rows = []
    for report in load_errors:
        if report.get("error_type") in {"BlockingIOError", "GatewayLockDeadlineExpired", "InterruptedError"}:
            continue
        error_count += 1
        if len(rows) >= 3:
            continue
        row = {
            key: redact_diagnostic_text(value[:256])
            for key in ("error_type", "error_code", "category", "reason", "effect_outcome", "next_action", "context")
            if isinstance(value := report.get(key), str) and value
        }
        if isinstance(report.get("path"), str):
            row["request_file"] = redact_diagnostic_text(Path(report["path"]).name[:96])
        rows.append(row)
    if rows:
        try:
            print("[gateway-processing-recovery] " + hot_json.dumps(
                {"error_count": error_count, "errors": rows}, ensure_ascii=False, sort_keys=True,
            ), file=sys.stderr, flush=True)
        except Exception as exc:
            loop_health.note_print_failure("gateway.recovery.processing", exc)


class _RequestDispatcher:
    """两层限流派发者:admission(request_worker.admission)→ claim → 提交执行池。

    所有执行线程复用 GatewayRunContext 的 owner 级 agent；每轮可变字段由
    ThreadLocalAgentAttribute 隔离，远程用户/群继续由 OwnerScopedAgentPool 分流。
    不再给每个执行线程重复构造 backend、工具表、记忆和 capability cache。
    stale lease 恢复扫描随派发节流跑(原 worker-0 职责收进派发者)。"""

    # LLM: 原submit Future在本实例局部保留，退休未结不能随业务线程返回丢弃；不是第二队列或审批表。
    # 以实时 owner 池预检派发，保留原 Future 直到完成核收。
    def __init__(self, context: GatewayRunContext, paths: GatewayPaths) -> None:
        self.context = context
        self.paths = paths
        self.bootstrap_agent = _gateway_agent_from_context(context)
        _attach_shared_owner_registry(self.bootstrap_agent, context)
        self.limits = AdmissionLimits.from_config(self.bootstrap_agent.config, agent=self.bootstrap_agent)
        # The request file and lease are authoritative.  If a provider/tool
        # call wedges during process shutdown, the next Gateway reclaims that
        # exact request; the old attempt cannot be allowed to hold Python open.
        idle_timeout = gateway_worker_idle_timeout(self.bootstrap_agent.config)
        from ..agent.agent_core.tool_loop.tool_wait_input import (
            ToolWaitGroup,
            watch_request_watermark,
        )
        from ..agent.gateway_parts.request_continuation import GatewayRequestContinuations
        from ..agent.gateway_parts.request_event_hub import subscribe_request_wake

        def subscribe_parked(claim, parked, wake):
            with ExitStack() as subscriptions:
                subscriptions.callback(subscribe_request_wake(paths, claim.request_id, wake, kinds=("cancel",)))
                subscriptions.callback(watch_request_watermark(claim.path, wake))
                if isinstance(parked, ToolWaitGroup):
                    subscriptions.callback(subscribe_request_wake(
                        paths, claim.request_id, parked.hint_input, kinds=("input",),
                    ))
                return subscriptions.pop_all().close

        running, owner_running = _runnable_gateway_worker_limits(self.limits, config=self.bootstrap_agent.config)
        diagnostics = getattr(context, "exec_diagnostics", None)
        watch = None
        seconds = getattr(self.bootstrap_agent.config, "gateway_exec_stall_seconds", 0.0)
        if diagnostics is not None and seconds > 0:
            from ..agent.observability.gateway_exec_stall import ExecStallWatch

            watch = ExecStallWatch(cap=running, seconds=seconds,
                                   cpu_cores=self.bootstrap_agent.config.gateway_exec_stall_cpu_cores)
        # S5-5：原写死 4，改为 max(4, 派生值)；仍不超过执行位上限。
        ready_running = min(running, derived_at_least("gateway_ready_workers", GATEWAY_READY_WORKERS_FLOOR_COUNT))
        # 执行与就绪池每个派发者只建一次，空闲工位按 idle_timeout 退役。
        self._executor = DurableDaemonThreadPoolExecutor(
            max_workers=running, thread_name_prefix="gw-exec",
            idle_timeout_seconds=idle_timeout,
        )
        # 探针检查原领取、启动模型并确认物理退出，不占业务执行位。
        self._ready_executor = DurableDaemonThreadPoolExecutor(
            max_workers=ready_running, thread_name_prefix="gw-ready",
            idle_timeout_seconds=idle_timeout,
        )
        self._continuations = GatewayRequestContinuations(
            self._executor, max_running=running, max_owner_running=owner_running,
            ready_executor=self._ready_executor, max_ready_running=ready_running,
            subscribe_parked=subscribe_parked, exec_stall_watch=watch,
        )
        if diagnostics is not None:
            from ..agent.observability.health_metrics import register_health_provider

            diagnostics.watch = watch
            register_health_provider("execution", "gw_exec_stall", diagnostics.public_status)
            register_health_provider(
                "execution",
                "gw_exec_pool",
                lambda max_workers=running, owner_max_workers=owner_running, ready_max_workers=ready_running, idle_seconds=idle_timeout: {
                    "max_workers": max_workers,
                    "owner_max_workers": owner_max_workers,
                    "ready_max_workers": ready_max_workers,
                    "idle_retire_seconds": idle_seconds,
                },
            )
        self._request_futures = {}
        self._future_gate = threading.Lock()
        config = getattr(self.bootstrap_agent, "config", None)
        self._scan_gate = GatewayInboxScanGate(
            aged_after_seconds=getattr(
                config, "gateway_pending_claim_aged_after_seconds", AgentConfig.gateway_pending_claim_aged_after_seconds,
            ),
            aged_lock_timeout_ms=getattr(
                config, "gateway_pending_claim_aged_lock_timeout_ms", AgentConfig.gateway_pending_claim_aged_lock_timeout_ms,
            ),
        )
        from ..agent.gateway_parts.queue_service import ensure_gateway_folders
        ensure_gateway_folders(paths)
        self._scan_gate.note_folders_ensured()
        self._scan_gate.claims = GatewayClaimContinuations(
            self._executor, running, self._future_gate, self._continuations.running_bodies,
            self._scan_gate._fairness, ready_executor=self._ready_executor, exec_stall_watch=watch,
            window=ready_running, poll_seconds=GATEWAY_REQUEST_POLL_INTERVAL_SECONDS,
        )
        self._recover_throttle = _RecoverThrottle(self.bootstrap_agent)
        self._startup_processing_recovery = getattr(context, "startup_recovery", None)
        startup = self._startup_processing_recovery
        self._processing_recovery_scan = startup.scan if startup is not None else ProcessingRecoveryScan()
        self._history_wait = _GatewayHistoryWaitSweep(self._scan_gate.claims.note_history_ready)
        self._next_input_reconcile_at = 0.0
        self._next_terminal_projection_at = 0.0
        # 启动后的第一次终态投影与输入对账扫描均走全量（崩溃恢复保证）；之后按目录时间戳与内存态节流。
        self._terminal_projection_startup = True
        self._input_reconcile_startup = True
        # 派发段失败与逃逸异常共用一份循环退避；三个后台修复段各自一份，失败只推迟自己的下次到期，绝不拖慢派发轮询
        #（tick 的约定：Historical projection and reconciliation scans must never sit in front of an interactive request）。
        self.backoff = LoopErrorBackoff()
        self.tick_failed = False
        self._recovery_backoff = LoopErrorBackoff()
        self._closing_backoff = LoopErrorBackoff()
        self._projection_backoff = LoopErrorBackoff()
        self._reconcile_backoff = LoopErrorBackoff()
        self._redispatched = 0
        self._tick_inbox_stamp: int | None = None
        # 维护车道只在生产派发循环里启动（_gateway_request_loop）；未启动时维护段照旧在 tick 内联执行。
        self.maintenance_lanes = _DispatcherMaintenanceLanes(self)

    # 函数用途: 复用扫描门的目录 mtime_ns 读取逻辑作为收件箱变化标记；缺少 inbox 目录字段时返回 None。
    def _current_inbox_stamp(self) -> int | None:
        inbox = getattr(getattr(self, "paths", None), "inbox", None)
        return None if inbox is None else GatewayInboxScanGate._inbox_mtime_ns(inbox)

    # 函数用途: 比较当前收件箱目录 mtime_ns 与本拍入口快照，供输入对账判断何时让出线程。
    def _inbox_changed_since_tick_start(self) -> bool:
        inbox = getattr(getattr(self, "paths", None), "inbox", None)
        if inbox is None:
            return False
        return GatewayInboxScanGate._inbox_mtime_ns(inbox) != getattr(self, "_tick_inbox_stamp", None)

    # 函数用途: 维护段之间先给新到的交互请求一次派发机会；收件箱未变时只是一次 stat，不重复扫描。
    def _redispatch_if_inbox_changed(self) -> int:
        if getattr(self, "tick_failed", False) or restart_draining():
            return 0
        scan_gate = getattr(self, "_scan_gate", None)
        try:
            claimed = self._commit_background_segment(
                lambda: dispatch_pending_requests(
                    self.paths, self.limits, self._submit, scan_gate=scan_gate,
                ), watermark="redispatch",
            )
        except BackgroundCommitRefused:
            return 0
        except Exception as exc:
            self.tick_failed = True
            _note_loop_tick_error(_DISPATCH_SEGMENT_SITE, exc, self.backoff)
            _note_dispatch_progress(scan_gate, completed=False)
            return 0
        _note_dispatch_progress(scan_gate, completed=True)
        if scan_gate is not None:
            self._tick_inbox_stamp = scan_gate._last_mtime_ns
        self._redispatched = getattr(self, "_redispatched", 0) + claimed
        return claimed


    # 恢复、终态投影、输入回执调和及孤儿锁清扫进入前调用note_dispatch_tick_progress刷新单调进展。改动须同步 test_gateway_safe_restart.py。
    # 函数用途: 派发一轮待处理请求并执行节流的恢复/投影/调和扫描，返回本轮派发数量。
    def tick(self) -> int:
        # New work gets the first bounded slice. Historical projection and
        # reconciliation scans must never sit in front of an interactive request.
        self._collect_request_futures()
        self.tick_failed = False
        self._redispatched = 0
        self._tick_inbox_stamp = self._current_inbox_stamp()
        dispatched = 0
        try:
            hold_reason = RESTART_DRAIN_HOLD_REASON if restart_draining() else ""
            dispatched = dispatch_pending_requests(
                self.paths,
                self.limits,
                self._submit,
                scan_gate=self._scan_gate,
                hold_reason=hold_reason,
            )
            if not hold_reason:
                self._tick_inbox_stamp = self._scan_gate._last_mtime_ns
        except Exception as exc:
            # 只有派发段自己失败才让外层守卫退避（没请求可派时）；账本记在 loop "dispatcher" 下，打印按循环退避限流。
            self.tick_failed = True
            _note_loop_tick_error(_DISPATCH_SEGMENT_SITE, exc, self.backoff)
        _note_dispatch_progress(self._scan_gate, completed=not self.tick_failed)
        try:
            self._run_maintenance_segments()
        except BackgroundCommitRefused:
            # 接班者继续原来源；已拒绝的段不推进本轮到期记录。
            pass
        return dispatched + self._redispatched

    def _commit_background_segment(self, operation, *, watermark):
        control = getattr(getattr(self, "context", None), "background_shutdown", None)
        return _commit_gateway_background(control, operation, owner="local/main", watermark=watermark)

    def _run_maintenance_segments(self):
        # 维护车道运行中：维护段由各自车道执行，派发 tick 不再内联任何维护段。
        lanes = self.__dict__.get("maintenance_lanes")
        if lanes is not None and lanes.running:
            return
        # Recovery and projections are independent durability domains. One
        # damaged receipt must not starve normal jobs or another repair domain.
        # _CLOSING_SITE 紧跟首轮派发且受 50ms 有界控制，段间重派发放在后续各维护段进入前，避免无段间隙时双扫。
        self._note_segment_progress()
        closing_backoff = self.__dict__.setdefault("_closing_backoff", LoopErrorBackoff())
        self._run_segment(_CLOSING_SITE, closing_backoff, self._closing_deadline_once)
        # 与 closing 段同为每轮有界段（retention_scan_slice_ms 限时），只刷新在途时钟不插重派发；
        # 失败按本段退避推迟，成功时下一轮立即继续上一片留下的游标。
        if time.monotonic() >= self.__dict__.get("_next_control_retention_at", 0.0):
            self._note_segment_progress()
            retention_backoff = self.__dict__.setdefault("_control_retention_backoff", LoopErrorBackoff())
            delay = self._run_segment(_CONTROL_RETENTION_SITE, retention_backoff, self._retain_control_operations_once)
            self._next_control_retention_at = time.monotonic() + delay if delay else 0.0
        if self._recover_throttle.due():
            self._note_segment_progress()
            self._redispatch_if_inbox_changed()
            self._recover_throttle.defer(self._run_segment(_RECOVERY_SITE, self._recovery_backoff, self._recover_once))
        now = time.monotonic()
        if now >= self._next_terminal_projection_at or self._inline_projection_changed(now):
            self._note_segment_progress()
            self._redispatch_if_inbox_changed()
            # 在读之前记下写代次；步内登记不可被当作既有空载的证明。
            progress = self._projection_progress_signature() if hasattr(self, "paths") else None
            delay = self._run_segment(_PROJECTION_SITE, self._projection_backoff, self._project_terminals_once)
            # 下次到期从本段实际结束时刻起算：慢段结束时不会立刻再次到期、背靠背重跑。
            finished = time.monotonic()
            wait = max(0.75, delay, self._projection_idle_delay())
            self._next_terminal_projection_at = finished + wait
            self._inline_projection_probe = None
            if not delay and wait > 0.75:
                self._inline_projection_probe = (finished + 0.75, progress)
        if now >= self._next_input_reconcile_at:
            self._note_segment_progress()
            self._redispatch_if_inbox_changed()
            delay = self._run_segment(_RECONCILE_SITE, self._reconcile_backoff, self._reconcile_inputs_once)
            self._next_input_reconcile_at = time.monotonic() + max(0.75, delay)
            # 对账是本拍最后一段：对账期间新到的交互请求在本拍返回前就派发，不等下一拍。
            self._redispatch_if_inbox_changed()

    # LLM: 车道版维护步与上面的内联版用同一段函数、同一退避与站点；返回本段距下次执行应等的秒数（从本段实际结束时刻起算）。
    #   车道上的段起止记在 loop_health 的车道账上，不改写派发 tick 的在途段名。
    # LLM: S4-5：processing 扫描跨片续读（游标跨步保留），单片“看了 0 条且到尾”不能证明目录为空，所以按整轮累计：
    #   从上一轮到尾之后起算的各片里正在停止的请求与读错之和都为 0、本片到尾，才声明空载；本轮未到尾且尚未看到时声明续扫
    #   （保留空载档位）。催收债务只来自正在停止的请求，停止写下到硬期限（120 秒起）之间远长于空载封顶，退避不会让催收迟到；
    #   正常在跑的请求不算有活，否则模型想多久这里就每 0.2 秒白看多久。段失败或拿不到摘要时扫描器已丢弃游标，累计清零。
    # 函数用途: closing 催收车道的一步，按派发轮询节奏推进，整轮没有正在停止的请求时进入空载退避。
    def _closing_lane_step(self) -> float:
        closing_backoff = self.__dict__.setdefault("_closing_backoff", LoopErrorBackoff())
        delay, summary = self._run_lane_segment_result(
            _CLOSING_SITE, closing_backoff, lambda: self._closing_deadline_once(),
        )
        if delay or not isinstance(summary, dict):
            self._closing_pass_seen = 0
            return delay
        seen = self.__dict__.get("_closing_pass_seen", 0) + int(summary.get("stopping") or 0) + int(
            summary.get("errors") or 0)
        if summary.get("complete") is not True:
            self._closing_pass_seen = seen
            return LaneContinue(GATEWAY_REQUEST_POLL_INTERVAL_SECONDS) if seen == 0 else delay
        self._closing_pass_seen = 0
        return LaneIdle(GATEWAY_REQUEST_POLL_INTERVAL_SECONDS) if seen == 0 else delay

    # LLM: S4-5：本片未耗尽预算即扫到了目录尾（扫描游标跨片续读，到尾说明本轮每条都已看过一次，可退的已退），声明空载——
    #   新债只随回执变老（按天计）产生，空载封顶 30 秒不影响退役时效。退役栅栏暂不可得时同样空载：
    #   此时本就不许退役，栅栏恢复后最多晚一个封顶。本车道兼做池内空闲连接回收与连接预算日志，封顶不超过池空闲期限的
    #   一半，回收最多晚半个期限。预算耗尽（含代次来源清点）时本轮未扫完，按轮询节奏续扫并保留空载档位（一轮要多片的
    #   目录才退得下来）；段失败或拿不到结果按有活处理。
    # 函数用途: 控制回执退役车道的一步；上一片没退完时下一步按轮询节奏沿原游标续扫，扫完无事可做时进入空载退避。
    def _retention_lane_step(self) -> float:
        retention_backoff = self.__dict__.setdefault("_control_retention_backoff", LoopErrorBackoff())
        delay, result = self._run_lane_segment_result(
            _CONTROL_RETENTION_SITE, retention_backoff, lambda: self._retain_control_operations_once(),
        )
        if delay or not isinstance(result, dict):
            return delay
        if result.get("budget_exhausted") is True:
            return LaneContinue(GATEWAY_REQUEST_POLL_INTERVAL_SECONDS)
        # T4-16：本进程有停放连接时空载等待有上限：外部进程写下恢复意图后，要等本车道（retire_idle_connections →
        #   sweep_parked_runtime_connections）扫到才关掉停放连接，它们持着代次门 SH，挡着对方的 EX。
        from ..agent.runtime_db.recovery_guard import parked_runtime_connections_present

        due = GATEWAY_PARKED_RECOVERY_SWEEP_SECONDS if parked_runtime_connections_present() else None
        # 目录未改时回执扫描睡至首条到龄或安全复核；共用的连接回收时钟和停放恢复上限不变。
        remaining = result.get("receipt_idle_seconds")
        if remaining is not None:
            due = remaining if due is None else min(due, remaining)
        return LaneIdle(GATEWAY_REQUEST_POLL_INTERVAL_SECONDS, due)

    # LLM: S1-3：每步先结清 due 账已到期的一页（登记即唤醒本车道），S1-4 再推进一页到期的停止义务，然后按原节流跑全量
    #   恢复扫描；两本账里还有记录时按各自下一条到期时刻醒来，取与全量扫描剩余时间的最小者。全量扫描节流与退避不变。
    # 函数用途: 恢复扫描车道的一步，按 due 账、停止义务与恢复节流中最早的到期时刻等待。
    def _schedule_stop_proofs(self, wake):
        """收尾段串行消费，首送按既有停止车道宽度推进，互不等对方退出。"""
        from ..agent.gateway_parts.control_operation_service import drain_stop_obligations
        from ..agent.gateway_parts.control_service import submit_stop_publication
        from ..agent.gateway_parts.http_lanes import http_stop_lane_workers
        from ..agent.gateway_parts.stop_convergence import due_stop_batches

        publishing = self.__dict__.setdefault('_stop_publications', {})
        for key, job in tuple(publishing.items()):
            if job.done():
                del publishing[key]
                job_result(job)
        previous = self.__dict__.get('_stop_proof_flight')
        if previous is not None and previous.done():
            self._stop_proof_flight = None
            if not previous.cancelled():
                job_result(previous)
            previous = None
        binding = getattr(getattr(self, 'context', None), 'stop_lane_binding', None)
        if binding is not None and not binding.done():
            return GATEWAY_REQUEST_POLL_INTERVAL_SECONDS
        router = binding.result() if binding is not None else None
        if router is None or not router.stop_submission_open:
            if publishing or previous is not None:
                return None
            return self._drain_stop_obligations()
        remaining = self.__dict__.get('_stop_retry_at', 0.0) - time.monotonic()
        if remaining > 0:
            return remaining
        fresh, page, wait = self._commit_background_segment(
            lambda: due_stop_batches(self.paths), watermark=_STOP_CONVERGENCE_SITE.context)
        if not fresh and not page:
            return wait
        width = http_stop_lane_workers()
        for key in fresh:
            if len(publishing) >= width:
                break
            if key in publishing:
                continue

            def publish(operation_id=key):
                return self._commit_background_segment(
                    lambda: drain_stop_obligations(self.bootstrap_agent, self.paths, page=[operation_id]),
                    watermark=_STOP_CONVERGENCE_SITE.context)

            job = submit_stop_publication(publish)
            publishing[key] = job
            job.add_done_callback(lambda finished: wake.set())
        if previous is not None or not page:
            return None
        future = router.submit_stop_maintenance(lambda: self._drain_stop_obligations(page))
        if future is None:
            return GATEWAY_REQUEST_POLL_INTERVAL_SECONDS
        self._stop_proof_flight = future
        future.add_done_callback(lambda finished: wake.set())
        return None

    def _recovery_lane_step(self) -> float:
        waits = [self._drain_deferred_closeouts()]
        if self._recover_throttle.due():
            self._recover_throttle.defer(
                self._run_segment(_RECOVERY_SITE, self._recovery_backoff, self._recover_once, lane=True))
        return min([self._recover_throttle.remaining(), *(wait for wait in waits if wait is not None)])

    # 函数用途: 跑一页延期终态收尾，返回距 due 账下一条到期的秒数（账空时 None；段失败时为本段退避秒数）。
    def _drain_deferred_closeouts(self) -> float | None:
        from ..agent.gateway_parts.recovery import recover_deferred_terminal_closeouts

        backoff = self.__dict__.setdefault("_deferred_closeout_backoff", LoopErrorBackoff())
        result: list[float | None] = [None]

        def drain() -> None:
            result[0] = recover_deferred_terminal_closeouts(self.paths, self._recovery_context())

        delay = self._run_segment(_DEFERRED_CLOSEOUT_SITE, backoff, drain, lane=True)
        return delay if delay else result[0]

    # LLM: S1-4：推进一页到期的停止义务（首次 POST 没在期限内收敛的 stop），返回距下一条到期义务的秒数。
    # 函数用途: 跑一页停止收敛，账空时返回 None；段失败时返回本段退避秒数。
    def _drain_stop_obligations(self, page=None) -> float | None:
        from ..agent.gateway_parts.control_operation_service import drain_stop_obligations

        backoff = self.__dict__.setdefault("_stop_convergence_backoff", LoopErrorBackoff())
        result: list[float | None] = [None]

        def drain() -> None:
            result[0] = drain_stop_obligations(self.bootstrap_agent, self.paths, page=page)

        delay = self._run_segment(_STOP_CONVERGENCE_SITE, backoff, drain, lane=True)
        self._stop_retry_at = time.monotonic() + delay if delay else 0.0
        return delay if delay else result[0]

    def _recovery_context(self, *, startup=False, planned_restart=False):
        from ..agent.gateway_parts.recovery import _non_negative_int, _RecoveryContext

        config = self.bootstrap_agent.config
        return _RecoveryContext(
            time.time(), _non_negative_int(config.gateway_request_max_attempts, default=1),
            max(1, int(config.gateway_processing_timeout_seconds or 1)), startup, self.bootstrap_agent, None,
            planned_restart=planned_restart,
        )

    def _inline_projection_changed(self, now):
        """内联降级没有车道订阅。只在空载长等待中核对一个目录及进程内写代次，绝不跳过错误冷却。"""
        probe = self.__dict__.get("_inline_projection_probe")
        if probe is None or now < probe[0]:
            return False
        self._inline_projection_probe = (now + 0.75, probe[1])
        stamp = _recovery_folder_stamp(self.paths.terminal)
        if stamp is not None and stamp == self._projection_stamp and self._projection_progress_signature() == probe[1]:
            return False
        self._note_projection_woken()
        return True

    def _ack_targeted_terminal_projections(self, target_ids: tuple[str, ...]) -> bool:
        from ..agent.gateway_parts.recovery import _ack_terminal_projection
        from ..agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex

        limited_targets = tuple(target_ids)[:16]
        config = getattr(getattr(self, "bootstrap_agent", None), "config", None)
        slice_ms = getattr(config, "retention_scan_slice_ms", AgentConfig.retention_scan_slice_ms)
        deadline = time.monotonic() + slice_ms / 1000
        index = RecoveryPendingIndex(self.paths.root, blocking=False, deadline=deadline)
        rows = index.versions("terminal", limited_targets)
        pending_rows = [(rid, ver) for rid, ver, pending in rows if pending == 1]
        if not pending_rows:
            return True
        terminal_dir = self.paths.root / "requests" / "terminal"
        for rid, ver in pending_rows:
            if not _ack_terminal_projection(self.paths, terminal_dir / f"{rid}.json", index, ver):
                return False
        return True

    def _remaining_parked_terminal_due(self) -> float | None:
        from ..agent.gateway_parts import recovery

        terminal = getattr(self.paths, "terminal", None)
        if terminal is None:
            return None
        with recovery._TERMINAL_MARKER_AUDIT_LOCK:
            parked = recovery._TERMINAL_PARKED_UNTIL.get(terminal)
            if not parked:
                return None
            earliest = min(parked.values())
        return earliest - recovery.time.time()

    # 函数用途: 终态投影车道的一步，定向唤醒按页长核验，无债唤醒零文件调用，周期兜底或溢出走分页全量。
    def _projection_lane_step(self, *, woken: bool = False, target_ids: tuple[str, ...] = (),
                              periodic_audit: bool = False, has_more_targets: bool = False,
                              overflow: bool = False, external_wake: bool = False,
                              publishing_in_progress: bool = False) -> float:
        self._projection_last_full_checked = False
        if not periodic_audit and not overflow and not external_wake and not self._terminal_projection_startup:
            # 答完的请求正由它自己的执行线程发布：隔一拍再看，不算欠账，空载档位保留。
            if publishing_in_progress and not target_ids:
                return LaneContinue(0.75)
            if woken or target_ids:
                effective_targets = target_ids
                if not effective_targets:
                    from ..agent.gateway_parts.recovery_pending_index import (
                        RecoveryPendingIndex,
                        is_terminal_projection_publishing,
                    )

                    has_debt, debt_ids = RecoveryPendingIndex(self.paths.root).inproc_pending_state(
                        "terminal", check_identity=True,
                    )
                    parked_rem = self._remaining_parked_terminal_due()
                    if has_debt is False and (parked_rem is None or parked_rem > 0.0):
                        return LaneIdle(0.75)
                    if has_debt is True:
                        ready_debt = tuple(
                            rid for rid in debt_ids if not is_terminal_projection_publishing(self.paths.root, rid)
                        )
                        if not ready_debt and debt_ids:
                            return LaneContinue(0.75)
                        effective_targets = ready_debt
                if effective_targets:
                    batch = tuple(effective_targets)[:16]
                    more_targets = has_more_targets or len(effective_targets) > 16
                    delay, settled = self._run_lane_segment_result(
                        _PROJECTION_SITE, self._projection_backoff,
                        lambda: self._ack_targeted_terminal_projections(batch),
                    )
                    if not delay and settled:
                        return 0.75 if more_targets else LaneIdle(0.75)
                    if delay:
                        return max(0.75, delay)
            else:
                from ..agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex

                has_debt, _ = RecoveryPendingIndex(self.paths.root).inproc_pending_state(
                    "terminal", check_identity=False,
                )
                parked_rem = self._remaining_parked_terminal_due()
                if (has_debt is False
                        and (parked_rem is None or parked_rem > 0.0)
                        and not self.__dict__.get("_projection_page_active", False)
                        and not self.__dict__.get("_projection_page_deferred", False)):
                    stamp = _recovery_folder_stamp(self.paths.terminal)
                    if stamp is not None and stamp == self.__dict__.get("_projection_stamp"):
                        idle = self.__dict__.get("_projection_idle_backoff")
                        if idle is None:
                            self._projection_idle_backoff = idle = IdleBackoff(cap_seconds=_RECOVERY_IDLE_AUDIT_SECONDS)
                        wait = max(0.75, idle.next_wait(LaneIdle(0.75)))
                        if parked_rem is not None:
                            wait = min(wait, max(0.75, parked_rem))
                        return wait
        delay = self._run_segment(_PROJECTION_SITE, self._projection_backoff, self._project_terminals_once, lane=True)
        self._projection_last_full_checked = not delay and not self.__dict__.get("_projection_page_deferred", False)
        wait = max(0.75, delay, self._projection_idle_delay())
        parked_rem = self._remaining_parked_terminal_due()
        if parked_rem is not None and not delay:
            wait = min(wait, max(0.75, parked_rem))
        return wait

    # LLM: S4-5：本片没有任何待核回执（一条没看、无错、无忙、未让路），且恢复投影证明回执域已追平、目录自最近一次完整
    #   发现扫描后没有变化时声明空载。本进程写回执会经写前登记唤醒本车道；其它进程的写入由空载封顶兜底发现。
    #   拿不到摘要或证明读取失败时按有活处理，回到 0.75 秒节奏。
    # 函数用途: 输入对账车道的一步；定向唤醒按页长核验，启动首拍与周期兜底走全量。
    def _reconcile_lane_step(self, *, woken: bool = False, target_ids: tuple[str, ...] = (),
                             inbox_needed: bool = False, periodic_audit: bool = False,
                             has_more_targets: bool = False, overflow: bool = False,
                             external_wake: bool = False) -> float:
        self._reconcile_last_full_checked = False
        startup = bool(self.__dict__.get("_input_reconcile_startup", False))
        force_full = bool(periodic_audit or startup or external_wake)
        effective_targets = () if (force_full or overflow) else target_ids
        skip_receipts = False
        known_receipt_state = False
        if not force_full and not overflow:
            if effective_targets:
                known_receipt_state = True
            else:
                from ..agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex

                has_debt, debt_ids = RecoveryPendingIndex(self.paths.root).inproc_pending_state("receipt", check_identity=woken)
                if has_debt is False:
                    skip_receipts = True
                    known_receipt_state = True
                elif has_debt is True and woken:
                    effective_targets = debt_ids
                    known_receipt_state = True
        skip_inbox = bool(not force_full and not inbox_needed and known_receipt_state)
        if skip_inbox and skip_receipts:
            return LaneIdle(0.75)
        previous = self.__dict__.pop("_receipt_rotation", None)
        targeted = bool(not force_full and not overflow and effective_targets)
        delay, summary = self._run_lane_segment_result(
            _RECONCILE_SITE, self._reconcile_backoff,
            lambda: self._reconcile_inputs_once(
                yield_to_dispatch=False,
                target_ids=effective_targets if targeted else (),
                skip_inbox=skip_inbox,
                skip_receipts=skip_receipts,
            ),
        )
        self._reconcile_last_full_checked = bool(
            not targeted and not skip_receipts and not skip_inbox and not delay and isinstance(summary, dict)
            and not summary.get("yielded")
            and not any(summary.get(key) for key in ("errors", "terminal_unknown_errors", "deferred_busy"))
        )
        if (startup and not delay and isinstance(summary, dict)
                and not summary.get("yielded") and not summary.get("discovery_advanced")
                and not any(summary.get(key) for key in ("errors", "terminal_unknown_errors", "deferred_busy"))):
            self._input_reconcile_startup = False
        if (not delay and isinstance(summary, dict)
                and not any(summary.get(key) for key in ("errors", "terminal_unknown_errors", "deferred_busy",
                                                         "pending_ack", "discovery_advanced"))):
            wait = self.__dict__.get("_inbox_recheck_wait")
            if wait is None or wait > 0:
                if skip_receipts:
                    return LaneIdle(0.75, wait)
                if targeted and not summary.get("yielded"):
                    if has_more_targets:
                        return 0.75
                    return LaneIdle(0.75, wait) if self._receipt_domain_settled() else 0.75
                if summary.get("checked"):
                    if not summary.get("yielded") and "cached_queued_wrapped" in summary:
                        return self._queued_rotation_wait(previous, summary["cached_queued_wrapped"], wait)
                elif summary.get("yielded"):
                    # 只对空拍耗尽时限短退避，不能把让路、忙锁或已领取的工作当作空载证明。
                    if summary.get("deadline_yield"):
                        cap = _EMPTY_DEADLINE_RETRY_CAP_SECONDS
                        return LaneIdle(0.75, min(cap, wait) if wait is not None else cap)
                elif summary.get("receipt_domain_settled") or self._receipt_domain_settled():
                    return LaneIdle(0.75, wait)
        return max(0.75, delay)

    # 只有跨过第一道页边界后，再完整核过一轮、且所有页都只命中未变化的 queued，才可在边界退避。
    # 中途仍逐拍轮转，发现、让路、忙、重查或写者换代均从头证明；绝不据此报告回执域已结清。
    def _queued_rotation_wait(self, previous, wrapped: bool, wait: float | None) -> float:
        from ..agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex

        signature = RecoveryPendingIndex(self.paths.root).pending_signature("receipt")
        if signature is None:
            return 0.75
        started = previous is not None and previous[0] == signature and previous[1]
        self._receipt_rotation = (signature, started or wrapped)
        if not started:
            return 0.75
        return LaneIdle(0.75, wait) if wrapped else LaneContinue(0.75)

    # LLM: 只读证明，失败（含投影忙、库缺失）一律按未追平处理；回执已进库时实体目录不是空载证据。
    # 函数用途: 判断输入回执域此刻是否无待核、无未发现的目录变化。
    def _receipt_domain_settled(self) -> bool:
        from ..agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
        from ..agent.user_space import kept_files

        receipt_dir = self.paths.root / "input_receipts"
        try:
            if not receipt_dir.is_dir() and not kept_files.is_family_marked(
                self.paths.root, kept_files.FAMILIES["gateway_input_receipt"],
            ):
                return True
            return RecoveryPendingIndex(self.paths.root, blocking=False).settled("receipt", receipt_dir)
        except Exception:
            return False

    def _ready_index_lane_step(self, stale_names: tuple[str, ...]) -> float:
        """推进一片就绪索引；写者释放锁后按已分类的争用证据退避。"""
        from ..agent.gateway_parts.request_event_hub import hub_for_paths, notify_dispatch_ready
        from ..agent.gateway_parts.request_ready_index import (
            ReadyReconcileDeferral,
            reconcile_ready_slice,
        )
        from ..agent.gateway_parts.request_worker import record_discovered_ready_retry

        backoff = self.__dict__.setdefault("_ready_index_backoff", LoopErrorBackoff())
        poll = GATEWAY_REQUEST_POLL_INTERVAL_SECONDS
        contention_backoff = self.__dict__.setdefault(
            "_ready_index_contention_backoff", LoopErrorBackoff(base_seconds=poll),
        )
        config = getattr(getattr(self, "bootstrap_agent", None), "config", None)
        slice_ms = getattr(config, "retention_scan_slice_ms", AgentConfig.retention_scan_slice_ms)
        deadline = time.monotonic() + slice_ms / 1000
        incomplete = False
        deferred: list[ReadyReconcileDeferral] = []
        settled: list[float] = []

        def mark_published() -> None:
            self._scan_gate.mark_ready_index_changed()
            hub = hub_for_paths(self.paths)
            if hub is not None:
                hub.publish(("dispatch",), "ready", "", {})

        def maintain() -> None:
            nonlocal incomplete
            if not _kept_in_rows(self.paths.inbox) and not self.paths.inbox.is_dir():
                return
            try:
                incomplete = reconcile_ready_slice(
                    self.paths.inbox, stale_names=stale_names, on_change=mark_published,
                    on_ready=lambda: notify_dispatch_ready(self.paths),
                    discovered_future=lambda path, payload: record_discovered_ready_retry(
                        self.paths, path, payload, deadline=deadline,
                    ),
                    on_settled=settled.append, deadline=deadline, on_deferred=deferred.append,
                )
            except Exception as exc:
                _annotate_segment_failure(exc, phase="ready_index_reconcile",
                                          attempt=backoff.consecutive_failures + 1)
                raise

        delay = self._run_segment(_READY_INDEX_SITE, backoff, maintain, lane=True)
        contention = any(fact.reason == "contention" for fact in deferred)
        self._ready_index_waiting_on_contention = contention
        if contention:
            loop_health.note_loop_deferral(_READY_INDEX_SITE.loop)
            contention_backoff.record_failure("ready_index_contention")
            jitter = 1.0 - random.random() * GATEWAY_IDLE_BACKOFF_JITTER_PERCENT / 100.0
            return max(delay, poll, contention_backoff.delay() * jitter)
        if not deferred:
            contention_backoff.record_success()
        cadence = poll if incomplete else random.uniform(0.60, 0.80)
        if not delay and settled and not incomplete and not stale_names:
            return LaneIdle(cadence, max(0.0, settled[-1] - time.time()))
        return max(cadence, delay)

    # LLM: R28：本段异常（含 SQLITE_BUSY）在上抛给段守卫前挂上脱敏的存储类、阶段与第几次连续失败，随原循环错误打印输出。
    #   OPT-O11：成功且此刻没有可跑的修复时声明空载，空载等待不越过最早一笔修复 not_before 与等待复查的下次时刻，且不短于
    #   原 0.5 s 节拍；入队与作业结束经 _notify_history_repairs 唤醒车道。到期项被并行上限或同键运行挡住、段出错时都照旧
    #   按原节拍（出错时取退避）返回。
    # 函数用途: 历史修复车道的一步：先推进有界修复，再推进等待中的历史准备。
    def _history_repair_lane_step(self) -> float:
        home = _dispatcher_candidate_home(self)
        if home is None:
            return self._history_repair_step()
        candidate = self.__dict__.get('_candidate_repairs')
        if candidate is None:
            control = getattr(getattr(self, 'context', None), 'background_shutdown', None)
            candidate = self._candidate_repairs = _CandidateIndexRepairs(home, getattr(self.bootstrap_agent, 'config', None), control)
        history = self.__dict__.get('_history_retry_at', 0.0) - time.monotonic()
        if history <= 0:
            history = self._history_repair_step()
            if self._history_backoff.delay():
                self._history_retry_at = time.monotonic() + float(history)
        candidate_due = candidate.step(getattr(self.__dict__.get('maintenance_lanes'), '_stop', None))
        if candidate_due is None:
            return history
        if isinstance(history, LaneIdle):
            return min(candidate_due, history.due_seconds) if history.due_seconds is not None else candidate_due
        return min(history, candidate_due)

    def _history_repair_step(self):
        backoff = self.__dict__.setdefault("_history_backoff", LoopErrorBackoff())
        def maintain():
            phase = "history_repairs"
            try:
                # 接班首次取作业前，先让持久等待页中的线程进入优先堆。完成后同片再消费提示。
                if getattr(self.__dict__.get("_history_wait"), "_next_at", None) == 0.0:
                    phase = "history_wait_step"
                    self._history_wait.step(self.paths, self.bootstrap_agent)
                    phase = "history_repairs"
                _maintain_gateway_history_repairs()
                if "_history_wait" in self.__dict__:
                    phase = "history_wait_step"
                    self._history_wait.step(self.paths, self.bootstrap_agent)
            except Exception as exc:
                _annotate_segment_failure(exc, phase=phase, attempt=backoff.consecutive_failures + 1)
                raise

        delay = self._run_segment(_HISTORY_REPAIR_SITE, backoff, maintain, lane=True)
        if delay:
            return max(_LOCK_SIDECAR_SLICE_PAUSE_SECONDS, delay)
        from ..agent.gateway_parts.request_context import gateway_history_repair_due_seconds

        if getattr(self.__dict__.get("_history_wait"), "more_signals", False):
            return GATEWAY_REQUEST_POLL_INTERVAL_SECONDS
        due = gateway_history_repair_due_seconds()
        if due is not None and due <= 0.0:
            return _LOCK_SIDECAR_SLICE_PAUSE_SECONDS
        if "_history_wait" in self.__dict__:
            sweep = self._history_wait.due_seconds()
            due = sweep if due is None else min(due, sweep)
        return LaneIdle(_LOCK_SIDECAR_SLICE_PAUSE_SECONDS,
                        None if due is None else max(_LOCK_SIDECAR_SLICE_PAUSE_SECONDS, due))

    # LLM: 相邻维护段切换时刷新loop_health在途单调钟；裸调tick不在途时不刷新。
    # 函数用途: 在进入下一维护段前重置单段卡死超时预算。
    def _note_segment_progress(self) -> None:
        loop_health.note_dispatch_tick_progress()


    def _run_lane_segment_result(
        self, site: _LoopSite, backoff: LoopErrorBackoff, operation: Callable[[], _SegmentResult],
    ) -> tuple[float, _SegmentResult | None]:
        """在原车道提交门内捕获动作结果，沿原守卫返回退避等待。"""
        result: _SegmentResult | None = None

        def capture() -> None:
            nonlocal result
            result = operation()

        delay = self._run_segment(site, backoff, capture, lane=True)
        return delay, result

    # LLM: 后台修复段的统一跑法：成功清零该段退避并返回 0；失败记账（loop "dispatcher"）、按该段自己的退避限流打印，
    #   返回该段应额外推迟的秒数——只推迟这一段的下次到期，不碰派发轮询，也不置 tick_failed。
    # 函数用途: 跑一个后台修复段，记录段耗时与慢日志，返回它下次到期要额外等的秒数。
    def _run_segment(self, site: _LoopSite, backoff: LoopErrorBackoff, operation: Callable[[], object], *,
                     lane: bool = False) -> float:
        started = time.monotonic()
        note_segment = loop_health.note_lane_segment if lane else loop_health.note_segment
        note_segment(site.context, None)
        stages: dict[str, float] = {}
        try:
            with collect_segment_stages() as stages:
                self._commit_background_segment(operation, watermark=site.context)
        except BackgroundCommitRefused:
            raise
        except Exception as exc:
            if (site is _HISTORY_REPAIR_SITE and isinstance(exc, sqlite3.Error)
                    and ((getattr(exc, "sqlite_errorcode", 0) or 0) & 255) == sqlite3.SQLITE_BUSY):
                loop_health.note_loop_deferral(site.loop)
                backoff.record_failure("history_repair_sqlite_busy")
            else:
                _note_loop_tick_error(site, exc, backoff)
            return backoff.delay()
        else:
            backoff.record_success()
            return 0.0
        finally:
            finished = time.monotonic()
            elapsed = max(0.0, finished - started)
            note_segment(site.context, elapsed * 1000.0)
            if elapsed >= _DISPATCH_SEGMENT_SLOW_LOG_SECONDS:
                gc_ms = gc_pause_meter.pause_ms_between(started, finished)
                gc_overlap = "unknown" if gc_ms is None else f"{gc_ms:.3f}"
                # RF-W3：段内登记了阶段计时（终态投影、输入对账）时一并带出，分辨锁等待与真实工作量。
                if stages:
                    logging.getLogger(__name__).warning(
                        "GATEWAY_DISPATCH_SEGMENT_SLOW segment=%s elapsed_ms=%d stages=%s gc_overlap_ms=%s%s",
                        site.context,
                        round(elapsed * 1000),
                        format_segment_stages(stages),
                        gc_overlap,
                        format_cursor_diagnostics(stages),
                    )
                else:
                    logging.getLogger(__name__).warning(
                        "GATEWAY_DISPATCH_SEGMENT_SLOW segment=%s elapsed_ms=%d gc_overlap_ms=%s",
                        site.context,
                        round(elapsed * 1000),
                        gc_overlap,
                    )

    # LLM: closing催收有界且独立于恢复退避，每拍检查硬期限；不代执行器结算，不释放claim。
    # 函数用途: 撤销超时回合的原审批等待并重发协作中断，返回本片扫描摘要（车道据此判断空载）。
    def _closing_deadline_once(self) -> dict:
        from ..agent.gateway_parts.closing_deadline import evaluate_closing_deadlines

        return evaluate_closing_deadlines(self.paths, self.bootstrap_agent, now=time.time())

    def _recover_once(self) -> None:
        startup = getattr(self, "_startup_processing_recovery", None)
        is_startup = startup is not None and startup.pending
        if is_startup:
            if not startup.ready_callback.done():
                self._recover_throttle.continue_scan()
                return
            if not self._processing_recovery_scan.more:
                # 完成状态由随后的一拍提交，避免叠加到已用完的扫描片预算。
                startup.ready_callback.result()()
                startup.pending = False
                return
        config = self.bootstrap_agent.config
        report = recover_gateway_processing_slice(
            self.paths, self._processing_recovery_scan,
            self._recovery_context(startup=True, planned_restart=startup.planned_restart)
            if is_startup else self._recovery_context(),
            limit=getattr(config, "retention_scan_slice_entries", AgentConfig.retention_scan_slice_entries),
            slice_ms=getattr(config, "retention_scan_slice_ms", AgentConfig.retention_scan_slice_ms),
        )
        _report_processing_recovery_failures(report.load_errors)
        if is_startup:
            startup.requeued += report.summary["requeued"]
            startup.failed += report.summary["failed"]
        if is_startup or self._processing_recovery_scan.more:
            delay = self._processing_recovery_scan.confirmation_delay()
            if delay is None:
                self._recover_throttle.continue_scan()
            else:
                self._recover_throttle.continue_scan(delay)

    # 满页表示仍有待核积压，启动完整核对后沿原游标继续扫描。
    def _project_terminals_once(self) -> None:
        from ..agent.io.readonly_sqlite import ProjectionReadUnavailableError

        config = getattr(getattr(self, "bootstrap_agent", None), "config", None)
        slice_ms = getattr(config, "retention_scan_slice_ms", AgentConfig.retention_scan_slice_ms)
        deadline = time.monotonic() + slice_ms / 1000
        startup, self._terminal_projection_startup = self._terminal_projection_startup, False
        limit = 16
        self._projection_page_deferred = True
        self._projection_deadline_yield = False
        page: dict = {}
        try:
            projected, errors = repair_gateway_terminal_projections(
                self.paths, agent=self.bootstrap_agent, limit=limit, full_scan=startup,
                page_report=page, slice_ms=slice_ms, deadline=deadline,
            )
            self._projection_busy_deferral_streak = 0
            self._terminal_projection_startup = startup and bool(page.get("discovery_pending"))
        except BlockingIOError:
            # 忙时不覆盖游标、不占用写者；下一拍仍沿原责任处理。
            self._terminal_projection_startup = startup
            self._projection_progress = None
            self._projection_busy_deferral_streak = 0
            return
        except ProjectionReadUnavailableError as exc:
            streak = int(self.__dict__.get("_projection_busy_deferral_streak", 0))
            if getattr(exc, "retryable", False) and streak < 2:
                self._projection_busy_deferral_streak = streak + 1
                self._terminal_projection_startup = startup
                self._projection_progress = None
                return
            self._projection_busy_deferral_streak = 0
            backoff = self.__dict__.get("_projection_backoff")
            _annotate_segment_failure(exc, phase="terminal_projection",
                                      attempt=(backoff.consecutive_failures if backoff is not None else 0) + 1)
            raise
        except Exception as exc:
            # S1-6（V2-W8a）：终态投影段的异常同样挂上脱敏诊断字段后原样上抛。
            backoff = self.__dict__.get("_projection_backoff")
            _annotate_segment_failure(exc, phase="terminal_projection",
                                      attempt=(backoff.consecutive_failures if backoff is not None else 0) + 1)
            raise
        # 领取数包含只需确认的行；无页报告时按处理数判断是否满页。
        page_full = max(projected + len(errors), int(page.get("selected") or 0)) >= limit
        # 不论页长短：scan_pending 也包含已遍历但仍待结算的行，完整页返回后才到时不算片内中断，都由进展签名区分
        #   重复待核与真实进展；只有片内耗尽、发现续扫或推进、游标争用须尽快重试。领取过行或仍有待核的页才读签名。
        expired = bool(page.get("budget_exhausted"))
        self._projection_page_deferred = bool(
            expired or page.get("cursor_contended") or page.get("discovery_pending") or page.get("discovery_advanced"))
        self._projection_page_full = page_full
        self._projection_page_active = bool(page_full or page.get("selected") or page.get("scan_pending"))
        self._projection_retry_due_at = page.get("retry_due_at")
        # 推进了发现游标（真进展）或游标锁忙（争用）都不按“仅超时”退避，沿 0.75 秒节拍续跑。
        self._projection_deadline_yield = bool(expired and not (
            page_full or page.get("selected") or projected or errors or page.get("discovery_advanced")
            or page.get("cursor_contended")))

    # LLM: 终态投影是兜底（正常完成路径自己写投影）。目录自上一拍无增删、本拍没领取也无待核时按空载退避（S4-5：独立于
    #   错误退避，不再把健康的空转记成失败），倍增空转间隔，封顶 90 秒；目录一变、片内未做完或本拍抛错立即回到 0.75 秒。
    #   S4-5f / R5 fix3：领取过行或仍有待核的页（不论长短）也可能是同一批永远确认不了的待核行（如能力收口未确认的
    #   终态、未到重试、交接未完成）。只有连续两拍目录未变、且恢复投影的进展签名完全相同——即这一拍没有任何确认、
    #   新登记、唤醒或隔离——才按空载退避，已知重试到期则等至到期或较早的审计上限；签名读不到一律按有活。真有进展时
    #   签名必变，节奏不变。不改结算、确认、游标与小时级全量复核合同。
    # 函数用途: 返回终态投影段因空转应额外推迟的秒数。
    def _projection_idle_delay(self) -> float:
        idle = self.__dict__.get("_projection_idle_backoff")
        if idle is None:
            self._projection_idle_backoff = idle = IdleBackoff(cap_seconds=_RECOVERY_IDLE_AUDIT_SECONDS)
        stamp = _recovery_folder_stamp(self.paths.terminal)
        same_directory = stamp is not None and stamp == self.__dict__.get("_projection_stamp")
        if self.__dict__.get("_projection_page_deferred", False):
            self._projection_progress = None
            self._projection_stamp = stamp
            if same_directory and self.__dict__.get("_projection_deadline_yield"):
                return idle.next_wait(LaneIdle(0.75, _EMPTY_DEADLINE_RETRY_CAP_SECONDS))
            idle.reset()
            return 0.0
        active = self.__dict__.get("_projection_page_active", True)
        progress = self._projection_progress_signature() if same_directory and active else None
        # 短页转满页也是真变化。仅后续仍是同一批、无进展的满页才能沿用退避。
        if progress is not None:
            progress = progress, self.__dict__.get("_projection_page_full", False)
        stalled = progress is not None and progress == self.__dict__.get("_projection_progress")
        self._projection_stamp, self._projection_progress = stamp, progress
        if same_directory and (not active or stalled):
            # 节拍与下方 max(0.75, …) 的终态投影平常节拍一致；待结算行都未到重试时刻时睡到最早到期（唤醒照常打断）。
            wait = idle.next_wait(LaneIdle(0.75))
            due_at = self.__dict__.get("_projection_retry_due_at")
            return wait if due_at is None else min(_RECOVERY_IDLE_AUDIT_SECONDS, max(0.0, due_at - time.monotonic()))
        idle.reset()
        return 0.0

    # 函数用途: 复用维护快照与写代次判断待核进展，游标轮转不计；签名缺失仍按有活处理。
    def _projection_progress_signature(self) -> tuple | None:
        from ..agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex

        return RecoveryPendingIndex(self.paths.root).pending_signature("terminal")

    # LLM: T4-18：投影车道被终态提示提前唤醒时由车道调用；复位终态投影段自己的空载档位，下一拍按平常节拍复查
    #   目录（粗粒度 mtime 的文件系统上目录戳可能没变，档位不能靠戳复位）。不做 IO。
    # 函数用途: 复位终态投影段的空载退避档位。
    def _note_projection_woken(self) -> None:
        self._projection_progress = None  # 不能用旧签名和旧重试到期为刚唤醒的第一拍续长等待。
        idle = self.__dict__.get("_projection_idle_backoff")
        if idle is not None:
            idle.reset()

    # LLM: 对账结果里的错误（对账抛错、带错误的终态未知）要抛给段守卫：进 loop_health 计数与限流打印，并只推迟本段自己的
    #   下次到期；不能像以前那样把 summary 丢掉让坏账回执被静默重读。
    def _reconcile_inputs_once(self, *, yield_to_dispatch: bool = True, target_ids: tuple[str, ...] = (),
                               skip_inbox: bool = False, skip_receipts: bool = False) -> dict | None:
        from ..agent.gateway_parts.inbox_fairness import reconcile_gateway_inbox

        config = getattr(self.bootstrap_agent, "config", None)
        entries = getattr(config, "retention_scan_slice_entries", AgentConfig.retention_scan_slice_entries)
        max_ms = getattr(config, "retention_scan_slice_ms", AgentConfig.retention_scan_slice_ms)
        # 各用独立片，入箱账本忙时仍给原输入回执完整时间；定向回执唤醒无需重扫入箱账本，无回执债时不扫回执。
        if not skip_inbox:
            self._inbox_recheck_wait = reconcile_gateway_inbox(self.paths, limit=entries, slice_ms=max_ms)
        if skip_receipts:
            return {"checked": 0, "receipt_domain_settled": True}
        deadline = time.monotonic() + max_ms / 1000

        should_yield = self._inbox_changed_since_tick_start if yield_to_dispatch else None
        if target_ids:
            summary = reconcile_gateway_input_receipts(
                self.paths, self.bootstrap_agent, limit=min(64, entries), deadline=deadline,
                should_yield=should_yield, target_ids=target_ids,
            )
        else:
            summary = reconcile_gateway_input_receipts(
                self.paths, self.bootstrap_agent, limit=min(64, entries), deadline=deadline,
                should_yield=should_yield,
            )
        raise_if_input_reconcile_unsettled(summary)
        # 本片推进了回执发现游标是真进展，不算仅超时的空拍。
        if (not yield_to_dispatch and summary and summary.get("yielded") and not summary.get("discovery_advanced")
                and time.monotonic() >= deadline):
            summary["deadline_yield"] = True
        return summary

    # 函数用途: 回执目录外只需核对停止登记及本页的损坏原件。仍按原节拍再看，不延后停止恢复。
    @staticmethod
    def _control_receipt_pause(paths, days, now):
        from ..agent.common.cache_freshness import cache_entry_trustworthy
        from ..agent.gateway_parts import control_operation_service as operations

        if days <= 0 or not isinstance(getattr(paths, "root", None), Path):
            return None
        with operations._CONTROL_RETENTION_SCAN_LOCK:
            proof = operations._CONTROL_RETENTION_PROOFS.get(paths.root)
            if proof is None:
                return None
            # 轮转表会被扫描者取走。只在原锁内截取一页不可变的文件戳，不在锁内查盘。
            registered = proof.registration_stamp is not None
            if len(proof.recheck) > operations._ControlRetentionScan.recheck_page_size:
                return None
            damaged = tuple(proof.recheck.items())
        if not registered and not damaged:
            remaining = operations.control_retention_idle_seconds(paths, now=now, retention_days=days)
            return None if remaining is None else {"receipt_idle_seconds": remaining, "budget_exhausted": False}
        if operations._control_retention_proven(paths, cutoff=now - days * operations.DAY_SECONDS, now=now) is not proof:
            return None
        for name, stamp in damaged:
            # 无戳的是未结义务、读失败或锁忙，必须照常推进。
            if stamp is None or not cache_entry_trustworthy(stamp[3]):
                return None
            try:
                info = (paths.root / "control_operations" / name).lstat()
            except OSError:
                # keep: 原件已换代或不可核验，仍走原扫描与恢复入口。
                return None
            if (not stat_mode.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or operations._control_retention_stamp(info) != stamp):
                return None
        return {"budget_exhausted": False}

    # LLM: 控制操作回执退役段：每个维护轮跑一片 prune（天数、条数、毫秒预算都取自已加载配置），并回收一次空闲 SQLite 连接。
    #   prune 抛错时 retire 仍在 finally 里照跑；异常交给段守卫记账、限流打印并按本段退避推迟（两步都失败时以 retire 的为准，prune 的挂在 __context__）。
    # 函数用途: 按配置预算退役一片超龄终态控制回执，并回收空闲 SQLite 连接；返回本片退役结果（车道据此判断空载）。
    def _retain_control_operations_once(self) -> dict:
        from ..agent.gateway_parts.control_operation_service import (
            prune_terminal_control_operations,
        )
        from ..agent.io.sqlite_pool import schedule_idle_retirement

        config = getattr(self.bootstrap_agent, "config", None)
        max_entries = getattr(config, "retention_scan_slice_entries", AgentConfig.retention_scan_slice_entries)
        max_ms = getattr(config, "retention_scan_slice_ms", AgentConfig.retention_scan_slice_ms)
        result = None
        try:
            now = time.time()
            days = getattr(config, "gateway_control_operation_retention_days", AgentConfig.gateway_control_operation_retention_days)
            result = self._control_receipt_pause(self.paths, days, now)
            if result is None:
                result = prune_terminal_control_operations(
                    self.paths, now=now, retention_days=days, max_entries=max_entries, max_ms=max_ms,
                )
        finally:
            # 独立的一片保证回执持续耗尽预算时，仍会轮转连接退休。
            continuing = schedule_idle_retirement(max_entries=max_entries, max_ms=max_ms)
            self._log_connection_budget(background=True)
        if continuing and result is not None:
            result["budget_exhausted"] = True
        return result

    # LLM: 4.1 清点只读、限频；打印 FD 总数/余量/按类型（含管道、socket、PG socket）、SQLite 在用与闲置合计、按连接数前几的库
    #   和外部池回调结果。清点或打印失败只交 loop_health 记账，不影响退役段结果。
    # 函数用途: 每隔固定时间把进程连接与 FD 预算快照写进 Gateway 日志，供排空与预算核对。
    def _log_connection_budget(self, *, background=False) -> None:
        now = time.monotonic()
        if now < self.__dict__.get("_next_connection_budget_log_at", 0.0):
            return
        self._next_connection_budget_log_at = now + _CONNECTION_BUDGET_LOG_INTERVAL_SECONDS

        def collect():
            try:
                from ..agent.gateway_parts.status_health import (
                    _VIEW_LOCK,
                    FD_ALARM_PERCENT,
                    usable_fd_limit,
                )
                from ..agent.io.sqlite_pool import periodic_budget_snapshot

                snapshot = periodic_budget_snapshot(_VIEW_LOCK, limit=_CONNECTION_BUDGET_LOG_TOP_DB_COUNT)
                # S0-5：FD 相对水位（占可用上限的百分比）随定期清点一起记录，达到告警线时 fd_alarm=true。
                fds = snapshot["fds"]
                usable = usable_fd_limit(fds.get("soft_limit"))
                if fds.get("total") is not None and usable:
                    fds["usage_percent"] = round(fds["total"] * 100.0 / usable, 2)
                    fds["alarm"] = fds["usage_percent"] >= FD_ALARM_PERCENT
                by_db = snapshot["sqlite"]["by_db"]
                top = sorted(by_db.items(), key=lambda item: -(item[1]["in_use"] + item[1]["idle"]))
                snapshot["sqlite"]["by_db"] = {
                    hashlib.blake2s(str(database).encode(), digest_size=8).hexdigest(): counts
                    for database, counts in top[:_CONNECTION_BUDGET_LOG_TOP_DB_COUNT]
                }
                print("[gateway-connection-budget] " + hot_json.dumps(snapshot, ensure_ascii=False, sort_keys=True), flush=True)
            except Exception as budget_exc:
                loop_health.note_print_failure("gateway_connection_budget", budget_exc)
            return {}, "complete"

        if background:
            # 复用已有健康采样后台工位；归档车道不承担全进程文件描述符和连接清点。
            from ..agent.gateway_parts.status_health import _sample_view

            _sample_view().read("connection_budget_log", collect, wait_first=False)
        else:
            collect()

    from contextvars import ContextVar as _ContextVar

    _request_release = _ContextVar[tuple[GatewayClaim, Callable[[], None]] | None](
        "gateway_request_admission_release", default=None,
    )

    @staticmethod
    def _request_admission_release_once(user_key: str, conversation_key: str) -> Callable[[], None]:
        lock = threading.Lock()
        released = False

        def release_once() -> None:
            nonlocal released
            with lock:
                if not released:
                    released = True
                    admission.release(user_key, conversation_key=conversation_key)

        return release_once

    def _submit(self, claim: GatewayClaim, user_key: str, conversation_key: str) -> None:
        release_once = self._request_admission_release_once(user_key, conversation_key)

        def complete(future) -> None:
            try:
                error = None if future.cancelled() else future.exception()
                if error is not None:
                    self._terminalize_request_error(claim, error)
            finally:
                release_once()

        # 调度器复制此 Context 给执行片；未进入生成器的失败走原 Future 的完成回调。
        token = self._request_release.set((claim, release_once))
        try:
            future = self._continuations.submit(
                claim, lambda: self._execute_steps(claim, user_key, conversation_key),
                owner_key=user_key, on_done=complete,
            )
        finally:
            self._request_release.reset(token)
        with self._future_gate:
            self._request_futures[future] = (claim, user_key, conversation_key)

    def _execute_steps(self, claim: GatewayClaim, user_key: str, conversation_key: str):
        from ..agent.gateway_parts.request_worker import _process_claimed_gateway_request_path_steps

        # 逻辑请求占位沿原 claim 跨等待保留；执行器只承接实际运行的片。
        with self._request_execution_scope(claim, user_key, conversation_key) as resolve_agent:
            return (yield from _process_claimed_gateway_request_path_steps(
                resolve_agent(), self.paths, claim.path, f"gw-exec-{threading.get_ident()}", claim=claim,
            ))

    @contextmanager
    def _request_execution_scope(self, claim: GatewayClaim, user_key: str, conversation_key: str):
        """复用同一原请求的 owner、终结栅栏与逻辑准入释放。"""
        agent = None
        bound = self._request_release.get()
        release_once = (bound[1] if bound is not None and bound[0] is claim
                        else self._request_admission_release_once(user_key, conversation_key))

        def resolve_agent():
            nonlocal agent
            agent = self._thread_agent()
            return agent

        try:
            yield resolve_agent
        except Exception as exc:
            from ..agent.conversation.agent_tool_approval import (
                find_approval_retirement_error,
            )

            if find_approval_retirement_error(exc) is not None:
                raise
            self._terminalize_request_error(claim, exc, agent=agent)
        finally:
            release_once()

    def _terminalize_request_error(self, claim: GatewayClaim, error: BaseException, *, agent=None) -> None:
        _print_gateway_loop_error("gateway_request_execute", claim.path.stem, error)
        try:
            terminalize_unhandled_claimed_gateway_request(
                self.paths,
                claim.path,
                error,
                agent=agent,
                expected_execution_attempt_id=claim.execution_attempt_id,
                expected_lease_epoch=claim.lease_epoch,
            )
        except Exception as terminalize_exc:
            _print_gateway_loop_error("gateway_request_terminalize", claim.path.stem, terminalize_exc)

    # LLM: Gateway后台维护；沿原owner实例、配额、停机与future生命周期，不建立第二任务账，联测维护拍。
    # 函数用途: 取得当前维护线程绑定的Agent，保留owner隔离实例。
    def _thread_agent(self) -> SimpleAgent:
        return self.bootstrap_agent

    def foreground_drain_blockers(self) -> list[dict]:
        """返回原在途领取的结构化证据，不在持锁时等待或读取工作结果。"""
        with self._future_gate:
            requests = tuple(self._request_futures.items())
            claims = self._scan_gate.claims
            pending = claims.blockers_locked() if claims is not None else ()
        handed_off = {claim.request_id for _, (claim, _, _) in requests}
        return [
            {"reason": "foreground_turn_unsettled", "ref": key, "side_effect_state": "unknown"}
            for key in pending if key not in handed_off
        ] + [
            {"reason": "foreground_turn_unsettled", "ref": claim.request_id,
             "execution_attempt_id": claim.execution_attempt_id, "lease_epoch": claim.lease_epoch,
             "side_effect_state": "unknown"}
            for future, (claim, _, _) in requests
            if not future.done() or future.cancelled() or future.exception() is not None
        ]

    def escalate_drain(self) -> None:
        self._continuations.drain(cancel_active=True)

    def shutdown(self, *, cancel_active: bool = False) -> None:
        self._processing_recovery_scan.close()
        if self._scan_gate.claims is not None:
            self._scan_gate.claims.drain()
        # 保留执行池处理原请求的关停续片，直到在途物理执行返回。
        self._continuations.drain(cancel_active=cancel_active).result()
        self._ready_executor.shutdown(wait=False)
        self._executor.shutdown(wait=False)
        self._collect_request_futures()
        with self._future_gate:
            pending = tuple(self._request_futures)
        from ..agent.conversation.agent_tool_approval import find_approval_retirement_error

        for future in pending:
            if future.done() and find_approval_retirement_error(future.exception()) is not None:
                raise future.exception()

    # LLM: dict只持原submit Future/claim，不新建任务；锁内仅snapshot/pop，permission try与canonical只读均在锁外。
    # 函数用途: 每轮只try原负向清理；准确canonical终态、旧attempt与claim俱已接收才移除，外层/物理未知仍保Future。
    def _collect_request_futures(self):
        from ..agent.conversation.agent_tool_approval import (
            complete_approval_retirement_future,
            find_approval_retirement_error,
        )

        with self._future_gate:
            rows = tuple(self._request_futures.items())
        for future, work in rows:
            if not future.done():
                continue
            error = future.exception()
            if find_approval_retirement_error(error) is not None and not complete_approval_retirement_future(error, work[0]):
                continue
            with self._future_gate:
                if self._request_futures.get(future) is work:
                    del self._request_futures[future]


# LLM: Gateway后台维护；沿原owner实例、配额、停机与future生命周期，不建立第二任务账，联测维护拍。
# 函数用途: 把共享活跃owner登记表绑定到隔离Agent，不复制其它owner业务状态。
def _attach_shared_owner_registry(agent: SimpleAgent, context: GatewayRunContext) -> None:
    """把基础代理上的共享活跃 owner 登记表同步给本 worker 的隔离 agent。best-effort。"""
    try:
        agent._active_owner_registry = shared_active_owner_registry(getattr(context, "agent", None))
    except Exception as exc:
        _print_gateway_loop_error("gateway_request_worker.owner_registry", "owner-registry", exc)


# 函数用途: 只看指定文件，不跟随末级链接。空日志没有提交，开关连接也会让它出现、消失。
def _runtime_file_stamp(path, *, wal):
    from ..agent.common.cache_freshness import cache_stat_signature, wal_stat_signature

    target = path.with_name(path.name + "-wal") if wal else path
    try:
        info = target.lstat()
    except FileNotFoundError:  # absent: 还没有这个库或日志，下次出现时重新取证
        return None
    if not stat_mode.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"运行库或写前日志不是独立普通文件: {target}")
    if not wal:
        return cache_stat_signature(info)
    return wal_stat_signature(info) if info.st_size else None


# 函数用途: 只核对主库与写前日志。
def _runtime_file_version(path):
    return _runtime_file_stamp(path, wal=False), _runtime_file_stamp(path, wal=True)


# 函数用途: 只在读取前已经过了文件系统同一时间刻度的保护期时保留空闲结论。
def _runtime_version_settled(version):
    from ..agent.common.cache_freshness import cache_entry_trustworthy

    return all(item is None or cache_entry_trustworthy(max(item[3:])) for item in version)


@dataclass(frozen=True, slots=True)
class _RuntimeWakeNotice:
    path: Path
    revision: int
    cursor: object | None = None
    source_version: tuple | None = None
    restarted: bool = False


# LLM: 只给主循环的唤醒事件用。事件本身照旧由发现方清，铃由歇着的主循环收，两件事互不相干。
# 类用途: 置位时顺手响铃的事件。
class _RingingEvent(threading.Event):
    # 函数用途: 记住要响的那只铃。
    def __init__(self, bell: threading.Event) -> None:
        threading.Event.__init__(self)
        self._bell = bell

    # 函数用途: 先置位再响铃，被叫醒的一方一定看得到。
    def set(self) -> None:
        threading.Event.set(self)
        self._bell.set()


class _OwnerWakeHints:
    """后台组合根只维护提示；通知锁不参与权威写事务，堆锁永不跨I/O。"""

    # LLM: 构造失败撤销本次已登记监听并保留原异常，不启动半成品提示设施。
    # 函数用途: 装配可丢失的唤醒提示，失败不留下订阅。
    def __init__(self, context):
        from ..agent.runtime_db.input_lifecycle import add_wake_listener
        from ..agent.scheduler.watchdog import GatewayPickupWindow
        from ..agent.user_space.storage_lane_proof import EmptyWakeProofs

        self.base = _gateway_agent_from_context(context)
        self.home = self.base.home_paths
        self.backstop = float(getattr(self.base.config, "owner_maintenance_scan_interval_seconds",
                                      AgentConfig.owner_maintenance_scan_interval_seconds))
        if self.backstop <= 0:
            self.backstop = float(AgentConfig.owner_maintenance_scan_interval_seconds)
        self.rescan = float(getattr(self.base.config, "background_owner_wake_rescan_seconds", BACKGROUND_OWNER_WAKE_RESCAN_SECONDS))
        # 有积压的 owner 维护续片按存储迁移同一 CPU 份额排下一拍（片间至少让出一个维护分片的协作时间）；份额 0 不加速。
        share = int(getattr(self.base.config, "storage_migration_cpu_budget_percent",
                            AgentConfig.storage_migration_cpu_budget_percent) or 0)
        self._continuation_share = min(100, max(0, share)) / 100
        self._continuation_floor = max(1, int(getattr(self.base.config, "retention_scan_slice_ms",
                                                      AgentConfig.retention_scan_slice_ms) or 1)) / 1000
        self._continuation_pause = None
        # owner -> (维护代次, 各存储通道游标, 本代次的续片决定)；只在通知锁内读写，owner 不再部分维护或被遗忘即丢弃。
        self._continuation_seen = {}
        # owner -> (算维护期限时所依据文件的代次, 单调时钟里最迟何时重算)；只在通知锁内读写。
        self._deadline_proofs = {}
        self.timer = TimerService(resample_seconds=self.backstop)
        gw_paths = getattr(context, "paths", None)
        gw_root = getattr(gw_paths, "root", None) if gw_paths is not None else None
        legacy_activity = self.home.global_index_dir / "owner_activity.sqlite3"
        if gw_root is not None:
            register_gateway_root_for_home(self.home.root, gw_root)
            self.index = OwnerActivityIndex(Path(gw_root) / "gateway_state.sqlite3", legacy_path=legacy_activity)
        else:
            self.index = OwnerActivityIndex(legacy_activity)
        self.due_index = getattr(getattr(self.base, "scheduler_repository", None), "due_index", None)
        if self.due_index is None:
            self.due_index = SchedulerDueIndex(self.home.global_index_dir / "scheduler_due.sqlite3")
        self.events = {kind: threading.Event() for kind in ("scheduler_due", "runtime_wake", "maintenance")}
        # 有人的日程到点、有人被叫醒，就响一声，主循环不用歇满那一秒。该规划谁仍看各自的表，铃声里没有名字。
        self.planner_bell = threading.Event()
        self.events["runtime_wake"] = _RingingEvent(self.planner_bell)
        for kind, event in self.events.items():
            self.timer.bind(kind, event)
        self._notice_lock = threading.RLock()
        self._closed = False
        self._closed_event = threading.Event()
        self._hint_failures = 0
        self._scheduler_changes = 0
        self._due_work_lock = threading.Lock()
        self._due_work_event = threading.Event()
        self._pickup_pressure = GatewayPickupWindow(self._due_work_lock, self._due_work_event)
        self._due_work_thread = None
        self._due_notices = OrderedDict()
        self._due_notice_inflight = None
        self._due_later = OrderedDict()
        self._due_fast_at = None
        self._warm_due = KeyedHeap()
        self._warm_latest = KeyedHeap()
        self._warm_at = None
        self._runtime_owners_dir = Path(self.home.owners_dir).absolute()
        self._runtime_work_event = threading.Event()
        self._runtime_work_thread = None
        self._runtime_notices = OrderedDict()
        self._planner_runtime = OrderedDict()
        self._planner_overflow = False
        self._runtime_discovered = OrderedDict()
        self._runtime_notice_inflight = None
        self._runtime_armed = {}
        self._runtime_verified = OrderedDict()
        self._runtime_empty = EmptyWakeProofs(gw_root, _GATEWAY_VIEW_MARKS_MAX_COUNT)
        self._runtime_control = getattr(context, "background_shutdown", None)
        self._due_work_limit = _positive_int_config(
            self.base, "owner_agent_pool_max_agents", default=_OWNER_POOL_DEFAULT_COUNT,
        )
        self._source_repair_failed = False
        self._source_repair_epoch = self.due_index.source_projection_epoch()
        self._armed = {}
        self._removers = []
        try:
            self._removers.append(self.due_index.add_gateway_due_consumer(self._due_changed, self._enqueue_later_due))
            self._removers.append(add_wake_listener(self._runtime_changed))
            self.discovery = bind_owner_activity_index(self.home.owners_dir, self.index,
                curator_config_provider=getattr(getattr(self.base, "memory_curator", None), "_effective_config", None),
                sweep_seconds=self.rescan, freshness_seconds=self.backstop, note_owner=self.note_owner, forget_owner=self.forget_owner,
                on_sweep_complete=self._source_sweep_complete, shared_sweep=True,
                prepare_page=self._prepare_discovery_schedule, renew_maintenance=self._renew_quiet_maintenance,
                # Windows 的 st_ctime 是创建时间，写时间也可能晚到句柄关闭才更新：文件签名证明不了没变，照旧逐户完整探测。
                note_quiet=None if os.name == "nt" else self.note_quiet_owners)
            self._removers.append(self.due_index.bind_gateway_pickups(self._pickup_pressure))
            self.base._owner_wake_hints = self
        except Exception:
            for remove in self._removers:
                remove()
            self._removers.clear()
            raise

    def bind_controller(self, kind, controller):
        controller._wake_hints = self
        controller._wake_event = self.events[kind]
        controller._hint_kind = kind

    def start(self):
        self.discovery.activate_revisions(self._source_current)
        self.timer.start()
        with self._due_work_lock:
            if self._runtime_work_thread is None and not self._closed_event.is_set():
                self._runtime_work_thread = start_gateway_loop_thread("gateway-runtime-projection", self._run_runtime_work)
            if self._due_work_thread is None and not self._closed_event.is_set():
                self._due_work_thread = start_gateway_loop_thread("gateway-scheduler-projection", self._run_due_work)

    def close(self):
        with self._notice_lock:
            self._closed = True
            self._closed_event.set()
        for remove in self._removers:
            remove()
        with self._due_work_lock:
            self._due_notices.clear()
            self._due_later.clear()
            self._warm_due = KeyedHeap()
            self._warm_latest = KeyedHeap()
            self._warm_at = None
            self._runtime_notices.clear()
            self._planner_runtime.clear()
            self._runtime_discovered.clear()
            self._runtime_verified.clear()
            self._runtime_notice_inflight = None
            self._runtime_work_event.set()
            self._due_work_event.set()
            workers = (self._runtime_work_thread, self._due_work_thread)
        deadline = time.monotonic() + 2
        for worker in workers:
            if worker is not None:
                worker.join(timeout=max(0.0, deadline - time.monotonic()))
        if workers[0] is None or not workers[0].is_alive():
            self._flush_empty_wakes()
        self.discovery.close()
        self.timer.stop(2)
        for event in self.events.values():
            event.set()
        if getattr(self.base, "_owner_wake_hints", None) is self:
            del self.base._owner_wake_hints
        if getattr(self.index, "_use_gateway_db", False) and self.index._gateway_root is not None:
            from ..agent.user_space import kept_files

            kept_files.close_connections(self.index._gateway_root, scope="gateway")

    def _publish(self, owner, kind, due, *, force=False):
        key = (owner, kind)
        if due is None and key not in self._armed and not force:
            return
        previous = self._armed.get(key)
        if not force and previous is not None and due is not None and max(previous, due) <= time.time():
            return  # 已到期但未推进：留给backstop，不反复重排过去时间自激唤醒。
        if force or key not in self._armed or self._armed[key] != due:
            self.timer.schedule(key, due)
            self.index.note_deadline(owner, kind, due, revision=next_hint_revision())
            if kind == "scheduler_due":
                with self._due_work_lock:
                    self._note_scheduler_warmup(owner, due)
            if due is None:
                self._armed.pop(key, None)
            else:
                self._armed[key] = due

    def _arm_scheduler_warmup(self, *, consumed=False):
        # 共用原到期提示锁和后台主拍的事件。只设一个最近时间，不重复重排同一截止点。
        first = self._warm_due.first()[0] - SCHEDULER_WARM_LEAD_SECONDS if self._warm_due else None
        if consumed and first is not None:
            first = max(first, time.time() + _COLD_OWNER_WARMUP_WAIT_SECONDS)
        if first != self._warm_at:
            self._warm_at = first
            self.timer.schedule(("scheduler-warm", "runtime_wake"), first)

    def _note_scheduler_warmup(self, owner, due):
        if due is None or due <= time.time():
            self._warm_due.discard(owner)
            self._warm_latest.discard(owner)
        else:
            # 容量等于原通知上限。只放弃最远的预热提示，真正的到期定时器和登记不变。
            if owner not in self._warm_due and len(self._warm_due) >= self._due_work_limit:
                last, key = self._warm_latest.first()
                if -last <= due:
                    return
                self._warm_due.discard(key)
                self._warm_latest.discard(key)
            self._warm_due.put(owner, due)
            self._warm_latest.put(owner, -due)
        self._arm_scheduler_warmup()

    def take_scheduler_warmups(self, *, now, limit):
        if self._warm_at is None or now < self._warm_at:
            return []
        ready = []
        with self._due_work_lock:
            for _ in range(min(limit, len(self._warm_due))):
                due, key = self._warm_due.first()
                if due > now + SCHEDULER_WARM_LEAD_SECONDS:
                    break
                self._warm_due.discard(key)
                self._warm_latest.discard(key)
                if due > now:
                    ready.append((key, due))
            self._arm_scheduler_warmup(consumed=True)
        return ready

    def _due_changed(self, owner, wake_before):
        """权威提交只排入通知，较早期限经轻量计时器立即提示原到期领取端。"""
        with self._due_work_lock:
            if self._closed_event.is_set():
                return
            self._scheduler_changes += 1
            if self._due_notice_inflight is not None and self._due_notice_inflight[0] == owner:
                self._due_notice_inflight = (owner, self._scheduler_changes)
            self._remember_due_work(self._due_notices, owner, self._scheduler_changes)
            if wake_before is not None and (
                self._due_fast_at is None or self._due_fast_at <= time.time() or wake_before < self._due_fast_at
            ):
                self._due_fast_at = wake_before
                self.timer.schedule(("scheduler-commit", "scheduler_due"), wake_before)

    def _enqueue_later_due(self, owner, due, confirmed_at):
        with self._due_work_lock:
            if self._closed_event.is_set():
                return
            queued = self._due_later.get(owner)
            if queued is None or confirmed_at > queued[1]:
                self._remember_due_work(self._due_later, owner, (due, confirmed_at))

    def _remember_due_work(self, pending, owner, work):
        pending[owner] = work
        if len(pending) > self._due_work_limit:
            pending.popitem(last=False)  # 任一溢出项仍由已提交的原到期行覆盖。
        self._due_work_event.set()

    def _run_due_work(self):
        """单工位交替消费后置投影和通知，不能占用到期领取或 owner 事务的线程。"""
        from ..agent.io.sqlite_pool import SQLITE_POOLED_CAPACITY_WAIT_SECONDS

        # 连接池准入和实际 SQL 各有一段资源预算，均不借用已经结束的 owner 写片。
        budget = max(self._continuation_floor, 2 * SQLITE_POOLED_CAPACITY_WAIT_SECONDS)
        while not self._closed_event.is_set():
            self._due_work_event.wait(self._pickup_pressure.retry_delay())
            with self._due_work_lock:
                later = self._due_later.popitem(last=False) if self._due_later else None
                notice = self._due_notices.popitem(last=False) if self._due_notices else None
                self._due_notice_inflight = notice
                if not self._due_later and not self._due_notices:
                    self._due_work_event.clear()
            if self._closed_event.is_set():
                return
            if later:
                owner, (due, confirmed_at) = later
                self._perform_later_due_work(owner, due, confirmed_at, budget)
            if notice and not self._closed_event.is_set():
                self._refresh_due_notice(*notice, budget)
            if not self._closed_event.is_set() and (key := self._pickup_pressure.due_notice()):
                self._deliver_pickup_notice(key)

    def _deliver_pickup_notice(self, key):
        from ..agent.conversation.background_delivery import deliver_pickup_pressure
        from ..agent.scheduler.monitor_attention import NOTICE_RETRY_SECONDS

        try:
            sent = deliver_pickup_pressure(self.base, key)
        except Exception as exc:  # 附加通知失效不能阻断到期投影或使工位退出。
            logging.getLogger(__name__).warning(
                "GATEWAY_PICKUP_NOTICE_DEFERRED error_type=%s next_action=retry_local_admin", type(exc).__name__)
            sent = False
        self._pickup_pressure.finish_notice(key, sent=sent, retry_seconds=NOTICE_RETRY_SECONDS)

    def _perform_later_due_work(self, owner, due, confirmed_at, budget):
        provider, kind, identity = owner
        try:
            self.due_index.publish_later_due(
                {"provider": provider, "kind": kind, "id": identity}, due,
                confirmed_at=confirmed_at, deadline=time.monotonic() + budget,
            )
        except Exception as exc:
            cause = exc.__cause__ or exc
            code = getattr(cause, "sqlite_errorcode", None)
            contended = isinstance(cause, BlockingIOError) or (
                type(code) is int and code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
            )
            reason = "SCHEDULER_LATER_DUE_WORK_DEFERRED" if contended else "SCHEDULER_LATER_DUE_WORK_FAILED"
            logging.getLogger(__name__).warning(
                "%s error_type=%s sqlite_errorcode=%s effect_outcome=lease_committed "
                "prior_projection=covered next_action=recheck_due_projection",
                reason, type(cause).__name__, code, exc_info=not contended,
            )

    def _read_owner_due(self, owner, budget):
        from ..agent.io.projection_read_error import ProjectionReadUnavailableError

        deadline = time.monotonic() + budget
        # 写者换代只让这一次只读核实落空；不重读就只能等到期租约兜底（约 30 秒）。有界短停，关停即止。
        for pause in (0.01, 0.02, 0.04):
            try:
                return self.due_index.next_due_at(owner, deadline=deadline)
            except ProjectionReadUnavailableError as exc:
                if (exc.retryable is not True or exc.reason not in ("projection_generation_changed", "sqlite_read_busy")
                        or time.monotonic() + pause >= deadline or self._closed_event.wait(pause)):
                    raise
        return self.due_index.next_due_at(owner, deadline=deadline)

    def _refresh_due_notice(self, owner, generation, budget):
        publishing = False
        try:
            due = self._read_owner_due(owner, budget)
            with self._notice_lock:
                if self._closed:
                    return
                with self._due_work_lock:
                    if self._due_notice_inflight != (owner, generation):
                        return  # 读期间有新提交或 owner 已退役，旧观察不布防。
                    key = (owner, "scheduler_due")
                    previous = self._armed.get(key)
                    # 仍读权威到期行。只省去已经布防且尚未到点的同一时刻，过期、撤销照常传递。
                    if due is not None and previous == due and due > time.time():
                        return
                    if previous != due:
                        self._note_scheduler_warmup(owner, due)
                    self.timer.schedule(key, due)
                    revision = next_hint_revision()
                    if due is None:
                        self._armed.pop(key, None)
                    else:
                        self._armed[key] = due
                        publishing = True
            self.index.note_deadline(owner, "scheduler_due", due, revision=revision)
        except Exception as exc:
            if publishing:
                # 定时器照常叫醒，只撤回没有成功登记的去重依据。
                with self._notice_lock:
                    if self._armed.get(key) == due:
                        self._armed.pop(key, None)
            self._hint_failures += 1
            logging.getLogger(__name__).warning(
                "SCHEDULER_DUE_NOTICE_REFRESH_FAILED error_type=%s effect_outcome=projection_committed "
                "next_action=authoritative_due_backstop", type(exc).__name__, exc_info=True,
            )

    def _runtime_owner(self, path):
        # 提交线程只做路径匹配。真正打开时由只读连接验证目录、文件和数据库代次。
        relative = Path(path).absolute().parent.relative_to(self._runtime_owners_dir).parts
        if len(relative) == 2 and relative[0] == "local":
            return ("local", "main" if relative[1] == "main" else "user", relative[1])
        if len(relative) == 4 and relative[0] == "providers" and relative[2] in ("users", "groups"):
            return (relative[1], "user" if relative[2] == "users" else "group", relative[3])
        raise ValueError("wake source is not a canonical owner database")

    def _runtime_changed(self, path, revision):
        try:
            owner = self._runtime_owner(path)
        except ValueError:
            return
        self._enqueue_runtime_notice(owner, path, revision, changed=True)

    def planner_pending(self):
        with self._due_work_lock:
            return bool(self._planner_runtime or self._planner_overflow)

    def take_planner_runtime(self, limit):
        with self._due_work_lock:
            notices = self._planner_runtime
            overflow, self._planner_overflow = self._planner_overflow, False
            return [notices.popitem(last=False)[0] for _ in range(min(limit, len(notices)))], overflow

    def _enqueue_runtime_notice(self, owner, path, revision, *, changed):
        with self._due_work_lock:
            if self._closed_event.is_set():
                return
            queued = self._runtime_notices.get(owner)
            if queued is not None and (not changed or revision <= queued.revision):
                return
            inflight = self._runtime_notice_inflight
            if inflight is not None and inflight[0] == owner:
                if not changed or revision <= inflight[1]:
                    return
                self._runtime_notice_inflight = None
            if changed:
                self._runtime_verified.pop(owner, None)
                self._runtime_discovered.pop(owner, None)
                self._runtime_notices[owner] = _RuntimeWakeNotice(path, revision)
                self._planner_runtime[owner] = None
                self.planner_bell.set()
                if len(self._planner_runtime) > self._due_work_limit:
                    self._planner_runtime.popitem(last=False)
                    self._planner_overflow = True
            elif len(self._runtime_notices) < self._due_work_limit:
                self._runtime_discovered.setdefault(owner, _RuntimeWakeNotice(path, revision))
            if len(self._runtime_notices) + len(self._runtime_discovered) > self._due_work_limit:
                if self._runtime_discovered:
                    self._runtime_discovered.popitem(last=False)
                else:
                    self._runtime_notices.popitem(last=False)
                    self.events["runtime_wake"].set()  # 通知超限时立即交给原有界发现。
            if not (self._runtime_notices or self._runtime_discovered):
                return
            self._runtime_work_event.set()

    def _run_runtime_work(self):
        from ..agent.io.sqlite_pool import SQLITE_POOLED_CAPACITY_WAIT_SECONDS

        while not self._closed_event.is_set():
            self._runtime_work_event.wait()
            with self._due_work_lock:
                if self._closed_event.is_set():
                    return
                if self._runtime_notices:
                    owner, notice = self._runtime_notices.popitem(last=False)
                    pending, changed = self._runtime_notices, True
                elif self._runtime_discovered:
                    owner, notice = self._runtime_discovered.popitem(last=False)
                    pending, changed = self._runtime_discovered, False
                else:
                    self._runtime_work_event.clear()
                    continue  # 等待唤醒到入锁之间，该 owner 可能已经被忘记。
                inflight = self._runtime_notice_inflight = (owner, notice.revision)
                if not (self._runtime_notices or self._runtime_discovered):
                    self._runtime_work_event.clear()
            continuation = None
            try:
                continuation = self._refresh_runtime(owner, notice, changed, SQLITE_POOLED_CAPACITY_WAIT_SECONDS)
            except Exception as exc:
                self._hint_failures += 1
                logging.getLogger(__name__).warning(
                    "RUNTIME_WAKE_NOTICE_REFRESH_FAILED error_type=%s effect_outcome=wake_committed "
                    "next_action=authoritative_wake_backstop", type(exc).__name__, exc_info=True,
                )
            finally:
                with self._due_work_lock:
                    if self._runtime_notice_inflight == inflight:
                        self._runtime_notice_inflight = None
                        if continuation is not None:
                            self._continue_runtime_notice(owner, pending, continuation, changed=changed)

    def _continue_runtime_notice(self, owner, pending, continuation, *, changed):
        if len(self._runtime_notices) + len(self._runtime_discovered) >= self._due_work_limit:
            if not changed:
                return
            if self._runtime_discovered:
                self._runtime_discovered.popitem(last=False)
            else:
                self.events["runtime_wake"].set()
                return  # 等新提交的通知先完成，原发现会重新接手旧页。
        pending[owner] = continuation
        self._runtime_work_event.set()

    _runtime_source_version = staticmethod(_runtime_file_version)

    # 函数用途: 只在原后台提交门内合写空户摘要；交接或存储故障时放弃本页，不延后任何唤醒。
    def _flush_empty_wakes(self):
        book = self._runtime_empty
        if not book.pending:
            return
        try:
            _commit_gateway_background(self._runtime_control, book.flush, owner="local/main",
                                       watermark="runtime_wake_empty")
        except BackgroundCommitRefused:
            # keep: 交接期间没有落盘权，下次启动重新查这一页即可。
            book.pending.clear()
        except (OSError, ValueError) as exc:
            self._hint_failures += 1
            _print_gateway_loop_error("runtime_wake.empty_write", str(book.root.joinpath(*book.parts)), exc)

    # 函数用途: 在原通知锁内记录本轮完整观察，用读视图的容量，避免活跃池轮转挤掉整轮冷户。
    def _remember_runtime_proof(self, owner, proof):
        self._runtime_verified.pop(owner, None)
        if proof is not None:
            self._runtime_verified[owner] = proof
            if len(self._runtime_verified) > _GATEWAY_VIEW_MARKS_MAX_COUNT:
                self._runtime_verified.popitem(last=False)

    def _refresh_runtime(self, owner, notice, changed, budget):
        from ..agent.io.projection_read_error import ProjectionReadUnavailableError
        from ..agent.runtime_db.input_lifecycle import (
            remember_runtime_wake_candidate,
            runtime_wake_ready_at,
        )
        from ..agent.runtime_db.repository import RuntimeRepository

        path, revision = notice.path, notice.revision
        version = self._runtime_source_version(path)
        proof = None
        if notice.cursor is None and not notice.restarted and _runtime_version_settled(version):
            # 已布防的将来到期项由原时钟叫醒。新提交、被忘记或分页中断都必须重新读取。
            proof = (path, version)
            with self._due_work_lock:
                armed = self._runtime_armed.get(owner)
                # Windows 的写时间可能等句柄关闭才更新，未来期限仍要问库里有没有更早的一项。
                if (not changed and self._runtime_verified.get(owner) == proof
                        and (armed is None or (os.name != "nt" and armed > time.time()))):
                    self._runtime_verified.move_to_end(owner)
                    return
        source_version = notice.source_version or version
        source_identity = source_version[0][:2] if source_version[0] is not None else None
        current_identity = version[0][:2] if version[0] is not None else None
        # 只复用冷访查空的结果。写通知和续页始终问原库，跨启动仍由下方原入口清掉过期的期限。
        empty_token = None
        book = self._runtime_empty
        if (not changed and proof is not None and current_identity is not None
                and book.root is not None and os.name != "nt"):
            if not book.loaded:
                try:
                    book.load()
                except (OSError, ValueError) as exc:
                    self._hint_failures += 1
                    _print_gateway_loop_error("runtime_wake.empty_read", str(book.root.joinpath(*book.parts)), exc)
            empty_token = book.token(owner, path, version)

        def is_current():
            with self._due_work_lock:
                return not self._closed_event.is_set() and self._runtime_notice_inflight == (owner, revision)

        row, next_cursor = None, None
        if current_identity is not None and source_identity == current_identity and empty_token not in book.known:
            repo = RuntimeRepository(path, read_only=True, existing_only=True)
            deadline = time.monotonic() + budget
            try:
                row, next_cursor = repo.runtime_wake_page(cursor=notice.cursor, deadline=deadline)
            except ProjectionReadUnavailableError as exc:
                # 冷 owner 没有已挂的调度器，错过提交提示可能要等下一次磁盘发现。只重读本页，不重放提交。
                pause = 0.01
                if (not changed or exc.retryable is not True or exc.reason != "projection_generation_changed"
                        or time.monotonic() + pause >= deadline):
                    raise
                if self._closed_event.wait(pause) or not is_current():
                    return
                if time.monotonic() >= deadline:
                    raise
                row, next_cursor = repo.runtime_wake_page(cursor=notice.cursor, deadline=deadline)
            if notice.cursor is not None or next_cursor is not None:
                # 单页已经在同一只读快照定标；只有跨页才需复核源代次。
                version = self._runtime_source_version(path)
                current_identity = version[0][:2] if version[0] is not None else None

        with self._due_work_lock:
            if self._closed_event.is_set() or self._runtime_notice_inflight != (owner, revision):
                return
            if version != source_version:
                if changed and (not notice.restarted or next_cursor is None or source_identity != current_identity):
                    # 首次重扫和有疑问的终态都让原发现复核前缀；发现工作本身不再自激。
                    self.events["runtime_wake"].set()
                if not notice.restarted:
                    return _RuntimeWakeNotice(path, revision, restarted=True)
                if source_identity != current_identity or row is None:
                    return  # 跨库游标、跨快照的空结果都不能覆盖原有提示。
            if next_cursor is not None:
                # 同一数据库持续写入时保留已有最早候选，游标仍按原顺序让出工位。
                return _RuntimeWakeNotice(path, revision, next_cursor, source_version, notice.restarted)
            due = runtime_wake_ready_at(row)
            remember_runtime_wake_candidate(path, row["wake_id"] if row is not None else None)
            previous = self._runtime_armed.get(owner)
            if not changed and previous is not None and due is not None and (
                previous == due or max(previous, due) <= time.time()
            ):
                # 刚写过的库在布防时还不能取证。以后期限相同，第一次看稳了就能记下。
                self._remember_runtime_proof(owner, proof if previous == due else None)
                # 已过期又没有新写入，交给原扫描兜底，避免通知自激。
                return
        try:
            self.index.note_deadline(
                owner, "runtime_wake", due, revision=revision, timeout=budget, is_current=is_current,
                clear_existing=not changed and due is None and previous is None,
            )
        except BlockingIOError:  # keep: 网关库的写权正被别人拿着，budget 已经等满；提示留在队里接着登记，不丢给一分钟后的兜底扫描
            return notice
        with self._due_work_lock:
            if self._closed_event.is_set() or self._runtime_notice_inflight != (owner, revision):
                return
            self.timer.schedule((owner, "runtime_wake"), due)
            self._remember_runtime_proof(owner, proof if version == source_version else None)
            if due is None:
                self._runtime_armed.pop(owner, None)
            else:
                self._runtime_armed[owner] = due
        if due is None and empty_token is not None and book.note(empty_token):
            self._flush_empty_wakes()

    def refresh_scheduler(self, *, made_progress=False):
        # 全局最小值只重建一个提示，不全表取快照；原claim分页仍是唯一领取路径。
        with self._notice_lock:
            if not self._closed:
                due = self.due_index.next_due_at(conservative_legacy=True)
                if due is not None and due <= time.time() and not made_progress:
                    due = time.time() + self.backstop
                self.timer.schedule(("scheduler-backstop", "scheduler_due"), due)

    def forget_owner(self, owner):
        with self._notice_lock:
            with self._due_work_lock:
                self._due_notices.pop(owner, None)
                self._note_scheduler_warmup(owner, None)
                self._due_later.pop(owner, None)
                if self._due_notice_inflight is not None and self._due_notice_inflight[0] == owner:
                    self._due_notice_inflight = None
                self._runtime_notices.pop(owner, None)
                self._planner_runtime.pop(owner, None)
                self._runtime_discovered.pop(owner, None)
                if not (self._runtime_notices or self._runtime_discovered):
                    self._runtime_work_event.clear()
                if self._runtime_notice_inflight is not None and self._runtime_notice_inflight[0] == owner:
                    self._runtime_notice_inflight = None
                self._runtime_armed.pop(owner, None)
                self._runtime_verified.pop(owner, None)
                self.timer.cancel((owner, "runtime_wake"))
            self._continuation_seen.pop(owner, None)
            self._deadline_proofs.pop(owner, None)
            for kind in self.events:
                if kind == "runtime_wake":
                    continue
                key = (owner, kind)
                self.timer.cancel(key)
                self._armed.pop(key, None)

    # 函数用途: 同一发现页共用已通过只读核验的行，不在逐户检查文件期间持有连接或通知锁。
    def _prepare_discovery_schedule(self, owners):
        from ..agent.scheduler.source_owner_index import SourceOwnerIndexError
        from ..agent.user_space.owner_resolver import owner_identity_from_config

        base = owner_identity_from_config(self.base.config)
        revision = self._scheduler_changes
        try:
            # 先取代次再读页。1208 或另一进程提交不会推进本进程的通知序号，且可能只改了 WAL。
            generation = _runtime_file_version(self.due_index.path)
            page = self.due_index.discovery_schedule(owners, (base.provider, base.owner_kind, base.owner_id))
        except (SourceOwnerIndexError, OSError, ValueError) as exc:
            self._source_repair_failed = True
            logging.getLogger(__name__).warning("SCHEDULER_DISCOVERY_PAGE_UNAVAILABLE path=%s reason=%r "
                                                "改为逐户核实，请检查调度索引和日志权限", self.due_index.path, exc)
            return
        step_looks.look_again(("discovery schedule", self), lambda: (revision, generation, page, dict(page.dues)))

    # 函数用途: 页内布防前现查主库及日志，代次不符就让原读口按本人主键取值，不能用同一步缓存的元数据。
    def _discovery_schedule(self, *, generation=None):
        saved = step_looks.once(("discovery schedule", self), lambda: None)
        if saved is not None and self._scheduler_changes == saved[0]:
            try:
                if generation is None:
                    generation = _runtime_file_version(self.due_index.path)
                if generation == saved[1]:
                    return saved[2], saved[3]
            except (OSError, ValueError) as exc:
                self._source_repair_failed = True
                logging.getLogger(__name__).warning("SCHEDULER_DISCOVERY_GENERATION_UNREADABLE path=%s reason=%r "
                                                    "本页未复用，请检查调度库及日志权限", self.due_index.path, exc)
            step_looks.forget(("discovery schedule", self))
        return None, {}

    def note_owner(self, owner, home):
        from ..agent.runtime_db.schema import runtime_db_path

        # 新恢复I/O不持提示堆锁；纯投影不构造业务Agent。
        from ..agent.scheduler.source_owner_index import SourceOwnerIndexError
        from ..agent.scheduler.source_owner_recovery import repair_source_owner

        with self._notice_lock:
            if self._closed:
                return
        epoch = None
        try:
            try:
                page, dues = self._discovery_schedule()
                epoch = page.epoch if page is not None else self.due_index.source_projection_epoch()
                if epoch != self._source_repair_epoch:
                    self._source_repair_epoch = epoch
                    self._source_repair_failed = True
                recovering = owner not in dues if page is not None else not self.due_index.source_discovery_ready()
            except SourceOwnerIndexError:
                self._source_repair_failed = True  # 当前页可能不是全轮起点，先拒绝签完成。
                recovering = True
            if recovering:
                repair_source_owner(self.due_index, self.home.root, owner, home)
        except Exception:
            self._source_repair_failed = True
            raise
        with self._notice_lock:
            if self._closed:
                return
            self._enqueue_runtime_notice(owner, runtime_db_path(home), next_hint_revision(), changed=False)
            _, dues = self._discovery_schedule()
            due = dues[owner] if owner in dues else self.due_index.next_due_at(owner)
            self._publish(owner, "scheduler_due", due)
            self.note_maintenance(owner, home)
            if (not recovering and not self._source_repair_failed and epoch == self._source_repair_epoch
                    and self._armed.get((owner, "scheduler_due")) == due):
                return epoch, due

    def note_quiet_owners(self, owners):
        """读源没变的一页 owner：到期行只查一次库并照常布防。返回已核对的 owner，其余由发现器逐户完整登记。"""
        from ..agent.scheduler.source_owner_index import SourceOwnerIndexError

        # 读取与布防同在提示锁内：之后的提交通知只会排在本次布防后面，旧时刻盖不掉新时刻。
        with self._notice_lock:
            # 维护续片中的 owner 期限随时间和本进程预约移动，仍须逐轮重算；其余期限来自已签名的文件，
            # 本进程的索引升级提示仍在原半小时复核时补上。
            owners = [owner for owner in owners if owner not in self._continuation_seen]
            if self._closed or not owners:
                return {}
            try:
                generation = _runtime_file_version(self.due_index.path)
                page, scheduled = self._discovery_schedule(generation=generation)
                dues = (self.due_index.quiet_due_page(owners) if page is None
                        else {owner: scheduled[owner] for owner in owners if owner in scheduled})
            except (SourceOwnerIndexError, OSError, ValueError) as exc:
                self._source_repair_failed = True
                logging.getLogger(__name__).warning("SCHEDULER_QUIET_PAGE_UNAVAILABLE path=%s reason=%r "
                                                    "改为逐户登记，请检查调度索引和日志权限", self.due_index.path, exc)
                return {}
            # 空且未布防的行在批读处已核完。真正要布防或撤销时，上一户写活动库期间可能又有提交。
            for owner in owners:
                if owner not in dues or (dues[owner] is None and (owner, "scheduler_due") not in self._armed):
                    continue
                try:
                    if generation != _runtime_file_version(self.due_index.path):
                        current = self.due_index.quiet_due_page((owner,))
                        if owner not in current:
                            del dues[owner]
                            continue
                        dues[owner] = current[owner]
                except (SourceOwnerIndexError, OSError, ValueError) as exc:
                    del dues[owner]
                    self._source_repair_failed = True
                    logging.getLogger(__name__).warning("SCHEDULER_QUIET_ROW_UNAVAILABLE path=%s owner=%r reason=%r "
                                                        "本户重新登记，请检查调度索引和日志权限", self.due_index.path, owner, exc)
                    continue
                due = dues[owner]
                self._publish(owner, "scheduler_due", due)
            return dues

    # 函数用途: 文件和到期行已核对。已交给维护车道的到期项不能再提前，其余仍按原时刻检查进程内提示。
    def _renew_quiet_maintenance(self, owner, home):
        with self._notice_lock:
            due = self._armed.get((owner, "maintenance"))
            if self._closed or due is not None and due <= time.time():
                return
        self.note_maintenance(owner, home)

    # 函数用途: base 的维护没到期，看一眼期限依据的文件就能证明；只给到点的抽查用，到期、有提示、上一拍没做完的都不走这里。
    def base_untouched(self, now) -> bool:
        return self.maintenance_settled(("local", "main", "main"), self.home.owner_home_dir, now)

    # LLM: 期限只由 maintenance_deadline_generation 列出的文件算出：一个都没变、布防的时刻没到，重算也还是没到期。他提问、
    #   聊天、被唤醒都不动这些文件。续片中的 owner 期限随时间移动，照旧重算；到点才变的退避由半小时一次的重算补上。
    # 函数用途: 这个人的维护没到期，不打开他的任何文件就能证明；证明不了时答 False。
    def maintenance_settled(self, owner, home, now) -> bool:
        from ..agent.user_space.owner_maintenance import maintenance_deadline_generation

        with self._notice_lock:
            due, proof = self._armed.get((owner, "maintenance")), self._deadline_proofs.get(owner)
            if (self._closed or proof is None or time.monotonic() >= proof[1] or owner in self._continuation_seen
                    or due is not None and due <= now):
                return False
        return maintenance_deadline_generation(Path(home)) is proof[0]

    def _source_current(self):
        if (not self._source_repair_failed and self._source_repair_epoch == self.due_index.source_projection_epoch()
                and self.due_index.source_discovery_ready()):
            return self._source_repair_epoch
        return None

    def _source_sweep_complete(self, successful):
        from ..agent.scheduler.source_owner_recovery import repair_source_owner
        from ..agent.user_space.owner_resolver import owner_identity_from_config

        page, _ = self._discovery_schedule()
        if page is not None and page.base_ready and page.complete and self._source_repair_epoch == page.epoch:
            self._source_repair_failed = False
            return
        epoch = self.due_index.source_projection_epoch()
        if epoch != self._source_repair_epoch:
            self._source_repair_epoch = epoch
            self._source_repair_failed = True
        if successful and not self._source_repair_failed:
            owner = owner_identity_from_config(self.base.config)
            repair_source_owner(self.due_index, self.home.root,
                (owner.provider, owner.owner_kind, owner.owner_id), self.home.owner_home_dir)
            self.due_index.mark_source_discovery_complete(expected_epoch=self._source_repair_epoch)
        self._source_repair_failed = False

    def note_maintenance(self, owner, home, *, not_before=None, startup_not_before=None):
        from ..agent.owner_wake_discovery import _SETTLED_RECHECK_SECONDS
        from ..agent.user_space import kept_files
        from ..agent.user_space.owner_maintenance import maintenance_deadline_generation

        current = time.time()
        if not_before is None and startup_not_before is None and self.maintenance_settled(owner, home, current):
            return False
        with owner_maintenance_target(home, writing=False) as current_owner:
            if not current_owner:
                with self._notice_lock:
                    if not self._closed:
                        self._publish(owner, "maintenance", None)
                return
        # 代次先于读取拿到：算的途中有人改，下一次就对不上。
        proof = maintenance_deadline_generation(Path(home)), time.monotonic() + _SETTLED_RECHECK_SECONDS
        # 期限的几处来源各自要问本人库里的见证，这一次只开一回库。
        with kept_files.readonly_probe_scope(Path(home), scope="user"):
            due = self._maintenance_deadline(owner, Path(home), current, not_before)
        if due is not None and startup_not_before is not None:
            due = max(due, startup_not_before)
        with self._notice_lock:
            if not self._closed:
                self._publish(owner, "maintenance", due)
                self._deadline_proofs[owner] = proof
        # 复用刚读出的同一份期限，不为优先队列再读一次策略、配额和维护回执。
        return due is not None and due <= current

    # 函数用途: 这个 owner 下一次该维护的时刻：留存、索引升级、退役迁移里最早的一个；都没有时为 None。
    def _maintenance_deadline(self, owner, home, current, not_before):
        from ..agent.local_storage.fts_upgrade import next_upgrade_at
        from ..agent.user_space.owner_maintenance import (
            maintenance_schedule_marker,
            retirement_retry_at,
        )

        marker = maintenance_schedule_marker(home)
        due = owner_retention_maintenance_at(home, now=current, marker=marker)
        if due is not None:
            # 积压通道游标确有前进的续片排在一个续片间隔之后（未来时刻才会真正布防）；其余到期仍交扫描间隔兜底，不自激。
            continuation = self._continuation_due(owner, marker, current)
            if continuation is not None and due <= current:
                due = continuation
        index_due = next_upgrade_at(home, marker, current)
        if index_due is not None:
            # FTS 预算只延后索引，owner 续作仍按自己的到期时间唤醒。
            if not_before is not None:
                index_due = max(index_due, not_before)
            due = index_due if due is None else min(due, index_due)
        # 已开始的退役迁移按自己的退避到期；维护拍只看索引头部，这一期限也须发表。
        retire_due = retirement_retry_at(home, now=current)
        if retire_due is not None:
            due = retire_due if due is None else min(due, retire_due)
        return due

    # LLM: 续片间隔 = 本拍线程 CPU / 份额 − 本拍墙钟（与存储迁移片后节流同式），下限一个维护分片的协作时间、上限扫描间隔；
    #   份额 0 时清空，续片回到扫描间隔节拍。只由维护线程在每拍结束后调用。
    # 函数用途: 按维护线程上一拍的 CPU 与墙钟更新积压续片的排期间隔。
    def note_maintenance_tick(self, cpu: float, wall: float) -> None:
        if self._continuation_share <= 0:
            self._continuation_pause = None
            return
        pause = max(self._continuation_floor, cpu / self._continuation_share - wall)
        self._continuation_pause = min(pause, self.backstop)

    # LLM: 推进只认积压通道自己的游标较上次观察真的变了（本进程首次观察该 owner 算一次推进）。部分维护的进度摘要
    #   会被无关的扫描游标交替改写、停滞标记可能永不置位，不能作推进依据。同一份标记（维护代次未变，例如同一拍的
    #   再次通知或发现扫描重读）沿用该代次的决定，不把同一推进算两次；过去的决定时刻由 _publish 交扫描间隔兜底。
    # 函数用途: 返回本 owner 积压续片的加速到期时刻；无推进、非积压、份额为 0 或标记无维护代次时为 None。
    def _continuation_due(self, owner, marker, current):
        epoch = marker.get("maintenance_epoch")
        if marker.get("maintenance_partial") is not True or type(epoch) is not int:
            with self._notice_lock:
                self._continuation_seen.pop(owner, None)
            return None
        cursors, backlog = _backlog_lanes(marker)
        with self._notice_lock:
            seen = self._continuation_seen.get(owner)
            if backlog and seen is not None and seen[0] == epoch:
                return seen[2]
            pause = self._continuation_pause
            pin = cursors.get("pins:projection")
            last = seen[1].get("pins:projection") if seen else None
            moved = pin and (not last or pin[0] == last[0] and pin[1] > last[1])
            advanced = marker.get("maintenance_partial_stalled") is not True and (moved or any(
                kind in cursors and (seen is None or seen[1].get(kind) != cursors[kind])
                for kind in backlog - {"pins:projection"}))
            due = current + pause if pause is not None and advanced else None
            self._continuation_seen[owner] = (epoch, cursors, due)
            if due is not None and moved:
                # 退役等工作已到期时，过去的 owner 期限不再响铃；本拍有推进才另约一次共用唤醒。
                self.timer.schedule(("pins:projection", "maintenance"), due)
            return due


# 片预算用尽、仍有待续工作的通道延后原因（既有通道回执词表）；无原因的未完成同样是待续工作。
#   工具输出通道的主索引分片压缩与偏移页分片续建同样是本通道的待续工作；是否加速仍只看通道游标是否真的前进。
_BUDGET_BOUND_REASONS = frozenset({"budget_exhausted", "budget", "byte_budget",
                                   "tool_output_index_compaction", "tool_output_offset_pages"})
# 不算推进的游标键（与 owner 维护进度摘要同一口径）：另有时刻键（*_at）；旧库改建回执是事实不是待办。
_NON_PROGRESS_KEYS = frozenset({"maintenance_epoch", "pressure", "legacy_rebuild", "oldest_due_age_seconds"})


# 函数用途: 递归去掉游标里不算推进的键，只留位置事实。
def _settled_progress(value):
    if isinstance(value, dict):
        return {key: _settled_progress(item) for key, item in value.items() if not (isinstance(key, str) and (
            key.endswith("_at") or key in _NON_PROGRESS_KEYS))}
    if isinstance(value, (list, tuple)):
        return [_settled_progress(item) for item in value]
    return value


def _lane_has_backlog(report):
    if not isinstance(report, dict) or report.get("complete") is not False:
        return False
    reason = report.get("deferred_reason")
    if reason is not None:
        return isinstance(reason, str) and reason in _BUDGET_BOUND_REASONS
    # 无计量的旧回执沿用未完成合同。当前回执明确零工作时由普通扫描复查。
    return not ("items" in report or "bytes" in report) or any(
        type(value) is int and value > 0 for value in (report.get("items"), report.get("bytes"), report.get("backlog")))


# LLM: 已出队通道、仅待复核投影来源和外部等待交普通扫描。游标去掉时刻键及事实回执再比较。
# 函数用途: 从 owner 维护标记取出各存储通道的游标文本与本片的积压通道集合。
def _backlog_lanes(marker: dict) -> tuple[dict, frozenset]:
    storage = marker.get("storage_maintenance")
    if not isinstance(storage, dict):
        storage = {}
    reports, cursors = storage.get("lane_reports"), storage.get("cursors")
    if not isinstance(reports, dict) or not isinstance(cursors, dict):
        reports, cursors = {}, {}  # 首片可能只发布了独立打包续点
    pending = storage.get("pending_kinds")
    checks = storage.get("projection_check_pending")
    backlog = frozenset(kind for kind, report in reports.items()
                        if (not isinstance(pending, list) or kind in pending)
                        and (not isinstance(checks, list) or kind not in checks)
                        and _lane_has_backlog(report))
    # 成对打包单独记续点。只在还有下页且游标前进时，和其它积压一样按本拍 CPU 份额续作。
    packing = storage.get("task_record_pack")
    if isinstance(packing, dict) and packing.get("pending") is True and isinstance(packing.get("cursor"), dict):
        cursors = {**cursors, "task_record_pack": packing["cursor"]}
        backlog |= {"task_record_pack"}
    observed = {kind: json.dumps(_settled_progress(cursor), sort_keys=True, default=str)
                for kind, cursor in cursors.items()}
    pin = marker.get("retention_pin_pacing")
    if (marker.get("retention_scan_partial") is True and isinstance(pin, dict) and "source" not in pin
            and isinstance(pin.get("generation"), str) and pin["generation"]
            and type(pin.get("validated")) is int and pin["validated"] > 0):
        observed["pins:projection"] = (pin["generation"], pin["validated"])
        backlog |= {"pins:projection"}
    return observed, backlog


class _HintedStopWait:
    """只替换原循环的等待；扫描体、异常退避与启动安全检查保持原样。"""
    def __init__(self, stop, event, backstop, closed_event, between=None):
        self.stop, self.event, self.backstop = stop, event, backstop
        self.closed_event = closed_event
        self.between = between

    def is_set(self):
        return self.stop.is_set() or self.closed_event.is_set()

    def wait(self, seconds):
        if self.is_set():
            return True
        delay = max(self.backstop, seconds)
        if self.between is not None:
            return self.between(self.event, delay, self.is_set)
        return self.event.wait(delay)


def _run_hinted_controller(controller, stop_event, site):
    hints = getattr(controller, "_wake_hints", None)
    between = getattr(controller, "_wait_with_k2a", None)
    if hints is None:
        if between is not None:
            stop_event = _HintedStopWait(stop_event, stop_event, 0, stop_event, between)
        wait = getattr(controller, "_scheduler_history_wait", None)
        if wait is None:
            _run_loop_with_backoff(stop_event, controller.tick, site)
        else:
            _run_loop_with_backoff(stop_event, controller.tick, site, success_wait=wait)
        return
    event = controller._wake_event
    cpu_started, paid_at = _thread_time(), 0.0

    def tick():
        nonlocal cpu_started, paid_at
        if stop_event.is_set() or hints._closed_event.is_set():
            return None
        # 先清事件再读权威源：扫描期间到达的通知保留到下一轮。
        event.clear()
        before = hints._scheduler_changes
        wall_started = max(time.monotonic(), paid_at)  # 被别的通知提前唤醒时，上一拍少等的时间仍计入本拍。
        maintaining = controller._hint_kind == "maintenance" and hints._continuation_share > 0
        with pin_maintenance_scope(stop_event if maintaining else None):
            result = controller.tick()
        try:
            if controller._hint_kind == "scheduler_due":
                hints.refresh_scheduler(made_progress=hints._scheduler_changes > before)
            else:
                hints.note_maintenance_tick(_thread_time() - cpu_started, time.monotonic() - wall_started)
                cpu_started, paid_at = _thread_time(), time.monotonic() + (hints._continuation_pause or 0)
                startup_not_before = None
                if _startup_grace_active(controller):
                    startup_not_before = time.time() + max(
                        0, STARTUP_GRACE_WINDOW_SECONDS - (time.monotonic() - controller._startup_started_at))
                if getattr(controller, "_refresh_base_deadline", True):
                    hints.note_maintenance(
                        ("local", "main", "main"), controller._base_home.owner_home_dir,
                        not_before=getattr(controller, '_fts_hint_not_before', None),
                        startup_not_before=startup_not_before,
                    )
        except Exception:
            hints._hint_failures += 1
        publish_history = getattr(controller, "_publish_scheduler_history_continuation", None)
        if publish_history is not None:
            try:
                # 留存策略读失败时，冷调度历史仍沿独立定时器推进。
                publish_history(hints)
            except Exception:
                hints._hint_failures += 1
        return result

    _run_loop_with_backoff(_HintedStopWait(stop_event, event, hints.backstop, hints._closed_event, between), tick, fast_replace(site, interval=hints.backstop))


def _ready_for_background_work(ready_event, stop_event) -> bool:
    """监听与本代 running 由宿主独立发布；绑定失败时只收尾，不先领走到期任务的租约。"""
    while ready_event is not None and not ready_event.is_set():
        if stop_event.is_set():
            return False
        if ready_event.wait(0.05):
            break
    return not stop_event.is_set()


def _construct_with_backoff(build: Callable[[], object], stop_event: threading.Event, site: _LoopSite) -> object:
    """开机时数据库忙或句柄暂缺，只按循环原有的退避推迟这条车道，不能让它到下次重启前一直缺席；停机时返回 None。"""
    backoff = LoopErrorBackoff()
    while not stop_event.is_set():
        try:
            return build()
        except Exception as exc:
            _note_loop_tick_error(site, exc, backoff)
        stop_event.wait(_wait_after_loop_error(backoff, site.interval))
    return None


def _start_lane(start: Callable, context, stop_event: threading.Event, worker_id: str) -> threading.Thread | None:
    """辅助车道造不出来时留一条线程按退避再造，不挡住后台主循环和其他车道。"""
    site = _LoopSite(worker_id, start.__name__, worker_id)
    try:
        return start(context, stop_event)
    except Exception as exc:
        _print_gateway_loop_error(site.context, worker_id, exc)

    def start_later() -> None:
        lane = _construct_with_backoff(lambda: start(context, stop_event), stop_event, site)
        if lane is not None:
            lane.join()

    return start_gateway_loop_thread(f"gateway-{worker_id}-start", start_later)


def _gateway_background_main_loop(context: GatewayRunContext, stop_event: threading.Event) -> None:
    loop_health.mark_background_main_started()
    supervisor = _construct_with_backoff(
        lambda: _BackgroundMainSupervisor(context), stop_event,
        _LoopSite("background-main", "gateway_background_main.initialize", "background-main"),
    )
    if supervisor is None:
        loop_health.mark_background_main_stopped()
        return
    poll_interval = supervisor.poll_interval
    # 提示初始化失败只降级本次提示，不能让原三条辅助循环和主循环等候重试。
    hints = None
    try:
        if getattr(context, "agent", None) is not None:
            hints = _OwnerWakeHints(context)
            hints.bind_controller("runtime_wake", supervisor)
            hints.start()
    except Exception as exc:
        _print_gateway_loop_error("gateway_owner_wake_hints.initialize", "background-main", exc)
        if hints is not None:
            hints.close()
        hints = context.agent._owner_wake_hints = None
        supervisor._wake_hints = supervisor._wake_event = None
    reconcile_thread = _start_lane(_start_orphan_reconcile_loop, context, stop_event, "orphan-reconcile")
    maintenance_thread = _start_lane(_start_owner_maintenance_loop, context, stop_event, "owner-maintenance")
    migration_thread = _start_lane(_start_storage_migration_loop, context, stop_event, "storage-migration")
    scheduler_due_thread = older_data_thread = None
    try:
        # 只闸住领取和执行：启动恢复、监听、停机和提示订阅均不依赖本轮首次 tick。
        if not _ready_for_background_work(getattr(context, "cold_start_ready_event", None), stop_event):
            return
        scheduler_due_thread = _start_lane(_start_scheduler_due_loop, context, stop_event, "scheduler-due")
        older_data_thread = _start_lane(_start_older_data_pass, context, stop_event, "older-data")
        _run_background_main_ticks(supervisor, stop_event, poll_interval)
        loop_health.mark_background_main_stopped()
    finally:
        if hints is not None:
            hints.close()
        _shutdown_background_main(
            supervisor,
            (reconcile_thread, maintenance_thread, migration_thread, scheduler_due_thread, older_data_thread),
        )


# LLM: 有活立刻下一拍，空闲按脏位和最早到期跳拍，连续出错仍按 LoopErrorBackoff 退避并限流打印。
# 函数用途: 跑后台主循环直到 stop_event 置位。
def _run_background_main_ticks(
    supervisor: object,
    stop_event: threading.Event,
    poll_interval: float,
) -> None:
    backoff = LoopErrorBackoff()
    site = _LoopSite("background-main", "gateway_background_main.tick", "background-main", poll_interval)
    while not stop_event.is_set():
        wait_seconds = _supervisor_tick_survives(supervisor, backoff, site)
        if wait_seconds <= 0:
            continue
        idle = getattr(supervisor, "_wait_for_idle_change", None)
        if idle is not None and wait_seconds == poll_interval and not backoff.consecutive_failures:
            try:
                if idle(stop_event, poll_interval):
                    continue
            except Exception as exc:
                # 可丢弃提示出错退回原轮询，不能终止后台主循环。
                _print_gateway_loop_error("gateway_background_main.idle", "background-main", exc)
        stop_event.wait(wait_seconds)


# LLM: Gateway后台维护；沿原owner实例、配额、停机与future生命周期，不建立第二任务账，联测维护拍。
# 函数用途: 按原停止事件关闭Gateway后台主循环及其资源。
def _shutdown_background_main(
    supervisor: object,
    controller_threads: tuple[threading.Thread | None, ...],
) -> None:
    shutdown = getattr(supervisor, "shutdown", None)
    if callable(shutdown):
        shutdown()
    control = getattr(supervisor, "_shutdown_control", None)
    deadline = getattr(control, "update_deadline", None)
    if deadline is not None:
        deadline = min(deadline, time.monotonic() + 2.0)
    for thread in controller_threads:
        if thread is not None:
            thread.join(timeout=_update_join_wait(deadline, 2.0))


def _update_join_wait(deadline: float | None, maximum: float) -> float:
    """更新停机共享原期限，其余路径仍各自等待完整的局部额度。"""
    return maximum if deadline is None else min(maximum, max(0.0, deadline - time.monotonic()))


# LLM: Gateway后台维护；沿原owner实例、配额、停机与future生命周期，不建立第二任务账，联测维护拍。
# 函数用途: 启动不依赖模型的孤儿核对线程，遵守原停止事件。
def _start_orphan_reconcile_loop(
    context: GatewayRunContext,
    stop_event: threading.Event,
) -> threading.Thread | None:
    """Start the model-independent orphan controller beside the LLM scheduler.

    A scheduler tick may spend minutes inside one model turn.  Restart recovery
    cannot share that execution slot: a runner heartbeat can still be fresh on
    the first post-restart tick and become reclaimable only while the model turn
    is blocked.  This controller owns no conversation turn; it only reconciles
    structured runner state on its own clock.
    """
    reconciler = _GatewayOrphanReconciler(context)
    if reconciler.interval <= 0:
        return None
    return start_gateway_loop_thread("gateway-orphan-reconcile", reconciler.run, (stop_event,))


# LLM: Gateway后台维护；沿原owner实例、配额、停机与future生命周期，不建立第二任务账，联测维护拍。
# 函数用途: 启动owner维护线程，沿原节拍和停止机制运行。
def _start_owner_maintenance_loop(
    context: GatewayRunContext,
    stop_event: threading.Event,
) -> threading.Thread | None:
    controller = _GatewayOwnerMaintenanceController(context)
    has_cold_settled = int(getattr(controller, "_cold_settled_ttl", 0) or 0) > 0
    if controller.interval <= 0 and not has_cold_settled:
        return None
    hints = getattr(getattr(context, "agent", None), "_owner_wake_hints", None)
    if hints is not None and controller.interval > 0:
        hints.bind_controller("maintenance", controller)
    return start_gateway_loop_thread("gateway-owner-maintenance", controller.run, (stop_event,))


# LLM: 旧数据无损封存只在 READY 之后由独立线程推进；每拍一个 owner 的一片，片内按配置 CPU 份额节流。
# 函数用途: 启动 owner 存储迁移线程；CPU 份额为 0 时不启动。
def _start_storage_migration_loop(
    context: GatewayRunContext,
    stop_event: threading.Event,
) -> threading.Thread | None:
    controller = _GatewayStorageMigrationController(context)
    if controller.cpu_budget <= 0 or controller.owners_dir is None:
        return None
    return start_gateway_loop_thread("gateway-storage-migration", controller.run, (stop_event,))


# 函数用途: 起一个线程，把开门以前没转完的旧数据接着转完；转完线程就结束。
def _start_older_data_pass(context: GatewayRunContext, stop_event: threading.Event) -> threading.Thread:
    def retire():
        from ..agent.adapter.feishu_directory import forget_unused_directories

        forget_unused_directories(context.agent)
        context.older_data.run(stop_event)

    return start_gateway_loop_thread("gateway-older-data", retire, ())


# 存储迁移线程的错误落点：计数进 loop_health 的 "storage-migration"，打印以 storage-migration 的名义限流。
_STORAGE_MIGRATION_SITE = _LoopSite("storage-migration", "gateway_storage_migration.tick", "storage-migration")


# 任务调用沿原 owner 留存通道核验删除授权和 legal hold，由该通道单独维护其冷静期。
_OWNER_LEGACY_PACK_KINDS = ("compact_evidence", "tool_result_blobs")


def _legacy_owner_pack_target(kind: str, owner: Path) -> tuple[Path, Path]:
    if kind == "compact_evidence":
        root = owner / "compact"  # OwnerHomeResult.compact_dir 的规范位置。
        return root / "evidence", root
    from ..agent.runtime_db.tool_result_blobs import tool_result_blob_root

    return tool_result_blob_root(owner), owner


def _compact_legacy_slice(kind, source, options, *, still_idle):
    if kind == "compact_evidence":
        from ..agent.conversation.store_io import (
            compact_legacy_compact_evidence_slice,
        )

        pack = compact_legacy_compact_evidence_slice
    elif kind == "tool_result_blobs":
        from ..agent.runtime_db.tool_result_blobs import compact_legacy_tool_result_blobs_slice

        pack = compact_legacy_tool_result_blobs_slice
    elif kind == "gateway_terminal":
        from ..agent.gateway_parts.runtime_file_retention import (
            compact_legacy_gateway_terminal_slice,
        )

        pack = compact_legacy_gateway_terminal_slice
    else:
        raise ValueError(f"unknown legacy segment lane: {kind}")
    return pack(source, **options) if still_idle() else None


# 读不到见证就是这一版尚未在本户启用；读忙和出生竞态按暂时故障交还终态片，cohort 行留到下一轮重验。
_OWNER_STATE_TRANSIENT_CODES = frozenset({"OWNER_STATE_READ_BUSY", "OWNER_STATE_WITNESS_MISSING"})


def owner_storage_activated_at(owner_root: Path) -> float | None:
    """本户启用这一版存储的时刻：已确认 K0 见证下 owner_state meta 最早的 imported_at（秒）。

    见证由首个域导入发布（agent/user_space/owner_state.py:_activate，meta.imported_at 见同文件建表处），
    回退再升级沿用同一 owner_state，最早时刻不变。没有见证时返回 None：网关终态流按旧存量保持原样。
    """
    from ..agent.user_space import owner_state

    try:
        with owner_state._owner(owner_root) as owner:
            ticket = owner_state._confirmed_file_row_ticket(owner)
            with owner_state._file_row_snapshot(owner, ticket, blocking=False) as db:
                row = db.execute("SELECT MIN(imported_at) FROM meta").fetchone()
    except owner_state.OwnerStateError as exc:
        if exc.code in _OWNER_STATE_TRANSIENT_CODES:
            raise BlockingIOError(errno.EAGAIN, "owner_storage_activation_busy") from exc
        return None
    except ValueError:
        return None
    value = row[0] if row else None
    return float(value) if type(value) in (int, float) and math.isfinite(value) and value > 0 else None


class _GatewayStorageMigrationController:
    """READY 后在同一车道推进 owner 归档、老文件合包及 Gateway 自身终态。"""

    def __init__(self, context: GatewayRunContext) -> None:
        from ..agent.user_space.storage_lane_proof import StorageLaneProofs, StorageRechecks
        from ..agent.user_space.storage_migration import storage_migration_slice_budget

        agent = _gateway_agent_from_context(context)
        config = getattr(agent, "config", None)
        home_paths = getattr(agent, "home_paths", None)
        self.owners_dir = getattr(home_paths, "owners_dir", None)
        base_home = getattr(home_paths, "owner_home_dir", None)
        self._base_home = Path(base_home) if base_home is not None else None
        self._on_base = self._base_home is not None
        self._ready_event = getattr(context, "cold_start_ready_event", None)
        paths = getattr(context, "paths", None)
        self._pack_paths = paths if isinstance(context, GatewayRunContext) and isinstance(paths, GatewayPaths) else None
        self._budget = storage_migration_slice_budget(config)
        self.cpu_budget = self._budget["cpu_budget"] if self._budget else 0.0
        self._idle_seconds = max(1.0, float(getattr(config, "owner_maintenance_scan_interval_seconds", 60.0) or 60.0))
        self._cursor: OwnerWakeCursor | None = None
        self._owner = None
        self._owner_pass_end = False
        self._owner_slot = 0
        self._owner_yielded = False
        self._pass_progress = False
        self._pack_pause = 0.0
        self._quiet_slot = False
        self._host_next_at = 0.0
        self._host_started_in_pass = False
        self._host_pending = False
        self._host_deferred = False
        self._host_before_owner = False
        self._agent = agent
        self._steady = False
        self._visited = 0
        self._audit_at = 0.0
        self._audit_cursor = None
        self._audit_base_due = True
        self._audit = OrderedDict()
        self._period_cache = None
        self._calendar = self._period_key() if self._budget else None
        self._audit_day = self._period_cache[0] if self._budget else None
        self._rollover = False
        self._backlog = OrderedDict()
        self._retry = StorageRechecks(_GATEWAY_VIEW_MARKS_MAX_COUNT, self._idle_seconds)
        self._looked_at: OrderedDict[Path, float] = OrderedDict()
        self._select_turn = 0
        self._incomplete = False
        self._advanced = False
        self._proofs = StorageLaneProofs("migration")
        self._proof = None
        self._domains = set()
        self._legacy_sweeps = OrderedDict()
        self._archive_prefixes = OrderedDict()
        self._stream_since: dict[Path, float] = {}

    def _policy(self, pack_ready):
        from ..agent.runtime_db.schema import RUNTIME_DB_SUPPORTED_SCHEMA_GENERATION
        from ..agent.settings.live_switches import refresh_live_switches
        from ..agent.user_space.storage_migration import (
            CHECKPOINT_SCHEMA,
            DOMAIN_ORDER,
            MANIFEST_SCHEMA,
        )

        config = self._agent.config
        if pack_ready:
            try:
                refresh_live_switches(config)
            except Exception:
                # 热配置异常由原合包入口报告。本轮不得签收，也不能卡住其他域的归档。
                return None
        return (RUNTIME_DB_SUPPORTED_SCHEMA_GENERATION, MANIFEST_SCHEMA, CHECKPOINT_SCHEMA, DOMAIN_ORDER,
                self._period_key(), self._budget["max_bytes"], self._budget["cold_segment_period"],
                self._budget["cold_segment_max_bytes"], pack_ready,
                getattr(config, "legacy_segment_unlink_grace_days", None) if pack_ready else None)

    def run(self, stop_event: threading.Event) -> None:
        while self._ready_event is not None and not self._ready_event.is_set():
            if stop_event.wait(0.2):
                return
        if stop_event.is_set():
            return
        upgrader = None
        if self._ready_event is not None:
            from ..agent.user_space.automatic_storage_upgrade import AutomaticStorageUpgrade

            worker = AutomaticStorageUpgrade(self._agent, self.owners_dir, self._base_home, self._idle_seconds)
            upgrader = start_gateway_loop_thread("gateway-storage-upgrade", worker.run, (stop_event,))
        try:
            self._run_cold_slices(stop_event)
        finally:
            if upgrader is not None:
                upgrader.join(timeout=2)

    def _run_cold_slices(self, stop_event: threading.Event) -> None:
        def tick_pass() -> bool:
            wall, cpu = time.monotonic(), _thread_time()
            continuing = self.tick()
            if self._budget is None:
                return continuing
            deadline = wall + self._budget["slice_seconds"]
            # 同拍只合并已确认的安静槽。预算用完、到轮尾或遇到实际工作即交还调度。
            for _ in range(1, self._budget["max_rows"]):
                if not (continuing and self._quiet_slot and time.monotonic() < deadline) or stop_event.is_set():
                    break
                continuing = self.tick()
            self._pack_pause = max(self._pack_pause, self._cpu_pause(wall, cpu))
            return continuing

        def delay(continuing: object) -> float:
            if continuing:
                return self._pack_pause
            wait = self._idle_seconds
            if self._host_deferred or (self._steady and getattr(self._agent, "_active_owner_registry", None) is not None):
                # 空轮短拍接收入站提示或重试前台让出的宿主片，不提前冷盘复查 owner。
                wait = min(wait, 2.0)
            return max(self._pack_pause, wait)

        _run_periodic_ticks(
            stop_event, tick_pass, _STORAGE_MIGRATION_SITE, delay,
            error_wait=lambda backoff: _wait_after_loop_error(backoff, self._idle_seconds),
            skip_zero_success_wait=True,
        )

    def tick(self) -> bool:
        from ..agent.user_space.storage_migration import (
            DOMAIN_ORDER,
            archive_settled,
            run_storage_migration_slice,
            watch_archive_sources,
        )

        self._pack_pause = 0.0
        self._quiet_slot = False
        if self._budget is None:
            return False
        self._pack_pause = self._budget["slice_seconds"]
        pack_ready = self._pack_paths is not None and self._ready_event is not None and self._ready_event.is_set()
        if pack_ready and not self._host_before_owner and self._host_due():
            if self._host_pack_turn():
                return True
        self._host_before_owner = False
        if self._owner is None and self._steady:
            self._owner = self._next_steady_owner()
            if self._owner is None:
                return self._end_pass()
        if self._owner is None:
            if self._on_base and self._base_home is not None and self._base_home.is_dir():
                self._owner = self._base_home
                self._on_base = False
            else:
                self._on_base = False
                page = discover_owner_home_page(self.owners_dir, limit=1, after_cursor=self._cursor)
                self._cursor = page.next_cursor
                if not page.targets:
                    if self._cursor is not None:
                        # 冷起投影准备页可能为空但还有下一页，要保住它的续点。
                        self._pack_pause = self._budget["slice_seconds"]
                        return True
                    return self._end_pass()
                self._owner = Path(page.targets[0].home_dir)
                self._owner_pass_end = self._cursor is None
        if not self._pack_source_present(self._owner):
            # 轮转期间被回收的 owner 不得由迁移锁入口重建。
            return self._finish_owner()

        archive_turns = len(DOMAIN_ORDER)
        if self._proof is None:
            policy = self._policy(pack_ready)
            self._proof = self._proofs.begin(self._owner, policy)
            if self._proof is None:
                self._quiet_slot = True
                return self._finish_owner()
            watch_archive_sources(self._owner, self._proof)
            prefix = self._archive_prefixes.get(self._owner)
            if pack_ready and policy is not None and prefix and self._proof.resume(prefix):
                # 合包因分页续作；只有同一 owner、同一代来源及未过期的四域才可跳过前缀。
                self._owner_slot = archive_turns
                self._domains.update(DOMAIN_ORDER)
            else:
                self._archive_prefixes.pop(self._owner, None)
        if self._owner_slot < archive_turns:
            wall, cpu = time.monotonic(), _thread_time()
            try:
                receipt = run_storage_migration_slice(self._owner, **self._budget)
            except Exception as exc:
                _print_gateway_loop_error("gateway_storage_migration.slice", "storage-migration", exc)
                receipt = {}
                self._owner_slot = archive_turns - 1
            if receipt.get("reason") == "foreground" and not self._owner_yielded:
                self._owner_yielded = True
                return True
            archived = bool(receipt.get("rows") or receipt.get("segments") or receipt.get("retired"))
            self._pass_progress |= archived
            self._advanced |= archived
            if archived:
                # 已在域入口偿还的节流计入墙钟，只等仍欠的 CPU 预算。
                self._pack_pause = self._cpu_pause(wall, cpu)
            else:
                self._quiet_slot = (receipt.get("complete") is True and not (
                    receipt.get("yielded") or receipt.get("error") or receipt.get("reason")))
                self._incomplete |= not self._quiet_slot
                if self._quiet_slot and receipt.get("domain") in DOMAIN_ORDER:
                    self._domains.add(receipt["domain"])
            if len(self._domains) == archive_turns:
                try:
                    if not archive_settled(self._owner, self._proof):
                        self._incomplete = True
                    elif pack_ready and self._proof.valid:
                        self._archive_prefixes[self._owner] = self._proof.prefix()
                        if len(self._archive_prefixes) > 128:
                            self._archive_prefixes.popitem(last=False)
                except (OSError, TypeError, AttributeError, ValueError, OverflowError) as exc:
                    self._incomplete = True
                    _print_gateway_loop_error("gateway_storage_migration.proof", "storage-migration", exc)
        elif pack_ready:
            kind = _OWNER_LEGACY_PACK_KINDS[self._owner_slot - archive_turns]
            directory, source = _legacy_owner_pack_target(kind, self._owner)
            if self._pack_source_present(directory):
                self._pack_slice(kind, source)
                self._incomplete |= not self._legacy_settled
            else:
                self._proof.watch(directory)
                # 若目录恰在存在性检查后到达，此轮没走过合包入口，不得把它签成已处理。
                if self._proof.sources.get(directory.relative_to(self._owner).as_posix()) is not None:
                    self._incomplete = True

        self._owner_yielded = False
        self._owner_slot += 1
        if self._owner_slot >= archive_turns + (len(_OWNER_LEGACY_PACK_KINDS) if pack_ready else 0):
            if not (self._advanced or self._incomplete) and len(self._domains) == archive_turns:
                # 签不下来只说明他这会儿正在说话、库又变了；该整理的都看过了，不用一分钟后再从头看一遍
                self._proofs.finish(self._proof, self._policy(pack_ready))
            return self._finish_owner()
        return True

    def _finish_owner(self) -> bool:
        if not (self._advanced or self._incomplete):
            self._archive_prefixes.pop(self._owner, None)
        self._proof = None
        self._domains.clear()
        if not self._steady:
            self._visited += 1
        self._backlog.pop(self._owner, None)
        if self._advanced:
            self._retry.forget(self._owner)
            self._backlog[self._owner] = time.monotonic() + self._idle_seconds
            if len(self._backlog) > _GATEWAY_VIEW_MARKS_MAX_COUNT:
                # 队列只记调度提示；溢出的 owner 仍在独立冷盘游标覆盖范围内。
                self._backlog.popitem(last=False)
        elif self._incomplete:
            self._retry.later(self._owner)
        else:
            self._retry.forget(self._owner)
            self._looked_at[self._owner] = time.monotonic()
            self._looked_at.move_to_end(self._owner)
            if len(self._looked_at) > _GATEWAY_VIEW_MARKS_MAX_COUNT:
                self._looked_at.popitem(last=False)
        self._advanced = self._incomplete = False
        self._owner = None
        self._owner_slot = 0
        self._owner_yielded = False
        return self._end_pass() if self._owner_pass_end else True

    def _period_key(self):
        # 只用于缩短跨日、周、月的调度延迟；真正的追平与回收仍由各域切片判定。
        from ..agent.contracts.storage_lane_budget import cold_segment_bucket

        # UTC 自然日内月键与周桶均不变。沿用独立的日历墙钟，不用维护车道的计时器。
        # 每个控制器只保留最近一天；回拨及周期切换与跨日一样重新算，不能只比较大小。
        seconds = _calendar_time_ns() // 1_000_000_000
        day = seconds // 86_400
        period = self._budget["cold_segment_period"]
        cached = self._period_cache
        if cached is not None and day == cached[0] and period == cached[1]:
            return cached[2]
        now = datetime.fromtimestamp(seconds, timezone.utc)
        key = (now.year, now.month, cold_segment_bucket(period, seconds) if period else None)
        self._period_cache = (day, period, key)
        return key

    def _looked_recently(self, owner: Path, now: float) -> bool:
        seen = self._looked_at.get(owner)
        return seen is not None and now < seen + _OWNER_STORAGE_REVISIT_SECONDS

    def _next_steady_owner(self):
        """真实推进、未完成重试、入站提示和冷盘页公平交替；任何一路都不能饿死另一路。"""
        from ..agent.common.host_path_safety import is_real_directory_within

        now = time.monotonic()
        calendar = self._period_key()
        # 按周归档时，同一周内跨日也要结束昨天的巡视冷却；归档凭据仍使用原周桶。
        if calendar != self._calendar or self._period_cache[0] != self._audit_day:
            self._audit_day = self._period_cache[0]
            self._calendar, self._rollover = calendar, True
            self._audit_at, self._audit_cursor = now, None
            self._audit_base_due = True
            self._looked_at.clear()
        if not self._audit and now >= self._audit_at:
            page = discover_owner_home_page(self.owners_dir, limit=_OWNER_MAINTENANCE_PAGE_OWNERS_COUNT,
                                            after_cursor=self._audit_cursor)
            self._audit_cursor = page.next_cursor
            for _ in range(_OWNER_MAINTENANCE_PAGE_OWNERS_COUNT):
                due = self._proofs.take_due()
                if due is None:
                    break
                self._retry.forget(due)
                self._audit[due] = None
            # 空的准备页不能当成已完成。保留续点，下一次只再推进一页。
            preparing = not page.targets and page.next_cursor is not None
            if self._base_home is not None and self._audit_base_due and not preparing:
                if self._base_home not in self._retry and not self._looked_recently(self._base_home, now):
                    self._audit[self._base_home] = None
                self._audit_base_due = False
            for home in (Path(item.home_dir) for item in page.targets):
                if home != self._base_home and home not in self._retry and not self._looked_recently(home, now):
                    self._audit[home] = None
            if self._audit_cursor is None:
                self._audit_base_due = True
            self._rollover &= self._audit_cursor is not None
            self._audit_at = now + (min(2.0, self._idle_seconds) if preparing or self._rollover else self._idle_seconds)
        owners = Path(self.owners_dir)
        for _ in range(4):
            turn = self._select_turn
            self._select_turn = (turn + 1) % 4
            candidate = None
            if turn == 0:
                registry = getattr(self._agent, "_active_owner_registry", None)
                if registry is not None and (identity := registry.take_migration_activity()) is not None:
                    try:
                        candidate = resolve_owner_home_location(owners.parent, identity).owner_home_dir
                        if owner_identity_from_owner_id(candidate.relative_to(owners).as_posix()) != identity:
                            continue
                    except (OSError, RuntimeError, ValueError):
                        # 提示不是授权。规范路径与配置根无法相互复核时跳过，不能退回别的 owner。
                        continue
                    self._retry.forget(candidate)
                    if self._looked_recently(candidate, now):
                        continue  # 不用记下来：到时间后的下一轮巡查会看到他
            elif turn == 1 and self._backlog:
                candidate = self._backlog.popitem(last=False)[0]
            elif turn == 2:
                candidate = self._retry.take_due(now)
            elif turn == 3 and self._audit:
                candidate = self._audit.popitem(last=False)[0]
            if candidate is not None and is_real_directory_within(owners.parent, candidate):
                self._audit.pop(candidate, None)
                return candidate
        return None

    def _host_due(self) -> bool:
        return time.monotonic() >= self._host_next_at or (self._host_pending and not self._host_started_in_pass)

    def _host_pack_turn(self) -> bool:
        from ..agent.gateway_parts.kept_archive import kept_round_due
        from ..agent.user_space import kept_files

        paths = self._pack_paths
        # 已入库的网关由归档器在完整轮末定下次时刻。没到点就不用先查目录、解析授权根和读策略。
        if not kept_round_due(paths, time.time()) and kept_files.is_enabled(paths.root, scope="gateway"):
            self._finish_host_turn(pending=False)
            return False
        if not any(self._pack_source_present(directory) for directory in
                   (paths.terminal, paths.root / "input_receipts", paths.receipt_archive)):
            self._finish_host_turn(pending=False)
            return False
        result = self._pack_slice("gateway_terminal", paths)
        self._finish_host_turn(pending=bool(result), deferred=result is None)
        return result is not None

    def _finish_host_turn(self, *, pending: bool, deferred: bool = False) -> None:
        self._host_pending = pending
        self._host_deferred = deferred
        self._host_started_in_pass = True
        self._host_before_owner = True
        # 前台占用只令本次准入让步，不应视为完成一整轮；下一短拍仍须通过同一安静窗口检查。
        self._host_next_at = time.monotonic() + (min(2.0, self._idle_seconds) if deferred else self._idle_seconds)

    @staticmethod
    def _pack_source_present(directory: Path) -> bool:
        if os.name == "nt":  # Windows 的目录联接不同于符号链接，沿用原判定。
            return directory.is_dir() and not directory.is_symlink()
        return directory.is_dir(follow_symlinks=False)

    def _host_pack_owner_root(self, paths: GatewayPaths) -> Path | None:
        from ..agent.common.host_path_safety import is_real_directory_within

        root = paths.root
        if self.owners_dir is None or not root.is_absolute() or ".." in root.parts:
            return None
        owners = Path(self.owners_dir)
        candidate = self._base_home
        inside_owners = root.is_relative_to(owners)
        # 先按配置路径归类，避免被链接移出 owners 的规范目录借用启动宿主的授权。
        if inside_owners:
            if root.parts[-4:] == ("workspace", "runtime", "services", "gateway"):
                candidate = root.parents[3]
            elif candidate is None or not root.is_relative_to(candidate):
                return None
        if candidate is None or not candidate.is_absolute():
            return None
        try:
            identity = owner_identity_from_owner_id(candidate.relative_to(owners).as_posix())
            if resolve_owner_home_location(owners.parent, identity).owner_home_dir != candidate:
                return None
            if real_path(root, strict=True) != root:
                return None
            # 大小写不敏感的文件系统上，外置路径也可能指向同一个 owners 目录。
            if not inside_owners and any(parent.samefile(owners) for parent in (root, *root.parents)):
                return None
            if not is_real_directory_within(owners.parent, root if inside_owners else candidate):
                return None
        except (OSError, RuntimeError, ValueError):
            return None
        return candidate

    def _new_stream_since(self, owner_root: Path) -> float | None:
        """本户启用这一版的时刻；启用后不再变，读到即缓存。只在终态片遇到到期的非 sealed_v1 流时调用。"""
        cached = self._stream_since.get(owner_root)
        if cached is None:
            cached = owner_storage_activated_at(owner_root)
            if cached is not None:
                self._stream_since[owner_root] = cached
        return cached

    def _pack_slice(self, kind, source) -> bool | None:
        from ..agent.settings.live_switches import refresh_live_switches
        from ..agent.user_space.storage_migration import (
            idle_foreground_window,
            legacy_segment_owner_allows_unlink,
            legacy_segment_unlink_guard,
        )

        # 合包入口可能在单个对象内持有共享索引锁和同步写文件，因此只在安静窗口进入。
        self._legacy_settled = False
        still_idle = idle_foreground_window()
        if still_idle is None:
            return None
        wall, cpu = time.monotonic(), _thread_time()
        receipt = None
        sweep = None
        try:
            config = self._agent.config
            refresh_live_switches(config)
            grace_days = config.legacy_segment_unlink_grace_days
            if type(grace_days) is not int or grace_days < 0:
                raise ValueError("legacy_segment_unlink_grace_days 必须是非负整数")
            options = {
                "max_entries": self._budget["max_rows"],
                "max_ms": round(self._budget["slice_seconds"] * 1000),
                "unlink_grace_seconds": grace_days * 86400,
            }
            owner_root = None
            if kind in _OWNER_LEGACY_PACK_KINDS:
                # Compact 入口拿的是同一 owner 的 compact 子目录，工具结果入口直接拿 owner 根。
                owner_root = source.parent if kind == "compact_evidence" else source
                options["allow_unlink"] = legacy_segment_owner_allows_unlink(owner_root)
                if self._proof is not None and self._domains and not self._advanced:
                    from ..agent.user_space.storage_lane_proof import LegacySweep

                    # 只保留续页前缀。遇到忙、错误、崩溃或容量淘汰，从域游标继续但不能签收缺前缀的那轮。
                    sweep_key = (owner_root, kind, self._proof.version)
                    sweep = self._legacy_sweeps.pop(sweep_key, None) or LegacySweep(owner_root)
                    options["idle_sweep"] = sweep
            elif kind == "gateway_terminal":
                owner_root = self._host_pack_owner_root(source)
                options["allow_unlink"] = owner_root is not None and legacy_segment_owner_allows_unlink(owner_root)
                options["loose_grace_seconds"] = config.gateway_terminal_loose_grace_seconds
                if options["allow_unlink"]:
                    # 只在本户允许删原件时启用新流收拢；不能删时不白发表。
                    options["new_stream_since"] = lambda: self._new_stream_since(owner_root)

            def unlink_guard(packed_at):
                # 新格式没有旧件冷静期，仍须持同一最新 owner 授权直到删除提交。
                return legacy_segment_unlink_guard(
                    config if packed_at is not None else None, owner_root,
                    packed_at if packed_at is not None else 0, now=time.time(),
                )

            options["unlink_guard"] = unlink_guard
            if period := config.cold_segment_period:
                options["period"] = period
            segment_max = config.cold_segment_max_bytes
            if segment_max:
                options["max_bytes"] = segment_max
            if not still_idle():
                return None
            receipt = _compact_legacy_slice(kind, source, options, still_idle=still_idle)
        except Exception as exc:
            _print_gateway_loop_error("gateway_storage_migration.legacy_pack", kind, exc)
            return False
        finally:
            self._pack_pause = self._cpu_pause(wall, cpu)
            if receipt is None:
                self._pack_pause = max(self._pack_pause, self._budget["slice_seconds"])

        if receipt is None:
            return None
        errors = receipt.get("errors")
        failure = receipt.get("error")
        if errors or failure:
            # 回执可能带相对路径。这里只报告各域已经归类的失败原因。
            reasons = tuple(errors) if isinstance(errors, dict) else tuple(
                row.get("reason") for row in errors or () if isinstance(row, dict) and row.get("reason")
            )
            code = failure.get("code") if isinstance(failure, dict) else failure
            logging.getLogger(__name__).warning(
                "STORAGE_LEGACY_PACK_ERRORS domain=%s error_code=%s reasons=%s", kind, code, reasons,
            )
        packed_or_unlinked = any(receipt.get(key) for key in (
            "packed", "unlinked", "cohort_packed", "cohort_unlinked", "cohort_replay_published",
        ))
        scanned = receipt.get("scanned_entries") or receipt.get("scanned") or receipt.get("visited")
        partial_scan = receipt.get("complete") is False and bool(scanned) and not (errors or failure)
        if not packed_or_unlinked:
            self._pack_pause = max(self._pack_pause, self._budget["slice_seconds"])
        self._quiet_slot = receipt.get("complete") is True and not (
            packed_or_unlinked or errors or failure or receipt.get("deferred_reason") or receipt.get("skipped"))
        if kind in _OWNER_LEGACY_PACK_KINDS:
            clean = not (errors or failure or receipt.get("deferred_reason") or receipt.get("skipped"))
            # 完整发现后仅剩冷静期，不应当成积压立即重跑四个域；实际推进仍按原 CPU 预算还债。
            self._legacy_settled = self._quiet_slot or (
                clean and receipt.get("complete") is True and sweep is not None and sweep.valid
                and sweep.cursor is None and not receipt.get("unlinked"))
            if partial_scan and sweep is not None and sweep.valid and sweep.cursor is not None:
                # 实际读完一页的合包下一轮按原间隔续上，不把它算成原地停滞。
                self._retry.forget(self._owner)
            self._advanced |= packed_or_unlinked and not self._legacy_settled
            if sweep is not None:
                if self._legacy_settled:
                    sweep.seal(self._proof)
                elif clean and not receipt.get("unlinked") and sweep.valid and sweep.cursor is not None:
                    self._legacy_sweeps[sweep_key] = sweep
                    if len(self._legacy_sweeps) > 128:
                        self._legacy_sweeps.popitem(last=False)
        self._pass_progress |= packed_or_unlinked
        return receipt.get("complete") is False and (packed_or_unlinked or partial_scan)

    def _cpu_pause(self, wall: float, cpu: float) -> float:
        return max(0.0, (_thread_time() - cpu) / self.cpu_budget - (time.monotonic() - wall))

    def _end_pass(self) -> bool:
        self._cursor = None
        self._on_base = self._base_home is not None
        self._owner_pass_end = False
        self._host_started_in_pass = False
        self._quiet_slot = False
        # 续点已落盘，跨 owner 一轮只有实际归档、合包或回收才需要快续。
        progressed = self._pass_progress
        self._pass_progress = False
        if not self._steady and (not progressed or self._visited > _OWNER_MAINTENANCE_PAGE_OWNERS_COUNT):
            # 冷起一轮之后不再因为一个 owner 有积压就反复重走所有目录。
            self._steady = True
            self._audit_at = time.monotonic() + self._idle_seconds
        self._visited = 0
        return progressed


# LLM: Gateway后台维护；沿原owner实例、配额、停机与future生命周期，不建立第二任务账，联测维护拍。
# 函数用途: 启动定时任务到期检查线程，不改任务授权或执行身份。
def _start_scheduler_due_loop(
    context: GatewayRunContext,
    stop_event: threading.Event,
) -> threading.Thread | None:
    controller = _GatewaySchedulerDueController(context)
    hints = getattr(getattr(context, "agent", None), "_owner_wake_hints", None)
    if hints is not None:
        hints.bind_controller("scheduler_due", controller)
    return start_gateway_loop_thread("gateway-scheduler-due", controller.run, (stop_event,))


def _supervisor_tick_survives(
    supervisor: _BackgroundMainSupervisor, backoff: LoopErrorBackoff, site: _LoopSite
) -> float:
    """永不停机硬保障:tick 的编排缝隙(种子重扫/owner 池同步/提交/汇报)不在 _safe_tick
    保护内,曾能把后台主循环线程整个杀死——网关被 systemd 拉着 active,干活的循环却再也
    不回来(真机 429 断供实锤的死法之一)。任何异常打点后退避一拍继续,循环只随
    stop_event 退出。"""
    # 后台主循环的进展年龄进 loop_health，经 /status 与心跳可见；卡死检测也以此为准。
    loop_health.mark_background_main_tick_started()
    try:
        busy = bool(supervisor.tick())
    except Exception as exc:
        _note_loop_tick_error(site, exc, backoff)
        return _wait_after_loop_error(backoff, site.interval)
    finally:
        loop_health.mark_background_main_tick_finished()
    backoff.record_success()
    if busy:
        return 0.0
    # 有空位但仅查过部分 owner 时，按分片节拍继续。完整轮转后恢复空闲间隔。
    if getattr(supervisor, "_thread_plan_remaining", 0):
        return min(site.interval, STORAGE_LANE_SLICE_MS / 1000)
    return site.interval


# LLM: Gateway后台维护；沿原owner实例、配额、停机与future生命周期，不建立第二任务账，联测维护拍。
# 函数用途: 按当前宿主依赖构造后台调度器，不直接执行模型任务。
def _build_background_scheduler(agent: SimpleAgent, channels: DeliveryService) -> BackgroundMainAgentScheduler:
    runtime = BackgroundMainAgentRuntime(agent=agent, store=agent.conversation_store, channels=channels)
    return BackgroundMainAgentScheduler(
        {
            "runtime": runtime,
            "store": agent.conversation_store,
            "collaboration_store": getattr(agent, "collaboration_store", None),
        }
    )


# 后台会话的全局并发基数：owner 与 thread 都已分车道，超出的保留在持久队列。
# 可由 config background_owner_workers 覆盖，无配置时沿AgentConfig唯一默认。
_BACKGROUND_OWNER_WORKER_COUNT = AgentConfig.background_owner_workers
# 普通owner后台会话并发上限，避免单个用户占满全局后台模型池。
_BACKGROUND_PER_OWNER_THREAD_COUNT = AgentConfig.background_threads_per_owner
# 管理员local/main有独立上限，仍与普通owner共用全局线程池。
_BACKGROUND_ADMIN_PER_OWNER_THREAD_COUNT = AgentConfig.background_admin_threads_per_owner
# 记忆策展并发 worker 数 2
_MEMORY_CURATOR_WORKER_COUNT = AgentConfig.memory_curator_workers
_BASE_SCHEDULER_KEY = "base"
# 调度器存活心跳节流(秒):>5 分钟没更新即疑死,配合 systemd 快速定位。
_HEARTBEAT_INTERVAL_SECONDS = 60
# 算实际消耗的 run 结果状态:只有真正执行了一次 curator 事务才记账;not_due(interval
# 未到/无新消息)、busy(他人持 lease)、disabled 都没碰 LLM,不算消耗。
_CURATOR_CONSUMED_STATUSES = frozenset({"succeeded", "failed"})


# LLM: Gateway后台维护；沿原owner实例、配额、停机与future生命周期，不建立第二任务账，联测维护拍。
# 函数用途: 读取owner记忆总开关，关闭时不调度Curator。
def _agent_memory_enabled(agent: object) -> bool:
    """owner memory_policy 总闸(effective flag):关闭则 curator 不调度。

    拿不到 effective policy 的路径(测试桩/旧装配)视为开启——与「memory_policy.json
    缺失视为开启」的默认语义一致,短路只发生在显式 enabled=false 时。"""
    policy = getattr(agent, "owner_policy", None)
    if policy is None:
        return True
    return bool(getattr(policy, "memory_enabled", True))


def _positive_worker_count(value: object, default: int) -> int:
    """后台车道只使用正整数工位配置，其余沿本车道的默认。"""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


# LLM: Gateway后台维护；沿原owner实例、配额、停机与future生命周期，不建立第二任务账，联测维护拍。
# 函数用途: 读取后台owner工作线程配置，沿原有效范围和默认值。
def _background_owner_workers(agent: object) -> int:
    config = getattr(agent, "config", None)
    value = getattr(config, "background_owner_workers", None)
    return _positive_worker_count(value, _BACKGROUND_OWNER_WORKER_COUNT)


# LLM: 此配置上限限制同一身份下不同持久会话线程同时运行的模型回合；零或非法值使用安全默认值。
# 函数用途: 读取单个用户后台会话的最大并发数。
def _background_threads_per_owner(agent: object) -> int:
    config = getattr(agent, "config", None)
    value = getattr(config, "background_threads_per_owner", None)
    return _positive_worker_count(value, _BACKGROUND_PER_OWNER_THREAD_COUNT)


# LLM: 管理员与普通owner使用独立配置；零、负数和不可解析值回落AgentConfig默认，不改变全局并发预算。
# 函数用途: 读取管理员local/main后台会话的最大并发数，不产生IO或启动工作。
def _background_admin_threads_per_owner(agent: object) -> int:
    config = getattr(agent, "config", None)
    value = getattr(config, "background_admin_threads_per_owner", None)
    return _positive_worker_count(value, _BACKGROUND_ADMIN_PER_OWNER_THREAD_COUNT)


# LLM: 记忆提取使用独立有界车道，防止低优先级所有者积压占满会话唤醒执行器；非法值保留安全默认值。
# 函数用途: 读取单 Gateway 同时运行的记忆策展数量，超出的 owner 留待下一轮。
def _memory_curator_workers(agent: object) -> int:
    config = getattr(agent, "config", None)
    value = getattr(config, "memory_curator_workers", None)
    return _positive_worker_count(value, _MEMORY_CURATOR_WORKER_COUNT)


# LLM: 此混入类只拥有进程内规划及执行槽位；持久会话来源和运行认领仍属于BackgroundMainAgentScheduler及存储层。
# 类用途: 为单 Gateway 按 owner 公平提交独立的 thread 后台车道。
# LLM: 只有后台循环的线程使用；一个用户的目录不响应时只留住他自己的线程，见 owner_steps 模块说明。
# 函数用途: 取得这个后台循环替单个用户读写文件时用的执行者。
def _owner_steps(supervisor) -> OwnerSteps:
    steps = getattr(supervisor, "_owner_step_runner", None)
    if steps is None:
        steps = supervisor._owner_step_runner = OwnerSteps(getattr(supervisor, "_leave_planner_scopes", None))
    return steps


# 上次规划没有任何唤醒在等，这以后他的库里有了新提交、但没有新唤醒也没有新观察（多半是他自己在说话）：最迟这么久再规划一次。
# measured: 12-24 逐条账单：一句 1.2 秒的问答引出 5 次规划，每次 12～24 次文件调用，其中 2 次只因为这句话自己写了库。
_PLAN_AFTER_COMMIT_SECONDS = 4.0


@dataclass(frozen=True)
class _PlannerSignature:
    """一个人此刻有没有新的事可做：facts 和 activity 变了就重新规划。"""

    facts: tuple
    activity: float
    # 本人运行库的日志长到哪里；唤醒和观察都在库里时才有。它没动，facts 里的这两样就没动，不用重新算。
    database: tuple | None = field(default=None, compare=False)


class _BackgroundOwnerPlannerMixin:
    # LLM: 只读取原store/数据库已声明路径的stat和登记本活动代次；未知或拒读时禁用退避，不扫描正文或创建新权威。
    #   S4-5g：活动代次取登记表的活动时刻（真实入站、到期调度认领），Gateway 自己的周期发现补登记不算新活动；
    #   没有活动时刻表的旧登记表替身沿用登记时刻。新唤醒落在 wake_queue/urgent|normal 子目录，两者的 stat 也进签名。
    # 函数用途: 发现新唤醒、请求、策略与数据库写入，使空闲owner在下一拍立即恢复规划。
    def _owner_planner_signature(self, scheduler: object) -> _PlannerSignature | None:
        from ..agent.conversation.observation_index import resolve_conv_db_scope
        from ..agent.conversation.store_wakes import _kept_db_family_stamp
        from ..agent.user_space import kept_files
        from ..agent.user_space.kept_file_families import resolve_kept_dir_ref

        store = getattr(scheduler, "store", None)
        agent = getattr(getattr(scheduler, "runtime", None), "agent", None)
        storage = getattr(store, "storage", None)
        storage_root = getattr(storage, "root", None)
        conv_scope_pair = resolve_conv_db_scope(storage_root) if isinstance(storage_root, Path) else None
        shared_db_stamp: object = ...
        if conv_scope_pair is not None:
            shared_db_stamp = _kept_db_family_stamp(kept_files.db_path_for_root(conv_scope_pair[0], "user"))

        wake_queue = getattr(storage, "wake_queue_dir", None)
        if wake_queue is None:
            wake_queue = getattr(store, "wake_queue_dir", None)
        wakes = getattr(store, "wakes", None)
        planning_rev_fn = getattr(wakes, "planning_revision", None)
        wakes_in_db = False
        if wake_queue is not None:
            urgent_dir = Path(wake_queue) / "urgent"
            wakes_in_db = (
                callable(planning_rev_fn)
                and resolve_kept_dir_ref(urgent_dir) is not None
                and kept_files.will_use_kept(urgent_dir / "probe.json")
            )

        observations = getattr(store, "observations", None)
        obs_rev_fn = getattr(observations, "planning_revision", None)
        obs_index = getattr(observations, "_index", None)
        obs_in_db = bool(
            callable(obs_rev_fn)
            and callable(getattr(obs_index, "is_runtime_db_backed", None))
            and obs_index.is_runtime_db_backed()
        )

        paths = [
            None if wakes_in_db else getattr(store, "wake_queue_dir", None),
            getattr(store, "policies_dir", None),
            getattr(store, "tasks_dir", None),
            getattr(store, "goals_dir", None),
            None if obs_in_db else getattr(store, "observations_dir", None),
            getattr(store, "guidance_dir", None),
            getattr(store, "session_tasks_dir", None),
            getattr(store, "background_claims_dir", None),
        ]
        revisions: list[tuple[str, int]] = []
        if callable(planning_rev_fn):
            try:
                rev_val = int(planning_rev_fn(db_stamp=shared_db_stamp))
            except TypeError:
                rev_val = int(planning_rev_fn())
            revisions.append(("wake_planning_revision", rev_val))
        if wake_queue is not None and not wakes_in_db:
            wake_queue_path = Path(wake_queue)
            paths.extend(wake_queue_path / lane for lane in ("urgent", "normal"))
        if obs_in_db and callable(obs_rev_fn):
            revisions.append(("obs_planning_revision", int(obs_rev_fn(db_stamp=shared_db_stamp))))
        database = shared_db_stamp if wakes_in_db and obs_in_db and shared_db_stamp is not ... else None
        database_stamps: list[tuple[str, tuple | None]] = []
        for repo in (getattr(getattr(agent, "subagents", None), "runtime_db", None), getattr(agent, "store", None)):
            db_path = getattr(repo, "db_path", None)
            if db_path is not None and database is None:
                database_stamps.append((str(db_path), _kept_db_family_stamp(Path(db_path))))
        service_repo = getattr(getattr(scheduler, "scheduler_service", None), "repository", None)
        paths.append(getattr(service_repo, "store_path", None))
        collaboration = getattr(scheduler, "collaboration_store", None)
        paths.append(getattr(collaboration, "cases_dir", None))
        from ..agent.conversation.store_io import kept_dir_read_active
        from ..agent.user_space import kept_files

        signatures = []
        for path in paths:
            if path is None:
                continue
            path_obj = Path(path)
            if kept_dir_read_active(path_obj):
                tok = kept_files.change_token(path_obj)
                signatures.append((str(path), ("kept", int(tok)) if tok is not None else None))
                continue
            try:
                stat = step_looks.entry(path_obj)
                if stat is not None and stat_mode.S_ISLNK(stat.st_mode):
                    stat = path_obj.stat()
                stamp = None if stat is None else (
                    stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns,
                )
            except FileNotFoundError:  # absent: 链接的目标消失，按原目录缺失的签名处理。
                stamp = None
            except OSError:
                return None
            signatures.append((str(path), stamp))
        signatures.extend(revisions)
        signatures.extend(database_stamps)
        if not signatures:
            return None
        return _PlannerSignature(tuple(signatures), self._owner_activity(scheduler), database)

    # LLM: 只在上次算签名时唤醒和观察都在本人库里才用。库外的调度账本和协作目录不在这一眼里，下一次规划（最多隔十秒）会看。
    # 函数用途: 本人的运行库从上次算签名到现在没有新提交，不用重新算签名。
    def _owner_database_rests(self, scheduler: object, previous: _PlannerSignature) -> bool:
        from ..agent.conversation.observation_index import resolve_conv_db_scope
        from ..agent.conversation.store_wakes import _kept_db_family_stamp
        from ..agent.user_space import kept_files

        if previous.database is None:
            return False
        scope = resolve_conv_db_scope(scheduler.store.storage.root)
        return scope is not None and _kept_db_family_stamp(kept_files.db_path_for_root(scope[0], "user")) == previous.database

    # LLM: 他自己说话、占用实例、写库都不是新的事；真正的新事（唤醒、观察、日程、协作）都写在签名的 facts 里，下一眼就比得出来。
    #   唤醒或观察不在库里时看不全，有唤醒在等时任何动静都可能放行它：这两种情况照旧一有动静就规划。
    # 函数用途: 这个人要不要马上规划，只由事实决定。
    def _plans_by_facts(self, key: object) -> bool:
        previous = self.__dict__.get("_owner_plan_signatures", {}).get(key)
        return previous is not None and previous.database is not None and not self.__dict__.get("_owner_signals_wait", {}).get(key, True)

    # 函数用途: 这个人有了动静：事实现在就看一眼；已经排好的下一次规划最多再等几秒，不由事实决定的马上规划。
    def _bring_plan_forward(self, key: object, now: float) -> None:
        checks = self.__dict__.get("_owner_next_check_at", {})
        if key in checks and self._plans_by_facts(key):
            checks[key] = min(checks[key], now + _PLAN_AFTER_COMMIT_SECONDS)
            self.__dict__.get("_owner_signature_probes", {}).pop(key, None)
        else:
            checks.pop(key, None)

    def _owner_activity(self, scheduler):
        registry, activity = getattr(self, "_registry", None), 0.0
        if registry is not None and hasattr(registry, "_recorded_at"):
            agent = scheduler.runtime.agent
            owner = owner_identity_from_config(agent.config)
            with registry._lock:
                stamps = getattr(registry, "_activity_at", registry._recorded_at)
                activity = stamps.get((owner.provider, owner.owner_kind, owner.owner_id), 0.0)
        return activity

    def _owner_backoff_cap(self):
        config = getattr(self._base_agent, "config", None)
        return _positive_float(getattr(config, "background_idle_owner_max_backoff_seconds", 0.0))

    def _owner_plan_backoff_state(
        self, key: object, scheduler: object, *, active: bool, retries: LaneRetrySnapshot | None = None,
    ) -> tuple:
        """活动和来源换代立即复核；条件等待不是每拍到期的计时器。"""
        streaks = self.__dict__.setdefault("_owner_idle_streaks", {})
        checks = self.__dict__.setdefault("_owner_next_check_at", {})
        signatures = self.__dict__.setdefault("_owner_plan_signatures", {})
        cap = self._owner_backoff_cap()
        now = time.monotonic()
        probes = self.__dict__.setdefault("_owner_signature_probes", {})
        by_facts = self._plans_by_facts(key)
        previous = signatures.get(key)
        wake = getattr(self, "_wake_event", None)
        # 退避时已提交最早截止点。复查过但不在候选里的旧失败，不能反复推翻更新的计划。
        check = checks.get(key, 0.0)
        if (cap and not active and previous is not None and now < check
                and wake is not None and not wake.is_set()
                and self._owner_activity(scheduler) == previous.activity):
            looked = now < probes.get(key, 0.0)
            if looked or self._owner_database_rests(scheduler, previous):
                if not looked:
                    with changing_loop_tables():
                        probes[key] = now + 2.0
                return True, cap, previous, False
        # 有运行中的车道时本来就立即规划，不发表空闲证据。等车道结束再取当前事实。
        signature = self._owner_planner_signature(scheduler) if cap and not active else None
        if retries is None:
            retries = self._lane_retry.snapshot(str(key))
        with changing_loop_tables():
            probes[key] = now + 2.0
            stirred = previous is not None and signature is not None and (
                signature.activity != previous.activity or signature.database != previous.database)
            # 有唤醒在等（例如等他这句话说完）时，每次提交、每次活动都可能放行它，照旧马上规划。
            changed = key in signatures and (
                stirred and not (by_facts and signature.database is not None)
                or getattr(previous, "facts", None) != getattr(signature, "facts", None))  # absent: 上次或这次没有算出签名，两边不同就重新规划
            retry_due = check <= now and any(check <= row.deadline <= now for row in retries.values())
            reset = active or changed or not cap or signature is None or retry_due
            if reset:
                streaks[key], checks[key] = 0, 0.0
            elif stirred:
                checks[key] = min(checks.get(key, 0.0), now + _PLAN_AFTER_COMMIT_SECONDS)
                signatures[key] = signature
        wait = not reset and time.monotonic() < checks.get(key, 0.0)
        return wait, cap, signature, reset

    # LLM: 只有与就绪扫描同一套只读准入放行的待处理唤醒才取消空闲退避；被延后/退避/恢复阻断的唤醒保持指数降频。
    # 函数用途: 将指数退避限制在原有待办的最早可行动时间以内。
    def _owner_plan_idle_delay(
        self, scheduler: object, delay: float, planned_at: float, vetoed: frozenset[str],
        *, paged: bool = False, deadline: float | None = None, retry_delay: float | None = None, owner_key: object = None,
    ) -> float:
        if vetoed:
            # 分页已跳过未获准入的车道，只有最早复查时刻已知时才能安全退避。
            if retry_delay is None:
                if paged:
                    return 0.0
            elif not math.isfinite(retry_delay) or retry_delay <= 0:
                return 0.0
            else:
                delay = min(delay, retry_delay)
        store = getattr(scheduler, "store", None)
        agent = getattr(getattr(scheduler, "runtime", None), "agent", None)
        home = getattr(agent, "home_paths", None)
        root = getattr(getattr(store, "storage", None), "root", None)
        if root is not None and getattr(home, "owner_home_dir", None) and getattr(home, "owner_id", None) and (paged or not vetoed):
            options = {}
            if deadline is not None:
                options["planner_deadline"] = min(time.monotonic() + STORAGE_LANE_SLICE_MS / 1000, deadline)
            schedule = _commit_gateway_background(
                getattr(self, "_shutdown_control", None),
                lambda: owner_wake_schedule(home.owner_home_dir, home.owner_id, root, **options),
                owner=home.owner_id, watermark="wake_schedule",
            )
            if not isinstance(schedule, tuple) or len(schedule) != 3:
                return 0.0
            complete, has_signals, due = schedule
            if (type(complete) is not bool or type(has_signals) is not bool
                    or due is not None and (type(due) not in (int, float) or not math.isfinite(due))):
                return 0.0
            with changing_loop_tables():
                self.__dict__.setdefault("_owner_signals_wait", {})[owner_key] = has_signals or not complete
            if complete and not has_signals:
                return min(delay, max(0.0, due - planned_at)) if due is not None else delay
            if complete and paged:
                # S4-5h：分页路径只在本拍就绪分页已扫完（调用方已核 gateway_ready_planning_incomplete 为假）且被拒车道外
                #   没有可运行线程时才走到这里：待处理唤醒都已按同一套准入门（延后、毒丸、供应退避、恢复阻断、等输入）
                #   判过，此刻都不可运行，保持封顶指数退避；退避到期（不超过 cap）后的下一次规划重新判定。
                return min(delay, max(0.0, due - planned_at)) if due is not None else delay
        if paged:
            # 不为计算空闲节拍再次全读旧 Wake/Pending；日程覆盖未知时按原快节拍重试。
            return 0.0
        wakes = getattr(store, "wakes", None)
        pending = getattr(wakes, "pending", None)
        if callable(pending):
            from ..agent.conversation.runtime import _wake_waits_this_tick

            backoff = getattr(scheduler, "_supply_backoff", None)
            guard = getattr(scheduler, "_recovery_guard", None)
            runtime = getattr(scheduler, "runtime", None)
            can_defer_check = (
                runtime is not None
                and hasattr(runtime, "agent")
                and hasattr(scheduler, "_wake_retry_after")
                and getattr(wakes, "attempts", None) is not None
            )
            for signal in pending():
                thread_id = str(getattr(signal, "thread_id", "") or "").strip()
                if not thread_id or thread_id in vetoed:
                    continue
                if (
                    can_defer_check
                    and hasattr(signal, "wake_signal_id")
                    and hasattr(signal, "reason")
                    and hasattr(signal, "root_task_id")
                    and hasattr(signal, "metadata")
                    and hasattr(signal, "created_at")
                    and _wake_waits_this_tick(scheduler, signal, planned_at)
                ):
                    continue
                if backoff is not None and not backoff.should_attempt(thread_id, planned_at):
                    continue
                task_id = str(getattr(signal, "root_task_id", "") or "").strip()
                if guard is not None and guard.block_for_task(task_id) is not None:
                    continue
                return 0.0
        report = getattr(getattr(store, "progress", None), "list_report", None)
        if callable(report):
            policies, errors = report(enabled_only=True)
            if errors:
                return 0.0
            for policy in policies:
                if getattr(policy, "thread_id", None) in vetoed:
                    continue
                delay = min(delay, max(0.0, float(policy.next_due_at) - planned_at))
        return delay

    # LLM: 空规划只改变进程内下次检查时刻，不修改wake/claim/任务；有活动或新代次时保持零退避。
    # 函数用途: 记录本owner本拍结果并递增封顶的空闲等待。
    def _note_owner_plan(self, key: object, signature: _PlannerSignature | None, delay: float, planned_mono: float) -> None:
        with changing_loop_tables():
            self._owner_plan_signatures[key] = signature
            next_at = planned_mono + delay
            if delay <= 0 or next_at <= time.monotonic():
                self._owner_idle_streaks[key], self._owner_next_check_at[key] = 0, 0.0
                return
            self._owner_idle_streaks[key] = min(5, self._owner_idle_streaks.get(key, 0) + 1)
            self._owner_next_check_at[key] = next_at

    # LLM: 只在真正规划的线程创建原作用域；连接始终跨拍复用，不改变后台执行连接及owner退休清理。
    # 函数用途: 为一个owner激活跨拍复用的SQLite规划连接表。
    def _planner_sqlite_scope(self, owner_key: object):
        from ..agent.runtime_db.sqlite_scope import (
            activate_sqlite_scope,
            new_persistent_sqlite_scope,
        )

        scopes = self.__dict__.setdefault("_owner_planner_sqlite_scopes", {})
        used_at = self.__dict__.setdefault("_owner_planner_scope_used_at", OrderedDict())
        with changing_loop_tables():
            scope = scopes.get(owner_key)
            if scope is None or scope.closed:
                scope = new_persistent_sqlite_scope()
                scopes[owner_key] = scope
            used_at.pop(owner_key, None)
            used_at[owner_key] = time.monotonic()
            if isinstance(used_at, OrderedDict):
                used_at.move_to_end(owner_key)
        return activate_sqlite_scope(scope)

    # LLM: 只回收进程内规划表，保留原持久任务；关闭失败按原日志上报，不吞中断或改owner身份。
    # 函数用途: 在owner退休或停机时关闭其规划连接。
    def _drop_owner_planner_scope(self, owner_key: object) -> None:
        from ..agent.runtime_db.sqlite_scope import close_persistent_sqlite_scope

        scope = getattr(self, "_owner_planner_sqlite_scopes", {}).pop(owner_key, None)
        getattr(self, "_owner_planner_scope_used_at", {}).pop(owner_key, None)
        if scope is None:
            return
        close = partial(close_persistent_sqlite_scope, scope)
        if scope.thread is threading.current_thread():
            close()
            return
        try:
            _owner_steps(self).run(("close", id(scope)), close)
        except OwnerStepLate:
            pass  # keep: 这个用户的目录没响应，关连接的那一步留在他自己的线程上，回来就关。

    # 连接只能由打开它的线程关；迟到的一步不再往表里放连接，所以换线程时一次取完。
    # 函数用途: 换线程时从表里取走旧线程的全部规划连接，返回由旧线程执行的关闭动作。
    def _leave_planner_scopes(self, thread):
        from ..agent.runtime_db.sqlite_scope import close_persistent_sqlite_scope

        scopes = self.__dict__.setdefault("_owner_planner_sqlite_scopes", {})
        left = [scopes.pop(key) for key, scope in tuple(scopes.items()) if scope.thread is thread]

        def close_mine():
            for scope in left:
                close_persistent_sqlite_scope(scope)

        return close_mine

    # LLM: 表只跟随当前owner调度器，60秒未使用即退役；逐owner收集错误后继续清理，最后传播首错。
    # 函数用途: 有界保留当前规划者并释放退出或长期未规划的owner连接。
    def _retain_owner_planner_scopes(self, owner_keys: set[object]) -> None:
        now = time.monotonic()
        used_at = getattr(self, "_owner_planner_scope_used_at", {})
        first_error = None
        for key in tuple(getattr(self, "_owner_planner_sqlite_scopes", {})):
            if key not in owner_keys or now - used_at.get(key, now) >= 60.0:
                try:
                    self._drop_owner_planner_scope(key)
                except BaseException as exc:
                    first_error = exc if first_error is None else first_error
        for state in (
            getattr(self, "_owner_idle_streaks", {}),
            getattr(self, "_owner_next_check_at", {}),
            getattr(self, "_owner_plan_signatures", {}),
            getattr(self, "_owner_signature_probes", {}),
            self.__dict__.setdefault("_owner_signals_wait", {}),
        ):
            for key in tuple(state):
                if key not in owner_keys:
                    state.pop(key, None)
        if first_error is not None:
            raise first_error


# LLM: 只读原用户活动代次，后台消息或元数据更新时间不算新用户输入；读不到不能解除挂起。
# 函数用途: 为等待新消息的车道取得规范线程入站标记。
def _thread_compact_retry_fingerprint(scheduler, thread_id):
    from .gateway_compact_retry import compact_retry_fingerprint

    try:
        return compact_retry_fingerprint(scheduler, thread_id)
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        return None


def _thread_inbound_marker(scheduler, thread_id: str) -> str | None:
    store = getattr(scheduler, "store", None) or getattr(
        getattr(getattr(scheduler, "runtime", None), "agent", None), "conversation_store", None
    )
    try:
        thread = store.threads.require(thread_id)
        metadata = thread.metadata or {}
        generation = metadata.get("user_activity_generation", 0)
        if type(generation) is not int or generation < 0:
            return None
        return hot_json.dumps([generation, metadata.get("last_user_activity_request_id", "")])
    except (AttributeError, KeyError, OSError, ValueError, DataCorruptionError):
        return None


# LLM: 只在压缩失败或结果待核实时问一次，不进热路径。执行线程（execution_threads 建的 work_ 会话）没有人能在里面说话；别的会话看有没有
#   还开着的定时任务布置在里面。清单读不出来时按有处理：多试一次没有坏处，停住却没人知道。
# 函数用途: 判断这个会话出错后能不能停下来等用户说话。
def _lane_may_wait_for_user(scheduler, thread_id: str) -> bool:
    from ..agent.scheduler.repository import SchedulerRepositoryError, scheduler_job_thread_ids

    if thread_id.startswith("work_"):
        return False
    service = getattr(scheduler, "scheduler_service", None)  # absent: 没有接定时服务的宿主没有定时任务
    if service is None:
        return True
    try:
        jobs, unreadable = service.repository.list_jobs()
    except (SchedulerRepositoryError, OSError):  # keep: 清单一时读不出不是没有任务，照有任务处理
        return False
    return not unreadable and not any(
        job["status"] == "active" and thread_id in scheduler_job_thread_ids(job) for job in jobs)


def _background_thread_deleted(scheduler, thread_id: str) -> bool:
    """只把规范线程记录确实缺失视为删除，损坏、权限错误和未发布继任线程仍走原诊断。记录在这个人的库里时问库，磁盘上本来就没有它。"""
    from ..agent.user_space import kept_files

    path_for = getattr(getattr(getattr(scheduler, "store", None), "storage", None), "thread_path", None)
    if not callable(path_for):
        return False
    path = path_for(thread_id)
    if not isinstance(path, Path):
        return False
    if kept_files.active_ref(path) is not None:
        return not kept_files.exists(path)
    return not os.path.lexists(path)


def _retire_deleted_thread_sources(scheduler, thread_id: str = "") -> bool:
    """退休删除线程的一页活跃来源，不扫历史、不修改原任务状态或重建旧线程。"""
    if thread_id and not _background_thread_deleted(scheduler, thread_id):
        return False
    store = getattr(scheduler, "store", None)
    if not callable(getattr(getattr(store, "storage", None), "thread_path", None)):
        return False
    wakes = store.wakes.pending(limit=100)
    try:
        observations = store.observations.unhandled_requiring_main(limit=100)
    except ObservationIndexIncomplete:
        observations = []  # 游标已推进；本拍仍可结清独立的 wake 和 policy。
    policies, _errors = store.progress.list_report(enabled_only=True)
    candidates = ({thread_id} if thread_id else
                  {row.thread_id for row in [*wakes, *observations, *policies] if row.thread_id})
    deleted = {key for key in candidates if _background_thread_deleted(scheduler, key)}
    if not deleted:
        return False
    for signal in wakes:
        if signal.thread_id in deleted:
            try:
                store.wakes.mark_handled(signal.wake_signal_id)
            except ObservationIndexIncomplete:
                # wake 已结案，关联观察的有界确认留给索引下一拍继续。
                pass
    ids = [event.observation_id for event in observations if event.thread_id in deleted]
    if ids:
        try:
            store.observations.mark_handled(ids)
        except ObservationIndexIncomplete:
            pass
    for policy in policies:
        if policy.thread_id in deleted:
            store.progress.disable(policy.policy_id)
    return True


# LLM: 仅持有本进程执行槽；规划缓存继承私有mixin，原scheduler/store仍是durable执行权威。
# 类用途: 公平提交owner/thread后台车道，不把规划连接传给执行线程。
def _retain_background_owner_order(previous, current):
    """保留仍活着的 owner 排队顺序，新增 owner 加在本轮后面。"""
    retained = deque(key for key in previous if key in current)
    seen = set(retained)
    retained.extend(key for key in current if key not in seen)
    return retained


class _BackgroundThreadLaneSupervisorMixin(_BackgroundOwnerPlannerMixin):
    def _project_owner_readiness(self, ready, key, now):
        check = getattr(self, "_owner_next_check_at", {}).get(key, 0.)
        probe = getattr(self, "_owner_signature_probes", {}).get(key, 0.)
        ready.schedule(key, check, probe, now)

    def _replace_planner_owner(self, ready, key, scheduler, now):
        if key in ready.links:
            ready.remove(key)
            for name in ("_owner_idle_streaks", "_owner_next_check_at", "_owner_plan_signatures", "_owner_signals_wait",
                         "_owner_signature_probes", "_leftovers_checked"):
                getattr(self, name, {}).pop(key, None)
            self._lane_retry.discard_owner(str(key))
            self._drop_owner_planner_scope(key)
        if scheduler is not None:
            ready.attach(key, scheduler)
            self._project_owner_readiness(ready, key, now)

    def _sync_planner_membership(self, now):
        ready = getattr(self, "_planner_ready", None)
        if ready is None:
            self._planner_ready = ready = OwnerReadiness()
            self._thread_plan_order = ready.order
        if ready.base is not self._base_scheduler:
            self._replace_planner_owner(ready, _BASE_SCHEDULER_KEY, self._base_scheduler, now)
            ready.base = self._base_scheduler
        schedulers = self._owner_schedulers
        if not isinstance(schedulers, OwnerSchedulers):
            # 仅在接管预装的普通映射时建一次索引，正常路径从空表开始。
            self._owner_schedulers = schedulers = OwnerSchedulers(schedulers)
            for key in ready.links:
                if key != _BASE_SCHEDULER_KEY:
                    schedulers.changed[key] = None
        while schedulers.changed:
            key = next(iter(schedulers.changed))
            self._replace_planner_owner(ready, key, schedulers.get(key), now)
            del schedulers.changed[key]
        return ready

    def _invalidate_planner_probes(self):
        # 发现先消费事件；没有键的通知按代次作废，绝不清空再重建全表。
        ready = getattr(self, "_planner_ready", None)
        if ready is not None:
            ready.epoch += 1

    def _wake_planner_owners(self, ready, limit):
        # 提示不等于就绪 owner。每个来源另给一小页跳过冷键、软键和重复键，
        # 满页可能仍有积压，只续一个短拍，不在锁内追空整个队列。
        hint_limit = limit + _OWNER_SYNC_SLICE_COUNT
        full_page = matched = overflow = keyed = False

        def activate(tags, bring_forward=None):
            nonlocal full_page, matched, keyed
            keyed |= bool(tags)
            if len(tags) == hint_limit:
                full_page = True
            for tag in tags:
                for key in ready.targets.get(tag, ()):
                    matched = True
                    if bring_forward is None:
                        getattr(self, "_owner_next_check_at", {}).pop(key, None)
                    else:
                        bring_forward(key, time.monotonic())
                    ready.activate(key)

        registry = getattr(self, "_registry", None)
        pool = getattr(self, "_owner_pool", None)
        hints = getattr(self, "_wake_hints", None)
        if callable(getattr(registry, "take_planner_activity", None)):
            activate(registry.take_planner_activity(hint_limit), self._bring_plan_forward)
            activate(registry.take_planner_due(hint_limit))
        if callable(getattr(pool, "take_planner_pins", None)):
            activate(pool.take_planner_pins(hint_limit), self._bring_plan_forward)
        if callable(getattr(hints, "take_planner_runtime", None)):
            tags, overflow = hints.take_planner_runtime(hint_limit)
            activate(tags)
        activate(take_schedule_changes(hint_limit))
        event = getattr(self, "_wake_event", None)
        signaled = bool(event is not None and event.is_set())
        # 带键通知已经逐项激活；只有丢键或无法定位的真实事件才让整轮探针失效。
        consumed = self.__dict__.pop("_planner_wake_pending", False)
        fresh = signaled and not getattr(self, "_planner_event_seen", False)
        if overflow or ((consumed or fresh) and not keyed):
            self._invalidate_planner_probes()
        self._planner_event_seen = signaled
        return full_page, matched

    def _expire_planner_scopes(self, now, limit):
        # 使用时重新排到末尾，最旧的一项未过期就不再看后面。
        used = getattr(self, "_owner_planner_scope_used_at", {})
        for _ in range(min(len(used), limit)):
            key = next(iter(used))
            if now - used[key] < 60.:
                break
            self._drop_owner_planner_scope(key)

    # LLM: 规划单线程且不调用模型，提交按所有者轮转、同时受全局及逐所有者上限约束，并以持久线程身份为键。
    # base及结构化main身份使用管理员上限，其余owner使用普通上限；就绪查询与剩余槽位共用同一所选预算。
    # 恢复扫描属于Gateway独立孤儿对账器，准备阶段必须跳过重复内联扫描，再提交就绪车道。
    # 每个owner的prepare/ready短查询始终跨拍复用连接；异常也解除Context，提交和后台执行不继承连接。
    # 函数用途: 复用规划连接后公平提交就绪会话；等待与暂停不占工位，单owner异常不影响其它窗口。
    def _submit_ready_thread_ticks(self) -> None:
        self._thread_submit_counts = (0, 0)
        global_limit = _background_owner_workers(self._base_agent)
        available = max(0, global_limit - len(self._inflight))
        per_owner_limit = _background_threads_per_owner(self._base_agent)
        admin_per_owner_limit = _background_admin_threads_per_owner(self._base_agent)
        planned_mono = time.monotonic()
        ready = self._sync_planner_membership(planned_mono)
        owner_count = 1 + len(self._owner_schedulers)
        self._expire_planner_scopes(planned_mono, min(global_limit, owner_count, _OWNER_SYNC_SLICE_COUNT))
        if available <= 0:
            self._thread_plan_remaining = 0
            return
        candidates: list[tuple[object, BackgroundMainAgentScheduler, list[str]]] = []
        planned_at = time.time()
        segment_limit = min(available, owner_count)
        before_wakes = len(ready.order) + len(ready.following)
        more_hints, woken = self._wake_planner_owners(ready, segment_limit)
        # 池内缓存驻留不代表执行；只有原pin计数才说明前台/后台正在租用这个实例，共享容量凭证不算租用。
        leased_pools = tuple(pool for pool in _iter_loaded_owner_pools(self)
                             if getattr(pool, "has_agent_leases", None) and pool.has_agent_leases())
        active_by_owner = getattr(self, "_active_by_owner", None)
        if active_by_owner is None:
            # 旧适配器只提供在途表；正常路径按提交与收割增量维护。
            active_by_owner = {}
            for key in self._inflight:
                if isinstance(key, tuple) and len(key) == 2:
                    active_by_owner.setdefault(key[0], set()).add(str(key[1]))
        for key, threads in active_by_owner.items():
            # 在途 owner 数不超过执行槽；只激活仍在等探测的项。
            if threads and key in ready.probes:
                ready.activate(key)
        members = getattr(self, "_scheduler_order", None)
        urgent = self.__dict__.setdefault("_urgent_schedulers", OrderedDict())
        take_main = getattr(getattr(self, "_registry", None), "take_main_activity", None)
        if take_main is not None and take_main():
            urgent[_BASE_SCHEDULER_KEY] = None
        for key in tuple(urgent):
            # 活动项与到期项共用同一就绪队列；条目数不超过在册调度器数。
            if key not in ready.links:
                del urgent[key]
                continue
            self._bring_plan_forward(key, planned_mono)
            ready.activate(key)
        # 关闭退避时，旧截止点全部到期；仍只按原有可用工位分片。
        due_until = planned_mono if self._owner_backoff_cap() else math.inf
        ready.promote(due_until, segment_limit)
        queued = len(ready.order)
        total_ready = queued + len(ready.following)
        idle_audit = False
        # 没有通知源时，为冷却中的 owner 保留一次有界磁盘复核机会；不扩大就绪额度或自激续拍。
        retry_probe = getattr(self, "_wake_event", None) is None and self._lane_retry.has_failures()
        registry = getattr(self, "_registry", None)
        proof = members is not None and callable(getattr(registry, "activity_revision", None))
        stamp, checked, earliest = None, 0, math.inf
        if proof:
            # 连续完整一圈均已承诺空闲退避时，最早复查前无须再次枚举。
            # 失败的复核点已加入截止队列；新活动、提示、pin、在途、配置变化和就绪队列都退回原就绪判断。
            revision = registry.activity_revision()
            cap = getattr(self._base_agent.config, "background_idle_owner_max_backoff_seconds", 0)
            wake = getattr(self, "_wake_event", None)
            probes = getattr(self, "_owner_signature_probes", {})
            stamp = (revision, cap) if wake is not None else (revision, cap, None)
            previous, checked, earliest = getattr(self, "_idle_rotation", (None, 0, math.inf))
            if (previous != stamp or earliest <= planned_mono or leased_pools or self._inflight or urgent
                    or woken or more_hints or total_ready or ready.deadlines.due(due_until)
                    or ready.probe_due(planned_mono)
                    or (wake is not None and wake.is_set())
                    or len(probes) < checked):
                checked, earliest = 0, math.inf
            elif checked >= owner_count:
                if wake is not None:
                    self._thread_plan_remaining = 0
                    return
                # 无提示不能跳过整拍。只在已证明的退避窗口内复查两个身份，
                # 每个被选者仍读磁盘；发现变化即在本拍恢复原空槽和时限，不缩执行额度。
                idle_audit = True
            self._idle_rotation = (stamp, 0, math.inf)
        # 原轮转的尾数可能只有一项，不能让它截断刚刚入队的活动或到期项。
        remaining = total_ready
        if not woken and total_ready == before_wakes:
            remaining = min(total_ready, getattr(self, "_thread_plan_remaining", 0) or total_ready)
        deferred = []
        visited = segments = candidates_planned = 0
        # 2.8：规划阶段时间预算；按就绪队列轮转，先给每个 owner 一个首槽。
        plan_deadline = time.monotonic() + _THREAD_PLAN_STAGE_BUDGET_SECONDS
        try:
            for _ in range(segment_limit):
                if idle_audit and visited >= 2 and checked >= owner_count:
                    break
                if visited and time.monotonic() >= plan_deadline:
                    break
                if visited < queued:
                    # 活动与原轮转交替；只从本波已排队者中提前一项，不把下一波拉回。
                    use_hint = bool(urgent) and not getattr(self, "_rotation_due", False)
                    owner_key = next(iter(ready.order))
                    if use_hint:
                        owner_key = next((key for key in urgent if key in ready.order), owner_key)
                    del ready.order[owner_key]
                    self._rotation_due = use_hint and owner_key in urgent
                elif ready.probe_due(planned_mono) or (ready.probes and (
                    (idle_audit and checked >= owner_count) or (retry_probe and not visited)
                )):
                    owner_key = ready.take_probe()
                    getattr(self, "_owner_signature_probes", {}).pop(owner_key, None)
                else:
                    break
                prompted = owner_key in urgent
                urgent.pop(owner_key, None)
                visited += 1
                scheduler = (self._base_scheduler if owner_key == _BASE_SCHEDULER_KEY
                             else self._owner_schedulers.get(owner_key))
                if owner_key != _BASE_SCHEDULER_KEY and members is not None:
                    # 成员表只存订阅与驻留身份，不做第二套轮转。池交接后不规划旧实例，
                    # 未兑现的活动留到退场交接，不把漏查算进空闲证明。
                    member = members.get(owner_key)
                    contains = getattr(member[1], "has_hard_agent", None) if member is not None else None
                    if (member is None or member[0] is not scheduler
                            or (contains is not None and not contains(scheduler.runtime.agent))):
                        if prompted:
                            deferred.append(owner_key)
                        checked, earliest = 0, math.inf
                        continue
                if scheduler is None:
                    continue
                owner_limit = (
                    admin_per_owner_limit
                    if owner_key == _BASE_SCHEDULER_KEY or getattr(owner_key, "owner_kind", None) == "main"
                    else per_owner_limit
                )
                if prompted and len(active_by_owner.get(owner_key, ())) >= owner_limit:
                    # owner 工位已满并非已完成规划；延后至本拍结束，避免挤掉其它 owner。
                    deferred.append(owner_key)
                try:
                    active_agents = set()
                    if leased_pools:
                        agent = getattr(getattr(scheduler, "runtime", None), "agent", None)
                        if any(pool.is_agent_pinned(agent) for pool in leased_pools):
                            active_agents.add(id(agent))
                    pending = _owner_steps(self).run(("plan", owner_key), partial(
                        self._plan_owner_threads,
                        owner_key,
                        scheduler,
                        owner_limit,
                        active_threads=active_by_owner.get(owner_key, set()),
                        active_agents=active_agents,
                        planned_at=planned_at,
                        planned_mono=planned_mono,
                        deadline=plan_deadline,
                    ))
                except OwnerStepLate:
                    # 只有他自己等：一秒后再问，目录恢复了就从头规划。
                    pending, later = None, time.monotonic() + OWNER_STEP_NEXT_PATIENCE_SECONDS
                    self.__dict__.setdefault("_owner_next_check_at", {})[owner_key] = later
                    self.__dict__.setdefault("_owner_signature_probes", {})[owner_key] = later
                    self.__dict__.setdefault("_owner_plan_signatures", {})[owner_key] = None
                finally:
                    self._project_owner_readiness(ready, owner_key, time.monotonic())
                if proof:
                    until = min(getattr(self, "_owner_next_check_at", {}).get(owner_key, 0.0),
                                getattr(self, "_owner_signature_probes", {}).get(owner_key, 0.0))
                    if (until <= planned_mono or pending
                            or getattr(self, "_owner_plan_signatures", {}).get(owner_key) is None):
                        checked, earliest = 0, math.inf
                    else:
                        checked, earliest = min(owner_count, checked + 1), min(earliest, until)
                if pending is None:
                    continue
                segments += 1
                pending = pending[:available]
                candidates_planned += len(pending)
                if pending and owner_count > 1:
                    self._submit_thread_candidates([(owner_key, scheduler, pending[:1])], available=available)
                    del pending[:1]
                if pending:
                    candidates.append((owner_key, scheduler, pending))
                available = max(0, global_limit - len(self._inflight))
                if not available:
                    return

            # 本拍已访问的 owner 都有机会取得首槽，按轮询提交其余车道。
            if candidates or not candidates_planned:
                self._submit_thread_candidates(candidates, available=available)
        finally:
            for key in deferred:
                urgent[key] = None
            if proof:
                self._idle_rotation = stamp, checked, earliest
                if idle_audit and checked >= owner_count:
                    # 安全轮转不是待执行积压，不能使主循环按短分片自唤醒。
                    remaining = visited
            self._thread_submit_counts = (segments, candidates_planned)
            more_due = more_hints or ready.deadlines.due(due_until) or (
                queued < segment_limit and ready.probe_due(planned_mono)
            )
            if idle_audit and checked >= owner_count:
                more_due = False
            # 预热或调度车道在途时按分片节拍收割：完成即接上调度器或规划新发唤醒，不等空闲间隔。
            # 只按调度车道自己的 owner 表查在途键，不逐拍枚举全部在途车道；被外部清掉的键在此剔除。
            lanes = self.__dict__.get("_scheduler_lane_owners")
            if lanes:
                self._scheduler_lane_owners = lanes = {key for key in lanes if (key, _SCHEDULER_LANE_ID) in self._inflight}
            settling = int(bool(getattr(self, "_owner_warmups", None)) or bool(lanes))
            self._thread_plan_remaining = (
                max(int(more_due), settling, remaining - visited) if len(self._inflight) < global_limit else settling
            )

    # 函数用途: 空闲复核与完整规划共用同一个退避节拍。
    def _idle_plan_interval(self, owner_key, cap):
        streak = self._owner_idle_streaks.get(owner_key, 0) + 1
        return min(cap, 0.5 * (2 ** min(2 * streak - 1, 5)))

    def _plan_owner_threads(
        self,
        owner_key: object,
        scheduler: BackgroundMainAgentScheduler,
        owner_limit: int,
        *,
        active_threads: set[str],
        active_agents: set[int],
        planned_at: float,
        planned_mono: float,
        deadline: float,
    ) -> list[str] | None:
        """退避返回 None；空列表表示本段没有可提交车道。仅规划期激活 SQLite 作用域。"""
        from ..agent.io.sqlite_pool import nonblocking_sqlite_checkout

        owner_slots = max(0, owner_limit - len(active_threads))
        if owner_slots <= 0:
            return []
        cap, signature = 0.0, None
        try:
            agent = getattr(getattr(scheduler, "runtime", None), "agent", None)
            # 前台正占用这个实例，只说明他在说话；后台会话在跑时照旧每拍规划。
            active = bool(active_threads) or id(agent) in active_agents and not self._plans_by_facts(owner_key)
            label = str(owner_key)
            retries = self._lane_retry.snapshot(label)
            wait, cap, signature, reset = self._owner_plan_backoff_state(
                owner_key, scheduler, active=active, retries=retries,
            )
            if wait:
                return None
            checked = self.__dict__.setdefault("_leftovers_checked", {})
            if checked.get(owner_key) is not scheduler:
                # 接着做的那一步要知道上一个进程做到哪里。
                _check_what_the_last_process_left(agent)
                with changing_loop_tables():
                    checked[owner_key] = scheduler
            with self._planner_sqlite_scope(owner_key), nonblocking_sqlite_checkout():
                # 复核点照旧到达。没有续页、失败或信号，且每个准备步骤仍然空闲，才续用原节拍。
                if (not reset and not retries and self._owner_idle_streaks.get(owner_key, 0) >= 3
                        and self._plans_by_facts(owner_key) and isinstance(scheduler, BackgroundMainAgentScheduler)
                        and scheduler.gateway_step_idle(planned_at)
                        and owner_schedule_still_empty(agent.home_paths.owner_home_dir, agent.home_paths.owner_id,
                                                      scheduler.store.storage.root, signature.database)):
                    self._note_owner_plan(owner_key, signature, self._idle_plan_interval(owner_key, cap), planned_mono)
                    return None
                partial = False
                try:
                    # 给持久唤醒留一个存储分片。窗口较短时平分余量，保持同一轮的全局截止时间。
                    # 单次 I/O 越过准备期限时，prepare_tick 保留步骤游标，完成一轮后让就绪读取先走。
                    remaining = max(0.0, deadline - time.monotonic())
                    prepare_until = deadline - min(remaining / 2, STORAGE_LANE_SLICE_MS / 1000)
                    scheduler.prepare_tick(now=planned_at, include_orphan_supervision=False, deadline=prepare_until)
                except ObservationIndexIncomplete:
                    partial = True
                finally:
                    _log_slow_prepare_operations(scheduler)
                try:
                    ready = scheduler.ready_thread_ids(
                        now=planned_at,
                        limit=owner_limit + len(active_threads) + len(retries),
                        deadline=deadline,
                        active_threads=active_threads,
                    )
                except ObservationIndexIncomplete:
                    # 同一原就绪查询取一个工位即可在读观察前返回已有 wake，所有准入门保持原样。
                    partial = True
                    ready = scheduler.ready_thread_ids(
                        now=planned_at, limit=1, deadline=deadline, active_threads=active_threads,
                    )
                # 用同一批准入结果决定提交和退避；不能为了算延迟再读模型、指纹或输入代次。
                pending = [tid for tid in ready if tid not in active_threads
                           and self._thread_lane_can_retry(scheduler, label, tid, retries)]
                delay = 0.0
                incomplete = getattr(scheduler, "gateway_ready_planning_incomplete", None)
                if (not pending and not active and cap and signature is not None and not partial
                        and time.monotonic() < deadline and not (callable(incomplete) and incomplete())):
                    vetoed = frozenset(ready)
                    retry_delay = (self._lane_retry.veto_delay(label, retries, vetoed, planned_mono)
                                   if retries or vetoed else math.inf)
                    if vetoed:
                        delay = cap
                    elif not reset or retries:
                        # 新事实由每2秒一次的签名复核带来，到期点由下面的日程给出；空规划只是兜底，按 1、4、16 秒拉开。
                        delay = min(retry_delay, self._idle_plan_interval(owner_key, cap))
                    if delay:
                        delay = self._owner_plan_idle_delay(
                            scheduler, delay, planned_at, vetoed, paged=callable(incomplete), deadline=deadline,
                            retry_delay=retry_delay, owner_key=owner_key,
                        )
            self._note_owner_plan(owner_key, signature, delay, planned_mono)
        except BackgroundCommitRefused:
            return []
        except ObservationIndexIncomplete:
            return []  # 分片同步继续下一拍，不进入异常退避或阻塞其它 owner。
        except Exception as exc:
            if isinstance(exc, KeyError) and _retire_deleted_thread_sources(scheduler):
                return []
            _print_gateway_loop_error(
                "gateway_background_main.plan",
                f"background-main:{owner_key}",
                exc,
            )
            if cap > 0:
                # 规划失败与空闲同样按封顶指数退避（上限沿用 background_idle_owner_max_backoff_seconds），
                # 已删除或读不出的 owner 不再每拍重复同一条错误；cap=0 仍每拍规划。
                streak = self._owner_idle_streaks.get(owner_key, 0) + 1
                self._note_owner_plan(owner_key, signature, min(cap, 0.5 * (2 ** min(streak, 5))), planned_mono)
            return []
        return pending[:owner_slots]

    # LLM: 配置与模型指纹只在失败车道复查（指纹只在环境暂停时读）；读取失败也局限于当前线程，不让一份坏配置阻塞同用户其它会话。
    # 函数用途: 检查一条后台车道是否可以再跑，不构造后端或占用模型执行工位。
    def _thread_lane_can_retry(
        self, scheduler: BackgroundMainAgentScheduler, label: str, thread_id: str,
        retries: LaneRetrySnapshot | None = None,
    ) -> bool:
        try:
            if _background_thread_deleted(scheduler, thread_id):
                _retire_deleted_thread_sources(scheduler, thread_id)
                self._lane_retry.succeeded(label, thread_id)
                return False
            return self._lane_retry.ready(
                label, thread_id, snapshot=retries,
                model_ready=lambda: thread_model_is_configured(scheduler.runtime.agent, thread_id),
                fingerprint=lambda: thread_model_fingerprint(scheduler.runtime.agent, thread_id),
                inbound_marker=lambda: _thread_inbound_marker(scheduler, thread_id),
                compact_fingerprint=lambda: _thread_compact_retry_fingerprint(scheduler, thread_id),
            )
        except Exception as exc:
            self._record_thread_failure(label, thread_id, exc)
            return False

    # LLM: 执行异常与恢复检查异常共用 typed 退避及脱敏日志，不修改持久 wake、claim 或 Goal。
    # 函数用途: 记录精确失败车道和恢复条件，环境级故障按车道暂停，普通错误从 BACKGROUND_MAIN_ERROR_BACKOFF_SECONDS 起连续翻倍冷却并封顶。
    def _record_thread_failure(self, label: str, thread_id: str, exc: Exception, *,
                               wait_for_inbound_marker: str | None = None,
                               compact_retry_fingerprint: str | None = None, scheduler=None) -> None:
        import inspect

        from ..agent.conversation.compact_guard import ConversationCompactError
        from ..agent.runtime_db.operations import RuntimeRecoveryRequiredError
        from ..agent.user_space.owner_quota import OwnerQuotaUnavailable

        is_headless = str(thread_id or "").startswith("thread-bg-")
        sig = inspect.signature(self._lane_retry.failed)
        kwargs = {"delay": BACKGROUND_MAIN_ERROR_BACKOFF_SECONDS, "wait_for_inbound_marker": wait_for_inbound_marker}
        if "headless" in sig.parameters:
            kwargs["headless"] = is_headless
        if "compact_fingerprint" in sig.parameters:
            kwargs["compact_fingerprint"] = compact_retry_fingerprint
        if (scheduler is not None and isinstance(exc, (RuntimeRecoveryRequiredError, ConversationCompactError))
                and not _lane_may_wait_for_user(scheduler, thread_id)):
            kwargs["may_wait_for_user"] = False
        self._lane_retry.failed(label, thread_id, exc, **kwargs)

        if isinstance(exc, (
            OwnerQuotaUnavailable, RuntimeRecoveryRequiredError, ConversationCompactError,
        )) or is_scheduler_store_contention(exc):
            return
        _print_gateway_loop_error(
            "gateway_background_main.iteration", f"background-main:{label}:{thread_id}", exc,
        )

    # LLM: 规划拍注入的调度车道入口：各 owner 的预留/准入/准备/挂接在有界后台池里并行推进，规划线程只做在途去重和空闲证明。
    #   同一 owner 同时至多一条（在途键即身份检查）；调度车道不占最后一个空工位（留给就绪会话），工位不足时返回 False，
    #   由规划拍按原分片同步推进，到期工作和会话车道都不饿死。
    # 函数用途: 为一个 owner 提交调度车道；在途、停机或已证明空闲时不重复提交。
    def _submit_scheduler_lane(self, scheduler: BackgroundMainAgentScheduler, now: float) -> bool:
        owner_key = (_BASE_SCHEDULER_KEY if scheduler is getattr(self, "_base_scheduler", None)
                     else id(scheduler.runtime.agent))
        lane_key = (owner_key, _SCHEDULER_LANE_ID)
        if lane_key in self._inflight or self._shutdown_control.stopping:
            return True
        service = getattr(scheduler, "scheduler_service", None)
        if service is None or service.tick_slice_idle(now=now):
            return True
        with changing_loop_tables():
            if len(self._inflight) + 1 >= _background_owner_workers(self._base_agent):
                return False
            agents_by_lane = getattr(self, "_retire_agents_by_lane", None)
            if agents_by_lane is None:
                self._retire_agents_by_lane = agents_by_lane = {}
                self._retire_lane_counts = {}
            self._inflight[lane_key] = self._get_executor().submit(self._run_scheduler_lane, scheduler, str(owner_key))
            self.__dict__.setdefault("_scheduler_lane_owners", set()).add(owner_key)
            agent_id = id(scheduler.runtime.agent)
            agents_by_lane[lane_key] = agent_id
            self._retire_lane_counts[agent_id] = self._retire_lane_counts.get(agent_id, 0) + 1
        return True

    # LLM: 车道登记为原停机执行片：停机/暂停时不接新片，片间复核停止；账本写仍由原仓库事务与 CAS 裁决。
    # 函数用途: 在后台池里背靠背推进一个 owner 的调度拍分片，返回(调度器, 新发唤醒, 本轮可续)。
    def _run_scheduler_lane(self, scheduler: BackgroundMainAgentScheduler, label: str) -> tuple:
        wake_ids: list[str] = []
        try:
            repo = getattr(getattr(scheduler.runtime.agent, "subagents", None), "runtime_db", None)
            with self._shutdown_control.observe(repo, lane=(label, _SCHEDULER_LANE_ID)):
                wake_ids = scheduler.advance_scheduler_runs(
                    deadline=time.monotonic() + _SCHEDULER_LANE_BUDGET_SECONDS,
                    stopping=lambda: self._shutdown_control.stopping,
                )
        except InterruptedError:
            pass
        service = getattr(scheduler, "scheduler_service", None)
        return scheduler, wake_ids, bool(service is not None and service.tick_slice_continuable())

    # LLM: 候选提交使用已有界执行器，工作者取得运行认领之前绝不改变持久来源状态。
    # LLM: 停机关闭同一进程内提交门；已入队但未进入的job仍由原观察入口拒绝。
    # 函数用途: 按 owner 轮询把候选会话填入剩余全局工位。
    def _submit_thread_candidates(
        self,
        candidates: list[tuple[object, BackgroundMainAgentScheduler, list[str]]],
        *,
        available: int,
    ) -> None:
        if not candidates or self._shutdown_control.stopping:
            return
        executor = self._get_executor()
        agents_by_lane = getattr(self, "_retire_agents_by_lane", None)
        if agents_by_lane is None:
            self._retire_agents_by_lane = agents_by_lane = {}
            self._retire_lane_counts = {}
        lane_counts = self._retire_lane_counts
        while not self._shutdown_control.stopping and available > 0 and any(rows for _key, _scheduler, rows in candidates):
            for owner_key, scheduler, rows in candidates:
                if available <= 0:
                    break
                if not rows:
                    continue
                thread_id = rows.pop(0)
                lane_key = (owner_key, thread_id)
                self._inflight[lane_key] = executor.submit(
                    self._counted_thread_tick,
                    scheduler,
                    str(owner_key),
                    thread_id,
                )
                if hasattr(self, "_active_by_owner"):
                    self._active_by_owner.setdefault(owner_key, set()).add(str(thread_id))
                agent = getattr(getattr(scheduler, "runtime", None), "agent", None)
                if agent is not None:
                    agent_id = id(agent)
                    agents_by_lane[lane_key] = agent_id
                    lane_counts[agent_id] = lane_counts.get(agent_id, 0) + 1
                available -= 1

    # LLM: 在途身份由所有者与线程联合确定；只检查所有者会把独立TUI会话当成同一执行，重新引入饥饿问题。
    # 函数用途: 列出某 owner 正在跑的后台会话 ID。
    def _active_threads_for_owner(self, owner_key: object) -> set[str]:
        if hasattr(self, "_active_by_owner"):
            return self._active_by_owner.get(owner_key, set())
        return {
            str(key[1])
            for key in self._inflight
            if isinstance(key, tuple) and len(key) == 2 and key[0] == owner_key
        }

    def _owner_retirement_busy(self, agent_id: int) -> bool:
        # 只有主拍线程提交、收割和回收。工作线程完成 future，由下一主拍更新此有界投影。
        return agent_id in getattr(self, "_retire_lane_counts", ())

    # LLM: 指标只统计真实会话模型车道，持久线程认领仍是跨进程防重复执行的最终边界。
    # LLM: 同一job携带本片停止观察，原claim后绑定；停止后不接新片，finally核原账而非另写终态。
    # 函数用途: 运行一条会话后台车道并更新并发指标。
    def _counted_thread_tick(
        self,
        scheduler: BackgroundMainAgentScheduler,
        label: str,
        thread_id: str,
    ) -> list[object]:
        background_tick_inflight(1)
        try:
            repo = getattr(getattr(scheduler.runtime.agent, "subagents", None), "runtime_db", None)
            with self._shutdown_control.observe(repo, lane=(label, thread_id)):
                return self._safe_thread_tick(scheduler, label, thread_id)
        except InterruptedError:
            return []
        finally:
            background_tick_inflight(-1)

    # LLM: 守护执行器必须严格遵守配置的全局上限。
    # 函数用途: 惰性创建全局有界后台会话线程池。
    def _get_executor(self) -> object:
        if self._executor is None:
            self._executor = DurableDaemonThreadPoolExecutor(
                max_workers=_background_owner_workers(self._base_agent),
                thread_name_prefix="bg-owner",
            )
        return self._executor

    # LLM: 关闭只取消两条车道中进程本地仍排队的提交；持久会话和记忆整理来源保持待处理，供重启恢复。
    # 关池之前先给本进程在途的唤醒尝试打停机标记（C6，mark_inflight_attempts_stopping 内部逐条吞掉写失败，不会让停机失败），
    # 下次 preflight 按不计数的 attempt:gateway_stopped 补记，部署重启不给在途唤醒计失败。
    # LLM: 主会话已运行future沿准确claim中断并共用两秒绝对预算核收，未退/未结必须交cleanup为incomplete。
    # 函数用途: 停止主会话与记忆策展线程池并关闭规划SQLite连接；不删除持久任务或记忆游标。
    def shutdown(self) -> None:
        from ..agent.conversation.wake_attempt_tracking import mark_inflight_attempts_stopping
        from ..agent.gateway_parts.owner_retention import shutdown_owner_retirement
        from ..agent.io.sqlite_scope import _cleanup_preserving_error

        mark_inflight_attempts_stopping(now=time.time())
        self._shutdown_control.stop()
        learning_repair = getattr(self, "_learning_repair_future", None)
        if learning_repair is not None:
            learning_repair.cancel()
        history_work = getattr(self, "_scheduler_history_work", None)
        if history_work is not None:
            history_work[1].cancel()
        pending_discovery = getattr(self, "_owner_discovery_pending", None)
        self._owner_discovery_pending = None
        if pending_discovery is not None:
            pending_discovery[0].cancel()
        executors = (
            getattr(self, "_executor", None),
            getattr(self, "_curator_executor", None),
            getattr(self, "_owner_warmup_executor", None),
            getattr(self, "_scheduler_history_executor", None),
        )
        self._executor = None
        self._curator_executor = None
        # 冷 owner 预热只是缓存装配：停机撤销排队项；运行中的构建已登记为停机执行片（C7），由下方 wait 计入未结证明。
        self._owner_warmup_executor = None
        self._scheduler_history_executor = None
        body_error = None
        try:
            shutdown_owner_retirement(self)
            for executor in executors:
                if executor is not None:
                    executor.shutdown(wait=False, cancel_futures=True)
            self._shutdown_control.wait()
        except BaseException as exc:
            body_error = exc
            raise
        finally:
            def _cleanup_curator_and_scopes() -> None:
                from concurrent.futures import wait

                running_retires: list[object] = []
                pending_batches: list[_CuratorPendingTeardown] = []
                pin_items: list[tuple[object, ExitStack]] = []
                soft_ids: list[object] = []
                with _curator_state_lock(self):
                    owner_inflight = getattr(self, "_curator_owner_inflight", None)
                    if isinstance(owner_inflight, dict):
                        owner_inflight.clear()
                    active_owners = getattr(self, "_curator_active_owners", None)
                    if isinstance(active_owners, dict):
                        active_owners.clear()
                    retire_futures = getattr(self, "_curator_retire_futures", None)
                    if isinstance(retire_futures, list):
                        running_retires = [
                            future for future in retire_futures
                            if not getattr(future, "done", lambda: True)()
                            and not (callable(getattr(future, "cancelled", None)) and future.cancelled())
                        ]
                        retire_futures.clear()
                    pending_store = getattr(self, "_curator_pending_teardowns", None)
                    if isinstance(pending_store, list):
                        for batch in pending_store:
                            if not batch.claimed:
                                batch.claimed = True
                                pending_batches.append(batch)
                        pending_store.clear()
                    pin_stacks = getattr(self, "_curator_pin_stacks", None)
                    if isinstance(pin_stacks, dict):
                        pin_items = list(pin_stacks.items())
                        pin_stacks.clear()
                    tracked_soft = getattr(self, "_curator_soft_agent_ids", None)
                    if isinstance(tracked_soft, set):
                        soft_ids = list(tracked_soft)
                        tracked_soft.clear()
                if running_retires:
                    try:
                        wait(running_retires, timeout=_update_join_wait(self._shutdown_control.update_deadline, 2.0))
                    except Exception:
                        pass
                for key, stack in pin_items:
                    _close_curator_pin_stack(key, stack)
                for batch in pending_batches:
                    _finish_curator_teardown(batch.items, batch.pool, batch.managed_pool)
                owner_pool = getattr(self, "_owner_pool", None)
                managed_pool = getattr(self, "_managed_owner_pool", None)
                for key in soft_ids:
                    _evict_soft_curator_agent(owner_pool, key, managed_pool=managed_pool)
                self._retain_owner_planner_scopes(set())
                _owner_steps(self).close()

            try:
                _cleanup_preserving_error(self._shutdown_scheduler_planning, body_error)
            except BaseException as exc:
                body_error = exc
                raise
            finally:
                _cleanup_preserving_error(_cleanup_curator_and_scopes, body_error)

    def _shutdown_scheduler_planning(self):
        # 仅停机时合并去重：退场通知可能尚未交换，或已摘除但还有运行中的末车道。
        owners = getattr(self, "_owner_schedulers", {})
        order = getattr(self, "_scheduler_order", {})
        retiring = getattr(self, "_retiring_schedulers", {})
        base = getattr(self, "_base_scheduler", None)
        unique = {id(base): base}
        unique.update((id(s), s) for s in owners.values())
        unique.update((id(s), s) for s in retiring.values())
        unique.update((id(row[0]), row[0]) for key, row in order.items() if key != _BASE_SCHEDULER_KEY)
        self._base_scheduler = None
        owners.clear()
        order.clear()
        retiring.clear()
        for name in ("_urgent_schedulers", "_active_warmups", "_owner_warmups", "_learning_repair_pending",
                     "_scheduler_history_pending", "_scheduler_history_results"):
            getattr(self, name, {}).clear()
        self._learning_repair_scheduler = self._learning_repair_future = self._scheduler_history_work = None
        first_error = None
        for scheduler in unique.values():
            try:
                close = getattr(scheduler, "close_gateway_ready_planning", None)
                if close is not None:
                    close()
            except BaseException as exc:
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error

    # LLM: 异常由 typed 退避组件隔离，不能终止 supervisor、消费事件或修改 Goal；慢流中的执行不经过此门。
    # LLM: 仅本宿主关闭期间的typed中断不计业务失败；其它异常仍沿原退避与结构化诊断。
    # 函数用途: 安全运行一个工作片；成功清除旧冷却，失败记录原诊断并等待对应恢复条件。
    def _safe_thread_tick(
        self,
        scheduler: BackgroundMainAgentScheduler,
        label: str,
        thread_id: str,
    ) -> list[object]:
        inbound_marker = None
        try:
            if _background_thread_deleted(scheduler, thread_id):
                _retire_deleted_thread_sources(scheduler, thread_id)
                self._lane_retry.succeeded(label, thread_id)
                return []
            inbound_marker = _thread_inbound_marker(scheduler, thread_id)
            result = list(scheduler.tick_thread(thread_id) or [])
            self._lane_retry.succeeded(label, thread_id)
            return result
        except ObservationIndexIncomplete:
            self._lane_retry.succeeded(label, thread_id)
            return []
        except Exception as exc:
            if isinstance(exc, InterruptedError) and self._shutdown_control.stopping:
                return []
            if isinstance(exc, KeyError) and _background_thread_deleted(scheduler, thread_id):
                _retire_deleted_thread_sources(scheduler, thread_id)
                self._lane_retry.succeeded(label, thread_id)
                return []
            from ..agent.conversation.background_execution import BackgroundCompactPreflightDeferred
            compact_key = (_thread_compact_retry_fingerprint(scheduler, thread_id)
                if isinstance(exc, BackgroundCompactPreflightDeferred) else None)
            self._record_thread_failure(label, thread_id, exc, wait_for_inbound_marker=inbound_marker,
                compact_retry_fingerprint=compact_key, scheduler=scheduler)
            return []




# LLM: supervisor 复用 owner agent 与规范会话存储；独立 thread 在有界池并发，模型/权限由工作片作用域隔离。
# 类用途: 统一后台会话、owner 发现和低优先级维护编排；不重复创建 Gateway 或修改持久任务的事实源。
class _BackgroundMainSupervisor(_BackgroundThreadLaneSupervisorMixin):
    """单 Gateway 的 owner/thread 后台调度入口，渠道交付沿原 DeliveryService。"""

    # LLM: 复用组合根和 owner 池；进程内执行池/退避不替代 durable claim，初始化不发模型请求。
    # LLM: 原context的停止观察与此supervisor一次绑定，不能用新对象替换在途责任。
    # 函数用途: 接线后台会话与维护资源，并建立可随进程退出回收的调度状态。
    def __init__(self, context: GatewayRunContext) -> None:
        self._startup_started_at = time.monotonic()
        self._base_agent = _gateway_agent_from_context(context)
        self._shutdown_control = getattr(context, "background_shutdown", None) or BackgroundShutdown()
        self._channels = self._base_agent.delivery_service
        self._registry = shared_active_owner_registry(getattr(context, "agent", None))
        self._base_scheduler = self._new_owner_scheduler(self._base_agent)
        self._learning_repair_future = None
        self._learning_repair_scheduler = None
        self._learning_repair_pending = OrderedDict()
        self._scheduler_history_work = None
        self._scheduler_history_executor = None
        self._scheduler_history_pending = OrderedDict()
        self._scheduler_history_results = {}
        self.poll_interval = _background_main_poll_interval()
        self._owner_pool: object | None = None
        # 已登记普通账号的受管派单由独立准入受管池承载；原普通池对其拒绝保持不变，容量共享。
        self._managed_owner_pool: object | None = None
        self._owner_schedulers = OwnerSchedulers()
        self._owner_planner_sqlite_scopes: dict[object, object] = {}
        self._owner_planner_scope_used_at: dict[object, float] = OrderedDict()
        self._owner_idle_streaks: dict[object, int] = {}
        self._owner_next_check_at: dict[object, float] = {}
        self._owner_plan_signatures: dict[object, _PlannerSignature | None] = {}
        self._owner_signals_wait: dict[object, bool] = {}
        self._leftovers_checked: dict[object, object] = {}
        self._next_owner_retire_at = 0.0
        # 后台整合按 owner + thread 分车道。持久 run claim 保证同会话单飞，
        # 进程内 in-flight 去重防止同一 thread 重复提交；不同 thread 可在有界池中并发。
        self._executor: object | None = None
        # 记忆策展走独立低优先级车道；不能占满主会话/child lifecycle wake 的工位。
        self._curator_executor: object | None = None
        # 冷 owner 构建在独立有界预热池里进行，键为 owner 三元身份，完成即移除，在途数不超过每拍额度。
        self._owner_warmup_executor: object | None = None
        self._owner_warmups: dict[tuple, object] = {}
        # 会话运行时 的 active turn 是 thread-scoped；这里也以 durable thread_id 作最小运行车道。
        self._inflight: dict[object, object] = OrderedDict()
        self._active_by_owner = {}
        self._lane_retry = BackgroundLaneRetry()
        # 磁盘级唤醒发现(治「睡死叫不醒」§1):登记表是进程内易失结构,网关重启清零、
        # LRU 会逐出,且只有新入站请求才补记;长盯守非阻塞挂起期恰恰没有新请求 →
        # scoped owner 的到点 policy 从此无人消费。这里启动即扫一次、之后按间隔重扫,
        # 把磁盘上「有 enabled policy / 待处理唤醒信号」的 owner 种回登记表,重启自愈。
        self._wake_rescan_interval = float(getattr(self._base_agent.config, "background_owner_wake_rescan_seconds", BACKGROUND_OWNER_WAKE_RESCAN_SECONDS))
        self._next_wake_rescan_at = 0.0
        self._wake_discovery_cursor: OwnerWakeCursor | None = None
        # 后台记忆策展唤醒:节流扫描 + 独立 in-flight 去重(见 _run_due_curators)。
        self._next_curator_run_at = 0.0
        self._curator_async_enabled = True
        self._curator_lock = threading.RLock()
        self._curator_inflight: dict[object, object] = {}
        self._curator_owner_inflight: dict[object, object] = {}
        self._curator_active_owners: dict[int, object] = {}
        self._curator_retire_futures: list[object] = []
        self._curator_pending_teardowns: list[_CuratorPendingTeardown] = []
        self._curator_pin_stacks: dict[object, ExitStack] = {}
        # 纯记忆 owner 只在拿到 curator worker 后临时实例化；完成即逐出，避免历史用户常驻吃内存。
        self._curator_soft_agent_ids: set[int] = set()
        # 轮转游标让 base、硬 owner 与软 owner 共用有限工位而不饿死后排。
        self._curator_candidate_cursor = 0
        # 策展每日全局配额(见 _run_due_curators):记账落盘到 global_index_dir,重启不丢。
        self._curator_quota_path: Path | None = None
        self._curator_quota_count = 0
        self._curator_quota_date = ""
        # 调度器存活心跳(见 _maybe_write_heartbeat):出事 5 分钟内定位调度循环是否还活着。
        self._heartbeat_path: Path | None = None
        self._next_heartbeat_at = 0.0
        index_dir = getattr(getattr(self._base_agent, "home_paths", None), "global_index_dir", None)
        if index_dir is not None:
            self._curator_quota_path = Path(str(index_dir)) / "curator_daily_quota.json"
            self._heartbeat_path = Path(str(index_dir)) / "background_supervisor_heartbeat.json"
            self._load_curator_quota()
        # 造完才绑定：中途失败的实例没有责任可收，也不能占住唯一绑定位挡住下一次构造。
        self._shutdown_control.bind(self)

    # LLM: Gateway后台维护；沿原owner实例、配额、停机与future生命周期，不建立第二任务账，联测维护拍。
    # 函数用途: 读取当天Curator已用配额，跨天重置而非恢复旧日额度。
    def _load_curator_quota(self) -> None:
        """启动时恢复当日配额计数(重启不丢);只认当天日期,跨天自然重置。"""
        if self._curator_quota_path is None or not self._curator_quota_path.is_file():
            return
        try:
            payload = json.loads(self._curator_quota_path.read_bytes().decode("utf-8"))
        except (OSError, UnicodeError, ValueError):
            return
        today = utc_now_iso()[:10]
        if not isinstance(payload, dict) or str(payload.get("date") or "") != today:
            return
        try:
            count = max(0, int(payload.get("count") or 0))
        except (TypeError, ValueError):
            return
        self._curator_quota_count = count
        self._curator_quota_date = today

    # LLM: Gateway后台维护；沿原owner实例、配额、停机与future生命周期，不建立第二任务账，联测维护拍。
    # 函数用途: 按节流周期写调度器存活心跳，供只读诊断观察。
    def _maybe_write_heartbeat(self) -> None:
        """调度器存活心跳:节流写 ts+pid 到 global_index_dir,诊断「调度循环死了没有」。"""
        now = time.time()
        if now < self._next_heartbeat_at:
            return
        self._next_heartbeat_at = now + _HEARTBEAT_INTERVAL_SECONDS
        if self._heartbeat_path is None:
            return
        try:
            self._heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
            self._heartbeat_path.write_bytes(
                hot_json.dumps({"ts": int(now), "pid": os.getpid()}, sort_keys=True).encode("utf-8")
            )
        except OSError:
            pass

    def _commit_tick_step(self, operation, *, watermark):
        return _commit_gateway_background(
            getattr(self, "_shutdown_control", None), operation, owner="local/main", watermark=watermark,
        )

    # LLM: 先回收完成车道，再限频释放无持久工作的空闲 owner；实例回收不能改变任务/唤醒状态。
    #   安全重启排空期间只回收已完成车道，不发现/提交新的会话或策展工作片，持久唤醒留给接班进程。
    # 函数用途: 推进后台调度、按需释放空闲用户缓存，并记录完成报告。
    def tick(self) -> bool:
        from ..agent.gateway_parts.owner_retention import tick_owner_retirement

        self._maybe_write_heartbeat()
        draining = restart_draining()
        phases = dict.fromkeys(_BACKGROUND_TICK_PHASES, 0)
        tick_started = cursor = time.monotonic()
        completed = False
        submit_started = None
        self._thread_submit_counts = (0, 0)
        if draining:
            self._thread_plan_remaining = 0
        reports: list[object] = []
        def mark_phase(name: str) -> None:
            nonlocal cursor
            now = time.monotonic()
            phases[name] = round(max(0.0, (now - cursor) * 1000))
            cursor = now

        try:
            if not draining:
                self._commit_tick_step(self._maybe_seed_wake_pending_owners, watermark="wake_discovery")
            mark_phase("seed")
            reports = self._collect_finished_ticks()
            mark_phase("collect")
            if not draining:
                self._commit_tick_step(
                    lambda: tick_owner_retirement(self, slow_seconds=_DISPATCH_SEGMENT_SLOW_LOG_SECONDS),
                    watermark="owner_retire",
                )
                mark_phase("retire")
                self._sync_owner_schedulers()
                mark_phase("sync")
                self._run_due_curators()
                mark_phase("curators")
                submit_started = cursor
                self._submit_ready_thread_ticks()
                mark_phase("submit")
            completed = True
        except BackgroundCommitRefused:
            if not reports:
                reports = self._collect_finished_ticks()
        finally:
            end = cursor if completed else time.monotonic()
            if not completed and submit_started is not None:
                phases["submit"] = round(max(0.0, (end - submit_started) * 1000))
            total = max(0.0, end - tick_started)
            if total >= _DISPATCH_SEGMENT_SLOW_LOG_SECONDS:
                gc_ms = gc_pause_meter.pause_ms_between(tick_started, end)
                logging.getLogger(__name__).warning(
                    "GATEWAY_BACKGROUND_TICK_SLOW total_ms=%d phases=%s segments=%d"
                    " candidates_planned=%d submit_ms=%d gc_overlap_ms=%s",
                    round(total * 1000),
                    ",".join(f"{name}:{phases[name]}" for name in _BACKGROUND_TICK_PHASES),
                    *self._thread_submit_counts,
                    phases["submit"],
                    "unknown" if gc_ms is None else f"{gc_ms:.3f}",
                )
        if not reports:
            return False
        _record_background_main_reports(reports)
        return True

    # LLM: Gateway后台维护；沿原owner实例、配额、停机与future生命周期，不建立第二任务账，联测维护拍。
    # 函数用途: 收割已完成的维护future，保留异常和后续调度边界。
    def _collect_finished_ticks(self) -> list[object]:
        out: list[object] = []
        agents_by_lane = getattr(self, "_retire_agents_by_lane", None)
        for _ in range(min(len(self._inflight), 64)):
            key = next(iter(self._inflight))
            future = self._inflight[key]
            if not getattr(future, "done", lambda: True)():
                if isinstance(self._inflight, OrderedDict):
                    self._inflight.move_to_end(key)
                else:
                    self._inflight[key] = self._inflight.pop(key)
                del future
                continue
            self._inflight.pop(key, None)
            active = getattr(self, "_active_by_owner", None)
            if active and isinstance(key, tuple) and key[0] in active:
                active[key[0]].discard(str(key[1]))
                if not active[key[0]]:
                    del active[key[0]]
            agent_id = agents_by_lane.pop(key, None) if agents_by_lane is not None else None
            if agent_id is not None:
                lane_counts = self._retire_lane_counts
                if lane_counts[agent_id] == 1:
                    del lane_counts[agent_id]
                    if agent_id in getattr(self, "_retiring_schedulers", ()):
                        self._retire_scheduler_batch((agent_id,))
                else:
                    lane_counts[agent_id] -= 1
            if isinstance(key, tuple) and len(key) == 2 and key[1] == _SCHEDULER_LANE_ID:
                self._finish_scheduler_lane(key[0], future)
            else:
                out.extend(self._tick_result(future, key))
            # 实测 EIO 的回溯用 f_back 指回收割帧；完成 Future 不留在该帧。
            del future
        return out

    # LLM: 只在规划线程合并车道结果：唤醒提示写回原调度器，新发唤醒或本轮仍可续做时把 owner 排进原活动队列。
    # 函数用途: 收割一条已结束的调度车道。
    def _finish_scheduler_lane(self, owner_key: object, future: object) -> None:
        self.__dict__.get("_scheduler_lane_owners", set()).discard(owner_key)
        try:
            scheduler, wake_ids, continuable = job_result(future)
        except Exception as exc:
            del future  # 保留原异常，仅释放消费帧持有的 Future。
            _print_gateway_loop_error("gateway_background_main.scheduler_lane", str(owner_key), exc)
            return
        scheduler._note_gateway_scheduler_wake_ids(wake_ids)
        if wake_ids or continuable:
            self.__dict__.setdefault("_urgent_schedulers", OrderedDict())[owner_key] = None
        if not wake_ids and getattr(self, "_owner_schedulers", {}).get(owner_key) is scheduler:
            service = getattr(scheduler, "scheduler_service", None)
            take = getattr(getattr(service, "_tick_progress", None), "take_settlement_check", None)
            pool = getattr(self, "_owner_pool", None)
            if type(pool) is OwnerScopedAgentPool and take and take():
                pool.request_settlement_check(scheduler.runtime.agent)

    # LLM: Gateway后台维护；沿原owner实例、配额、停机与future生命周期，不建立第二任务账，联测维护拍。
    # 函数用途: 解析一次维护future的真实结果，不把异常写成成功。
    def _tick_result(self, future: object, key: object) -> list[object]:
        try:
            return list(job_result(future) or [])
        except Exception as exc:
            del future
            _print_gateway_loop_error("gateway_background_main.owner_result", str(key), exc)
            return []

    def _idle_dispatch_delay(self, now):
        """下一个真实截止点。无变更时不执行 collect/retire/sync/curate/plan。"""
        ready = getattr(self, "_planner_ready", None)
        retirement = getattr(self, "_owner_retire_maintenance", None)
        if (ready is None or ready.order or ready.following or ready.probe_due(now)
                or self._owner_schedulers.changed or self._owner_warmups or self._inflight
                or getattr(self, "_urgent_schedulers", None) or getattr(self, "_retiring_schedulers", None)
                or getattr(self, "_owner_discovery_pending", None) or getattr(retirement, "future", None)
                or self._curator_inflight or self._curator_owner_inflight or self._curator_retire_futures
                or self._curator_pending_teardowns or not self._owner_backoff_cap()
                or self._shutdown_control.stopping or restart_draining()):
            return 0.0
        # 未接入通知的生产者仍按原一秒上界观察。只读已有合并位，不取走键，也不扫描 owner。
        pools = _iter_loaded_owner_pools(self)
        if (self._registry.planner_pending() or self._wake_hints.planner_pending()
                or schedule_changes_pending() or any(pool.planner_pending() for pool in pools)):
            return 0.0
        delay = min(_HEARTBEAT_INTERVAL_SECONDS, self._next_heartbeat_at - time.time(), self._next_wake_rescan_at - now)
        if self._next_curator_run_at:
            delay = min(delay, self._next_curator_run_at - now)
        if pools:
            delay = min(delay, self._next_owner_retire_at - now, getattr(self, "_scheduler_audit_at", now) - now)
        if ready.deadlines.rows:
            delay = min(delay, ready.deadlines.rows[0][0] - now)
        if ready.probes:
            delay = min(delay, next(iter(ready.probes.values()))[1] - now)
        return delay

    # LLM: 忙时一拍之后也要歇，原来谁也叫不醒它，日程刚到点的人白等一秒。响一声只早起一次：铃在这里收，
    #   那一拍没有空位取人时，下一次照样歇满，不会不停地转。
    # 函数用途: 忙时歇一拍；有人要马上规划，或者要停机，就提前起来。
    def _rest_until_called(self, subscribe, seconds):
        bell = self._wake_hints.planner_bell
        release = subscribe(bell.set)
        try:
            bell.wait(seconds)
        finally:
            release()
            bell.clear()
        return True

    def _wait_for_idle_change(self, stop_event, poll):
        # 只在无在途且具备可中断等待时跳拍。先登记停止，再读到期与脏位，绝不清除发现方的事件。
        event = getattr(self, "_wake_event", None)
        subscribe = getattr(stop_event, "subscribe_wake", None)
        if event is None or not callable(subscribe) or self._wake_rescan_interval <= 0:
            return False
        now = time.monotonic()
        if now < getattr(self, "_wake_discovery_retry_at", 0.0):
            return False
        delay = self._idle_dispatch_delay(now)
        if delay <= 0:
            return self._rest_until_called(subscribe, poll)
        deadline = now + delay
        bell = self._wake_hints.planner_bell
        release = subscribe(bell.set)
        try:
            while not (stop_event.is_set() or event.is_set()):
                remaining = deadline - time.monotonic()
                if remaining <= 0 or bell.wait(min(poll, remaining)):
                    break
                now = time.monotonic()
                remaining = self._idle_dispatch_delay(now)
                if remaining <= 0:
                    break
                deadline = min(deadline, now + remaining)
            return True
        finally:
            release()
            bell.clear()

    def _maybe_seed_wake_pending_owners(self) -> None:
        """只消费已完成的发现页。本拍从不等 owner 磁盘读。"""
        if self._wake_rescan_interval <= 0 or getattr(getattr(self, "_shutdown_control", None), "stopping", False):
            return
        pending = getattr(self, "_owner_discovery_pending", None)
        if pending is not None:
            future, cursor, interval = pending
            if future.done():
                self._owner_discovery_pending = None
                self._apply_owner_discovery(future, cursor, interval)
            return
        now = time.monotonic()
        if now < getattr(self, "_wake_discovery_retry_at", 0.0):
            return
        hints = getattr(self, "_wake_hints", None)
        priority_wake = hints is not None and self._wake_event.is_set()
        if now < self._next_wake_rescan_at and not priority_wake:
            return
        if priority_wake:
            self._wake_event.clear()
            # 发现可能先取走通知；交由规划方读完键后判断是否要全局补查。普通续页不代表有变化。
            if not getattr(self, "_planner_event_seen", False):
                self._planner_wake_pending = True
            self._planner_event_seen = False
        owners_dir = getattr(getattr(self._base_agent, "home_paths", None), "owners_dir", None)
        if not owners_dir:
            self._next_wake_rescan_at = now + self._wake_rescan_interval
            return
        limit = _positive_int_config(self._base_agent, "owner_agent_pool_max_agents", default=_OWNER_POOL_DEFAULT_COUNT)
        interval = min(self._wake_rescan_interval, hints.backstop) if hints is not None else self._wake_rescan_interval
        cursor = self._wake_discovery_cursor
        future = _owner_discovery_executor().submit(
            discover_wake_pending_owner_page, owners_dir, limit=min(limit, _OWNER_SYNC_SLICE_COUNT), after_cursor=cursor,
            **({"priority_wake": True} if priority_wake else {}),
        )
        self._owner_discovery_pending = (future, cursor, interval)

    def _apply_owner_discovery(self, future, cursor, interval) -> None:
        """在原停机提交门内登记完成页。读失败保留原游标并限制重试频率。"""
        try:
            page = job_result(future)
        except Exception:  # noqa: BLE001 发现只是提示，失败保留原页
            logging.getLogger(__name__).warning("owner wake discovery failed (owners_dir=%s)",
                                                getattr(getattr(self._base_agent, "home_paths", None), "owners_dir", None),
                                                exc_info=True)
            self._wake_discovery_retry_at = time.monotonic() + min(interval, _OWNER_DISCOVERY_FAILURE_RETRY_SECONDS)
            return
        self._wake_discovery_retry_at = 0.0
        with discovery_record_scope() as records:
            record_discovery_page(self._registry, page)
        next_cursor = page.next_cursor
        self._wake_discovery_cursor = next_cursor
        now = time.monotonic()
        self._next_wake_rescan_at = _next_owner_discovery_at(now, interval, next_cursor)
        hints = getattr(self, "_wake_hints", None)
        if hints is not None and next_cursor is None:
            # 提前通知及其续页不重置常规检查。已过期的故障页仍由原退避负责，不能据此空转。
            regular = min(hints.discovery.next_sweep_at, hints.discovery.next_review_at)
            if now < regular < self._next_wake_rescan_at:
                self._next_wake_rescan_at = regular
        if records.seeded:
            print(f"[gateway-background-main] wake-pending owners seeded from disk: {records.seeded}", flush=True)

    # LLM: 只为登记表硬事实保留会话调度器，仅需记忆整理的所有者延后到有界记忆车道内实例化。
    # 函数用途: 同步真正有前台、任务或盯守工作的 owner 会话调度器。
    def _sync_owner_schedulers(self) -> None:
        registry = self._registry
        changes = getattr(registry, "scheduler_changes", None)
        warmups = self.__dict__.setdefault("_owner_warmups", {})
        hints = getattr(self, "_wake_hints", None)
        warm_at = getattr(hints, "_warm_at", None)
        warming_due = warm_at is not None and warm_at <= time.time()
        if changes is not None:
            if (not registry.has_members() and not self._owner_schedulers and not warmups
                    and getattr(self, "_owner_pool", None) is None and not warming_due):
                return
        elif not registry.snapshot() and not self._owner_schedulers and not warmups:
            return
        pool = self._ensure_owner_pool()
        if pool is None:
            return
        managed = self._ensure_managed_owner_pool()
        now = time.monotonic()
        if changes is not None:
            self.__dict__.setdefault("_scheduler_order", OrderedDict.fromkeys((_BASE_SCHEDULER_KEY,)))
            # 到期交接和活动仍由登记本驱动；磁盘自愈只在低频轮转中检查一片。
            audit = now >= getattr(self, "_scheduler_audit_at", 0.0)
            if audit:
                self._scheduler_audit_at = now + 2.0
            self.__dict__.setdefault("_retiring_schedulers", {})
            exits = self._take_pool_exits(pool, managed)
            activated = set()
            # 只记录两槽预热中的活动；收割、失败或离表时交给规划队列或原复核队列。
            warming = self.__dict__.setdefault("_active_warmups", set())
            steps, late_checks = _owner_steps(self), self.__dict__.setdefault("_late_owner_checks", {})
            for key, (step, urgent) in tuple(late_checks.items()):
                if not steps.late(step):
                    del late_checks[key]
                    registry.retry_scheduler_checks((key,), activated=(key,) if urgent else ())
            arrivals, gone, checks = changes(_OWNER_SYNC_SLICE_COUNT, audit=audit, activated=activated)
            retired = exits.keys() | gone.keys()
            for identity in tuple(self.__dict__.get("_late_retirements", ())):
                if not steps.late(("plan", identity)):
                    self._late_retirements.remove(identity)
                    retired.add(identity)
            if not hasattr(self, "_retire_lane_counts"):
                # 旧适配器自行移除在途项；正常车道则在最后一个任务被收割时交接。
                retired.update(self._retiring_schedulers)
            self._retire_scheduler_batch(retired)
        else:
            # 仅提供快照的旧登记适配器没有增量接口，保留原公平轮转与池快照合同。
            owners = registry.hard_snapshot()
            rows = {(o.provider, o.owner_kind, o.owner_id): o for o in owners}
            order = _retain_background_owner_order(getattr(self, "_owner_build_order", ()), rows)
            self._owner_build_order = order
            checks = {key: rows[key] for key in islice(order, _OWNER_SYNC_SLICE_COUNT)}
            arrivals = {}

        inspected = set()
        missed = set()
        builds = 0
        deadline = time.monotonic() + _THREAD_PLAN_STAGE_BUDGET_SECONDS
        for index, (key, owner) in enumerate(checks.items()):
            if index and time.monotonic() >= deadline:
                if changes is not None:
                    registry.retry_scheduler_checks(reversed(tuple(checks)[index:]), first=True, activated=activated)
                break
            inspected.add(key)
            if changes is None:
                order.rotate(-1)
            try:
                is_managed = managed is not None and managed.handles(owner)
                target = managed if is_managed else pool
                peek = getattr(target, "peek", None)
                options = {"planner": True} if type(target) is OwnerScopedAgentPool else {}
                # 受管用户换代时，这一眼会顺手关掉旧实例，要动他的目录。
                peeked = (None if not callable(peek) else peek(owner, **options) if not is_managed
                          else _owner_steps(self).run(("peek", key), partial(peek, owner)))
                if not callable(peek) or peeked is not None:
                    agent = _owner_steps(self).run(("resident", key), partial(
                        self._resident_owner_agent, target, owner, is_managed, peeked, options))
                    if agent is not None:
                        if changes is not None:
                            self._attach_owner_scheduler(key, owner, target, agent, active=key in activated)
                        continue
                    if peeked is not None:
                        missed.add(id(peeked))
                if key in warmups:
                    if changes is not None and key in activated:
                        warming.add(key)
                    continue
                if (builds >= _COLD_OWNER_BUILDS_PER_TICK_COUNT
                        or len(warmups) >= _COLD_OWNER_BUILDS_PER_TICK_COUNT):
                    if changes is not None:
                        registry.retry_scheduler_checks((key,), activated=activated)
                    continue
                builds += 1
                warmups[key] = self._get_owner_warmup_executor().submit(self._warm_owner, target, owner, is_managed)
                if changes is not None and key in activated:
                    warming.add(key)
            except OwnerStepLate as late:
                self._check_owner_later(key, late, key in activated)
            except BackgroundCommitRefused:
                if changes is not None:
                    registry.retry_scheduler_checks(tuple(checks)[index:], activated=activated)
                    self._finish_scheduler_changes(pool, managed, missed)
                return
            except Exception as exc:
                if changes is not None:
                    registry.retry_scheduler_checks((key,), activated=activated)
                _print_gateway_loop_error("gateway_background_main.owner_build", str(owner.owner_id), exc)

        # 驻留硬实例和冷预热分开：新登记只需查自己的现有实例；不扫描池，不批量构建。
        # 受管归属/代次必须走下方原复核路径，不以普通池的旧代替代它。
        for key, owner in arrivals.items():
            if key in inspected or key[:2] == ("local", "user"):
                continue
            try:
                resident = getattr(pool, "resident_scheduler_agent", None)
                agent = resident(key) if resident is not None else pool.peek(owner)
                if agent is not None:
                    self._attach_owner_scheduler(key, owner, pool, agent, arrival=True)
            except OwnerStepLate as late:
                self._check_owner_later(key, late, True)
            except Exception as exc:
                _print_gateway_loop_error("gateway_background_main.owner_build", str(owner.owner_id), exc)

        if warming_due and changes is not None and len(warmups) < _COLD_OWNER_BUILDS_PER_TICK_COUNT:
            # 真实活动和已到期冷构建先占位。提前构建不登记活动、不提前挂调度器，更不领取租约。
            self._warm_upcoming_owners(hints, pool, managed, warmups)

        if warmups:
            submitted = dict(warmups)
            self._settle_owner_warmups(warmups)
            if changes is not None:
                for key, future in submitted.items():
                    if key in warmups:
                        continue
                    if key in warming:
                        warming.remove(key)
                        activated.add(key)
                    owner = registry.scheduler_owner(key)
                    if owner is None:
                        continue
                    if future.cancelled() or future.exception() is not None:
                        registry.retry_scheduler_checks((key,), activated=activated)
                        continue
                    try:
                        target = _pool_for_owner(owner, pool, managed)
                        agent = future.result()
                        options = {"planner": True} if type(target) is OwnerScopedAgentPool else {}
                        if agent is None or id(agent) in missed or target.peek(owner, **options) is not agent:
                            registry.retry_scheduler_checks((key,), activated=activated)
                            continue
                        self._attach_owner_scheduler(key, owner, target, agent, active=key in activated)
                    except OwnerStepLate as late:
                        self._check_owner_later(key, late, key in activated)
                    except Exception as exc:
                        registry.retry_scheduler_checks((key,), activated=activated)
                        _print_gateway_loop_error("gateway_background_main.owner_build", str(owner.owner_id), exc)

        if changes is not None:
            self._finish_scheduler_changes(pool, managed, missed)
        else:
            active = {id(agent): agent for target in (pool, managed) if target is not None
                      for agent in target.hard_agents() if id(agent) not in missed}
            self._retire_scheduler_batch(self._owner_schedulers.keys() - active.keys())
            for identity, agent in active.items():
                try:
                    self._install_owner_scheduler(identity, agent)
                except OwnerStepLate:
                    pass  # keep: 旧登记表每拍都重新核对全部实例，下一拍自然再来。

    # 函数用途: 某个用户的目录还没响应：原调度器留着不动，等那一步回来再核对他。
    def _check_owner_later(self, key, late, urgent):
        checks = self.__dict__.setdefault("_late_owner_checks", {})
        _step, before = checks.get(key, (None, False))
        checks[key] = late.args[0], before or urgent

    def _resident_owner_agent(self, target, owner, is_managed, peeked, options):
        if is_managed:
            self._reconcile_managed_owner(target, owner)
        cached_only = getattr(target, "get_cached_only", None)
        if peeked is None or not callable(cached_only):
            return target.get(owner) if is_managed else target.get(owner, hard=True, touch=False)
        return cached_only(owner, hard=True, touch=False, **options)

    def _take_pool_exits(self, pool, managed):
        exits = {}
        for target in (pool, managed):
            take = getattr(target, "scheduler_exits", None)
            if take is not None:
                exits.update(take())
        if exits:
            urgent = getattr(self, "_urgent_schedulers", {})
            pending = {key for identity, key in exits.items() if identity in urgent}
            self._registry.retry_scheduler_checks(exits.values(), first=True, activated=pending)
        return exits

    def _finish_scheduler_changes(self, pool, managed, missed):
        # 本拍预热/换代也可能逐出另一实例；在进入规划前再交换一次，不再做新构建。
        exits = self._take_pool_exits(pool, managed)
        gone = self._registry.scheduler_exits()
        self._retire_scheduler_batch(missed | exits.keys() | gone.keys())

    def _attach_owner_scheduler(self, key, owner, target, agent, *, active=False, arrival=False):
        activated = (key,) if active else ()
        # 订阅与退出在各自原锁下交换，不叠锁；发布前必须仍为同一登记及池实例。
        watch = getattr(target, "watch_scheduler", None)
        if ((watch is not None and not watch(key, agent))
                or not self._registry.watch_scheduler(key, owner, agent)):
            self._registry.retry_scheduler_checks((key,), activated=activated)
            return
        identity = id(agent)
        parked = self._retiring_schedulers.pop(identity, None)
        if parked is not None:
            # 同一实例在末车道收割前重新入场：接回原调度器，不再构造第二份。
            self._owner_schedulers.setdefault(identity, parked)
        if self._install_owner_scheduler(identity, agent):
            if identity not in self._scheduler_order:
                self._idle_rotation = (None, 0, math.inf)
                # 保留到退场通知：异步空闲摘除可能先从 _owner_schedulers 移走它。
                self._scheduler_order[identity] = (self._owner_schedulers[identity], target)
                if isinstance(self._owner_schedulers, OwnerSchedulers):
                    self._owner_schedulers.changed[identity] = None
            if active or (arrival and self._registry.take_arrival_activity(key, agent)):
                self.__dict__.setdefault("_urgent_schedulers", OrderedDict())[identity] = None
        else:
            self._registry.retry_scheduler_checks((key,), activated=activated)

    def _install_owner_scheduler(self, identity, agent):
        if identity not in self._owner_schedulers:
            try:
                self._owner_schedulers[identity] = _owner_steps(self).run(
                    ("scheduler", identity), partial(self._new_owner_scheduler, agent))
            except OwnerStepLate:
                raise
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    "GATEWAY_OWNER_SCHEDULER_INIT_FAILED owner_instance=%x error_type=%s "
                    "effect_outcome=not_started next_action=retry_on_next_sync",
                    identity, type(exc).__name__,
                )
                return False
        return True

    def _retire_scheduler_batch(self, identities):
        if not identities:
            return
        # 正常车道由提交/收割同步维护计数；旧适配器最多只遍历一遍在途车道，不做笛卡尔积。
        busy = getattr(self, "_retire_lane_counts", None)
        if busy is None:
            busy = {lane[0] for lane in self._inflight if isinstance(lane, tuple) and len(lane) == 2}
        retiring = getattr(self, "_retiring_schedulers", None)
        released = set()
        first_error = None
        for identity in identities:
            previous = None
            if retiring is not None:
                getattr(self, "_urgent_schedulers", {}).pop(identity, None)
                removed = self._scheduler_order.pop(identity, None)
                if removed is not None:
                    previous, _ = removed
                self._idle_rotation = (None, 0, math.inf)
            planning = _owner_steps(self).late(("plan", identity))
            if identity in busy or planning:
                if retiring is not None:
                    # 异步摘除可能已删主表。每个忙实例只保留一项，条目数不超过在途车道。
                    retiring.setdefault(identity, self._owner_schedulers.get(identity, previous))
                    if planning:
                        self.__dict__.setdefault("_late_retirements", set()).add(identity)
                continue
            if retiring is not None:
                previous = retiring.pop(identity, previous)
            released.add(str(identity))
            scheduler = self._owner_schedulers.pop(identity, previous)
            try:
                self._close_owner_scheduler(identity, scheduler)
            except Exception as exc:
                if first_error is None:
                    first_error = exc
        if released and hasattr(self, "_lane_retry"):
            self._lane_retry.discard_owners(released)
        if first_error is not None:
            raise first_error

    def _close_owner_scheduler(self, identity, scheduler):
        for name in ("_owner_idle_streaks", "_owner_next_check_at", "_owner_plan_signatures", "_owner_signature_probes",
                     "_owner_signals_wait",
                     "_leftovers_checked"):
            getattr(self, name, {}).pop(identity, None)
        try:
            if scheduler is not None:
                for name in ("_learning_repair_pending", "_scheduler_history_pending", "_scheduler_history_results"):
                    getattr(self, name, {}).pop(id(scheduler), None)
                close = getattr(scheduler, "close_gateway_ready_planning", None)
                if close is not None:
                    close()
        finally:
            self._drop_owner_planner_scope(identity)

    def _new_owner_scheduler(self, agent):
        from ..agent.scheduler.service import SchedulerService

        scheduler = _build_background_scheduler(agent, self._channels)
        scheduler._gateway_submit_learning_repair = self._submit_learning_repair
        scheduler._gateway_submit_scheduler_lane = self._submit_scheduler_lane
        service = getattr(scheduler, "scheduler_service", None)
        if service is not None:
            scheduler_ref = weakref.ref(scheduler)

            def advance_history(*, deadline):
                current = scheduler_ref()
                if current is None:
                    return {"complete": False, "status": "owner_unavailable"}
                return self._advance_scheduler_history_repair(current, deadline)

            service._gateway_history_repair = advance_history
            if isinstance(service, SchedulerService) and service.repository.due_index is not None:
                service._gateway_due_registry = self._registry
            supervisor_ref = weakref.ref(self)

            def private_settlement():
                supervisor, current = supervisor_ref(), scheduler_ref()
                pool = getattr(supervisor, "_owner_pool", None)
                if (current is None or type(pool) is not OwnerScopedAgentPool
                        or getattr(current, "_gateway_scheduler_wake_ids", ())):
                    return False
                instance = current.runtime.agent
                key = pool.private_settlement_key(instance)
                return (key is not None and supervisor._owner_schedulers.get(id(instance)) is current
                        and supervisor._registry.settlement_only(key))

            service._gateway_private_settlement = private_settlement
        return scheduler

    def _advance_scheduler_history_repair(self, scheduler, deadline):
        # 规划只查账本元数据、收割和投递；规范账本和 SQLite 的证明仍由原仓库完成。
        deferred = {"complete": False, "status": "deferred"}
        if self._shutdown_control.stopping or time.monotonic() >= deadline:
            return deferred
        # 账本文件只在这里读，下面只改表。
        watermark = self._scheduler_history_watermark(scheduler)
        with changing_loop_tables():
            return self._next_scheduler_history_repair(scheduler, deadline, watermark, deferred)

    def _next_scheduler_history_repair(self, scheduler, deadline, watermark, deferred):
        current_key = id(scheduler)
        pending = self._scheduler_history_pending
        results = self._scheduler_history_results
        work = self._scheduler_history_work
        if work is not None and work[1].done():
            previous, future, submitted = work
            self._scheduler_history_work = work = None
            try:
                result = job_result(future)
            except Exception as exc:
                result = {"complete": False, "error": type(exc).__name__}
            if result.get("error"):
                logging.getLogger(__name__).warning(
                    "GATEWAY_SCHEDULER_HISTORY_REPAIR_DEFERRED error_type=%s cursor_preserved=true",
                    result["error"],
                )
            if previous is self._base_scheduler or self._owner_schedulers.get(id(previous.runtime.agent)) is previous:
                # 别人的账本不在这个用户的一步里读：用工位做完那一片时读到的；之后又变了，他自己下次规划会看出来。
                observed = watermark if previous is scheduler else result.get("watermark")
                previous_key = id(previous)
                complete = observed is not None and observed == submitted and result.get("complete", False)
                if complete:
                    results[previous_key] = observed, result, False
                if not complete or result.get("cleanup_pending"):
                    pending[previous_key] = previous, observed

        result = deferred
        receipt = results.get(current_key)
        if receipt is not None:
            observed, checked, delivered = receipt
            progress = getattr(scheduler.scheduler_service, "_tick_progress", None)
            if observed != watermark or (delivered and getattr(progress, "history_pending", False)):
                results.pop(current_key)
            else:
                result = checked
                results[current_key] = observed, checked, True
        if (result is deferred or result.get("cleanup_pending")) and (work is None or work[0] is not scheduler):
            pending[current_key] = scheduler, watermark

        budget = deadline - time.monotonic()
        if work is None and pending and budget > 0:
            executor = getattr(self, "_scheduler_history_executor", None)
            if executor is None:
                executor = self._scheduler_history_executor = DurableDaemonThreadPoolExecutor(
                    max_workers=1, thread_name_prefix="scheduler-history",
                )
            key = next(iter(pending))
            selected, submitted = pending[key]
            future = executor.submit(
                self._run_scheduler_history_repair, selected, min(budget, STORAGE_LANE_SLICE_MS / 1000.0),
            )
            pending.pop(key)
            self._scheduler_history_work = selected, future, submitted
        return result

    @staticmethod
    def _scheduler_history_watermark(scheduler):
        from ..agent.scheduler.history_index import history_source_watermark

        try:
            return history_source_watermark(scheduler.scheduler_service.repository.history_path)
        except OSError:
            return None

    def _run_scheduler_history_repair(self, scheduler, budget):
        return {**self._scheduler_history_repair_slice(scheduler, budget), "watermark": self._scheduler_history_watermark(scheduler)}

    def _scheduler_history_repair_slice(self, scheduler, budget):
        started = time.monotonic()
        try:
            with self._observe_background_repair(scheduler) as ready:
                if not ready:
                    return {"complete": False, "status": "owner_unavailable"}
                return scheduler.scheduler_service.repository._advance_history_index_slice(deadline=started + budget)
        except InterruptedError:
            return {"complete": False, "status": "interrupted"}
        finally:
            elapsed = time.monotonic() - started
            if elapsed >= _DISPATCH_SEGMENT_SLOW_LOG_SECONDS:
                logging.getLogger(__name__).warning(
                    "GATEWAY_SCHEDULER_HISTORY_REPAIR_SLOW elapsed_ms=%d", round(elapsed * 1000),
                )

    def _submit_learning_repair(self, scheduler, deadline: float) -> None:
        # 学习欠账仍由原任务和 wake 自愈。此处只投递一个维护片，不在规划线程执行存储 I/O。
        if self._shutdown_control.stopping:
            return
        from ..agent.conversation.session_tasks import completed_learning_repair_due

        future = self._learning_repair_future
        repairing = future is not None and not future.done() and scheduler is self._learning_repair_scheduler
        due = not repairing and completed_learning_repair_due(getattr(getattr(scheduler, "runtime", None), "agent", None))
        with changing_loop_tables():
            self._next_learning_repair(scheduler, due, deadline)

    def _next_learning_repair(self, scheduler, due: bool, deadline: float) -> None:
        future = self._learning_repair_future
        if future is not None and future.done():
            self._learning_repair_future = self._learning_repair_scheduler = None
            try:
                job_result(future)
            except Exception:
                logging.getLogger(__name__).warning("GATEWAY_LEARNING_REPAIR_WORKER_FAILED", exc_info=True)
        pending = self._learning_repair_pending
        if due:
            pending.setdefault(id(scheduler), scheduler)
        budget = deadline - time.monotonic()
        if not pending or self._learning_repair_future is not None or budget <= 0:
            return
        from ..agent.conversation.runtime import submit_maintenance_slice
        from ..agent.user_space.storage_lanes import STORAGE_LANE_SLICE_MS

        # 完整遍历会使规划游标回到首位，学习工位单独保留活跃 owner 的到达顺序。
        key, selected = pending.popitem(last=False)
        self._learning_repair_future = submit_maintenance_slice(
            self._run_learning_repair, (selected, min(budget, STORAGE_LANE_SLICE_MS / 1000.0)),
        )
        self._learning_repair_scheduler = selected

    def _run_learning_repair(self, scheduler, budget: float) -> None:
        started = time.monotonic()
        try:
            with self._observe_background_repair(scheduler) as ready:
                if ready:
                    scheduler._run_completed_task_learning_repair(deadline=started + budget)
        except InterruptedError:
            return
        finally:
            elapsed = time.monotonic() - started
            if elapsed >= _DISPATCH_SEGMENT_SLOW_LOG_SECONDS:
                logging.getLogger(__name__).warning(
                    "GATEWAY_LEARNING_REPAIR_WORKER_SLOW elapsed_ms=%d", round(elapsed * 1000),
                )

    @contextmanager
    def _observe_background_repair(self, scheduler):
        agent = scheduler.runtime.agent
        with ExitStack() as stack:
            if self._shutdown_control.stopping:
                yield False
                return
            if agent is not self._base_agent:
                for pool in _iter_loaded_owner_pools(self):
                    pin = getattr(pool, "pin_background", None)
                    if pin is not None:
                        if stack.enter_context(pin(agent)):
                            break
                    elif any(item is agent for item in pool.hard_agents()):
                        stack.enter_context(pool.pin(agent, touch=False))
                        break
                else:
                    yield False
                    return
            repo = getattr(getattr(agent, "subagents", None), "runtime_db", None)
            with self._shutdown_control.observe(repo):
                yield True

    # LLM: 完成回收不受新任务节流影响；记忆策展与自学习都关闭时不得创建软 owner，运行中的 future 仍按原合同结束。
    #   自学习开启时即使 memory_curator_enabled=false 也要运转本车道，自动总结 Skill 请求才会被处理。
    # 函数用途: 及时释放已完成的记忆整理实例，再按开关、有限 worker 和轮转游标调度到期工作。
    def _run_due_curators(self) -> None:
        """后台记忆策展唤醒:按有限 worker 轮转 base、硬 owner 与纯策展软 owner。

        只负责「按时唤醒」:到期判断/租约/失败退避/journal 回滚全在 run_if_due 内部,
        调度器不做重复判断(curator.py:164 run_if_due 自带 pending/turn/interval/daily 触发)。
        提取批次的 LLM 调用可能耗时几十秒,必须丢进独立有界线程池并做 in-flight 去重。
        冷 owner 解析/构造与慢退场同样下放到预热/策展后台池，绝不阻塞后台主循环。
        """
        soft_agent_ids = getattr(self, "_curator_soft_agent_ids", set())
        self._curator_soft_agent_ids = soft_agent_ids
        pool = getattr(self, "_owner_pool", None)
        async_enabled = bool(getattr(self, "_curator_async_enabled", False))
        _retire_finished_curators(self, soft_agent_ids, pool, async_teardown=async_enabled)
        now = time.monotonic()
        if not _background_curation_enabled(self._base_agent) or now < self._next_curator_run_at:
            return
        self._next_curator_run_at = now + _positive_int_config(
            self._base_agent, "owner_maintenance_scan_interval_seconds", default=60
        )
        available = max(
            0,
            _memory_curator_workers(self._base_agent) - _curator_inflight_total(self),
        )
        if available <= 0:
            return
        registry = getattr(self, "_registry", None)
        if getattr(self, "_managed_owner_pool", None) is None:
            has_members = getattr(registry, "has_members", None)
            if callable(has_members):
                needed = has_members()
            else:
                needed = any(getattr(registry, name, lambda: [])() for name in ("soft_snapshot", "hard_snapshot"))
            if needed:
                self._ensure_managed_owner_pool()
        candidates = _curator_candidates(self, pool)
        if not candidates:
            if hasattr(registry, "curator_page") and registry.curator_page(now, 1):
                self._next_curator_run_at = min(self._next_curator_run_at, now + 1.0)
            return
        self._curator_candidate_cursor = _submit_due_curators(
            self,
            candidates,
            available,
            soft_agent_ids,
            pool,
        )

        # A full page or a saturated worker pool must not postpone the unexamined tail by a minute.
        if hasattr(registry, "curator_page") and registry.curator_page(now, 1):
            self._next_curator_run_at = min(self._next_curator_run_at, now + 1.0)

    def _curator_daily_quota(self) -> int:
        default = AgentConfig.curator_daily_quota
        limit = getattr(getattr(self._base_agent, "config", None), "curator_daily_quota", default)
        return limit if type(limit) is int and limit >= 0 else default

    # LLM: Gateway后台维护；沿原owner实例、配额、停机与future生命周期，不建立第二任务账，联测维护拍。
    # 函数用途: 只读检查Curator当日剩余额度，实际消费另行记账。
    def _curator_quota_available(self) -> bool:
        """常规车道当日剩余配额检查(不记账)。提交前调用:还有额度才发起 curator run。"""
        quota = self._curator_daily_quota()
        if quota <= 0:
            return True  # 配额关闭 = 不限额
        today = utc_now_iso()[:10]
        with _curator_state_lock(self):
            if self._curator_quota_date != today:
                self._curator_quota_date = today
                self._curator_quota_count = 0
            return self._curator_quota_count < quota

    # LLM: 额度0只取消准入限制，实际消费仍沿原date/count记账；不改变真实执行后的调用时机或建立第二账。
    # 函数用途: 在真实Curator事务执行后更新每日消费记录，不限额也保留计数与持久化。
    def _curator_quota_record_consumed(self) -> None:
        """实际执行后记账:只有真正跑了一次 curator 事务(提取/晋升/提交)才扣配额。

        提交前扣的旧语义把「每次 tick 的提交检查」都算消耗——run_if_due 大多返回
        not_due(interval 未到/无新消息),没烧 LLM 也照样扣(真机:当日配额被推到
        3651)。按 run 结果记账后,配额 ≈ 实际 LLM 消耗。按日滚动,落盘重启不丢。"""
        today = utc_now_iso()[:10]
        with _curator_state_lock(self):
            if self._curator_quota_date != today:
                self._curator_quota_date = today
                self._curator_quota_count = 0
            self._curator_quota_count += 1
            count = self._curator_quota_count
            quota_path = self._curator_quota_path
        if quota_path is not None:
            try:
                quota_path.parent.mkdir(parents=True, exist_ok=True)
                quota_path.write_bytes(
                    hot_json.dumps({"date": today, "count": count}, sort_keys=True).encode("utf-8")
                )
            except OSError:
                pass  # 配额账本写失败不阻塞策展(内存计数仍在)

    # LLM: Gateway后台维护；沿原owner实例、配额、停机与future生命周期，不建立第二任务账，联测维护拍。
    # 函数用途: 只读Curator待处理原因或活动lease，决定是否进入紧急车道。
    def _curator_has_pending_reason(self, agent: object) -> bool:
        from ..agent.memory_api import curator_pending_reason_ready

        return curator_pending_reason_ready(agent, now=time.time())

    # LLM: 记忆整理仍按原准入条件（记忆总闸、紧急原因或当日配额）决定是否运行；辅助模型缺席或冷却时仅允许跑零模型确定性维护；
    #   自动总结 Skill 在其后独立运行，两者失败互不影响。
    # 函数用途: 在策展车道里依次执行到期的记忆整理和待处理的自动总结 Skill。
    def _safe_run_curator(self, agent: object, label: str) -> object:
        control = getattr(self, "_shutdown_control", None)
        if control is not None and not control.admit_maintenance_stage():
            return None
        try:
            with control.observe(None) if control is not None else nullcontext():
                _recover_owner_feedback_reviews(agent, label)
            from ..agent.memory_api import pending_curator_retry

            allowed = _curator_run_allowed(self, agent)
            retry = None
            if getattr(getattr(agent, "config", None), "memory_curator_enabled", True) and _agent_memory_enabled(agent):
                with control.observe(None) if control is not None else nullcontext():
                    retry = pending_curator_retry(agent, now=time.time(), denied=allowed is False)
            if allowed and retry is None:
                state = getattr(getattr(agent, "memory_curator", None), "state_store", None)
                with control.observe_curator(id(agent), state) if control is not None else nullcontext():
                    result = self._run_memory_curator(agent, label)
            else:
                with control.observe(None) if control is not None else nullcontext():
                    result = _run_memory_curator_maintenance(agent, label)
        except InterruptedError:
            return None
        try:
            with control.observe(None) if control is not None else nullcontext():
                _run_skill_learning(agent, label)
        except InterruptedError:
            # 正常内存维护可能已落账。本代禁止再领取新 Skill。
            pass
        return result

    # LLM: 只有真正执行了一次 curator 事务才扣当日配额；异常只写诊断。
    # 函数用途: 运行一次记忆整理并按结果记账。
    def _run_memory_curator(self, agent: object, label: str) -> object:
        try:
            result = agent.memory_curator.run_if_due()
        except BackgroundAdmissionClosed:
            raise
        except Exception as exc:
            _print_gateway_loop_error("gateway_memory_curator.iteration", label, exc)
            return None
        status = str(getattr(result, "status", "") or "").strip().lower()
        if status in _CURATOR_CONSUMED_STATUSES:
            self._curator_quota_record_consumed()
        return result

    # LLM: 此执行器是独立低优先级容量车道，排队的会话唤醒绝不能排在记忆提取调用后等待。
    # 函数用途: 惰性创建记忆策展专用线程池，并按配置限制全 Gateway 并发。
    def _get_curator_executor(self) -> object:
        if self._curator_executor is None:
            self._curator_executor = DurableDaemonThreadPoolExecutor(
                max_workers=_memory_curator_workers(self._base_agent),
                thread_name_prefix="memory-curator",
            )
        return self._curator_executor

    # 函数用途: 按预约先后使用空闲预热槽，不抢占真实活动的构建名额。
    def _warm_upcoming_owners(self, hints, pool, managed, warmups):
        room = _COLD_OWNER_BUILDS_PER_TICK_COUNT - len(warmups)
        for key, due in hints.take_scheduler_warmups(now=time.time(), limit=room):
            # 主身份已由基础实例承载；只有正式到期才 note_main_activity。
            if key[0] == "local" or key in warmups:
                continue
            provider, kind, uid = key
            try:
                if kind == "group":
                    owner = OwnerIdentity.provider_group(provider, uid)
                elif kind == "user":
                    owner = OwnerIdentity.provider_user(provider, uid)
                else:
                    continue
                if managed is not None and managed.handles(owner):
                    continue  # 不由时间提示触发受管交接。
                if pool.peek(owner) is None:
                    warmups[key] = self._get_owner_warmup_executor().submit(
                        self._warm_owner, pool, owner, False, due)
            except BackgroundCommitRefused:
                return
            except Exception as exc:
                _print_gateway_loop_error("gateway_background_main.owner_build", str(uid), exc)

    # LLM: 冷 owner 构建只走原池（同 owner 合流、容量与构造槽位不变）；独立于会话与策展池，不占它们的工位。
    # 函数用途: 惰性创建有界冷 owner 预热池，让后台单拍不再同步等待冷构建。
    def _get_owner_warmup_executor(self) -> object:
        executor = getattr(self, "_owner_warmup_executor", None)
        if executor is None:
            executor = self._owner_warmup_executor = DurableDaemonThreadPoolExecutor(
                max_workers=_COLD_OWNER_BUILDS_PER_TICK_COUNT,
                thread_name_prefix="owner-warmup",
                idle_timeout_seconds=_OWNER_WORKER_IDLE_SECONDS,
            )
        return executor

    def _reconcile_managed_owner(self, target, owner):
        with self._shutdown_control.commit_scope():
            def commit(operation):
                return commit_transition_gate(operation, owner=owner.owner_id)

            return commit_transition_gate(
                lambda: target.reconcile(owner, commit_transition=commit),
                owner=owner.owner_id, watermark="managed_dispatch_scan",
            )

    # LLM: C7：首个副作用前登记现成停机执行片，覆盖受管交接、构建到池发布；停机或重启暂停后 observe 拒绝新片。
    # 函数用途: 在有界预热池里冷构建一个 owner（受管先交接旧派单），停机证明可见其在途。
    def _warm_owner(self, target, owner, managed: bool, upcoming=None):
        with self._shutdown_control.observe(None):
            if upcoming is not None:
                now = time.time()
                if not (now < upcoming <= now + SCHEDULER_WARM_LEAD_SECONDS
                        and scheduler_warm_candidate(self._base_agent.home_paths.root, owner, now=now, due=upcoming)):
                    return None
                return target.warm_if_room(owner)
            if managed:
                self._reconcile_managed_owner(target, owner)
                return target.get(owner)
            if type(target) is OwnerScopedAgentPool:
                registry = getattr(self, "_registry", None)
                predicate = getattr(registry, "settlement_only", None)
                # 至多 1ms，只在预热工作者认领之前。仍不明就按普通外借代构建，绝不追认。
                options = {"timeout": 0.001} if type(registry) is ActiveOwnerRegistry else {}
                if predicate and predicate((owner.provider, owner.owner_kind, owner.owner_id), **options):
                    return target.warm_settlement(owner)
            return target.get(owner, hard=True, touch=False)

    # LLM: 规划线程只为构建让出一小段：收割已完成的预热，未完成的留在预热池继续，下拍 peek 命中后再接调度器；失败沿原 owner_build 诊断。
    # 函数用途: 收割已完成的冷 owner 预热，记录失败并释放在途名额。
    def _settle_owner_warmups(self, warmups: dict) -> None:
        if not warmups:
            return
        from concurrent.futures import wait

        wait(tuple(warmups.values()), timeout=_COLD_OWNER_WARMUP_WAIT_SECONDS)
        for key, future in list(warmups.items()):
            if not future.done():
                continue
            warmups.pop(key, None)
            error = None if future.cancelled() else future.exception()
            # 停机/重启暂停门的拒绝不是构建失败：owner 保持冷，下一拍再提交。
            if error is not None and not isinstance(error, (InterruptedError, BackgroundCommitRefused)):
                _print_gateway_loop_error("gateway_background_main.owner_build", str(key[-1]), error)

    # LLM: 与业务控制共用同一基础Agent上的受管池；失败只记录诊断，不回落普通池或克隆管理员实例。
    # 函数用途: 惰性取得受管普通用户的独立准入池。
    def _ensure_managed_owner_pool(self) -> object | None:
        return _resolve_managed_owner_pool(
            self,
            error_context="gateway_background_main.managed_owner_pool",
            component="background-main",
        )

    # LLM: Gateway后台维护；沿原owner实例、配额、停机与future生命周期，不建立第二任务账，联测维护拍。
    # 函数用途: 惰性取得请求链共用的owner池，失败记录原诊断而不另造池。
    def _ensure_owner_pool(self) -> object | None:
        if self._owner_pool is not None:
            return self._owner_pool
        try:
            from ..agent.gateway_parts.request_worker import _owner_pool

            self._owner_pool = _owner_pool(self._base_agent)  # 与请求路共用 owner 池，配置沿原路径去固化。
        except Exception as exc:
            _print_gateway_loop_error("gateway_background_main.owner_pool", "background-main", exc)
            self._owner_pool = None
        return self._owner_pool


# LLM: 先回收已结束记忆整理future，再计算容量；软所有者代理只在对应future结束后逐出，硬事实及基础代理保持常驻。
# 逐出失败仅作诊断，不改变调度权威。
# 函数用途: 清掉已结束的记忆策展 future，并释放这轮临时加载的软 owner agent。
def _resolve_managed_owner_pool(
    holder: object,
    *,
    error_context: str,
    component: str,
) -> object | None:
    managed = getattr(holder, "_managed_owner_pool", None)
    if managed is not None:
        return managed
    try:
        from ..agent.gateway_parts.managed_owner_runtime import managed_owner_pool_for_agent

        holder._managed_owner_pool = managed_owner_pool_for_agent(holder._base_agent)
    except Exception as exc:
        _print_gateway_loop_error(error_context, component, exc)
        holder._managed_owner_pool = None
    return holder._managed_owner_pool


def _iter_loaded_owner_pools(
    holder: object,
    primary_pool: object | None = None,
) -> tuple[object, ...]:
    primary = primary_pool if primary_pool is not None else getattr(holder, "_owner_pool", None)
    managed = getattr(holder, "_managed_owner_pool", None)
    pools: list[object] = []
    seen_ids: set[int] = set()
    for current in (primary, managed):
        if current is not None and id(current) not in seen_ids:
            seen_ids.add(id(current))
            pools.append(current)
    return tuple(pools)


def _pool_for_owner(
    owner: object,
    primary_pool: object | None,
    managed_pool: object | None,
) -> object | None:
    if managed_pool is not None:
        handles = getattr(managed_pool, "handles", None)
        if callable(handles) and handles(owner):
            return managed_pool
    return primary_pool


_curator_async_warmup_local = threading.local()


def _curator_state_lock(supervisor: object):
    lock = getattr(supervisor, "_curator_lock", None)
    return lock if lock is not None else nullcontext()


def _curator_candidate_dedup_key(candidate: object) -> object:
    if hasattr(candidate, "provider") and hasattr(candidate, "owner_kind") and hasattr(candidate, "owner_id"):
        return (candidate.provider, candidate.owner_kind, candidate.owner_id)
    try:
        hash(candidate)
        return candidate
    except TypeError:
        return ("id", id(candidate))


def _reap_curator_owner_inflight_locked(supervisor: object) -> None:
    owner_inflight = getattr(supervisor, "_curator_owner_inflight", None)
    if not isinstance(owner_inflight, dict):
        return
    for owner_key, future in list(owner_inflight.items()):
        if getattr(future, "done", lambda: True)():
            owner_inflight.pop(owner_key, None)


def _curator_inflight_total(supervisor: object) -> int:
    with _curator_state_lock(supervisor):
        _reap_curator_owner_inflight_locked(supervisor)
        inflight = getattr(supervisor, "_curator_inflight", {})
        owner_inflight = getattr(supervisor, "_curator_owner_inflight", None)
        pending = len(owner_inflight) if isinstance(owner_inflight, dict) else 0
        return len(inflight) + pending


def _curator_pin_store(supervisor: object) -> dict[object, ExitStack]:
    pin_stacks = getattr(supervisor, "_curator_pin_stacks", None)
    if not isinstance(pin_stacks, dict):
        pin_stacks = {}
        supervisor._curator_pin_stacks = pin_stacks
    return pin_stacks


def _close_curator_pin_stack(key: object, stack: ExitStack) -> None:
    try:
        stack.close()
    except Exception as exc:
        _print_gateway_loop_error("gateway_memory_curator.pin_release", str(key), exc)


def _release_curator_pin(supervisor: object, key: object) -> None:
    with _curator_state_lock(supervisor):
        pin_stacks = getattr(supervisor, "_curator_pin_stacks", None)
        if not isinstance(pin_stacks, dict):
            return
        stack = pin_stacks.pop(key, None)
    if stack is None:
        return
    _close_curator_pin_stack(key, stack)


def _pin_loaded_curator_agent(
    supervisor: object,
    agent: object,
    pool: object | None,
) -> None:
    if agent is getattr(supervisor, "_base_agent", None):
        return
    key = id(agent)
    with _curator_state_lock(supervisor):
        pin_stacks = _curator_pin_store(supervisor)
        if key in pin_stacks:
            return
    for current_pool in _iter_loaded_owner_pools(supervisor, pool):
        hard_agents = getattr(current_pool, "hard_agents", None)
        pin = getattr(current_pool, "pin", None)
        if not callable(hard_agents) or not callable(pin):
            continue
        if type(current_pool) is OwnerScopedAgentPool:
            if not current_pool.has_hard_agent(agent):
                continue
        elif not any(item is agent for item in hard_agents()):
            continue
        stack = ExitStack()
        try:
            options = {"planner": True} if type(current_pool) is OwnerScopedAgentPool else {}
            stack.enter_context(pin(agent, touch=False, **options))
        except BaseException:
            stack.close()
            raise
        with _curator_state_lock(supervisor):
            pin_stacks = _curator_pin_store(supervisor)
            if key in pin_stacks:
                duplicate = True
            else:
                pin_stacks[key] = stack
                duplicate = False
        if duplicate:
            stack.close()
        return


@dataclass
class _CuratorPendingTeardown:
    """记录尚未确认执行的策展退场批次，防止停机取消排队 future 时漏释放软 owner 或 pin。"""

    items: list[tuple[object, ExitStack | None, bool]]
    pool: object | None
    managed_pool: object | None
    claimed: bool = False


def _curator_pending_teardown_store(supervisor: object) -> list[_CuratorPendingTeardown]:
    pending = getattr(supervisor, "_curator_pending_teardowns", None)
    if not isinstance(pending, list):
        pending = []
        supervisor._curator_pending_teardowns = pending
    return pending


def _claim_curator_teardown_batch(supervisor: object, batch: _CuratorPendingTeardown) -> bool:
    with _curator_state_lock(supervisor):
        if batch.claimed:
            return False
        batch.claimed = True
        pending = getattr(supervisor, "_curator_pending_teardowns", None)
        if isinstance(pending, list):
            try:
                pending.remove(batch)
            except ValueError:
                pass
        return True


def _run_curator_teardown_batch(supervisor: object, batch: _CuratorPendingTeardown) -> None:
    if not _claim_curator_teardown_batch(supervisor, batch):
        return
    _finish_curator_teardown(batch.items, batch.pool, batch.managed_pool)


def _finish_curator_teardown(
    items: list[tuple[object, ExitStack | None, bool]],
    pool: object | None,
    managed_pool: object | None,
) -> None:
    for key, stack, is_soft in items:
        if stack is not None:
            _close_curator_pin_stack(key, stack)
        if is_soft:
            _evict_soft_curator_agent(pool, key, managed_pool=managed_pool)


def _reap_curator_retire_futures(supervisor: object) -> None:
    with _curator_state_lock(supervisor):
        retire_futures = getattr(supervisor, "_curator_retire_futures", None)
        if not isinstance(retire_futures, list) or not retire_futures:
            return
        still_running: list[object] = []
        done: list[object] = []
        for future in retire_futures:
            if getattr(future, "done", lambda: True)():
                done.append(future)
            else:
                still_running.append(future)
        retire_futures[:] = still_running
    for future in done:
        if callable(getattr(future, "cancelled", None)) and future.cancelled():
            continue
        exc_getter = getattr(future, "exception", None)
        if callable(exc_getter):
            try:
                err = exc_getter()
            except Exception as exc:
                err = exc
            if err is not None:
                _print_gateway_loop_error("gateway_memory_curator.teardown", "curator-teardown", err)


def _retire_finished_curators(
    supervisor: object,
    soft_agent_ids: set[object],
    pool: object | None,
    *,
    async_teardown: bool = False,
) -> None:
    _reap_curator_retire_futures(supervisor)
    teardown_items: list[tuple[object, ExitStack | None, bool]] = []
    with _curator_state_lock(supervisor):
        _reap_curator_owner_inflight_locked(supervisor)
        inflight = getattr(supervisor, "_curator_inflight", {})
        active_owners = getattr(supervisor, "_curator_active_owners", None)
        pin_stacks = getattr(supervisor, "_curator_pin_stacks", None)
        managed = getattr(supervisor, "_managed_owner_pool", None)
        for key, future in list(inflight.items()):
            if not getattr(future, "done", lambda: True)():
                continue
            inflight.pop(key, None)
            if isinstance(active_owners, dict):
                active_owners.pop(key, None)
            stack = pin_stacks.pop(key, None) if isinstance(pin_stacks, dict) else None
            was_soft = key in soft_agent_ids
            if was_soft:
                soft_agent_ids.discard(key)
            if stack is not None or was_soft:
                teardown_items.append((key, stack, was_soft))
    if not teardown_items:
        return
    if async_teardown and getattr(supervisor, "_curator_async_enabled", False):
        get_warmup = getattr(supervisor, "_get_owner_warmup_executor", None)
        if callable(get_warmup):
            batch = _CuratorPendingTeardown(teardown_items, pool, managed)
            with _curator_state_lock(supervisor):
                _curator_pending_teardown_store(supervisor).append(batch)
            try:
                future = get_warmup().submit(_run_curator_teardown_batch, supervisor, batch)
            except Exception:
                future = None
            if future is not None:
                with _curator_state_lock(supervisor):
                    retire_futures = getattr(supervisor, "_curator_retire_futures", None)
                    if isinstance(retire_futures, list):
                        retire_futures.append(future)
                return
            if not _claim_curator_teardown_batch(supervisor, batch):
                return
    _finish_curator_teardown(teardown_items, pool, managed)


# LLM: 软代理逐出只是内存清理，不是权限或调度门；逐出失败不得阻塞其他所有者的记忆整理车道。
# 函数用途: 尝试释放一个软 owner agent；失败只写诊断，不打断后台循环。
def _evict_soft_curator_agent(
    pool: object | None,
    key: object,
    managed_pool: object | None = None,
) -> None:
    seen_ids: set[int] = set()
    for current_pool in (pool, managed_pool):
        if current_pool is None or id(current_pool) in seen_ids:
            continue
        seen_ids.add(id(current_pool))
        evict = getattr(current_pool, "evict_soft_agent_id", None)
        if not callable(evict):
            continue
        try:
            evict(key)
        except Exception as exc:
            _print_gateway_loop_error("gateway_memory_curator.soft_evict", str(key), exc)


# The registry owns the due prefix. A peek holds no pin and acknowledging an old token
# never suppresses concurrent inbound activity or an eviction followed by re-registration.
def _curator_candidates(
    supervisor: object,
    pool: object | None,
) -> list[tuple[str, object]]:
    registry = supervisor._registry
    page = getattr(registry, "curator_page", None)
    if callable(page):
        now = time.monotonic()
        rows = []
        supervisor._curator_tokens = {}
        if now >= getattr(supervisor, "_curator_base_due", 0.0):
            rows.append(("agent", supervisor._base_agent))
        for key, token, owner, hard in page(now, _OWNER_SYNC_SLICE_COUNT):
            candidate = owner
            if hard:
                target = _pool_for_owner(owner, pool, getattr(supervisor, "_managed_owner_pool", None))
                lookup = getattr(target, "resident_scheduler_agent", None)
                try:
                    candidate = lookup(key) if callable(lookup) else getattr(target, "peek", lambda _: None)(owner)
                except Exception as exc:
                    _print_gateway_loop_error("gateway_memory_curator.owner_pool", "memory-curator", exc)
                    candidate = None
                if candidate is None or candidate is supervisor._base_agent:
                    registry.defer_curator(key, token, now + 60.0)
                    continue
            rows.append(("agent" if hard else "owner", candidate))
            supervisor._curator_tokens[id(candidate)] = (key, token)
        return rows

    # Compatibility for snapshot-only pool adapters without a membership journal.
    candidates: list[tuple[str, object]] = [("agent", supervisor._base_agent)]
    seen_agent_ids = {id(supervisor._base_agent)}
    for current_pool in _iter_loaded_owner_pools(supervisor, pool):
        try:
            for agent in current_pool.hard_agents():
                if id(agent) not in seen_agent_ids:
                    seen_agent_ids.add(id(agent))
                    candidates.append(("agent", agent))
        except Exception as exc:
            _print_gateway_loop_error(
                "gateway_memory_curator.owner_pool",
                "memory-curator",
                exc,
            )
    candidates.extend(("owner", owner) for owner in supervisor._registry.soft_snapshot())
    return candidates


# 函数用途: 在原预热工位核对已消费来源。只延长冷用户的原票，新活动和发现的新版本可随时换票。
def _settle_quiet_curator(supervisor, kind, candidate, ticket):
    from ..agent.memory_api import MemoryCuratorStateStore, _owner_home_skill_learning_state

    agent = getattr(supervisor, "_base_agent", None) if kind == "owner" else candidate
    curator = getattr(agent, "memory_curator", None)
    effective = getattr(curator, "_effective_config", None)
    if (not isinstance(getattr(curator, "state_store", None), MemoryCuratorStateStore)
            or not callable(effective) or not getattr(agent, "home_paths", None)
            or not getattr(agent.config, "memory_curator_enabled", True)
            or _startup_grace_active(supervisor)):
        return False
    if kind == "owner":
        if not isinstance(candidate, OwnerIdentity):
            return False
        owner = resolve_owner_home(agent.home_paths.root, candidate)
        home, owner_id = owner.home_dir, owner.owner_id
    else:
        home = getattr(agent.home_paths, "owner_home_dir", None)
        if not home or curator.state_store.path != Path(home) / "memory/curator/state.json":
            return False
        home, owner_id = Path(home), getattr(agent, "owner_id", "local/main")
        if not _agent_memory_enabled(agent) or _skill_learning_pending(agent):
            return False
    if (getattr(agent.config, "enable_self_learning", False)
            and (home / "data/skill_learning").is_dir()
            and _owner_home_skill_learning_state(home) != "not_due"):
        return False

    # 函数用途: 保持账号复核、停机门和调度工位的提交顺序，退出后不再签收。
    def commit(operation):
        # 函数用途: 注销或替换的本地账号不补建目录。
        def apply():
            with owner_maintenance_target(home) as current:
                return current and operation()

        return _commit_gateway_background(getattr(supervisor, "_shutdown_control", None), apply,
                                          owner=owner_id, watermark="curator_empty_day")

    now = time.time()
    deadline = MemoryCuratorStateStore.settle_idle(
        home, config=effective(), timezone_name=getattr(agent.config, "timezone", ""),
        now=now, commit=commit)
    if deadline is None:
        return False
    if ticket and kind == "owner":
        with changing_loop_tables():
            supervisor._registry.defer_curator(*ticket, time.monotonic() + deadline - now)
    else:
        # 常驻用户还接收非发现层的直接写入，按原拍重核。
        _ack_curator_candidate(supervisor, candidate, retry=True)
    return True


# LLM: 复用原 pool.peek/get/acquire_pinned；unknown 不缓存为无活，失败隔离到准确 owner，不造第二逐出器。
# 函数用途: 先查磁盘再物化冷 owner 并持有 pin 直到提交结束，启动保护期仅允许紧急策展冷构建。
def _resolve_curator_candidate(
    kind: str,
    candidate: object,
    pool: object | None,
    *, supervisor=None,
) -> tuple[object | None, bool]:
    if kind != "owner":
        return candidate, False
    managed = getattr(supervisor, "_managed_owner_pool", None) if supervisor is not None else None
    target_pool = _pool_for_owner(candidate, pool, managed)
    if target_pool is None:
        return None, True
    try:
        peek = getattr(target_pool, "peek", None)
        loaded = peek(candidate) if callable(peek) else None
        if loaded is not None:
            if supervisor is not None:
                with _curator_state_lock(supervisor):
                    already_inflight = id(loaded) in getattr(supervisor, "_curator_inflight", {})
                    already_pinned = id(loaded) in _curator_pin_store(supervisor)
                if not already_inflight and not already_pinned:
                    pin = getattr(target_pool, "pin", None)
                    if callable(pin):
                        stack = ExitStack()
                        try:
                            stack.enter_context(pin(loaded, touch=False))
                            with _curator_state_lock(supervisor):
                                if id(loaded) in _curator_pin_store(supervisor) or id(loaded) in getattr(supervisor, "_curator_inflight", {}):
                                    duplicate = True
                                else:
                                    _curator_pin_store(supervisor)[id(loaded)] = stack
                                    duplicate = False
                            if duplicate:
                                stack.close()
                        except Exception:
                            stack.close()
                            if callable(peek) and peek(candidate) is None:
                                loaded = None
                            else:
                                raise
            if loaded is not None:
                return loaded, True
        if supervisor is not None:
            state, urgent = _cold_curator_precheck(supervisor, candidate)
            if state == "not_due" and getattr(_curator_async_warmup_local, "active", False):
                _curator_async_warmup_local.not_due = True
            if state == "not_due" or (_startup_grace_active(supervisor) and not urgent):
                return None, True
            if not getattr(_curator_async_warmup_local, "active", False):
                builds = getattr(supervisor, "_curator_cold_builds", 0)
                if builds >= _COLD_CURATOR_BUILDS_PER_TICK_COUNT:
                    return None, True
                supervisor._curator_cold_builds = builds + 1
        acquire_pinned = getattr(target_pool, "acquire_pinned", None)
        if supervisor is not None and callable(acquire_pinned):
            stack = ExitStack()
            try:
                agent = stack.enter_context(acquire_pinned(candidate, hard=False))
            except BaseException:
                stack.close()
                raise
            key = id(agent)
            with _curator_state_lock(supervisor):
                if key in getattr(supervisor, "_curator_inflight", {}) or key in _curator_pin_store(supervisor):
                    duplicate = True
                else:
                    _curator_pin_store(supervisor)[key] = stack
                    duplicate = False
            if duplicate:
                stack.close()
            return agent, True
        agent = target_pool.get(candidate, hard=False)
        pin = getattr(target_pool, "pin", None)
        if supervisor is not None and agent is not None and callable(pin):
            key = id(agent)
            with _curator_state_lock(supervisor):
                need_pin = key not in getattr(supervisor, "_curator_inflight", {}) and key not in _curator_pin_store(supervisor)
            if need_pin:
                stack = ExitStack()
                try:
                    stack.enter_context(pin(agent, touch=False))
                    with _curator_state_lock(supervisor):
                        if key in getattr(supervisor, "_curator_inflight", {}) or key in _curator_pin_store(supervisor):
                            duplicate = True
                        else:
                            _curator_pin_store(supervisor)[key] = stack
                            duplicate = False
                    if duplicate:
                        stack.close()
                except BaseException:
                    stack.close()
                    raise
        return agent, True
    except Exception as exc:
        _print_gateway_loop_error(
            "gateway_memory_curator.owner_build",
            str(getattr(candidate, "owner_id", "")),
            exc,
        )
        return None, True


# LLM: 准入只读类型化记忆策略、待处理原因、额度、持久技能学习队列和准确在途映射；被拒软候选先放 pin 再逐出。
# 模型正文或推断的任务重要性不参与裁决。
# 函数用途: 判断一个 agent 本轮是否可提交策展车道（记忆整理或自动总结 Skill），并释放被策略跳过的软 agent。
def _curator_candidate_is_admitted(
    supervisor: object,
    agent: object,
    *,
    is_soft: bool,
    pool: object | None,
) -> bool:
    key = id(agent)
    with _curator_state_lock(supervisor):
        if key in supervisor._curator_inflight:
            return False
    if _curator_run_allowed(supervisor, agent) or _curator_maintenance_due(agent) or _skill_learning_pending(agent):
        return True
    # 即使没有确定性维护，也要由同一受控工作车道保存本次拒绝；不能让主拍写盘或消耗模型配额。
    store = getattr(getattr(agent, "memory_curator", None), "state_store", None)
    if (callable(getattr(store, "defer_dispatch", None)) and _agent_memory_enabled(agent)
            and getattr(getattr(agent, "config", None), "memory_curator_enabled", True)
            and supervisor._curator_has_pending_reason(agent)):
        return True
    _release_curator_pin(supervisor, key)
    if is_soft:
        managed = getattr(supervisor, "_managed_owner_pool", None)
        _evict_soft_curator_agent(pool, key, managed_pool=managed)
    return False


# LLM: 记忆整理准入条件：全局 memory_curator_enabled、owner 记忆总闸开启、后台辅助模型已配置且不在冷却期，
#   并且有紧急原因（pending reason/active lease）或当日配额。辅助模型未配置时返回 False（0次后台LLM调用）。
#   准入通过但模型线路正处于进程内供应窗口时返回 None：本次只跳过模型调用，不能签收成持久拒绝。
# 函数用途: 判断这个 agent 现在能否运行记忆整理。
def _curator_run_allowed(supervisor: object, agent: object) -> bool | None:
    from ..agent.settings.curator_profile import (
        auxiliary_profile_cooldown_remaining,
        effective_auxiliary_model_profile,
    )

    config = getattr(agent, "config", None)
    if not getattr(config, "memory_curator_enabled", True) or not _agent_memory_enabled(agent):
        return False
    auxiliary_profile = effective_auxiliary_model_profile(config)
    if config is not None and hasattr(config, "memory_curator_model_profile"):
        if not auxiliary_profile:
            return False
        if auxiliary_profile_cooldown_remaining(auxiliary_profile) > 0:
            return False
    if not (supervisor._curator_has_pending_reason(agent) or supervisor._curator_quota_available()):
        return False
    return True if _curator_provider_ready(agent) else None


# 函数用途: 记忆整理的模型线路是否不在进程内供应窗口里（到点时由这次读取领取共享探针）。
def _curator_provider_ready(agent: object) -> bool:
    ready = getattr(getattr(getattr(agent, "memory_curator", None), "dependencies", None), "provider_ready", None)
    return ready is None or ready(None)


# LLM: 仅在全局及 owner 记忆总闸开启且 curator 暴露确定性 run_maintenance_if_due 时允许零模型维护准入。
# 函数用途: 检查无辅助模型场景下是否应放行记忆策展确定性维护。
def _curator_maintenance_due(agent: object) -> bool:
    config = getattr(agent, "config", None)
    if not getattr(config, "memory_curator_enabled", True) or not _agent_memory_enabled(agent):
        return False
    curator = getattr(agent, "memory_curator", None)
    if not callable(getattr(curator, "run_maintenance_if_due", None)):
        return False
    last_mono = getattr(curator, "_maintenance_at", None)
    if isinstance(last_mono, (int, float)):
        interval = 0
        eff = getattr(curator, "_effective_config", None)
        if callable(eff):
            try:
                interval = int(getattr(eff(), "interval_seconds", 0) or 0)
            except Exception:
                interval = 0
        if interval <= 0:
            try:
                interval = int(getattr(getattr(curator, "config", None), "interval_seconds", 0) or 0)
            except (TypeError, ValueError):
                interval = 0
        if interval > 0 and (time.monotonic() - float(last_mono)) < float(interval):
            owner_home = getattr(getattr(agent, "home_paths", None), "owner_home_dir", "")
            if owner_home:
                try:
                    from ..agent.owner_wake_discovery import _memory_read_index_pending

                    if _memory_read_index_pending(Path(str(owner_home))):
                        return True
                except Exception:
                    return True
            return False
    return True


def _recover_owner_feedback_reviews(agent: object, label: str) -> None:
    """Retry saved review publication inside the bounded owner maintenance lane."""
    config = getattr(agent, "config", None)
    if not getattr(config, "memory_curator_enabled", True) or not _agent_memory_enabled(agent):
        return
    home = getattr(agent, "home_paths", None)
    promotion = getattr(agent, "memory_promotion", None)
    runtime_db = getattr(getattr(agent, "subagents", None), "runtime_db", None)
    if home is None or promotion is None or runtime_db is None:
        return
    try:
        promotion.recover_feedback_reviews(
            runtime_db, owner_home=home.owner_home_dir,
            limit=getattr(config, "retention_scan_slice_entries", AgentConfig.retention_scan_slice_entries),
        )
    except Exception as exc:
        _print_gateway_loop_error("gateway_memory_curator.feedback_review", label, exc)


# LLM: 辅助模型缺席或冷却时执行零 LLM 的记忆维护（归档旧经验/压缩候选），绝不调 run_if_due。
# 函数用途: 安全运行记忆策展的确定性维护。
def _run_memory_curator_maintenance(agent: object, label: str) -> object:
    if not _curator_maintenance_due(agent):
        return None
    curator = getattr(agent, "memory_curator", None)
    run_maint = getattr(curator, "run_maintenance_if_due", None)
    if not callable(run_maint):
        return None
    try:
        return run_maint()
    except BackgroundAdmissionClosed:
        raise
    except Exception as exc:
        _print_gateway_loop_error("gateway_memory_curator.maintenance", label, exc)
        return None


# LLM: 判定当前技能学习车道是否缺少可用后台模型（未配置且无显式注入后端，或正处于冷却期）。
# 函数用途: 返回学习车道当前是否只能运行确定性维护而应推迟模型消费。
def _learning_model_unavailable(config: object, learning: object) -> bool:
    if config is None or not hasattr(config, "memory_curator_model_profile"):
        return False
    from ..agent.settings.curator_profile import (
        auxiliary_profile_cooldown_remaining,
        effective_auxiliary_model_profile,
    )

    auxiliary_profile = effective_auxiliary_model_profile(config)
    if auxiliary_profile:
        return auxiliary_profile_cooldown_remaining(auxiliary_profile) > 0
    explicit_backend = getattr(getattr(learning, "runtime", None), "backend", None)
    if explicit_backend is not None and getattr(explicit_backend, "name", "") != "unconfigured":
        return False
    return True


# LLM: 只读 agent.skill_learning 的持久队列；服务缺席（自学习关闭）或检查异常都按没有请求处理。
# 函数用途: 判断这个 agent 是否有待处理的自动总结 Skill 请求。
def _skill_learning_pending(agent: object) -> bool:
    learning = getattr(agent, "skill_learning", None)
    has_pending = getattr(learning, "has_pending", None)
    if not callable(has_pending):
        return False
    try:
        config = getattr(agent, "config", None)
        if _learning_model_unavailable(config, learning):
            has_maint = getattr(learning, "has_maintenance_work", None)
            return bool(callable(has_maint) and has_maint())
        return bool(has_pending())
    except Exception:
        return False


# LLM: 自动总结失败只写诊断，不影响同车道的记忆整理结果与其它 owner；辅助模型未配置或在冷却期时不消费 FIFO、不调模型，
#   仅在自主维护或待接管提案到期时执行零模型维护（maintenance_only=True）。
# 函数用途: 处理这个 agent 最早的一条自动总结 Skill 请求或确定性维护。
def _run_skill_learning(agent: object, label: str) -> None:
    learning = getattr(agent, "skill_learning", None)
    run_pending = getattr(learning, "run_pending", None)
    if not callable(run_pending):
        return
    config = getattr(agent, "config", None)
    model_unavailable = _learning_model_unavailable(config, learning)
    try:
        if model_unavailable:
            has_maint = getattr(learning, "has_maintenance_work", None)
            if not callable(has_maint) or not has_maint():
                return
            result = run_pending(maintenance_only=True)
        else:
            result = run_pending()
        status = getattr(result, "status", "")
        code = getattr(result, "code", "")
        if status in {"failed", "quarantined"} or code == "SKILL_PROPOSAL_SOURCE_UNREADABLE":
            exc = RuntimeError(code)
            exc._gateway_segment_detail = {
                "status": status,
                "code": code,
                "request_key": getattr(result, "request_key", ""),
                "reason": getattr(result, "reason", ""),
                "effect_outcome": getattr(result, "effect_outcome", "") or "unknown",
                "next_action": (
                    "核对本键的原候选存储。修复后学习车道会按原请求进度恢复。"
                    if code == "SKILL_PROPOSAL_SOURCE_UNREADABLE"
                    else "按错误码与原请求回执核对状态后再处理。"
                ),
            }
            _print_gateway_loop_error("gateway_skill_learning.iteration", label, exc)
    except BackgroundAdmissionClosed:
        raise
    except Exception as exc:
        _print_gateway_loop_error("gateway_skill_learning.iteration", label, exc)


# LLM: 策展车道的全局开关：记忆整理或自学习任一开启即运转；两者都关时不实例化任何软 owner。
# 函数用途: 判断后台策展车道是否需要运转。
def _background_curation_enabled(agent: object) -> bool:
    config = getattr(agent, "config", None)
    raw_path = getattr(config, "config_path", None)
    if raw_path is not None and str(raw_path).strip():
        try:
            if Path(raw_path).expanduser().is_file():
                from ..agent.settings.live_switches import refresh_live_switches

                refresh_live_switches(config)
        except Exception:
            pass
    return bool(getattr(config, "memory_curator_enabled", True) or getattr(config, "enable_self_learning", False))


# LLM: 只有提交辅助入口可修改记忆整理在途映射；软代理在future结束前保持常驻，提交失败先逐出再上抛，让监督器重试面对干净代理池。
# 函数用途: 把一个已准入 agent 提交到专用策展线程池，并登记去重 future。
def _submit_curator_candidate(
    supervisor: object,
    agent: object,
    *,
    is_soft: bool,
    soft_agent_ids: set[object],
    pool: object | None,
    owner_key: object = None,
    ticket=None,
) -> None:
    key = id(agent)
    managed = getattr(supervisor, "_managed_owner_pool", None)
    try:
        _pin_loaded_curator_agent(supervisor, agent, pool)
        with _curator_state_lock(supervisor):
            inflight = getattr(supervisor, "_curator_inflight", {})
            if key in inflight:
                return
            def execute(target, label):
                result = supervisor._safe_run_curator(target, label)
                if ticket is not None:
                    _record_quiet_curator(supervisor, target, ticket, result)
                return result

            future = supervisor._get_curator_executor().submit(
                execute,
                agent,
                str(getattr(agent, "owner_id", "local")),
            )
            inflight[key] = future
            if is_soft:
                soft_agent_ids.add(key)
            if owner_key is not None:
                active_owners = getattr(supervisor, "_curator_active_owners", None)
                if isinstance(active_owners, dict):
                    active_owners[key] = owner_key
    except Exception:
        _release_curator_pin(supervisor, key)
        if is_soft:
            _evict_soft_curator_agent(pool, key, managed_pool=managed)
        raise


def _warm_and_submit_curator(
    supervisor: object,
    kind: str,
    candidate: object,
    soft_agent_ids: set[object],
    pool: object | None,
    owner_key: object,
    ticket=None,
) -> None:
    shutdown_control = getattr(supervisor, "_shutdown_control", None)
    if shutdown_control is not None and getattr(shutdown_control, "stopping", False):
        with _curator_state_lock(supervisor):
            owner_inflight = getattr(supervisor, "_curator_owner_inflight", None)
            if isinstance(owner_inflight, dict):
                owner_inflight.pop(owner_key, None)
        return
    agent = None
    is_soft = True
    try:
        observe = getattr(shutdown_control, "observe", None)
        scope = observe(None) if callable(observe) else nullcontext()
        with scope:
            if _settle_quiet_curator(supervisor, kind, candidate, ticket):
                return
            _curator_async_warmup_local.active = True
            _curator_async_warmup_local.not_due = False
            try:
                agent, is_soft = _resolve_curator_candidate(kind, candidate, pool, supervisor=supervisor)
            finally:
                _curator_async_warmup_local.active = False
            if agent is None:
                if ticket and _curator_async_warmup_local.not_due:
                    _delay_quiet_curator(supervisor, supervisor._base_agent, ticket)
                return
            if not _curator_candidate_is_admitted(
                supervisor,
                agent,
                is_soft=is_soft,
                pool=pool,
            ):
                with _curator_state_lock(supervisor):
                    already_inflight = id(agent) in getattr(supervisor, "_curator_inflight", {})
                if not already_inflight:
                    _release_curator_pin(supervisor, id(agent))
                    if is_soft:
                        _evict_soft_curator_agent(
                            pool,
                            id(agent),
                            managed_pool=getattr(supervisor, "_managed_owner_pool", None),
                        )
                return
            with _curator_state_lock(supervisor):
                if id(agent) in getattr(supervisor, "_curator_inflight", {}):
                    return
                if shutdown_control is not None and getattr(shutdown_control, "stopping", False):
                    _release_curator_pin(supervisor, id(agent))
                    if is_soft:
                        _evict_soft_curator_agent(
                            pool,
                            id(agent),
                            managed_pool=getattr(supervisor, "_managed_owner_pool", None),
                        )
                    return
                _submit_curator_candidate(
                    supervisor,
                    agent,
                    is_soft=is_soft,
                    soft_agent_ids=soft_agent_ids,
                    pool=pool,
                    owner_key=owner_key,
                    ticket=ticket,
                )
    except (BackgroundCommitRefused, InterruptedError):
        if agent is not None:
            with _curator_state_lock(supervisor):
                already_inflight = id(agent) in getattr(supervisor, "_curator_inflight", {})
            if not already_inflight:
                _release_curator_pin(supervisor, id(agent))
                if is_soft:
                    _evict_soft_curator_agent(
                        pool,
                        id(agent),
                        managed_pool=getattr(supervisor, "_managed_owner_pool", None),
                    )
    except Exception as exc:
        _print_gateway_loop_error(
            "gateway_memory_curator.async_dispatch",
            str(getattr(candidate, "owner_id", "")),
            exc,
        )
    finally:
        with _curator_state_lock(supervisor):
            owner_inflight = getattr(supervisor, "_curator_owner_inflight", None)
            if isinstance(owner_inflight, dict):
                owner_inflight.pop(owner_key, None)


def _delay_quiet_curator(supervisor, agent, ticket, deadlines=()):
    now = time.monotonic()
    cadence = _positive_int_config(supervisor._base_agent, "owner_maintenance_scan_interval_seconds", default=60)
    interval = _positive_int_config(agent, "memory_curator_interval_seconds",
                                    default=AgentConfig.memory_curator_interval_seconds)
    delay = min(interval, 300)
    if deadlines:
        delay = min(delay, min(deadlines) - time.time())
    last = getattr(getattr(agent, "memory_curator", None), "_maintenance_at", None)
    if isinstance(last, (int, float)):
        delay = min(delay, last + interval - now)
    return supervisor._registry.defer_curator(*ticket, now + max(cadence, delay))


def _record_quiet_curator(supervisor, agent, ticket, result):
    """Only a confirmed idle receipt may extend a retry. Never read state in the coordinator."""
    if isinstance(result, dict):
        status, reason, warnings = result.get("status"), result.get("reason"), result.get("warnings")
    else:
        status = getattr(result, "status", None)
        reason = getattr(result, "reason", None)
        warnings = getattr(result, "warnings", None)
    try:
        if _skill_learning_pending(agent):
            return
        if status != "not_due" or reason != "interval" or warnings:
            from ..agent.memory_api import pending_curator_retry

            now = time.time()
            due = pending_curator_retry(agent, now=now)
            if due is not None:
                supervisor._registry.defer_curator(*ticket, time.monotonic() + due - now)
            elif not _curator_provider_ready(agent):
                # 供应窗口不写持久回执：只在内存里按安静节拍推迟，线路恢复后的下次到访照常运行。
                _delay_quiet_curator(supervisor, agent, ticket)
            return
        deadlines = []
        home = getattr(getattr(agent, "home_paths", None), "owner_home_dir", None)
        if home:
            from ..agent.owner_wake_discovery import curator_work_is_due

            curator = agent.memory_curator
            if curator_work_is_due(Path(home), curator.state_store.load(), curator_config=curator._effective_config(),
                                   timezone_name=curator.timezone_name, deadline_out=deadlines):
                return
        _delay_quiet_curator(supervisor, agent, ticket, deadlines)
    except Exception:
        # The scheduled short retry remains valid when a proof cannot be obtained.
        return


def _ack_curator_candidate(supervisor, candidate, *, retry):
    with changing_loop_tables():
        # 迟到的那一步到此为止：工位已经让给别人，不再登记，也不再提交。
        return _defer_curator_candidate(supervisor, candidate, retry=retry)


def _defer_curator_candidate(supervisor, candidate, *, retry):
    registry = getattr(supervisor, "_registry", None)
    if not hasattr(registry, "defer_curator"):
        return
    now = time.monotonic()
    cadence = _positive_int_config(supervisor._base_agent, "owner_maintenance_scan_interval_seconds", default=60)
    if candidate is supervisor._base_agent:
        supervisor._curator_base_due = now + cadence
        return
    token = getattr(supervisor, "_curator_tokens", {}).get(id(candidate))
    if token is None:
        return
    if not retry:
        return _delay_quiet_curator(supervisor, candidate, token)
    return registry.defer_curator(*token, now + cadence)


# LLM: 每检查一个候选即推进游标；每拍两个冷构建，保护期仅延迟非紧急策展，不阻止 future 核收。
# 函数用途: 公平扫描候选，限制冷实例初始化成本并保存下轮位置。
def _submit_due_curators(
    supervisor: object,
    candidates: list[tuple[str, object]],
    available: int,
    soft_agent_ids: set[object],
    pool: object | None,
) -> int:
    index = int(getattr(supervisor, "_curator_candidate_cursor", 0) or 0) % len(candidates)
    examined = 0
    supervisor._curator_cold_builds = 0
    async_enabled = bool(getattr(supervisor, "_curator_async_enabled", False))
    get_warmup = getattr(supervisor, "_get_owner_warmup_executor", None)
    use_async = async_enabled and callable(get_warmup)
    if use_async:
        with _curator_state_lock(supervisor):
            _reap_curator_owner_inflight_locked(supervisor)
        warmup_executor = get_warmup()
    else:
        warmup_executor = None
    async_warmups = 0
    while available > 0 and examined < len(candidates):
        if not use_async and supervisor._curator_cold_builds >= _COLD_CURATOR_BUILDS_PER_TICK_COUNT:
            break
        kind, candidate = candidates[index]
        if use_async and kind == "owner":
            owner_key = _curator_candidate_dedup_key(candidate)
            with _curator_state_lock(supervisor):
                owner_inflight = getattr(supervisor, "_curator_owner_inflight", None)
                active_owners = getattr(supervisor, "_curator_active_owners", None)
                in_warmup = isinstance(owner_inflight, dict) and owner_key in owner_inflight
                in_run = isinstance(active_owners, dict) and owner_key in active_owners.values()
                warmup_count = len(owner_inflight) if isinstance(owner_inflight, dict) else 0
            if not in_warmup and not in_run and (
                async_warmups >= _COLD_CURATOR_BUILDS_PER_TICK_COUNT
                or warmup_count >= _COLD_CURATOR_BUILDS_PER_TICK_COUNT
            ):
                break
            index = (index + 1) % len(candidates)
            examined += 1
            ticket = _ack_curator_candidate(supervisor, candidate, retry=True)
            if in_warmup or in_run:
                continue
            with _curator_state_lock(supervisor):
                owner_inflight = getattr(supervisor, "_curator_owner_inflight", None)
                if isinstance(owner_inflight, dict):
                    owner_inflight[owner_key] = _RunningFutureSentinel()
                try:
                    future = warmup_executor.submit(
                        _warm_and_submit_curator,
                        supervisor,
                        kind,
                        candidate,
                        soft_agent_ids,
                        pool,
                        owner_key,
                        ticket,
                    )
                except Exception:
                    if isinstance(owner_inflight, dict):
                        owner_inflight.pop(owner_key, None)
                    raise
                if isinstance(owner_inflight, dict):
                    if getattr(future, "done", lambda: False)():
                        owner_inflight.pop(owner_key, None)
                    else:
                        owner_inflight[owner_key] = future
            async_warmups += 1
            available -= 1
            continue
        index = (index + 1) % len(candidates)
        examined += 1
        try:
            available -= _owner_steps(supervisor).run(
                ("curator", _curator_candidate_dedup_key(candidate)),
                partial(_consider_curator_candidate, supervisor, kind, candidate, soft_agent_ids, pool))
        except OwnerStepLate:
            _ack_curator_candidate(supervisor, candidate, retry=True)
    return index


# 函数用途: 核对一个候选并在准入时提交策展，返回占用的工位数（0 或 1）。
def _consider_curator_candidate(supervisor, kind, candidate, soft_agent_ids, pool) -> int:
    if (kind != "owner" and _startup_grace_active(supervisor)
            and not supervisor._curator_has_pending_reason(candidate) and not _skill_learning_pending(candidate)):
        _ack_curator_candidate(supervisor, candidate, retry=True)
        return 0
    if kind != "owner":
        with _curator_state_lock(supervisor):
            running = id(candidate) in getattr(supervisor, "_curator_inflight", {})
        if running:
            _ack_curator_candidate(supervisor, candidate, retry=True)
            return 0
    token = getattr(supervisor, "_curator_tokens", {}).get(id(candidate))
    if _settle_quiet_curator(supervisor, kind, candidate, token):
        return 0
    agent, is_soft = _resolve_curator_candidate(kind, candidate, pool, supervisor=supervisor)
    if agent is None:
        _ack_curator_candidate(supervisor, candidate, retry=True)
        return 0
    if not _curator_candidate_is_admitted(
        supervisor,
        agent,
        is_soft=is_soft,
        pool=pool,
    ):
        _ack_curator_candidate(supervisor, candidate, retry=is_soft)
        with _curator_state_lock(supervisor):
            still_inflight = id(agent) in getattr(supervisor, "_curator_inflight", {})
        if not still_inflight:
            _release_curator_pin(supervisor, id(agent))
            if is_soft:
                _evict_soft_curator_agent(
                    pool,
                    id(agent),
                    managed_pool=getattr(supervisor, "_managed_owner_pool", None),
                )
        return 0
    ticket = _ack_curator_candidate(supervisor, candidate, retry=True)
    _submit_curator_candidate(
        supervisor,
        agent,
        is_soft=is_soft,
        soft_agent_ids=soft_agent_ids,
        pool=pool,
        ticket=ticket,
    )
    return 1


class _RunningFutureSentinel:
    """内部占位标记，确保同步/并发执行器提交期间 dedup 槽位已就绪。"""

    @staticmethod
    def done() -> bool:
        return False


# 单进程 owner 维护每拍最多使用的单调时钟秒数。
_OWNER_MAINTENANCE_TICK_BUDGET_SECONDS = 20.0
# 单进程 owner 维护每页发现的 owner 数。
_OWNER_MAINTENANCE_PAGE_OWNERS_COUNT = 4
# 单进程 owner 维护每拍最多翻的页数。
_OWNER_MAINTENANCE_MAX_PAGES_COUNT = 256
# 优先续作队列最多记住的 owner 数。
_OWNER_MAINTENANCE_PRIORITY_OWNERS_COUNT = 64


# LLM: 只推迟非紧急retention/闲置压缩；安全清理在保护期照跑，原分页与owner边界保持，不创建冷Agent。
# 类用途: 分页维护磁盘保留和空闲会话压缩，沿原安全清理及已加载执行器范围运行。
class _GatewayOwnerMaintenanceController:
    """Apply one bounded owner retention page per tick without creating agents."""

    # LLM: 只给非紧急 retention 建启动时钟，安全恢复不经本 controller。
    # 函数用途: 绑定基础目录、维护游标和交互保护窗口。
    def __init__(self, context: GatewayRunContext) -> None:
        self._startup_started_at = time.monotonic()
        self._base_agent = _gateway_agent_from_context(context)
        self._base_home = getattr(self._base_agent, "home_paths", None)
        self._shutdown_control = getattr(context, "background_shutdown", None)
        self._cursor: OwnerWakeCursor | None = None
        self._priority: OrderedDict[tuple, object] = OrderedDict()
        self._discovery_debt = False
        self._discovery_turn = True
        # 启动后第一轮完整磁盘发现走完前仍逐页全扫，用来给活动索引补齐各owner的维护期限。
        self._discovery_seeded = False
        self._last_maintenance_audit = None
        self._published_maintenance_audit = None
        self._maintenance_pages_left = 0
        # 只有 not_due 后实际读到的新到期项才借一次快续片。仅标记现有 FIFO 键及 base，不重排普通积压。
        self._maintenance_rechecks: set[tuple] = set()
        self._base_yield = self._base_settled = False
        self._base_idle_first = False
        self._scheduler_history_observed = OrderedDict()
        self._scheduler_history_scoped = OrderedDict()
        self._scheduler_history_base_catchup = False
        self._next_scheduler_history_owner_scan = 0.0
        self._idle_compact_cursor: dict = {}
        self._cold_settled_ttl = max(0, int(getattr(context, "cold_start_settled_ttl_seconds", 0) or 0))
        self._cold_settled_state: dict[str, object] = {}
        self._cold_settled_done = self._cold_settled_ttl <= 0
        self._cold_ready_event = getattr(context, "cold_start_ready_event", None)
        self.interval = max(
            0.0,
            _float_config(
                self._base_agent,
                "owner_maintenance_scan_interval_seconds",
                default=60.0,
            ),
        )

    def _advance_cold_settled_sweep(self, *, stop_event: threading.Event | None = None) -> bool:
        if getattr(self, "_cold_settled_done", True):
            return True
        ttl_seconds = max(0, int(getattr(self, "_cold_settled_ttl", 0) or 0))
        if ttl_seconds <= 0:
            self._cold_settled_done = True
            return True
        from .gateway_process import run_cold_start_settled_sweep_step

        state = getattr(self, "_cold_settled_state", None)
        if not isinstance(state, dict):
            state = {}
            self._cold_settled_state = state
        slice_ms = _positive_int_config(
            self._base_agent,
            "retention_scan_slice_ms",
            default=AgentConfig.retention_scan_slice_ms,
        )
        try:
            done = self._commit_base_maintenance(
                lambda: run_cold_start_settled_sweep_step(
                    self._base_agent, state, ttl_seconds=ttl_seconds, max_owners_per_tick=8,
                    slice_ms=slice_ms, stop_event=stop_event,
                ), watermark="cold_settled_sweep",
            )
        except BackgroundCommitRefused:
            return False
        except Exception as exc:
            _print_gateway_loop_error("gateway_owner_maintenance.cold_settled_sweep", "owner-maintenance", exc)
            self._cold_settled_done = True
            return True
        self._cold_settled_done = bool(done)
        return bool(done)

    def _run_cold_start_settled_sweep(self, stop_event: threading.Event) -> None:
        if getattr(self, "_cold_settled_done", True):
            return
        if not _ready_for_background_work(getattr(self, "_cold_ready_event", None), stop_event):
            return
        while not getattr(self, "_cold_settled_done", True) and not stop_event.is_set():
            done = self._advance_cold_settled_sweep(stop_event=stop_event)
            if done or stop_event.is_set():
                break
            stop_event.wait(0.01)

    # LLM: 节奏交给 _run_loop_with_backoff：出错记账、限流打印、等 max(interval, 退避)。
    # 函数用途: 跑维护循环直到 stop_event 置位。
    def run(self, stop_event: threading.Event) -> None:
        try:
            self._run_cold_start_settled_sweep(stop_event)
            if getattr(self, "interval", 0.0) <= 0:
                return
            _run_hinted_controller(
                self, stop_event,
                _LoopSite("owner-maintenance", "gateway_owner_maintenance.tick", "owner-maintenance", self.interval),
            )
        finally:
            # 部分初始化的 controller 退出时尚无扫描资源，清理不能遮蔽原循环结果。
            idle_cursor = getattr(self, "_idle_compact_cursor", None)
            if isinstance(idle_cursor, dict):
                for scan in idle_cursor.pop("directories", {}).values():
                    scan.close()

    # LLM: 正常先base及闲置压缩，优先项限半拍；base耗尽后让出下拍，发现债与旧FIFO轮转、同拍去重。
    #   摘要由 _maintenance_summary 汇总（failed 只算整次被拒与执行期动作失败，另有 refused / isolated），只打印、不落盘；容量兜底取AgentConfig。
    # 函数用途: 保护期后有界追赶 owner 维护，保留原摘要与安全清理。
    def _commit_base_maintenance(self, operation, *, watermark):
        return _commit_gateway_background(
            getattr(self, "_shutdown_control", None), operation,
            owner=getattr(getattr(self, "_base_home", None), "owner_id", None) or "local/main",
            watermark=watermark,
        )

    def tick(self, *, now: float | None = None) -> dict[str, int]:
        try:
            return self._tick_maintenance(now=now)
        except BackgroundCommitRefused:
            self._scheduler_history_base_catchup = False
            getattr(self, "_scheduler_history_scoped", {}).clear()
            return _maintenance_summary([], 0)

    def _tick_storage(self):
        if not storage_control.ENABLED:
            return
        from ..agent.user_space.storage_activation import Activation

        runner = getattr(self, "_storage_pass", None)
        if runner is None:
            runner = self._storage_pass = Activation(self._base_home.root)
        if not runner.idle:
            self._commit_storage(runner.tick)

    def _wait_with_k2a(self, event, seconds, stopping):
        # 快片仅复用本来在等待的这一条车道；已有提示或普通截止先到就立即交回原调度。
        runner = getattr(self, "_storage_pass", None)
        due = getattr(runner, "catchup_at", None)
        if due is None:
            return event.wait(seconds)
        end = time.monotonic() + seconds

        def available():
            return not event.is_set() and not stopping() and time.monotonic() < end

        while due is not None and due < end:
            if event.wait(max(0.0, due - time.monotonic())) or stopping():
                return True
            if not available():
                break
            try:
                self._commit_storage(lambda: runner.catchup_tick(available))
            except BackgroundCommitRefused:
                break
            following = runner.catchup_at
            if following is not None and following <= due:  # 未获提交门或临时中断，不在原地空转。
                break
            due = following
        return event.wait(max(0.0, end - time.monotonic()))

    def _commit_storage(self, operation):
        try:
            self._commit_base_maintenance(operation, watermark="storage_activation")
        except BackgroundCommitRefused:
            raise
        except Exception:
            # 提示若未能入账，原预约仍在；不重放已经提交的留存。
            logging.getLogger(__name__).warning("STORAGE_ACTIVATION_CURSOR_UNAVAILABLE")

    def _notify_projection(self, report, owner_home):
        # 原留存通道已退出。身份来自本次作用域，绝不拿回执中的路径或飞书短名寻户。
        opened = getattr(report, "projection_opened", False) is True
        store = getattr(report, "projection_store", None)
        if (not opened and store is None) or report.target != str(owner_home):
            return
        runner = getattr(self, "_storage_pass", None)
        if runner is None or not owner_home.is_relative_to(runner.home / "owners"):
            return
        owner = owner_home.relative_to(runner.home / "owners").as_posix()
        # An index can advance without pins. Only a separate genuine publication goes to K2a's booked recheck.
        update = store is not None and (bool(store) or runner.has_projection(owner))
        if opened or update:
            def deliver():
                if update:
                    runner.note_projection(owner, store)
                if opened:
                    runner.notify_projection(owner)
            self._commit_storage(deliver)

    def _tick_maintenance(self, *, now: float | None = None) -> dict[str, int]:
        self._tick_storage()
        self._refresh_base_deadline = True
        started = time.monotonic()
        current = float(now if now is not None else time.time())
        last = self._last_maintenance_audit
        before_audit = last is not None and last <= current < last + self.interval
        if (self._scheduler_history_needs_wake() and started < self._next_scheduler_history_owner_scan
                and not self._maintenance_pages_left and not self._maintenance_rechecks
                and (last is None or before_audit)):
            self._refresh_base_deadline = self._scheduler_history_base_catchup
            self._resume_scheduler_history()
            return _maintenance_summary([], 0)
        self._next_scheduler_history_owner_scan = started + getattr(self, "interval", 0)
        if not getattr(self, "_cold_settled_done", True):
            self._advance_cold_settled_sweep()
        hints = getattr(self, "_wake_hints", None)
        indexed = getattr(hints, "index", None) is not None
        startup = _startup_grace_active(self)
        audit = not before_audit or (not indexed and not self._maintenance_pages_left and not self._maintenance_rechecks)
        base_due = self._base_yield or ("local", "main", "main") in self._maintenance_rechecks
        if indexed and not startup:
            try:
                base_due = self._note_due_owners(hints, current) or base_due
            except Exception:
                hints._hint_failures += 1
                audit = base_due = True
        self._base_settled = indexed and audit and not base_due and hints.base_untouched(current)
        base_due = base_due or audit
        self._refresh_base_deadline = base_due and not self._base_settled
        if audit:
            self._commit_base_maintenance(
                lambda: _cleanup_loaded_runtime_safety(self._base_agent), watermark="runtime_safety",
            )
        if base_due:
            self._advance_base_scheduler_history()
        if startup:
            return _maintenance_summary([], 0)
        from ..agent.local_storage.fts_upgrade import (
            FTS_UPGRADE_INTERVAL_SECONDS,
            fts_upgrade_tick_scope,
        )
        started = time.monotonic()
        deadline = started + _OWNER_MAINTENANCE_TICK_BUDGET_SECONDS
        # 单个 owner 的提示只推进到期工作，不借机把全局清理、基础 owner 和冷发现再跑一遍。
        if audit:
            self._maintenance_pages_left = 0
            self._advance_global_index_compaction(current)
        discover = audit or self._discovery_debt or self._maintenance_pages_left
        if not (base_due or discover or self._priority):
            return _maintenance_summary([], 0)
        self._fts_hint_not_before = None
        with fts_upgrade_tick_scope(deadline=deadline) as fts_budget:
            try:
                reports = []
                yield_base = self._base_yield and bool(self._priority or self._discovery_debt)
                self._base_yield = False
                if base_due and not yield_base and time.monotonic() < deadline:
                    self._maintain_base_owner_isolated(current, reports, deadline)
                limit = _positive_int_config(
                    self._base_agent,
                    "owner_agent_pool_max_agents",
                    default=_OWNER_POOL_DEFAULT_COUNT,
                )
                priority_deadline = started + _OWNER_MAINTENANCE_TICK_BUDGET_SECONDS / 2
                visited, scanned = set(), 0
                discovery_first = self._discovery_debt and self._discovery_turn
                # 无预算的base拍不能消耗非base轮次；有机会时新/旧债交替，双方不互相饿死。
                if time.monotonic() < deadline:
                    self._discovery_turn = not discovery_first
                if discovery_first:
                    scanned = self._discover_maintenance_owners(current, reports, visited, deadline, limit)
                for key, identity in list(self._priority.items()):
                    if key in visited:
                        continue
                    if time.monotonic() >= priority_deadline:
                        break
                    self._run_scoped_owner(identity, current, reports)
                    visited.add(key)
                if discover and not discovery_first:
                    scanned = self._discover_maintenance_owners(current, reports, visited, deadline, limit)
                if yield_base and time.monotonic() < deadline:
                    self._maintain_base_owner_isolated(current, reports, deadline)
                if audit:
                    self._last_maintenance_audit = current
                summary = _maintenance_summary(reports, scanned)
                if summary["ran"] or summary["failed"]:
                    print(
                        "[gateway-owner-maintenance] "
                        + hot_json.dumps(summary, ensure_ascii=False, sort_keys=True),
                        flush=True,
                    )
                _print_maintenance_refusals(reports)
                return summary
            finally:
                try:
                    exhausted = fts_budget.exhausted()
                except Exception:
                    # 只隔离hint采样，不能掩盖维护业务体的原异常；保守保留原节流。
                    exhausted = True
                if exhausted:
                    self._fts_hint_not_before = current + max(self.interval, FTS_UPGRADE_INTERVAL_SECONDS)

    # LLM: 共享 global_index 的物理压缩是宿主级唯一通道（选举、游标与预算见 run_global_index_compaction_slice），每拍只推进一页：
    #   在本拍任何 owner 的 maintenance.json 锁之外、不受 local/main 的 retention.json 到期约束，走与基础维护同一后台提交门。
    #   提交门拒绝（重启/交接中）照原样上抛给 tick，其它失败只打印，不影响本拍 owner 维护；页出错（该文件已退避）打印回执错误。
    # 函数用途: 推进一页宿主级共享索引压缩。
    def _advance_global_index_compaction(self, current: float) -> None:
        home = getattr(self, "_base_home", None)
        if not isinstance(getattr(home, "global_index_dir", None), Path):
            return
        from ..agent.user_space.home_index_compact import run_global_index_compaction_slice

        try:
            receipt = self._commit_base_maintenance(
                lambda: run_global_index_compaction_slice(
                    home, now=current, config=getattr(self._base_agent, "config", None), memory_backups=True),
                watermark="global_index_compaction",
            )
        except BackgroundCommitRefused:
            raise
        except Exception as exc:
            _print_gateway_loop_error("gateway_owner_maintenance.global_index_compaction", "owner-maintenance", exc)
            return
        if receipt.get("errors"):
            try:
                print("[gateway-global-index-compaction] " + hot_json.dumps(
                    {"errors": receipt["errors"], "deferred_reason": receipt.get("deferred_reason", "")},
                    ensure_ascii=False, sort_keys=True), flush=True)
            except Exception as print_exc:
                loop_health.note_print_failure("gateway_owner_maintenance.global_index_compaction", print_exc)

    # LLM: base owner 失败与 _run_scoped_owner 同口径：提交门拒绝照原样上抛，其它异常只打印，同拍 scoped owner 照常维护。
    # 函数用途: 隔离 local/main 维护异常，不让它中断其它 owner 的维护。
    def _maintain_base_owner_isolated(self, current, reports, deadline):
        try:
            self._maintain_base_owner(current, reports, deadline)
        except BackgroundCommitRefused:
            raise
        except Exception as exc:
            label = getattr(getattr(self, "_base_home", None), "owner_id", None) or "local/main"
            _print_gateway_loop_error("gateway_owner_maintenance.owner", label, exc)

    def _maintain_base_owner(self, current, reports, deadline):
        """原base入口共享一次机会，retention与idle两阶段轮转，均不在期限后新开。"""
        stages = ('idle', 'retention') if self._base_idle_first else ('retention', 'idle')
        if self._base_settled:
            stages = ('idle',)
            reports.append(OwnerMaintenanceResult(False, 'not_due'))
        try:
            for offset, stage in enumerate(stages):
                if offset and time.monotonic() >= deadline:
                    break
                # 只轮转下次机会，不宣称本阶段完成；失败的canonical due责任仍保留。
                self._base_idle_first = stage == 'retention'
                if stage == 'retention':
                    from ..agent.user_space.owner_maintenance import invoke_owner_maintenance

                    def maintain():
                        report = invoke_owner_maintenance(run_owner_retention_if_due, self._base_home,
                            now=current, config=getattr(self._base_agent, "config", None))
                        self._maintain_egress_audit(report, deadline)
                        return report

                    key = ("local", "main", "main")
                    self._maintenance_rechecks.discard(key)
                    report = self._commit_base_maintenance(maintain, watermark="retention")
                    reports.append(report)
                    self._notify_projection(report, self._base_home.owner_home_dir)
                    if getattr(report, "status", None) == "not_due" and self._recheck_due(
                            self._base_home.owner_home_dir, current, retention_only=True):
                        self._maintenance_rechecks.add(key)
                else:
                    from ..agent.gateway_parts.compact_operations import (
                        idle_compact_maintenance_tick,
                    )

                    idle_cursor = getattr(self, "_idle_compact_cursor", None)
                    if not isinstance(idle_cursor, dict):
                        idle_cursor = self._idle_compact_cursor = {}
                    self._commit_base_maintenance(
                        lambda: idle_compact_maintenance_tick(self._base_agent, cursor=idle_cursor, now=current),
                        watermark="idle_compact",
                    )
        finally:
            try:
                exhausted = time.monotonic() >= deadline
            except Exception:
                # 额外观察失败不能覆盖业务首因；无法确认剩余额度时保守留债。
                exhausted = True
            self._base_yield = exhausted
            if exhausted:
                self._discovery_debt = True

    def _maintain_egress_audit(self, report: OwnerMaintenanceResult, deadline: float) -> None:
        """基主正常维护只触发一片宿主审计物理维护。保留裁决不授予共享账删行权限。"""
        if (not report.ran or report.carried or report.epoch <= 0 or report.status != "success"
                or report.apply_outcome != "applied" or getattr(report.retention, "legal_hold", None) is not False
                or time.monotonic() >= deadline):
            return
        home = self._base_home
        root = getattr(home, "root", None)
        if (not isinstance(root, Path) or not root.is_absolute()
                or home.owner_home_dir != root / "owners" / "local" / "main"):
            return

        from ..agent.attempt.egress_audit import EgressAuditStore, EgressAuditUnavailable

        try:
            EgressAuditStore(root).maintenance_step(owner_id="local/main")
        except EgressAuditUnavailable as exc:
            _print_gateway_loop_error("gateway_owner_maintenance.egress_audit", "owner-maintenance", exc)

    def _discover_maintenance_owners(self, current, reports, visited, deadline, limit):
        """发现不因超时停摆；无法服务或入FIFO的首项钉住原身份游标，下拍先偿还。"""
        scanned, pages = 0, 0
        # 有索引只给首轮补登期限，之后每次审计一页。索引不可用时按原总页数上限分片兜底，
        # 不因让出工位而让后页多等一个周期，也不在一拍内遍历整棵目录。
        indexed = getattr(getattr(self, "_wake_hints", None), "index", None) is not None
        budget = self._maintenance_pages_left or _OWNER_MAINTENANCE_MAX_PAGES_COUNT
        self._maintenance_pages_left = 0
        seed_pages = max(1, _OWNER_MAINTENANCE_PRIORITY_OWNERS_COUNT // _OWNER_MAINTENANCE_PAGE_OWNERS_COUNT)
        paced = indexed and self._discovery_seeded
        max_pages = 1 if paced else min(budget, seed_pages if indexed else 2 * seed_pages)
        while pages < max_pages and (pages == 0 or time.monotonic() < deadline):
            page = discover_owner_home_page(self._base_home.owners_dir,
                limit=min(limit, _OWNER_MAINTENANCE_PAGE_OWNERS_COUNT), after_cursor=self._cursor)
            pages += 1
            scanned += page.scanned
            accounted_cursor = self._cursor
            for target in page.targets:
                key = (target.identity.provider, target.identity.owner_kind, target.identity.owner_id)
                if key not in visited:
                    if time.monotonic() >= deadline:
                        if key not in self._priority:
                            if len(self._priority) >= _OWNER_MAINTENANCE_PRIORITY_OWNERS_COUNT:
                                # 不另留owner列表，也不让发现游标跨过未入债的owner。
                                self._cursor = accounted_cursor
                                self._discovery_debt = True
                                return scanned
                            self._priority[key] = target.identity
                    else:
                        self._cursor = accounted_cursor
                        if key not in self._priority and self._audit_settled(key, target, current):
                            self._advance_settled_owner(target.identity, key, reports)
                        else:
                            self._run_scoped_owner(target.identity, current, reports)
                        visited.add(key)
                accounted_cursor = key
            self._cursor = page.next_cursor
            self._discovery_debt = False
            if page.next_cursor is None:
                self._discovery_seeded = True
                break
        if not paced and self._cursor is not None and pages == max_pages:
            self._maintenance_pages_left = budget - pages
        return scanned

    # LLM: 每拍只看三处头部：活动索引里维护期限已到的owner（一次有界查询）、本进程FTS待升级提示、本进程刚追加调度历史的owner；
    #   都进原有界优先FIFO，满了的历史提示放回下拍。不逐owner读行，不扫磁盘。
    # 函数用途: 把已到期或刚有变化的owner登记进本拍优先维护队列。
    def _note_due_owners(self, hints, now) -> bool:
        from ..agent.local_storage.fts_upgrade import active_hint_homes
        from ..agent.scheduler.history_index import note_history_change, take_history_changes

        base = ("local", "main", "main")
        cap = _OWNER_MAINTENANCE_PRIORITY_OWNERS_COUNT
        # 同时到期的队列可能超过一页，独立查看 base 的单个已布防时刻，不让它排在页尾。
        armed = getattr(hints, "_armed", {}).get((base, "maintenance"))
        base_due = armed is not None and armed <= now
        for key in hints.index.due_owners("maintenance", now=now, limit=cap):
            if key == base:
                base_due = True
            elif key in self._priority or len(self._priority) < cap:
                self._priority[key] = OwnerIdentity(*key)
        owners_dir = Path(os.path.realpath(self._base_home.owners_dir))
        changed = take_history_changes()
        for home, history in [*((home, False) for home in active_hint_homes(now)), *((home, True) for home in changed)]:
            try:
                identity = owner_identity_from_owner_id(Path(home).relative_to(owners_dir).as_posix())
            except (ValueError, KeyError, IndexError):
                continue
            key = (identity.provider, identity.owner_kind, identity.owner_id)
            if key == base:
                base_due = True
                continue
            if key in self._priority or len(self._priority) < cap:
                self._priority[key] = identity
            elif history:
                note_history_change(Path(home, "data", "scheduler", "history.jsonl"))
        return base_due

    @staticmethod
    def _recheck_due(owner_home, current, *, retention_only=False):
        try:
            # base 没有 scoped 前置探测；FTS 片预算用尽也会返回 not_due，不能把原索引欠账误当新通知。
            if retention_only:
                at = owner_retention_maintenance_at(owner_home, now=current)
                return at is not None and at <= current
            return owner_maintenance_due(owner_home, now=current) is True
        except Exception:
            # 额外分类失败不能抹掉已完成的维护回执；沿原定期发现重试。
            return False

    def _audit_settled(self, key, target, current) -> bool:
        hints = getattr(self, "_wake_hints", None)
        return hints is not None and hints.maintenance_settled(key, target.home_dir, current)

    # LLM: 只给轮到谁看谁的抽查用；到期的、有提示的都在优先队列里走原入口。期限照旧布防着，不重算。
    # 函数用途: 维护没到期、文件没动过的 owner 只推进调度历史，和原入口算出没到期时做的事一样。
    def _advance_settled_owner(self, identity, key, reports) -> None:
        reports.append(OwnerMaintenanceResult(False, 'not_due'))
        try:
            self._advance_scoped_scheduler_history(identity, key)
        except BackgroundCommitRefused:
            raise
        except Exception as exc:
            _print_gateway_loop_error("gateway_owner_maintenance.owner", "/".join(key), exc)

    # LLM: 仅解析该 owner 的目录并调用原维护入口；单 owner 异常隔离，成功后只将仍到期者放入有界 FIFO。
    # 函数用途: 维护一个 scoped owner 并登记下拍需要优先续作的对象。
    def _run_scoped_owner(self, identity, current, reports) -> None:
        key = (identity.provider, identity.owner_kind, identity.owner_id)
        self._maintenance_rechecks.discard(key)
        try:
            from ..agent.user_space.managed_owner_generation import require_managed_owner_generation

            location = resolve_owner_home_location(self._base_home.root, identity)
            require_managed_owner_generation("request_admission")
            try:
                # 优先队列直接进正式入口。入口仍现查是否到期，结束后再核对新提交的续作。
                due = key in self._priority or owner_maintenance_due(location.owner_home_dir, now=current)
            except Exception:
                due = None  # 优化探测未知时仍走原正式入口，不将源错误当not_due。
            if due is False:
                self._priority.pop(key, None)
                reports.append(OwnerMaintenanceResult(False, 'not_due'))
                owner_home = location.owner_home_dir
            else:
                def maintain():
                    self._priority.pop(key, None)
                    owner = resolve_owner_home(self._base_home.root, identity)
                    scoped_home = home_paths_with_owner(self._base_home, owner)
                    from ..agent.user_space.owner_maintenance import invoke_owner_maintenance

                    config = getattr(self._base_agent, "config", None)
                    if getattr(self._base_agent, "runtime_path_resolution", None):
                        from ..agent.gateway_parts.request_worker import (
                            _config_without_runtime_paths,
                        )

                        # 宿主解析出的会话目录只属于宿主，作用域维护从本户目录发现会话。
                        config = _config_without_runtime_paths(self._base_agent)
                    report = invoke_owner_maintenance(run_owner_retention_if_due, scoped_home, now=current, config=config)
                    return report, scoped_home.owner_home_dir

                report, owner_home = _commit_gateway_background(
                    getattr(self, "_shutdown_control", None), maintain, owner=identity.owner_id, watermark="retention",
                )
                reports.append(report)
                self._notify_projection(report, owner_home)
            self._advance_scoped_scheduler_history(identity, key)
        except BackgroundCommitRefused:
            raise
        except Exception as exc:
            self._priority.pop(key, None)
            label = "/".join(key)
            _print_gateway_loop_error("gateway_owner_maintenance.owner", label, exc)
            return
        hints = getattr(self, "_wake_hints", None)
        # 前置探测只能省本次执行，不能用作执行后的事实。优先复用发布时的新读；没有结论就独立复核。
        next_due = None
        if hints is not None:
            from ..agent.local_storage.fts_upgrade import (
                FTS_UPGRADE_INTERVAL_SECONDS,
                current_tick_budget,
            )
            budget = current_tick_budget()
            not_before = current + max(self.interval, FTS_UPGRADE_INTERVAL_SECONDS) if budget is not None and budget.exhausted() else None
            try:
                next_due = hints.note_maintenance(key, owner_home, not_before=not_before)
            except Exception:
                hints._hint_failures += 1
        if type(next_due) is not bool:
            next_due = self._recheck_due(owner_home, current)
        if next_due and len(self._priority) < _OWNER_MAINTENANCE_PRIORITY_OWNERS_COUNT:
            self._priority[key] = identity
            if reports[-1].status == "not_due":
                self._maintenance_rechecks.add(key)

    def _advance_scheduler_history(self, home, *, publish_status=False) -> bool:
        from ..agent.assets.asset_candidates import refresh_owner_asset_candidates
        from ..agent.assets.description_backfill_pass import run_owner_description_backfill
        from ..agent.user_space.owner_maintenance import (
            advance_scheduler_history_slice,
            refresh_owner_asset_usage,
        )

        observations = self._scheduler_history_observed
        key = home.owner_home_dir
        previous = observations.pop(key, None)
        progress = advance_scheduler_history_slice(
            home, previous=previous, log_interval_seconds=self.interval,
        )
        observations[key] = progress
        # 完整性回执最多覆盖一轮有界发现；64 个优先工位轮转时不冲掉上一页。续作队列和每拍工作量不变。
        if len(observations) > _OWNER_MAINTENANCE_PAGE_OWNERS_COUNT * _OWNER_MAINTENANCE_MAX_PAGES_COUNT:
            observations.popitem(last=False)
        if publish_status:
            loop_health.note_scheduler_history_index(progress.status)
        hints = getattr(self, "_wake_hints", None)
        if hints is not None and progress.checkpoint.complete and (
            progress.progressed or previous is not None and previous.history_pending
        ):
            hints.events["scheduler_due"].set()
        if progress.checkpoint.complete and not _startup_grace_active(self):
            # 使用账高频刷新：base 与有调度历史的 scoped owner 每个维护拍都经过这里，历史投影刚确认完整；启动保护期内不跑。
            #   按 owner 戳到期才真跑（默认 15 分钟、单次 5 s 预算），在同一后台提交门内、任何调度锁之外，故障内部隔离。
            usage = refresh_owner_asset_usage(getattr(self, "_base_agent", None), home)
            if isinstance(usage, dict) and (usage.get("changed") or usage.get("partial")):
                # 历史已变但刷新间隔未到，或本片没跑完：保留提示，下一拍只再看这个owner，不等兜底轮。
                from ..agent.scheduler.history_index import note_history_change

                note_history_change(home.owner_scheduler_history_jsonl)
            # 固化候选与修复任务（S5）：紧跟使用账刷新、同一间隔与到期戳语义，不调用模型，故障内部隔离。
            refresh_owner_asset_candidates(getattr(self, "_base_agent", None), home)
            run_owner_description_backfill(getattr(self, "_base_agent", None), home)
        return progress.progressed and progress.checkpoint.needs_catch_up(STORAGE_LANE_SLICE_BYTES)

    def _advance_base_scheduler_history(self) -> None:
        home = getattr(self, "_base_home", None)
        if getattr(home, "owner_scheduler_history_jsonl", None) is not None:
            self._scheduler_history_base_catchup = self._commit_base_maintenance(
                lambda: self._advance_scheduler_history(home, publish_status=True),
                watermark="scheduler_history_index",
            )

    def _advance_scoped_scheduler_history(self, identity, key) -> None:
        from ..agent.scheduler.history_archive import _SOURCE_PARTS

        location = resolve_owner_home_location(self._base_home.root, identity)
        # 无历史源的 owner 只需轻定位；有源时仍经原完整路径与提交门推进。
        if not location.owner_home_dir.joinpath(*_SOURCE_PARTS).is_file():
            self._scheduler_history_scoped.pop(key, None)
            return
        owner = resolve_owner_home(self._base_home.root, identity)
        if not owner.scheduler_history_jsonl.is_file():
            self._scheduler_history_scoped.pop(key, None)
            return
        scoped_home = home_paths_with_owner(self._base_home, owner)

        def advance():
            # 历史续片也会刷新资产用量，不受 retention 到期与否控制。
            with owner_maintenance_target(scoped_home.owner_home_dir) as current_owner:
                return current_owner and self._advance_scheduler_history(scoped_home)

        catching_up = _commit_gateway_background(
            getattr(self, "_shutdown_control", None), advance,
            owner=identity.owner_id, watermark="scheduler_history_index",
        )
        # 每个续片机会轮到队尾，已登记的大欠账不会被刚发现的 owner 挤掉。
        self._scheduler_history_scoped.pop(key, None)
        if catching_up and len(self._scheduler_history_scoped) < _OWNER_MAINTENANCE_PRIORITY_OWNERS_COUNT:
            self._scheduler_history_scoped[key] = identity

    def _resume_scheduler_history(self) -> None:
        """快续片只遍历已登记的积压，普通维护仍沿原扫描节奏。"""
        if self._scheduler_history_base_catchup:
            self._advance_base_scheduler_history()
        if self._scheduler_history_scoped:
            key, identity = next(iter(self._scheduler_history_scoped.items()))
            try:
                self._advance_scoped_scheduler_history(identity, key)
            except BackgroundCommitRefused:
                raise
            except Exception as exc:
                self._scheduler_history_scoped.pop(key, None)
                _print_gateway_loop_error("gateway_owner_maintenance.scheduler_history_index", "/".join(key), exc)

    def _scheduler_history_needs_wake(self) -> bool:
        return bool(getattr(self, "_scheduler_history_base_catchup", False)
                    or getattr(self, "_scheduler_history_scoped", {}))

    def _scheduler_history_wait(self) -> float:
        return (min(self.interval, STORAGE_LANE_SLICE_MS / 1000)
                if self._maintenance_pages_left or self._maintenance_rechecks or self._scheduler_history_needs_wake()
                else self.interval)

    def _publish_scheduler_history_continuation(self, hints) -> None:
        # 提示会重置相对等待，绝对审计时间不能被临近到期的单户通知顺延。
        audit = self._last_maintenance_audit
        if audit is not None and self._published_maintenance_audit != audit:
            hints.timer.schedule(("maintenance-audit", "maintenance"), audit + self.interval)
            self._published_maintenance_audit = audit
        if self._scheduler_history_needs_wake():
            pause = max(STORAGE_LANE_SLICE_MS / 1000, hints._continuation_pause or 0)
            hints.timer.schedule(("scheduler-history", "maintenance"), time.time() + pause)
        if self._maintenance_pages_left or self._maintenance_rechecks:
            # 首轮和刚读到的新工作只让出一个分片，不借重型清理的限速延后它们。
            hints.timer.schedule(("maintenance-seed", "maintenance"), time.time() + STORAGE_LANE_SLICE_MS / 1000)


# LLM: 摘要只打印、不落盘，没有持久化读取方。failed 只算整次被拒（apply_outcome=refused，即 retention 用
#   _POLICY_LEVEL_ERROR_CODES 判定的整份拒绝）和执行期动作失败；「执行了、只有路径级隔离错误」只进 isolated；
#   持久化的 status 不受影响。从 _GatewayOwnerMaintenanceController.tick 抽出只为控制函数长度，语义不变。
#   按 epoch 计数：续扫片（carried）只沿用上一 epoch 的结论，不再计入 failed/refused/isolated，另记 carried 与
#   carried_refused；两键只在有续扫片时出现，无续扫时输出与旧摘要逐字相同。
# 函数用途: 把一拍里各 owner 的维护结果汇总成扫描数、跑了几个、失败、被拒、隔离五个计数。
def _only_retention_policy_missing(report: OwnerMaintenanceResult) -> bool:
    reasons = getattr(report, "reasons", ())
    return (getattr(report, "status", "") == "policy_missing"
            and all(reason.partition("@")[0] == "MEMORY_RETENTION_POLICY_MISSING" for reason in reasons))


def _maintenance_summary(reports: list[OwnerMaintenanceResult], scanned: int) -> dict[str, int]:
    fresh = list(_fresh_maintenance_decisions(reports))
    carried = [report for report in reports if getattr(report, "carried", False)]
    summary = {
        "scanned": scanned,
        "ran": sum(report.ran for report in reports),
        "failed": sum(
            (report.apply_outcome == "refused" and not _only_retention_policy_missing(report))
            or report.failed_action_count > 0
            for report in fresh
        ),
        "refused": sum(report.apply_outcome == "refused" for report in fresh),
        "isolated": sum(
            report.apply_outcome == "applied" and report.isolated_error_count > 0
            for report in fresh
        ),
    }
    missing = sum(getattr(report, "status", "") == "policy_missing" for report in fresh)
    if missing:
        summary["policy_missing"] = missing
    if carried:
        summary["carried"] = len(carried)
        summary["carried_refused"] = sum(report.apply_outcome == "refused" for report in carried)
    return summary


# LLM: 只打印本轮新判定的整份拒绝（carried 已在原 epoch 打过）；每条带 epoch、目标 owner 目录与结构化原因（错误码@路径），
#   不含文件正文；打印失败只交 loop_health 记账，不改变维护结果。
# 函数用途: 让每次保留整份拒绝都在 Gateway 日志里留下 epoch、原因和目标。
def _fresh_maintenance_decisions(reports):
    seen = set()
    for report in reports:
        if getattr(report, "carried", False):
            continue
        epoch, target = getattr(report, "epoch", 0), getattr(report, "target", "")
        if epoch > 0 and target:
            key = (target, epoch)
            if key in seen:
                continue
            seen.add(key)
        yield report


def _print_maintenance_refusals(reports: list[OwnerMaintenanceResult]) -> None:
    for report in _fresh_maintenance_decisions(reports):
        if report.apply_outcome != "refused":
            continue
        try:
            print(
                ("[gateway-owner-maintenance-policy-missing] " if _only_retention_policy_missing(report)
                 else "[gateway-owner-maintenance-refused] ")
                + hot_json.dumps(
                    {"epoch": getattr(report, "epoch", 0), "target": getattr(report, "target", ""),
                     "reasons": list(getattr(report, "reasons", ()))},
                    ensure_ascii=False, sort_keys=True,
                ),
                flush=True,
            )
        except Exception as print_exc:
            loop_health.note_print_failure("gateway_owner_maintenance.refused", print_exc)


# LLM: 原 SQLite due 索引优先；legacy 全盘修复延到启动保护后，不建立第二调度权威。
# 类用途: 立即唤醒已到期 owner，并在空闲阶段补旧索引。
class _GatewaySchedulerDueController:
    """Wake due scoped owners from one indexed projection, then revalidate locally.

    通道运行时 keeps cron jobs in one SQLite store and arms from the earliest
    ``nextRunAt``.  My-agent keeps each owner's JSON ledger as authority, so
    this controller adapts that pattern with a shared SQLite due-owner index.
    It never executes a job or reads another owner's prompt.
    """

    # LLM: 索引唤醒立即运行；只有legacy全盘修复受保护期约束，缺字段容量沿AgentConfig默认。
    # 函数用途: 绑定原调度索引、启动时钟和修复完成标志。
    def __init__(self, context: GatewayRunContext) -> None:
        self._startup_started_at = time.monotonic()
        self._legacy_repair_done = False
        self._legacy_repair_retry_at = 0.0
        self._projection_repair_at = 0.0
        self._wall_clock = WallClockWatch()
        self._base_agent = _gateway_agent_from_context(context)
        self._registry = shared_active_owner_registry(getattr(context, "agent", None))
        repository = getattr(self._base_agent, "scheduler_repository", None)
        due_index = getattr(repository, "due_index", None)
        self._due_index = due_index or SchedulerDueIndex(
            self._base_agent.home_paths.global_index_dir / "scheduler_due.sqlite3"
        )
        self.interval = _background_main_poll_interval()
        pool_limit = _positive_int_config(
            self._base_agent,
            "owner_agent_pool_max_agents",
            default=_OWNER_POOL_DEFAULT_COUNT,
        )
        self._claim_limit = max(1, min(pool_limit, _background_owner_workers(self._base_agent)))
        self._lease_seconds = max(30.0, self.interval * 6)
        from ..agent.scheduler.schedule import scheduler_slow_seconds

        self._slow_seconds = scheduler_slow_seconds(self._base_agent.config)

    # LLM: 未索引旧表修复不得挡在已索引任务的首次 tick 前。
    # 函数用途: 立即运行到期唤醒循环，重型修复交由后续 tick。
    def run(self, stop_event: threading.Event) -> None:
        self._projection_worker = DurableDaemonThreadPoolExecutor(
            max_workers=1, thread_name_prefix="scheduler-due-projection-repair",
        )
        try:
            _run_hinted_controller(
                self, stop_event,
                _LoopSite("scheduler-due", "gateway_scheduler_due.tick", "scheduler-due", self.interval),
            )
        finally:
            self._projection_worker.shutdown(wait=False, cancel_futures=True)

    # LLM: 失败不标完成，下一拍仍可重试；保护期不阻塞原 due 索引消费。
    # 函数用途: 保护期后补一次旧调度表索引。
    def _repair_legacy_once(self) -> None:
        if (self._legacy_repair_done or _startup_grace_active(self)
                or time.monotonic() < self._legacy_repair_retry_at):
            return
        try:
            repaired = self._due_index.repair_legacy_owner_ledgers(
                self._base_agent.home_paths.owners_dir
            )
            self._legacy_repair_done = repaired.get("completed") is True
            if repaired.get("indexed"):
                self._projection_repair_at = 0.0
            if int(repaired.get("scanned") or 0) or int(repaired.get("errors") or 0):
                print(
                    "[gateway-scheduler-due] legacy repair "
                    + hot_json.dumps(repaired, ensure_ascii=False, sort_keys=True),
                    flush=True,
                )
        except Exception as exc:
            _print_gateway_loop_error("gateway_scheduler_due.repair", "scheduler-due", exc)
        finally:
            if not self._legacy_repair_done:
                self._legacy_repair_retry_at = time.monotonic() + BACKGROUND_MAIN_ERROR_BACKOFF_SECONDS

    def _repair_projection_page(self, now: float, claimed) -> None:
        worker = getattr(self, "_projection_worker", None)
        if worker is None:
            return
        if any(row.recheck_projection for row in claimed):
            self._projection_repair_at = now
        future = getattr(self, "_projection_future", None)
        if future is None:
            pending = self._projection_repair_at
            if pending is None or pending > now:
                return
            future = self._projection_future = worker.submit(
                self._due_index.repair_due_projection_page, self._base_agent.home_paths.owners_dir.parent,
                now=now, limit=self._claim_limit, retry_delay=self._lease_seconds,
                slice_seconds=STORAGE_LANE_SLICE_MS / 1000.0,
            )
            self._projection_repair_at = None
            event = getattr(self, "_wake_event", None)
            if event is not None:
                def wake_for_remaining(completed):
                    if not completed.cancelled() and (completed.exception() is not None or completed.result() is not None):
                        event.set()

                future.add_done_callback(wake_for_remaining)
            return
        if not future.done():
            return
        self._projection_future = None
        try:
            pending = job_result(future)
        except Exception as exc:
            from ..agent.io.projection_read_error import ProjectionReadUnavailableError
            from ..agent.scheduler.due_index import SchedulerDueIndexError
            from ..agent.scheduler.repository import (
                _sqlite_lock_contended,
                projection_read_transient,
            )

            cause = exc.__cause__ if isinstance(exc, SchedulerDueIndexError) else exc
            if (projection_read_transient(cause) or isinstance(cause, BlockingIOError)
                    or isinstance(cause, sqlite3.Error) and _sqlite_lock_contended(cause)):
                reason = cause.reason if isinstance(cause, ProjectionReadUnavailableError) else "index_busy"
                logging.getLogger(__name__).warning(
                    "GATEWAY_SCHEDULER_DUE_REPAIR_DEFERRED error_type=%s reason=%s cursor_preserved=true "
                    "next_action=recheck_due_projection", type(cause).__name__, reason,
                )
            else:
                _print_gateway_loop_error("gateway_scheduler_due.projection_repair", "scheduler-due", exc)
            pending = now + self._lease_seconds
        # 工位读完最后一页后可能又有重复领取，不能用旧页的空结果抹掉新请求。
        if self._projection_repair_at is None and pending is not None:
            self._projection_repair_at = max(now + self.interval, pending)
        hints = getattr(self, "_wake_hints", None)
        if hints is not None:
            hints.timer.schedule(("scheduler-projection-repair", "scheduler_due"), self._projection_repair_at)

    # LLM: 等这一批人全部登记好才叫，被叫醒的那一拍一次就能取齐。
    # 函数用途: 有人的日程到点了，叫主循环马上来规划。
    def _call_the_planner(self, rows) -> None:
        hints = getattr(self, "_wake_hints", None)  # absent: 提示设施没有建起来，主循环按自己的一秒节拍看
        if rows and hints is not None:
            hints.planner_bell.set()

    # LLM: 每行只查询同一身份键，不物化全表；主身份也须唤醒，但不进入 scoped 登记或宣告。
    # 函数用途: 先唤醒已索引 owner，再于保护期后补旧索引，不重复刷屏宣告。
    def tick(self, *, now: float | None = None) -> int:
        current = time.time() if now is None else now
        rows = self._due_index.claim_due_owners(
            now=now,
            limit=self._claim_limit,
            lease_seconds=self._lease_seconds,
            slow_seconds=self._slow_seconds,
            conservative_legacy=True,
            observe_claim=self._registry.claim_scheduler_due,
        )
        announced = 0
        for row in rows:
            if row.provider == "local" and row.owner_kind == "main":
                self._registry.note_main_activity()
                continue
            if row.owner_kind == "group":
                owner = OwnerIdentity.provider_group(row.provider, row.owner_id)
            else:
                owner = OwnerIdentity.provider_user(row.provider, row.owner_id)
            already_active = self._registry.contains(owner)
            self._registry.record(owner)
            if not already_active:
                announced += 1
        self._call_the_planner(rows)
        if announced:
            print(
                f"[gateway-scheduler-due] due owners announced: {announced}",
                flush=True,
            )
        if self._wall_clock.moved() < 0:
            # 墙钟被向后拨动，已排好的时点都落在将来。逐个账本按新时间重排，不能等旧时间再到一次。
            self._projection_repair_at = current
        self._repair_projection_page(current, rows)
        self._repair_legacy_once()
        return announced


# 本机主账号在孤儿收敛器名单里的键。
_BASE_OWNER_KEY = ("local", "main", "main")


# LLM: 独立于对话回合的死 runner 孤儿收敛器；复用共享 owner 登记表与独立 scoped-agent 池，巡检节流与完成水位变化联动须与 test_gateway_orphan_reconciler.py 保持一致。
# 类用途: 在网关后台周期性扫描并回收失联的子代理与任务运行态，不阻塞主模型执行。
class _GatewayOrphanReconciler:
    """Reconcile dead runners without waiting for an LLM conversation turn.

    The owner registry is shared with request/background paths, while this
    reconciler has its own scoped-agent pool.  That keeps model execution and
    controller liveness independent; persistence locks remain the authority for
    concurrent state changes.
    """

    def __init__(self, context: GatewayRunContext) -> None:
        self._base_agent = _gateway_agent_from_context(context)
        self._registry = shared_active_owner_registry(getattr(context, "agent", None))
        self._owner_pool: object | None = None
        self._managed_owner_pool: object | None = None
        self._discovery_cursor: OwnerWakeCursor | None = None
        self.interval = max(
            0.0,
            _float_config(
                self._base_agent,
                "orphan_supervision_interval_seconds",
                default=60.0,
            ),
        )
        self._base_executor: DurableDaemonThreadPoolExecutor | None = None
        self._owner_executor: DurableDaemonThreadPoolExecutor | None = None
        self._owner_worker_limit = _background_owner_workers(self._base_agent)
        self._base_inflight: object | None = None
        self._owner_inflight: dict[tuple[str, str, str], object] = {}
        self._base_next_at = 0.0
        self._owner_next_at: dict[tuple[str, str, str], float] = {}
        # 每个还有未结登记的人：最近一次变动、上次看完的时刻，以及他在到期堆里唯一有效的那一条。
        self._quiet_since: dict[tuple[str, str, str], float] = {}
        self._looked_at: dict[tuple[str, str, str], float] = {}
        self._queued: dict[tuple[str, str, str], int] = {}
        self._next_discovery_at = 0.0
        self._owners_dir = getattr(getattr(self._base_agent, "home_paths", None), "owners_dir", None)
        # 规范根：符号链接/别名写进来的提示与持久标记都落到同一 owner 键。
        self._root = Path(os.path.realpath(self._owners_dir)).parent if self._owners_dir else None
        gw_paths = getattr(context, "paths", None)
        gw_root = getattr(gw_paths, "root", None) if gw_paths is not None else None
        if self._root is not None and gw_root is not None:
            register_gateway_root_for_home(self._root, gw_root)
        self._journal = (
            OrphanJournalReader(self._root, gateway_root=gw_root) if self._root is not None else None
        )
        self._journal_cursor = 0
        self._journal_seen: int | None = None
        self._journal_startup: int | None = None
        self._journal_retry_at = 0.0
        # 只为在册 owner 记最近见到的持久 seq；退役时按它 CAS 删行，表随在册集合有界。
        self._journal_seq: dict[tuple[str, str, str], int] = {}
        self._base_seq = 0
        # 已证实空闲、等着一起删的标记（编号 → 见过的 seq）；一个间隔至多删一批，其间又有变化的所有者先撤回。
        self._settled_marks: dict[str, int] = {}
        self._clear_marks_at = 0.0
        if self._root is not None:
            orphan_changes.follow(self._root)
        self._change_cursor = orphan_changes.cursor()
        self._bootstrap = True
        self._backfill = True
        self._cold_base = False
        self._base_pending = True
        self._watch_limit = max(orphan_changes.capacity, _positive_int_config(
            self._base_agent, "owner_agent_pool_max_agents", default=_OWNER_POOL_DEFAULT_COUNT))
        # 仅控制线程修改。一个身份至多占一个待办或在途槽，不用堆墓碑。
        self._watched: dict[OwnerWakeCursor, OwnerIdentity] = {}
        self._ready: list[tuple[float, int, OwnerWakeCursor, bool]] = []
        self._serial = 0
        self._changed_inflight: set[OwnerWakeCursor] = set()
        self._idle_until: OrderedDict[OwnerWakeCursor, float] = OrderedDict()
        self._settle_ready: deque[OwnerWakeCursor] = deque()
        # 结清队列与到期堆共用在途槽，续页独立推进。
        self._orphan_owners: OrderedDict[tuple[str, str, str], OwnerIdentity] = OrderedDict()
        self._orphan_settle_after: dict[tuple[str, str, str], str] = {}
        self._orphan_inflight: set[tuple[str, str, str]] = set()

    # LLM: 孤儿控制器使用有界可运行集合，不得把启动时发现的全部冷所有者预填进执行器私有无界队列。
    # 函数用途: 启动 base 与 owner 两条孤儿恢复车道，并在停止时非阻塞回收线程池。
    def run(self, stop_event: threading.Event) -> None:
        # Base/local and every scoped owner are independent controller lanes.
        # Building or scanning one owner may be slow; it must never postpone
        # dead-runner recovery for another owner.  Each lane remains
        # single-flight and all mutations still pass through the same
        # workspace lock, lifecycle gate and durable attempt fencing.
        self._base_executor = DurableDaemonThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="orphan-base",
            idle_timeout_seconds=max(60.0, self.interval),
        )
        self._owner_executor = DurableDaemonThreadPoolExecutor(
            max_workers=self._owner_worker_limit,
            thread_name_prefix="orphan-owner",
            idle_timeout_seconds=_OWNER_WORKER_IDLE_SECONDS,
        )
        poll_interval = min(1.0, max(0.1, self.interval / 10.0))
        try:
            # 常驻 tick 走统一节奏：出错记账、限流打印、等 max(poll_interval, 退避)。
            _run_loop_with_backoff(
                stop_event, self._async_tick,
                _LoopSite("orphan-reconcile", "gateway_orphan_reconcile.tick", "orphan-reconcile", poll_interval),
            )
        finally:
            self._shutdown_executors()

    def _async_tick(self, *, now: float | None = None) -> None:
        current = time.monotonic() if now is None else float(now)
        self._collect_finished_sweeps()
        self._accept_changes(current)
        self._clear_settled_marks(current)
        self._submit_base_sweep(current)
        self._submit_owner_sweeps(current)

    # LLM: Gateway后台维护；沿原owner实例、配额、停机与future生命周期，不建立第二任务账，联测维护拍。
    # 函数用途: 收割已经完成的owner扫描future，不重复提交同一工作。
    def _collect_finished_sweeps(self) -> None:
        # 扫描内已经发布、尚未消费的提示仍属在途代。先按原单飞规则登记续扫，
        # 不能先退役再把自己的提交误作新一代，下一秒反复唤醒自己。
        if (self._base_inflight is not None or self._owner_inflight) and self._change_cursor < orphan_changes.cursor():
            self._accept_changes(time.monotonic())
        future = self._base_inflight
        if future is not None and getattr(future, "done", lambda: True)():
            self._base_inflight = None
            report = self._consume_sweep_result(future, "base")
            # 冷却只由控制线程在收割时写：完成之后至少再隔一个 interval。
            self._base_next_at = max(self._base_next_at, self._look_again_at(_BASE_OWNER_KEY, report, self._base_pending))
            if not isinstance(report, dict) or report.get("orphan_idle") is not True:
                self._base_pending = True
            elif not self._base_pending and self._base_seq:
                self._settled_marks["local/main"] = self._base_seq
                self._base_seq = 0
        del future  # 异常回溯可留下收割帧；不在这里持有 Future。
        for key in list(self._owner_inflight):
            future = self._owner_inflight[key]
            if not getattr(future, "done", lambda: True)():
                del future
                continue
            self._owner_inflight.pop(key, None)
            report = self._consume_sweep_result(future, "/".join(key))
            del future
            if key in self._orphan_inflight:
                self._orphan_inflight.discard(key)
                self._retire_orphan_owner(key, report)
                if key in self._orphan_owners:
                    self._settle_ready.append(key)
            elif key in self._watched:
                self._owner_next_at[key] = max(self._owner_next_at.get(key, 0.0), self._look_again_at(
                    key, report, key in self._changed_inflight))
                self._finish_owner(key, report)

    # 函数用途: 排定下次何时再查一个人。有活在跑、刚有变化或没查清，照常隔一个 interval；只剩查不出新结果的旧登记时，
    #   离最近一次变动越久看得越稀，晚来的时间不超过已经等了的四分之一，最久一天一次。
    def _look_again_at(self, key, report, changed) -> float:
        from ..agent.common.cleanup_calendar import DAY_SECONDS

        now = self._looked_at[key] = time.monotonic()
        if changed or not isinstance(report, dict) or report.get("orphan_quiet") is not True:
            self._quiet_since.pop(key, None)
            return now + self.interval
        waited = now - self._quiet_since.setdefault(key, now)
        return now + max(self.interval, min(DAY_SECONDS, waited / 4))

    # 函数用途: 有新变化时不再等放稀的那一轮，回到上次看完后的正常间隔。
    def _soonest(self, key) -> float:
        self._quiet_since.pop(key, None)
        return self._looked_at[key] + self.interval if key in self._looked_at else 0.0

    def _finish_owner(self, key, report):
        changed = key in self._changed_inflight
        self._changed_inflight.discard(key)
        if (isinstance(report, dict) and report.get("orphan_settle_due")
                and key not in self._orphan_owners and len(self._orphan_owners) < self._watch_limit):
            self._orphan_owners[key] = self._watched[key]
            self._settle_ready.append(key)
        idle = isinstance(report, dict) and report.get("orphan_idle") is True
        if not idle and (not isinstance(report, dict) or report.get("state") == "owner_pool_unavailable"):
            # 失败车道不能证明空闲；只有 owner 目录已不存在时才出名单，免得删掉的 owner 永占一席。
            idle = not self._owner_home_exists(self._watched[key])
        if not changed and idle:
            self._watched.pop(key)
            for known in (self._quiet_since, self._looked_at, self._queued):
                known.pop(key, None)
            self._idle_until[key] = self._owner_next_at.pop(key)
            if len(self._idle_until) > self._watch_limit:
                self._idle_until.popitem(last=False)
            seq = self._journal_seq.pop(key, 0)
            if seq:
                self._settled_marks[self._owner_ref(key)] = seq
        else:
            self._enqueue_owner(key)

    def _owner_home_exists(self, owner) -> bool:
        try:
            return self._root is None or resolve_owner_home(self._root, owner).home_dir.is_dir()
        except (OSError, ValueError, TypeError):
            return True

    @staticmethod
    def _owner_ref(key) -> str:
        provider, kind, owner_id = key
        if provider == "local" and kind in ("main", "user"):
            return f"local/{owner_id}"
        return f"providers/{provider}/{'groups' if kind == 'group' else 'users'}/{owner_id}"

    def _clear_settled_marks(self, now):
        if not self._settled_marks or now < self._clear_marks_at:
            return
        self._clear_marks_at = now + self.interval
        free = orphan_changes.release(self._root, self._settled_marks, self._change_cursor)
        marks = [(ref, self._settled_marks.pop(ref)) for ref in sorted(free)]
        if not marks:
            return
        try:
            self._journal.clear(marks)
        except (sqlite3.Error, OSError) as exc:
            # 行留在盘上：下次启动按启动候选先探测一次，不丢义务。
            _print_gateway_loop_error("gateway_orphan_reconcile.journal_clear", "orphan-reconcile", exc)

    # LLM: Gateway后台维护；沿原owner实例、配额、停机与future生命周期，不建立第二任务账，联测维护拍。
    # 函数用途: 消费单次扫描结果，分别保留进展、异常和未知状态；返回结果，异常时返回 None。
    @staticmethod
    def _consume_sweep_result(future: object, label: str) -> object:
        try:
            return job_result(future)
        except Exception as exc:
            del future
            _print_gateway_loop_error(
                "gateway_orphan_reconcile.owner",
                label,
                exc,
            )
            return None

    # 函数用途: 孤儿结清片已走完、出错或不可用时让 owner 出名单并丢弃续点；仍有续作的留在名单里下一拍续作。
    def _retire_orphan_owner(self, key: tuple[str, str, str], report: object) -> None:
        if isinstance(report, dict) and report.get("orphan_settle") == "pending":
            # 续点由控制线程按结清片的回报写入，工作线程只读。
            self._orphan_settle_after[key] = str(report.get("orphan_settle_after") or "")
            return
        self._orphan_owners.pop(key, None)
        self._orphan_settle_after.pop(key, None)

    # LLM: 提交时先占据节拍，执行包装器在完成后延长冷却；single-flight仍由原future维护。
    # 函数用途: 有空位且到期时提交base巡检，不把执行耗时算入下一次休息。
    def _submit_base_sweep(self, now: float) -> None:
        if not self._base_pending or self._base_inflight is not None or now < self._base_next_at:
            return
        executor = self._base_executor
        if executor is None:
            return
        self._base_next_at = now + self.interval
        self._base_inflight = executor.submit(self._sweep_base)
        self._base_pending = False

    # LLM: 成功及异常都在future完成前写入完成时间冷却；max保留已存在的更晚预约。
    # 函数用途: 执行base巡检并保证结束后至少休息一个interval。
    def _sweep_base(self) -> dict[str, object]:
        return self._sweep_and_check(self._base_agent, "base")

    def _enqueue_owner(self, key, *, probe=False):
        self._serial += 1
        self._queued[key] = self._serial
        heapq.heappush(self._ready, (self._owner_next_at.get(key, 0.0), self._serial, key, probe))

    def _watch(self, owner, *, changed=False) -> bool:
        key = self._owner_key(owner)
        if key in self._watched:
            if changed and key in self._owner_inflight and key not in self._orphan_inflight:
                self._changed_inflight.add(key)
            elif changed and (due := self._soonest(key)) < self._owner_next_at[key]:
                self._owner_next_at[key] = due
                self._enqueue_owner(key)
            return True
        if len(self._watched) >= self._watch_limit:
            return False
        self._watched[key] = owner
        # 刚结清的旧代冷却不能挡住新提交。未结或仍在途的扫描仍按原周期、原单飞推进。
        previous = self._idle_until.pop(key, 0.0)
        settled = self._settled_marks.pop(self._owner_ref(key), 0)
        if settled:
            self._journal_seq[key] = settled
        self._owner_next_at[key] = 0.0 if changed else previous
        self._enqueue_owner(key, probe=not changed)
        return True

    def _note_owner_ref(self, ref, *, changed, seq=0) -> bool:
        """规范 owner 编号 → 在册；名单已满返回 False，持久游标停在原处。提示不授予租用或执行权。"""
        try:
            owner = owner_identity_from_owner_id(ref)
        except (TypeError, ValueError):
            return True
        key = self._owner_key(owner)
        if self._owner_ref(key) != ref:
            return True  # 归一后换了身份的别名不冒充另一个 owner。
        if key == _BASE_OWNER_KEY:
            if changed and self._base_inflight is None:
                self._base_next_at = min(self._base_next_at, self._soonest(key)) if self._base_pending else 0.0
            self._base_pending = True
            self._base_seq = max(self._base_seq, seq, self._settled_marks.pop(ref, 0))
            return True
        # 在途扫描可能早于这条标记背后的提交开始，不能凭它证实空闲：按变化处理，收割后再扫一次。
        if not self._watch(owner, changed=changed or key in self._owner_inflight):
            return False
        if seq:
            self._journal_seq[key] = max(self._journal_seq.get(key, 0), seq)
        return True

    def _accept_changes(self, now):
        if self._root is None:
            return
        # 快路径：本进程提交提示。环被覆盖也不补查，持久标记仍在盘上。
        end = orphan_changes.cursor()
        while self._change_cursor < end:
            cursor, refs, lost = orphan_changes.read(self._change_cursor)
            if lost:  # 环里被覆盖的变化只可能属于还有标记的所有者（没有标记的都已落盘），全部当作有变化。
                refs = (*orphan_changes.marked(self._root), *refs)
            for root, ref in dict.fromkeys(refs):
                if root == self._root:
                    self._note_owner_ref(ref, changed=True)
            self._change_cursor = cursor
        self._follow_journal(now)

    def _follow_journal(self, now):
        # 每拍一次单行点查；只有计数器前进才翻一页（≤256 行），O(变化)。读失败隔一个 interval 再试，不逐拍刷错。
        if now < self._journal_retry_at:
            return
        try:
            latest = self._journal.last_seq()
            if latest == self._journal_seen:
                return
            if self._journal_startup is None or latest < self._journal_cursor:
                # 首读或库被替换、回退：已有标记都当启动候选，先廉价探测。
                self._journal_startup, self._journal_cursor = latest, 0
            rows = self._journal.read(self._journal_cursor)
            for ref, seq in rows:
                if not self._note_owner_ref(ref, changed=seq > self._journal_startup, seq=seq):
                    return
                self._journal_cursor = seq
            if len(rows) < ORPHAN_JOURNAL_PAGE:
                self._journal_seen = latest
        except (sqlite3.Error, OSError) as exc:
            self._journal_retry_at = now + self.interval
            _print_gateway_loop_error("gateway_orphan_reconcile.journal", "orphan-reconcile", exc)

    # 函数用途: 只在控制线程借原有孤儿日志的库，网关复用现有事务，独立控制器复用日志连接。
    def _orphan_book(self, *, writing):
        from ..agent.user_space import kept_files

        gateway = self._journal._gateway_root
        if gateway is None:
            return self._journal._connection()
        if writing:
            return kept_files.transaction(gateway, scope="gateway", durable=False, wait_ms=0)
        return kept_files.read_connection(gateway, scope="gateway")

    # 函数用途: 只取本页已查清的身份。库坏了仍按原途径逐户查看，不妨碍在途工作。
    def _orphan_checked(self, targets):
        refs = [self._owner_ref(self._owner_key(target.identity)) for target in targets]
        if not refs or not self._journal.path.is_file():
            return {}
        try:
            with self._orphan_book(writing=False) as conn:
                if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='orphan_checked'").fetchone():
                    return {}
                rows = conn.execute(
                    "SELECT owner_ref, checked_ns, stamp FROM orphan_checked "
                    "WHERE owner_ref IN (SELECT value FROM json_each(?))", (hot_json.dumps(refs),))
                return {row[0]: (row[1], row[2]) for row in rows}
        except (OSError, sqlite3.Error) as exc:
            _print_gateway_loop_error("gateway_orphan_reconcile.read_checked", "orphan-reconcile", exc)
            return {}

    # 函数用途: 每页只记新查清的结果。删掉过期待复核的旧证据，已离开的用户不占永久位置。
    def _remember_orphan_page(self, checked):
        from ..agent.common.cleanup_calendar import DAY_SECONDS

        if not checked:
            return
        try:
            with self._orphan_book(writing=True) as conn:
                conn.execute("CREATE TABLE IF NOT EXISTS orphan_checked("
                             "owner_ref TEXT PRIMARY KEY,checked_ns INTEGER NOT NULL,stamp TEXT NOT NULL)")
                conn.execute("CREATE INDEX IF NOT EXISTS orphan_checked_time ON orphan_checked(checked_ns)")
                conn.execute("DELETE FROM orphan_checked WHERE owner_ref IN ("
                             "SELECT owner_ref FROM orphan_checked WHERE checked_ns<? ORDER BY checked_ns LIMIT ?)",
                             (_calendar_time_ns() - DAY_SECONDS * 10**9, len(checked)))
                conn.executemany("INSERT INTO orphan_checked(owner_ref,checked_ns,stamp) VALUES(?,?,?) "
                                 "ON CONFLICT(owner_ref) DO UPDATE SET checked_ns=excluded.checked_ns,stamp=excluded.stamp",
                                 checked)
        except (OSError, sqlite3.Error) as exc:
            _print_gateway_loop_error("gateway_orphan_reconcile.save_checked", "orphan-reconcile", exc)

    # 函数用途: 规范库和存量库一并核对，任一库刚写过、旁文件不全或有链接就不采用旧证明。
    @staticmethod
    def _orphan_database_stamp(home):
        from ..agent.common.cache_freshness import (
            cache_entry_trustworthy,
            cache_stat_signature,
            wal_stat_signature,
        )
        from ..agent.runtime_db.schema import runtime_evidence_paths

        stamp = []
        observed = _calendar_time_ns()
        for path in runtime_evidence_paths(home):
            stamp.append(str(path))
            for suffix in ("", "-wal", "-shm", "-journal"):
                try:
                    info = os.lstat(str(path) + suffix)
                except FileNotFoundError:  # absent: 写前日志和共享内存允许同时不存在，缺了主库则交回原核验。
                    if not suffix or (suffix == "-shm" and stamp[-1] is not None):
                        return None
                    stamp.append(None)
                    continue
                if not stat_mode.S_ISREG(info.st_mode) or info.st_nlink != 1 or suffix == "-journal":
                    return None
                if suffix == "-shm":
                    stamp.append((info.st_dev, info.st_ino))
                    continue
                signature = wal_stat_signature(info) if suffix == "-wal" else cache_stat_signature(info)
                if not cache_entry_trustworthy(max(signature[3:]) + _calendar_time_ns() - observed):
                    return None
                stamp.append(signature)
        return stamp

    # 函数用途: 重启逐户接下去，已查清的两本库只比代次。子代理正文能原地修改，仍由原投影入口逐项判定。
    def _orphan_probe_due(self, target, previous, checked, deadline):
        from ..agent.common.cleanup_calendar import DAY_SECONDS
        from ..agent.owner_wake_discovery import _agent_projections_need_orphan_probe

        home = target.home_dir
        ref = self._owner_ref(self._owner_key(target.identity))
        now = _calendar_time_ns()
        try:
            stamp = self._orphan_database_stamp(home)
            if stamp and ref in previous:
                when, saved = previous[ref]
                if (type(when) is int and 0 <= now - when < DAY_SECONDS * 10**9
                        and saved == hashlib.sha256(repr((ref, when, stamp)).encode()).hexdigest()):
                    return _agent_projections_need_orphan_probe(home, deadline=deadline)
        # keep: 不可靠的证据绝不签成空闲，按原规则交监督核验。
        except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
            logging.getLogger(__name__).debug("孤儿预检需核验 owner=%s error=%s", ref, exc)
            return True
        if owner_needs_orphan_probe(home, deadline=deadline):
            return True
        if stamp:
            checked.append((ref, now, hashlib.sha256(repr((ref, now, stamp)).encode()).hexdigest()))
        return False

    def _scan_owner_page(self, now):
        if not self._owners_dir or now < self._next_discovery_at:
            return
        if self._cold_base:
            self._cold_base = False
            self._base_pending = True
            self._next_discovery_at = now + 7200.0
            return
        room = self._watch_limit - len(self._watched)
        if not room:
            return
        # 启动时沿有界游标补齐一次（升级前或写标记失败的存量）。兜底每五秒至多一户，整轮结束至少休眠两小时。
        limit = min(room, 64) if self._backfill else 1
        self._next_discovery_at = now + (1.0 if self._backfill else 5.0)
        deadline = time.monotonic() + _THREAD_PLAN_STAGE_BUDGET_SECONDS
        try:
            page = discover_owner_home_page(self._owners_dir, limit=limit, after_cursor=self._discovery_cursor)
            previous, checked = self._orphan_checked(page.targets), []
            try:
                for target in page.targets:
                    key = self._owner_key(target.identity)
                    if key in self._watched:
                        self._watch(target.identity, changed=self._backfill)
                    elif self._orphan_probe_due(target, previous, checked, deadline):
                        self._watch(target.identity)
                    self._discovery_cursor = key
                    if time.monotonic() >= deadline:
                        return
            finally:
                self._remember_orphan_page(checked)
            self._discovery_cursor = page.next_cursor
            if page.next_cursor is None:
                self._cold_base = not self._backfill
                self._backfill = False
                self._next_discovery_at = now + (5.0 if self._cold_base else 7200.0)
        except Exception as exc:
            _print_gateway_loop_error("gateway_orphan_reconcile.orphan_discovery", "orphan-reconcile", exc)

    def _submit_owner_sweeps(self, now: float) -> None:
        if self._bootstrap:
            # 硬登记只在接管时采一次，包括订阅前已开工、投影尚未来得及发布的任务。
            for owner in reversed(self._registry.hard_snapshot()):
                self._watch(owner)
            self._bootstrap = False
        self._scan_owner_page(now)
        executor = self._owner_executor
        if executor is None:
            return
        held = []
        try:
            while (len(self._owner_inflight) < self._owner_worker_limit
                   and self._ready and self._ready[0][0] <= now):
                entry = heapq.heappop(self._ready)
                key = entry[2]
                if self._queued.get(key) != entry[1]:
                    continue  # 有了更早的一次，这条是放稀时留下的旧排期。
                if key in self._owner_inflight:
                    held.append(entry)
                    continue
                self._owner_next_at[key] = now + self.interval
                try:
                    sweep = self._probe_owner if entry[3] else self._sweep_owner
                    self._owner_inflight[key] = executor.submit(sweep, self._watched[key], "/".join(key))
                except Exception:
                    self._enqueue_owner(key)
                    raise
        finally:
            for entry in held:
                heapq.heappush(self._ready, entry)
        # 冷结清仍单飞；占位冲突最多为在途数，不扫描全部等待者。
        for _ in range(len(self._settle_ready)):
            if len(self._owner_inflight) >= self._owner_worker_limit:
                break
            key = self._settle_ready.popleft()
            if key in self._owner_inflight:
                self._settle_ready.append(key)
                continue
            try:
                self._owner_inflight[key] = executor.submit(
                    self._settle_owner_orphans, self._orphan_owners[key], "/".join(key))
            except Exception:
                self._settle_ready.appendleft(key)
                raise
            self._orphan_inflight.add(key)

    def _probe_owner(self, owner, label):
        return self._sweep_owner(owner, label, probe=True)

    def _sweep_and_check(self, agent, label, *, probe=False):
        from ..agent.agent_core.orchestration.dispatch.capability_auto_sweep import (
            orphan_supervision_idle,
        )
        from ..agent.common.cleanup_calendar import DAY_SECONDS

        # 冷启动可能仅剩过期的 owner 投影，早退前也要核对；这里只发一片，不在 tick 上扩扫。
        try:
            lifecycle = getattr(getattr(agent, "subagents", None), "lifecycle", None)
            advance = getattr(lifecycle, "advance_stale_eligibility", None)
            more = bool(advance and advance(agent, deadline=time.monotonic() + _THREAD_PLAN_STAGE_BUDGET_SECONDS))
        except Exception as exc:
            # 该页不完整时仍执行原有监督（含索引恢复），不把异常解释为空闲。
            more = True
            _print_gateway_loop_error("gateway_orphan_reconcile.stale_eligibility", label, exc)
        # 启动时硬登记也可能仅是一次历史交互。确认无债就不进工作区巡检锁。
        if probe:
            try:
                if orphan_supervision_idle(agent):
                    return {"owner": label, "orphan_idle": not more}
            except Exception:
                pass  # 探测无法证明空闲，仍走现有完整监督和错误处理。
        report = self._sweep(agent, label)
        if not isinstance(report, dict):
            return report
        try:
            report["orphan_idle"] = not more and orphan_supervision_idle(agent, report)
            report["orphan_quiet"] = not (
                more or report["orphan_idle"] or report.get("skipped_locked")
                or agent.subagents.runtime_db.has_running_attempt(started_after=_calendar_time_ns() / 1e9 - DAY_SECONDS))
            home = getattr(getattr(agent, "home_paths", None), "owner_home_dir", None)
            if home and label != "base" and not report["orphan_idle"]:
                quiet = getattr(getattr(agent, "config", None), "lease_stale_without_heartbeat_seconds", None)
                report["orphan_settle_due"] = _owner_has_orphaned_subagent_run(
                    Path(home), stale_after_seconds=quiet if type(quiet) in (float, int) and quiet > 0 else 0.0)
        except Exception as exc:
            report["orphan_idle"] = False
            _print_gateway_loop_error("gateway_orphan_reconcile.idle_probe", label, exc)
        return report

    # LLM: 受管池原子租用、普通池取实例后显式 pin，都不续空闲期；退出时按原顺序归还。
    # 函数用途: 在巡检或结清期间租住 owner 的准确实例。
    @staticmethod
    @contextmanager
    def _leased_owner(owner: OwnerIdentity, target_pool: object, managed: object | None):
        with ExitStack() as stack:
            acquire_pinned = getattr(target_pool, "acquire_pinned", None)
            if target_pool is managed and callable(acquire_pinned):
                scoped = stack.enter_context(acquire_pinned(owner, touch=False))
            else:
                scoped = target_pool.get(owner, touch=False)
                pin = getattr(target_pool, "pin", None)
                if callable(pin):
                    stack.enter_context(pin(scoped, touch=False))
            yield scoped

    # LLM: 冷 owner 只为结清孤儿子代理租用原实例（不续空闲期），每次推进一页：条数上限与本片预算先到先停、带续点返回，
    #   单条结清在创建锁内完成、锁忙即让出；页未走完下一拍立即续作，走完即出名单（新残留由发现页重新登记）。
    #   LOCAL_UNMANAGED 与工作区不在本 owner home 下的管理器由 settle_orphaned_running_page 原样拒绝。
    # 函数用途: 为孤儿名单上的冷 owner 推进一片有界的子代理孤儿结清，回报本 owner 是否还有续作。
    def _settle_owner_orphans(self, owner: OwnerIdentity, label: str) -> dict[str, object]:
        from ..agent.conversation.runtime import PENDING_WAKE_CONSUME_LIMIT_COUNT

        key = self._owner_key(owner)
        pool = self._ensure_owner_pool()
        managed = self._ensure_managed_owner_pool()
        target_pool = _pool_for_owner(owner, pool, managed)
        if target_pool is None:
            return {"owner": label, "state": "owner_pool_unavailable"}
        with self._leased_owner(owner, target_pool, managed) as scoped:
            lifecycle = getattr(getattr(scoped, "subagents", None), "lifecycle", None)
            home = getattr(getattr(scoped, "home_paths", None), "owner_home_dir", None)
            if lifecycle is None or not home:
                return {"owner": label, "orphan_settle": "unavailable"}
            following = lifecycle.settle_orphaned_running_page(
                owner_home=Path(home), after=self._orphan_settle_after.get(key, ""),
                deadline=time.monotonic() + _THREAD_PLAN_STAGE_BUDGET_SECONDS,
                limit=PENDING_WAKE_CONSUME_LIMIT_COUNT,
                stale_after_seconds=getattr(
                    getattr(scoped, "config", None), "lease_stale_without_heartbeat_seconds", None),
            )
        if following is not None:
            return {"owner": label, "orphan_settle": "pending", "orphan_settle_after": following}
        return {"owner": label, "orphan_settle": "complete"}

    # LLM: 租用准确实例不续空闲期；初始化/租用/巡检失败都在finally记录完成后冷却，不影响其它owner车道。
    # 函数用途: 安全巡检单个用户，退出后至少休息一个interval，避免慢巡检无间隔重跑。
    def _sweep_owner(
        self,
        owner: OwnerIdentity,
        label: str,
        *,
        probe: bool = False,
    ) -> dict[str, object]:
        # 冷却由控制线程收割时写入（_collect_finished_sweeps），工作线程不碰控制器表。
        pool = self._ensure_owner_pool()
        managed = self._ensure_managed_owner_pool()
        target_pool = _pool_for_owner(owner, pool, managed)
        if target_pool is None:
            return {"owner": label, "state": "owner_pool_unavailable"}
        with sqlite_connection_scope(True), self._leased_owner(owner, target_pool, managed) as scoped:
            return self._sweep_and_check(scoped, label, probe=probe)

    # LLM: Gateway后台维护；沿原owner实例、配额、停机与future生命周期，不建立第二任务账，联测维护拍。
    # 函数用途: 从宿主owner事实生成稳定登记键，不用显示名称猜身份。
    @staticmethod
    def _owner_key(owner: OwnerIdentity) -> tuple[str, str, str]:
        return (
            str(getattr(owner, "provider", "") or ""),
            str(getattr(owner, "owner_kind", "") or ""),
            str(getattr(owner, "owner_id", "") or ""),
        )

    # LLM: Gateway后台维护；沿原owner实例、配额、停机与future生命周期，不建立第二任务账，联测维护拍。
    # 函数用途: 关闭维护执行器并回收其资源，不把未完成工作伪装成完成。
    def _shutdown_executors(self) -> None:
        if getattr(self, "_root", None) is not None:
            orphan_changes.unfollow(self._root)
        journal = getattr(self, "_journal", None)
        if journal is not None:
            journal.close()
        executor = getattr(self, "_base_executor", None)
        self._base_executor = None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)
        executor = getattr(self, "_owner_executor", None)
        self._owner_executor = None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)

    # LLM: Gateway后台维护；沿原owner实例、配额、停机与future生命周期，不建立第二任务账，联测维护拍。
    # 函数用途: 为孤儿核对惰性取得原owner池，失败保留原错误诊断。
    def _ensure_owner_pool(self) -> object | None:
        if self._owner_pool is not None:
            return self._owner_pool
        try:
            from ..agent.gateway_parts.request_worker import _owner_pool

            self._owner_pool = _owner_pool(self._base_agent)
        except Exception as exc:
            _print_gateway_loop_error("gateway_orphan_reconcile.owner_pool", "orphan-reconcile", exc)
        return self._owner_pool

    # LLM: 受管普通账号由独立准入池承载，与背景维护共用同一实例与失败隔离。
    # 函数用途: 为孤儿核对惰性取得受管owner池。
    def _ensure_managed_owner_pool(self) -> object | None:
        return _resolve_managed_owner_pool(
            self,
            error_context="gateway_orphan_reconcile.managed_owner_pool",
            component="orphan-reconcile",
        )

    # LLM: Gateway后台维护；沿原owner实例、配额、停机与future生命周期，不建立第二任务账，联测维护拍。
    # 函数用途: 执行本owner的一次维护扫描，沿原配额、忙态和停止边界。
    @staticmethod
    def _sweep(agent: SimpleAgent, label: str) -> dict[str, object]:
        from ..agent.agent_core.orchestration.dispatch.capability_auto_sweep import (
            supervise_stalled_orphans,
        )

        summary = dict(supervise_stalled_orphans(agent) or {})
        report: dict[str, object] = {"owner": label, **summary}
        if (any(int(summary.get(key) or 0) for key in ("running_reclaimed", "watch_respawned", "orphans_revived"))
                or _provider_supply_activity(summary)):
            print(
                "[gateway-orphan-reconcile] " + hot_json.dumps(report, ensure_ascii=False, sort_keys=True),
                flush=True,
            )
        return report


# LLM: S1-6（V2-W8b）：供应重派的延后、跳过、阻塞与额度耗尽原本静默。任一 provider_supply_* 计数非零（或清单非空）、
#   或窗口等待秒数为正时，也打印同一行摘要。字段全由 redispatch_provider_supply_failures 产出，本处不新增；熔断键本身是
#   HMAC，行内没有密钥或 token。
# 函数用途: 判断编排扫描摘要里是否有值得打印的供应重派决策。
def _provider_supply_activity(summary: dict[str, object]) -> bool:
    wait = summary.get("provider_window_wait_seconds")
    if isinstance(wait, (int, float)) and not isinstance(wait, bool) and wait > 0:
        return True
    return any((isinstance(value, (list, dict)) and bool(value)) or (type(value) is int and value != 0)
               for key, value in summary.items() if key.startswith("provider_supply_"))


# LLM: 后台报告日志是事后排障的唯一入口，必须带上真实投递结果、唤醒确认和正文引用；
# 只打印 reason/task/thread 会让“答复到底有没有出去”无法从日志复原。
# 函数用途: 记录每条后台主代理报告的结构化投递事实。
def _record_background_main_reports(reports: list[object]) -> None:
    for report in reports:
        response = str(getattr(report, "response", "") or "")
        payload = {
            "thread_id": str(getattr(report, "thread_id", "") or ""),
            "task_id": str(getattr(report, "task_id", "") or ""),
            "reason": str(getattr(report, "reason", "") or ""),
            "delivery_status": str(getattr(report, "delivery_status", "") or ""),
            "delivery_reason": str(getattr(report, "delivery_reason", "") or ""),
            "wake_handled": bool(getattr(report, "wake_handled", False)),
            "commit_kind": str(getattr(report, "commit_kind", "") or ""),
            "message_id": str(getattr(report, "message_id", "") or ""),
            "route_ownership": str(getattr(report, "route_ownership", "") or ""),
            "response_chars": len(response),
            "task_status": str(getattr(report, "task_status", "") or ""),
        }
        print(
            "[gateway-background-main] "
            f"reason={redact_diagnostic_text(payload['reason'][:96])!r} task={redact_diagnostic_text(payload['task_id'][:96])!r} thread={redact_diagnostic_text(payload['thread_id'][:96])!r} "
            f"delivery={redact_diagnostic_text(payload['delivery_status'][:96])!r} delivery_reason={redact_diagnostic_text(payload['delivery_reason'][:96])!r} "
            f"commit={redact_diagnostic_text(payload['commit_kind'][:96])!r} message={redact_diagnostic_text(payload['message_id'][:96])!r} "
            f"route={redact_diagnostic_text(payload['route_ownership'][:96])!r} wake_handled={payload['wake_handled']} "
            f"task_status={redact_diagnostic_text(payload['task_status'][:96])!r} chars={payload['response_chars']}",
            flush=True,
        )


# LLM: 每拍控制器分页仍有界，尚未完成的发现周期在相邻页之间不得继承稳态下较长的重扫延迟。
# 函数用途: 决定 owner 磁盘发现下一次运行时间；有后页就下个 tick 继续，整轮扫完才按配置休眠。
def _next_owner_discovery_at(
    now: float,
    interval: float,
    next_cursor: OwnerWakeCursor | None,
) -> float:
    return float(now) if next_cursor is not None else float(now) + max(0.0, float(interval))


# 固定配置字段在导入时绑定，维护拍只选择对应的读取器。
_LOOP_CONFIG_READERS = {
    key: attrgetter(key)
    for key in (
        "owner_agent_pool_max_agents",
        "owner_maintenance_scan_interval_seconds",
        "memory_curator_interval_seconds",
        "retention_scan_slice_ms",
        "orphan_supervision_interval_seconds",
        "gateway_processing_timeout_seconds",
    )
}


# LLM: Gateway后台维护；沿原owner实例、配额、停机与future生命周期，不建立第二任务账，联测维护拍。
# 函数用途: 读取受约束正整数配置，失效输入沿原默认。
def _positive_int_config(agent: SimpleAgent, key: str, *, default: int) -> int:
    try:
        read = _LOOP_CONFIG_READERS[key]
        parsed = int(read(agent.config))
    except (AttributeError, TypeError, ValueError):
        # 缺字段/非数字(测试桩 SimpleNamespace 等)一律回退默认,不崩——后台循环永不停机
        return default
    return parsed if parsed > 0 else default


# LLM: 后台主循环与调度器唤醒控制器的 tick 节奏只由两个代码常量推导（请求轮询与心跳取小，夹在 1～5 秒），不再读配置；
#   两处调用方都用它再推导 lease 秒数，改公式要一起看。
# 函数用途: 算后台主循环每拍等多久（默认算出 1 秒）。
def _background_main_poll_interval() -> float:
    return max(1.0, min(5.0, GATEWAY_REQUEST_POLL_INTERVAL_SECONDS, _REQUEST_LEASE_INTERVAL_SECONDS))


# LLM: Gateway后台维护；沿原owner实例、配额、停机与future生命周期，不建立第二任务账，联测维护拍。
# 函数用途: 读取维护循环浮点配置，保留原默认与范围处理。
def _float_config(agent: SimpleAgent, key: str, *, default: float) -> float:
    try:
        read = _LOOP_CONFIG_READERS[key]
        return float(read(agent.config))
    except (TypeError, ValueError):
        return default


# LLM: Gateway后台维护；沿原owner实例、配额、停机与future生命周期，不建立第二任务账，联测维护拍。
# 类用途: 保存过期lease恢复扫描节流状态，避免每拍重复全扫。
class _RecoverThrottle:
    """worker-0 的 stale lease 恢复扫描节流：按 processing 超时的 1/3（至少 2 秒）执行。

    恢复扫描要遍历 processing 目录并逐文件读 JSON，原来每个轮询周期（0.2s）都跑，
    空闲时是主要的无效 IO；节流后检测延迟上界仍远小于 lease 超时。"""

    # LLM: Gateway后台维护；沿原owner实例、配额、停机与future生命周期，不建立第二任务账，联测维护拍。
    # 函数用途: 初始化过期lease扫描节流时间，不在构造时启动扫描。
    def __init__(self, agent: SimpleAgent) -> None:
        timeout = _float_config(agent, "gateway_processing_timeout_seconds", default=120.0)
        self._interval = max(2.0, timeout / 3.0 if timeout > 0 else 30.0)
        self._next_at = 0.0

    # LLM: Gateway后台维护；沿原owner实例、配额、停机与future生命周期，不建立第二任务账，联测维护拍。
    # 函数用途: 判断当前时刻是否达到恢复扫描间隔，并更新节流状态。
    def due(self) -> bool:
        now = time.monotonic()
        if now < self._next_at:
            return False
        self._next_at = now + self._interval
        return True

    # LLM: 恢复段失败时由派发者调用，只把下次到期往后推（取更晚者），不缩短既有节流；0 表示不推。
    # 函数用途: 恢复扫描失败后按退避推迟下一次扫描。
    def defer(self, seconds: float) -> None:
        if seconds > 0:
            self._next_at = max(self._next_at, time.monotonic() + float(seconds))

    # 函数用途: 返回距下次恢复扫描到期的秒数，供维护车道按到期时刻等待。
    def remaining(self) -> float:
        return max(0.0, self._next_at - time.monotonic())

    def continue_scan(self, delay: float = GATEWAY_REQUEST_POLL_INTERVAL_SECONDS) -> None:
        """已有目录页待读取时复用正常派发间隔，整轮结束后恢复租约扫描节奏。"""
        self._next_at = min(self._next_at, time.monotonic() + delay)


# LLM: 心跳文件写入循环：写失败只记日志不退出；
#   载荷字段与代际锚点见 _write_gateway_heartbeat。
# 函数用途: Gateway 主进程的心跳线程主体，stop_event 置位后退出。
def _gateway_heartbeat_loop(context: GatewayRunContext, stop_event: threading.Event) -> None:
    from ..agent.contracts.storage_lane_budget import STORAGE_LANE_SLICE_ENTRIES
    from ..agent.gateway_parts.io import GatewayQueueCensus, GatewayQueueStats, gateway_queue_stats

    paths = context.paths
    agent = getattr(context, "agent", None)
    stats_lock = threading.Lock()
    stats_stop = threading.Event()
    stats = GatewayQueueStats(None)
    census = GatewayQueueCensus(paths, page=STORAGE_LANE_SLICE_ENTRIES)

    def sample() -> None:
        nonlocal stats
        observed = gateway_queue_stats(paths, before_entry=lambda: not stats_stop.is_set(),
                                       require_readable=True, census=census)
        if observed is not None and not stats_stop.is_set():
            with stats_lock:
                stats = observed

    def tick() -> None:
        with stats_lock:
            observed = stats
        _write_gateway_heartbeat(paths, agent, status="running", pid=os.getpid(), context=context, queue_stats=observed)

    def cadence(_unused: object) -> float:
        return max(1, GATEWAY_HEARTBEAT_INTERVAL_SECONDS)

    # 统计线程只读队列。停机通知可结束分片，不等待慢磁盘调用，也不会覆盖终态心跳。
    stats_site = _LoopSite("heartbeat-queue-stats", "gateway_heartbeat.queue_stats", "heartbeat-queue-stats")
    if stop_event.is_set():
        return
    def stats_cadence(_unused):
        if census.scan is not None or census.hints or not census.audit_at:
            return STORAGE_LANE_SLICE_MS / 1000.0
        return cadence(None)

    def run_stats(stop: threading.Event, collect: Callable[[], object], site: _LoopSite,
                  success_wait: Callable[[object], float], *, error_wait: Callable[[LoopErrorBackoff], float]) -> None:
        try:
            _run_periodic_ticks(stop, collect, site, success_wait, error_wait=error_wait)
        finally:
            census.close()

    threading.Thread(
        target=run_stats,
        args=(stats_stop, sample, stats_site, stats_cadence),
        kwargs={"error_wait": cadence},
        name="gateway-heartbeat-queue-stats",
        daemon=True,
    ).start()

    # 心跳写失败仍按原节奏重试。
    site = _LoopSite("heartbeat", "gateway_heartbeat.write", "heartbeat")
    try:
        _run_periodic_ticks(stop_event, tick, site, cadence, error_wait=cadence)
    finally:
        stats_stop.set()


# 心跳优先运输本次运行上下文的出生身份和启动锚点。兼容调用只能继承同出生身份的已发布锚点。
def _write_gateway_heartbeat(
    paths: GatewayPaths,
    agent: SimpleAgent | None,
    *,
    status: str,
    pid: int,
    context: GatewayRunContext | None = None,
    queue_stats=None,
) -> None:
    from ..agent.gateway_parts.io import GatewayQueueStats

    if agent is None:
        raise RuntimeError("Gateway 心跳缺少已初始化的 agent")
    diagnostics = getattr(context, "exec_diagnostics", None)
    watch = diagnostics.watch if diagnostics is not None and status == "running" else None
    if watch is not None:
        try:
            report = watch.sample()
            if report is not None and diagnostics.watch is watch:
                hang_diagnostics.write_exec_stall_record(paths.root, report)
        except Exception as exc:
            _print_gateway_loop_error("gateway.exec_stall_diagnostic", "heartbeat", exc)
    from ..agent.gateway_parts.daemon_metadata import build_process_identity
    from ..agent.gateway_parts.io import gateway_lock_writers_drained

    if context is not None:
        identity = context.process_identity
        started_at = context.process_started_at
    else:
        identity = build_process_identity(pid)
        started_at = _heartbeat_generation_started_at(paths, pid, identity)

    observed = queue_stats if queue_stats is not None else GatewayQueueStats(None)
    counts = observed.counts()
    ages = observed.ages(now=time.time())
    sampled_at = observed.sampled_at
    if queue_stats is None and status not in {"starting", "running"}:
        current = _read_json_payload(paths.heartbeat)
        if (current.get("pid") == pid and current.get("process_identity") == identity
                and current.get("started_at") == started_at):
            if isinstance(current.get("request_counts"), dict):
                counts = current["request_counts"]
            if isinstance(current.get("queue_ages"), dict):
                ages = current["queue_ages"]
            sampled_at = current.get("queue_stats_sampled_at")

    snapshot = loop_health.snapshot()
    pending_count = counts.get("pending", 0)
    health = evaluate_dispatcher_stall(snapshot, pending_count=pending_count if type(pending_count) is int else 0)
    if loop_health.note_dispatcher_stall(bool(health["dispatcher_stalled"]) and status == "running"):
        _record_dispatcher_stall(paths, health)
    # 后台主循环卡死探测（仿派发线程）：60-TUI 实测后台主循环冻结 41 分钟没有任何告警或栈。
    background = evaluate_background_main_stall(snapshot)
    if loop_health.note_background_main_stall(bool(background["background_main_stalled"]) and status == "running"):
        _record_background_main_stall(paths, background, snapshot.get("background_main_thread_ident"))
    _commit_gateway_heartbeat(
        paths,
        {
            "status": status,
            "process_identity": identity,
            "request_lease_mode": "process" if gateway_lock_writers_drained(paths) else "bridge",
            "pid": pid,
            "started_at": started_at,
            "updated_at": time.time(),
            "gateway_workspace": str(paths.root),
            "subagent_workspace": str(agent.subagents.workspace),
            "task_continuation": "owner_scoped_event_driven",
            "request_counts": counts,
            "queue_ages": ages,
            "queue_stats_sampled_at": sampled_at,
            # 两层限流在飞快照(全局 total + 每用户计数):压测/排障看"谁占着坑"。
            "inflight": admission.snapshot(),
            # 派发线程存活与最近一次 tick：有 pending 却没人派发时，先看这里而不是只看 pending 数。
            **health,
            # 后台主循环管监控、提醒和后台回合；它不在了，前台照常回答，只有这里看得出来。
            **background,
        },
    )


# LLM: 只采集本进程且禁发信号，避免抢占原SIGUSR1；原健康结果不因磁盘/诊断异常而变成功或停止发布。
# 函数用途: 为首次派发卡死保存私有栈、内核事实及文本日志。
def _record_dispatcher_stall(paths, health):
    reason = health["dispatcher_stall_reason"]
    try:
        facts = hang_diagnostics.capture_gateway_hang_facts(paths, os.getpid(), stage=reason, send_sigusr1=False,
                                                            stalled_thread_ident=health.get("dispatcher_thread_ident"), automatic=True)
    except Exception as exc:
        facts = {"capture_error": type(exc).__name__}
    payload = {**health, **facts, "pid": os.getpid(), "reason": reason}
    try:
        with paths.log.open("ab") as handle:
            line = "[gateway-dispatcher-stalled] " + hot_json.dumps(payload, ensure_ascii=False) + os.linesep
            handle.write(line.encode("utf-8"))
    except Exception as exc:
        _print_gateway_loop_error("gateway.dispatcher.stall_log", "heartbeat", exc)



# LLM: 与派发卡死同一套落点：专用转储文件先写卡住的后台主线程栈，gateway.log 只记一行结构化摘要。
# 函数用途: 记录一次后台主循环卡死 episode 的诊断。
def _record_background_main_stall(paths, health, thread_ident):
    reason = health["background_main_stall_reason"]
    try:
        facts = hang_diagnostics.capture_gateway_hang_facts(paths, os.getpid(), stage=f"background_main_{reason}",
                                                            send_sigusr1=False, stalled_thread_ident=thread_ident, automatic=True)
    except Exception as exc:
        facts = {"capture_error": type(exc).__name__}
    payload = {**health, **facts, "pid": os.getpid(), "reason": reason}
    try:
        with paths.log.open("ab") as handle:
            line = "[gateway-background-main-stalled] " + hot_json.dumps(payload, ensure_ascii=False) + os.linesep
            handle.write(line.encode("utf-8"))
    except Exception as exc:
        _print_gateway_loop_error("gateway.background_main.stall_log", "heartbeat", exc)


def _commit_gateway_heartbeat(paths: GatewayPaths, payload: dict) -> None:
    if payload["status"] in {"stopped", "failed", "interrupted", "http_server_error"}:
        _commit_terminal_standalone_heartbeat(paths, payload)
    else:
        write_json_file(paths.heartbeat, payload)


class _HeartbeatOwnedElsewhere(Exception):
    pass


def _commit_terminal_standalone_heartbeat(paths: GatewayPaths, payload: dict) -> None:
    def replace_current(current: dict) -> dict:
        if current and (
            type(current.get("pid")) is not int or current["pid"] != payload["pid"]
            or ("process_identity" in current and current["process_identity"] != payload["process_identity"])
            or current.get("started_at") not in (None, 0, payload["started_at"])
        ):
            raise _HeartbeatOwnedElsewhere
        return payload

    try:
        update_json_file_atomic(paths.heartbeat, replace_current)
    except _HeartbeatOwnedElsewhere:
        # 原短锁内发现继任者或无法核验的记录，保留其字节。
        return


def _heartbeat_generation_started_at(paths: GatewayPaths, pid: int, identity: dict) -> float:
    from ..agent.gateway_parts.daemon_metadata import complete_process_identity

    birth = complete_process_identity(identity)
    if birth is None:
        return 0.0
    for payload in (_read_json_payload(paths.state), _read_json_payload(paths.heartbeat)):
        if (type(payload.get("pid")) is not int or payload["pid"] != pid
                or complete_process_identity(payload.get("process_identity")) != birth):
            continue
        started_at = _positive_float(payload.get("started_at"))
        if started_at > 0:
            return started_at
    return 0.0


# LLM: state/heartbeat 都是非原子写，读旧载荷只为继承一个字段；任何解析/IO 问题都必须降级成空字典，
#   绝不能把异常抛回心跳写入路径（心跳一停，外部会把它当成网关死亡）。
# 函数用途: 尽力读取一份 JSON 对象载荷，失败返回空字典。
def _read_json_payload(path: Path) -> dict:
    try:
        payload = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


# LLM: 时间字段可能是字符串/None/负数（旧记录或人工改过），只接受正数，其余按"没有"处理。
# 函数用途: 把任意值转成正浮点数，非正数或解析失败返回 0.0。
def _positive_float(value: object) -> float:
    try:
        parsed = float(value or 0.0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return parsed if math.isfinite(parsed) and parsed > 0 else 0.0


# LLM: pid 字段同样可能缺失或非法，非正数一律按"不匹配"处理，避免把别的进程代当成本代。
# 函数用途: 把任意值转成正整数，非正数或解析失败返回 0。
def _positive_int(value: object) -> int:
    try:
        parsed = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed > 0 else 0


# LLM: 所有后台循环的错误打印入口，本函数绝不抛异常：stderr 所在磁盘写满时 print 抛 OSError，让它逃出 except 块就会
#   杀掉调用它的循环线程（2026-09-28 生产事故：派发线程静默退出）。打印失败只在 loop_health 记一笔（不做 IO），
#   经 /status 与心跳可见；磁盘恢复后打印照常。
# 函数用途: 把循环里的异常按结构化报告打印到 stderr，打印失败也不影响调用方。
# LLM: 只从回溯取最内层 agent 层（agent_py_agent.agent.*）对象的类名作为"存储类"，车道自身的派发者帧不算；不取路径、库名、
#   SQL 或异常正文。阶段名与连续失败次数由调用段给出；结果挂在异常私有属性上，由 _print_gateway_loop_error 合并进原
#   结构化错误行。找不到时记 unknown；异常对象不接受属性时静默跳过，不改分类。
# 函数用途: 给维护段异常挂上脱敏的 store_class / phase / attempt 诊断字段。
def _annotate_segment_failure(exc: BaseException, *, phase: str, attempt: int) -> None:
    store_class = ""
    frame = exc.__traceback__
    while frame is not None:
        owner = frame.tb_frame.f_locals.get("self")
        if owner is not None and str(getattr(type(owner), "__module__", "")).startswith("agent_py_agent.agent."):
            store_class = type(owner).__name__
        frame = frame.tb_next
    safe_class = "".join(char for char in store_class if char.isascii() and (char.isalnum() or char == "_"))[:64]
    try:
        exc._gateway_segment_detail = {
            "store_class": safe_class or "unknown",
            "phase": str(phase)[:64],
            "attempt": max(1, int(attempt)),
        }
    except Exception:
        return


# LLM: RF-W3：prepare_tick 逐步骤计时（_last_prepare_timings）里超过派发慢阈值的步骤按名字各打一行；只做观测，不改调度。
# 函数用途: 记录一次 owner 规划里慢的准备步骤。
def _log_slow_prepare_operations(scheduler: object) -> None:
    timings = getattr(scheduler, "_last_prepare_timings", ())
    if not isinstance(timings, tuple):
        return
    threshold_ms = _DISPATCH_SEGMENT_SLOW_LOG_SECONDS * 1000.0
    for item in timings:
        if not (isinstance(item, tuple) and len(item) == 2):
            continue
        name, elapsed_ms = item
        if isinstance(elapsed_ms, (int, float)) and elapsed_ms >= threshold_ms:
            logging.getLogger(__name__).warning(
                "GATEWAY_PREPARE_OPERATION_SLOW op=%s elapsed_ms=%d", name, round(elapsed_ms))


def _print_gateway_loop_error(context: str, worker_id: str, exc: BaseException) -> None:
    try:
        report = runtime_error_report(exc, context=context)
        report["worker_id"] = worker_id
        detail = getattr(exc, "_gateway_segment_detail", None)
        if isinstance(detail, dict):
            report.update(detail)
        print("[gateway-loop-error] " + hot_json.dumps(report, ensure_ascii=False, sort_keys=True), file=sys.stderr)
    except Exception as print_exc:
        loop_health.note_print_failure(context, print_exc)
