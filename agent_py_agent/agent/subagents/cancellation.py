# LLM: 子代理取消在原 creation guard 内固定整树、关闭原权限和冻结资源；清理只消费固定清单，禁止重查恢复后的树。
#   唯一例外是可重试准入拒绝的重做：只重做原冻结 run 的失败步骤（或选择失败时只纳入首次冻结前已创建的 run）。
# 模块用途: 为模型、会话和宿主提供同一套子代理停止准备与清理，保留终态结果及部分失败。
from __future__ import annotations

import logging
import math
import sqlite3
import subprocess
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from threading import Lock

from ..common.opaque_id import validate_opaque_id
from ..common.subprocess_admission import runner_attempt_occupies_slot
from ..concurrency.interrupt import is_interruptible_registered
from ..conversation.goal_delegation import transition_delegated_goal
from ..runtime_db.operations import AGENT_RUN_TERMINAL_STATUSES, RuntimeConflictError
from ..runtime_db.run_cancellation import (
    RuntimeCancellationConflict,
    RuntimeCancellationTarget,
    cancel_runtime_run,
)
from ..runtime_errors import runtime_error_report
from ..tooling import process_resource_stop as process_resources
from ..tooling.process_registry import observed_process_identity_gone
from ..tooling.process_resource_stop import FrozenProcessStop
from ..tooling.process_scope import ProcessExecutionScope
from . import cancellation_hosts
from .cancellation_hosts import (
    FrozenRunnerStop,
    cleanup_runner_stop,
    escalate_exclusive_runner_stop,
    freeze_runner_stop,
    signal_runner_attempt,
)
from .coordination import defer_until_creation_guards_exit
from .direct_parent_lifecycle import terminal_lessons, terminal_snapshot
from .lesson_ledger import LessonIdentity, append_run_status
from .model_capabilities import capability_request_requires_parent_resolution
from .models import (
    SUBAGENT_ENDED_STATUSES,
    SUBAGENT_RECOVERY_CLOSED_STATUSES,
    SUBAGENT_TERMINAL_STATUSES,
    FailureType,
    SubAgentTask,
    TaskStatus,
)
from .runner_session_liveness import (
    has_fresh_runner_session,
    runner_session_matches_stop,
    runner_session_of,
)
from .task_control import TASK_CONTROL_ATTR

# 停止后的投影：默认仍是原 CANCELLED；显式任务控制只可选择 PAUSED/ABANDONED，且必须带已落盘的精确控制代次。
_CONTROL_PROJECTIONS = frozenset({TaskStatus.PAUSED.value, TaskStatus.ABANDONED.value})


# LLM: task 为调用方已授权的 canonical 快照；执行身份在创建锁内复核，普通进度/新增孩子不等于换代。
#   projection 缺省 CANCELLED 保持原合同；PAUSED/ABANDONED 只投影这一精确 run，不写取消结果，后代仍按原取消处理。
# 类用途: 声明要停止的原子代理及控制来源，不从自然语言推断资源范围。
@dataclass(frozen=True)
class CancelSubagentTaskRequest:
    task: SubAgentTask
    reason: str
    kill_process: bool = True
    source: str = "runtime"
    projection: str = TaskStatus.CANCELLED.value
    control_generation: int = 0
    authority_absent: bool = False

    # LLM: 显式投影没有精确控制代次就拒绝，避免绕过“回执先于撤权”。
    # 函数用途: 校验投影取值与控制代次。
    def __post_init__(self) -> None:
        if self.authority_absent and self.projection != TaskStatus.CANCELLED.value:
            raise ValueError("权威缺行仅允许清理原取消目标")
        if self.projection != TaskStatus.CANCELLED.value and (
            self.projection not in _CONTROL_PROJECTIONS or int(self.control_generation or 0) <= 0
        ):
            raise ValueError("显式停止投影只接受带精确控制代次的 PAUSED/ABANDONED")


# LLM: 缺权威且停止前已终态的旧记录（身份不全或与其它记录共用宿主）不交付可发信号的PID；创建锁内只冻结记录过的
#   宿主PID与出生令牌、各runner会话是否已自行收尾（工具退出证明），以及会话宿主是否齐全。清理阶段不重读任务。
# 类用途: 缺权威旧记录的退出核对依据，仅供只读三态核对，不授权信号。
@dataclass(frozen=True)
class LegacyRunnerExitBasis:
    hosts: tuple[tuple[int, str], ...]
    sessions_closed: bool
    complete: bool


# LLM: 只携带准备阶段选中的原资源和回执；不持 agent、查询回调或可扩大范围的 selector。
#   legacy_exit 只在缺权威、停止前已终态且宿主身份不可用/共享时冻结，供清理期只读核对。
# 类用途: 把一个子代理已经关闭的权限及资源交给锁外清理。
@dataclass(frozen=True)
class FrozenSubagentStop:
    report: dict[str, object]
    runner: FrozenRunnerStop
    resources: FrozenProcessStop | None = None
    confirm_cleanup: Callable[[], None] | None = None
    legacy_exit: LegacyRunnerExitBasis | None = None


# LLM: fixed stops 与 failures 来自同一创建事务；失败不能丢掉其它已经关闭和冻结的成员。
#   deferred/redo 只在锁外清理调用方接管重做时出现：可重试准入拒绝的原冻结步骤及其重做入口，
#   重做只针对原冻结 run（选择失败时只纳入首次冻结前已创建的 run），不扩大范围。
# 类用途: 保存一次子树停止的固定批次及准备错误，异步 worker 不再发现新孩子。
@dataclass(frozen=True)
class FrozenSubagentStops:
    stops: tuple[FrozenSubagentStop, ...] = ()
    failed: tuple[dict[str, object], ...] = ()
    deferred: tuple[dict[str, object], ...] = ()
    redo: Callable[[], FrozenSubagentStops] | None = None

    # LLM: 此属性仅判断准备是否完整，不表示进程已经退出；保持 cleanup 前的冻结真值语义。
    #   runner 退出由 cleanup_subagent_stops 复核，通过 failed 使 ok=False，不回写冻结事实。
    # 函数用途: 让控制入口把部分冻结失败报告为未确认。
    @property
    def unconfirmed(self) -> bool:
        return bool(self.failed) or bool(self.deferred) or any(
            "activity_failure" in stop.report or (
                stop.resources is not None and (stop.resources.background_freeze_error or stop.resources.pty_request_error)
            )
            for stop in self.stops
        )


# 类用途: 一个因可重试准入拒绝而未完成的原冻结步骤（authority 或 projection），带重做所需的原请求与回执。
@dataclass(frozen=True)
class _DeferredStopStep:
    stage: str
    request: CancelSubagentTaskRequest
    failure: dict[str, object]
    authority: dict | None = None
    report: dict | None = None


# S1：锁外重做停止准备步骤的首次退避（之后翻倍）；重做总窗口由调用方给出（同步调用方为 0，即不重做）。
SUBAGENT_STOP_REDO_BASE_SECONDS = 0.25
# S1：重做退避的上限；容量拒绝通常在数秒内随其它控制请求结束而解除。
SUBAGENT_STOP_REDO_MAX_SECONDS = 4.0


# LLM: 只有“本次未执行”的准入拒绝（effect_outcome=not_started 且可重试）、运行索引暂不可用与 Gateway 锁等待预算耗尽
#   才算可重做；恢复需求、执行身份变化、授权拒绝等一律照原样计入失败。
# 函数用途: 判断一次停止准备错误能否留给锁外清理线程重做。
def deferrable_stop_error(exc: BaseException) -> bool:
    from ..runtime_db.recovery_guard import RuntimeDatabaseDeferred
    from .services.persistence.run_index import SubagentRunIndexUnavailable

    if isinstance(exc, (SubagentRunIndexUnavailable, BlockingIOError)):
        return True
    if getattr(exc, "error_code", None) == "GATEWAY_LOCK_BUSY":
        return True
    return (isinstance(exc, RuntimeDatabaseDeferred) and exc.retryable is True
            and exc.effect_outcome == "not_started")


# LLM: 调用方已完成 owner/父子授权；本入口再核原版本并在共同 C 内选择后代，任何耗时进程退出都在返回后。
#   普通停止把准入拒绝计入 failed；锁外清理入口只重做作用域内已验证的原冻结步骤。
# 函数用途: 一次固定整个停止范围，先向所有原执行轮发中断，再逐项关闭权限并冻结资源。
def prepare_subagent_stops(
    agent: object, requests: list[CancelSubagentTaskRequest], *, include_descendants: bool = True,
) -> FrozenSubagentStops:
    return _prepare_subagent_stops(agent, requests, include_descendants, None)


def prepare_subagent_stops_for_cleanup(agent: object, requests: list[CancelSubagentTaskRequest]) -> FrozenSubagentStops:
    """冻结原子树；准入暂拒的步骤随回执交还锁外清理者。"""
    return _prepare_subagent_stops(agent, requests, True, [])


def _prepare_subagent_stops(agent, requests, include_descendants, deferred):
    if not requests:
        return FrozenSubagentStops()
    manager = agent.subagents
    with manager.creation_guard():
        current = {request.task.id: manager.load(request.task.id) for request in requests}
        conflicts = {request.task.id for request in requests
                     if _control_identity(current[request.task.id]) != _control_identity(request.task)}
        if conflicts and deferred is None:
            raise RuntimeConflictError("停止目标执行身份已变化，不能沿旧请求选择新的执行轮")
        absent_ids = {request.task.id for request in requests if request.authority_absent}
        tasks = _stop_scope_tasks(manager, requests, include_descendants, current)
        by_id = {task.id: task for task in tasks}
        children = _subtree_children(tasks) if include_descendants else {}
        selected: dict[str, CancelSubagentTaskRequest] = {}
        failed = []
        excluded = set(conflicts)
        if include_descendants:
            visited = set()
            for run_id in conflicts:
                excluded.update(_subtree_ids(by_id, children, run_id, visited))
        visited = set(excluded)
        for request in requests:
            head = current[request.task.id]
            if head.id in excluded:
                error = RuntimeConflictError("停止目标执行身份已变化，不能沿旧请求选择新的执行轮")
                failed.append(_failure(head.id, error, "subagent_stop.authority"))
                continue
            by_id[head.id] = head
            ids = _subtree_ids(by_id, children, head.id, visited) if include_descendants else [head.id]
            for run_id in ids:
                # 根沿用请求的投影与控制代次；后代仍按原取消处理。
                selected.setdefault(run_id, replace(request, task=head) if run_id == head.id else CancelSubagentTaskRequest(
                    by_id[run_id], request.reason, request.kill_process, request.source,
                    authority_absent=run_id in absent_ids,
                ))
        signals = {
            run_id: signal_runner_attempt(run_id, request.task.runner_active_attempt_id)
            for run_id, request in selected.items()
        }
        closed = {}
        for run_id, request in selected.items():
            try:
                closed[run_id] = _close_authority(manager, request)
            except Exception as exc:
                _note_stop_failure(failed, deferred, exc, _DeferredStopStep(
                    "authority", request, _failure(run_id, exc, "subagent_stop.authority")))
        for run_id, authority in closed.items():
            signals[run_id] = _signal_queued_attempt(run_id, selected[run_id].task.runner_active_attempt_id, authority,
                                                     signals[run_id])
        closed_ids = {run_id for run_id, authority in closed.items() if authority.get("status") != "authority_absent"}
        stops = [_freeze_closed_run(agent, selected[run_id], authority, tasks, closed_ids, signals[run_id],
                                    failed, deferred, by_id)
                 for run_id, authority in closed.items()]
        return _stop_batch(agent, stops, failed, deferred, tasks, closed_ids, signals)


# LLM: Q-02：排队等 runner 名额的执行轮还没激活（runner_active_attempt_id 为空），停止前的精确中断只发给活动执行轮，
#   送不到它（它排队期间已按同名登记）。执行权关闭后按回执里的执行轮（RuntimeDB 的当前待启动轮、文件模式的预留轮）
#   补发：只在本进程确有线程按该执行轮登记时才发（只读查登记，不拿中断当探针），排队者立即离开；查时还没登记的，
#   登记后的持久停止核对会看到已关闭的执行权。关权失败的不发，排队者照旧等到名额后自行复核。与活动执行轮相同时
#   不重发；送达即报 attempt_signaled（线程退出待确认，与活动执行轮被中断同一语义）。只用已有回执，不新增 I/O。
# 函数用途: 执行权关闭后向排队中的待启动执行轮补发精确中断，返回本 run 最终的中断送达结果。
def _signal_queued_attempt(run_id: str, active_attempt_id: str | None, authority: dict, signal: str) -> str:
    attempt_id = str(authority.get("attempt_id") or "")
    if attempt_id == str(active_attempt_id or ""):
        return signal
    if not is_interruptible_registered(f"subagent-runner-attempt:{run_id}:{attempt_id}"):
        return signal
    return "attempt_signaled" if signal_runner_attempt(run_id, attempt_id) == "attempt_signaled" else signal


# LLM: 与原逐项顺序一致：先按已关闭集合冻结 runner，再写投影，最后冻结进程资源；投影失败不丢 runner 与资源。
# 函数用途: 为一个已关闭执行权的 run 构造冻结停止项，失败按可否重做分别记账。
def _freeze_closed_run(agent, request, authority, tasks, closed_ids, signal, failed, deferred, by_id):
    manager = agent.subagents
    run_id = request.task.id
    authority_absent = authority.get("status") == "authority_absent"
    runner = freeze_runner_stop(
        request.task, tasks, closed_ids, kill_process=request.kill_process,
        tools_exit_confirmed=not authority_absent and _runner_never_started_handler(manager, authority),
        **({"orphan_attempt_id": authority["attempt_id"]} if authority_absent else {}),
    )
    if authority_absent and runner.report.get("status") == "no_pid":
        attrs = request.task.attributes or {}
        start = attrs.get("background_start") or {}
        session = attrs.get("runner_session")
        prior_stop = (attrs.get("cancel_subagents") or {}).get("stop_receipt") or {}
        pending = attrs.get("orphan_stop_pending") or {}
        if (start.get("pid") or prior_stop.get("pid") or (pending.get("stop_receipt") or {}).get("pid")
                or (session is not None and not isinstance(session, dict))
                or (session and (session.get("in_process") is not True
                                or session.get("status") not in {"completed", "failed"}))):
            # 降级为无 PID 的文件投影不能抹掉已发表的宿主证据。
            runner = FrozenRunnerStop({"status": "identity_unavailable"})
    report = {"run_id": run_id, "runtime_authority": authority, "thread_interrupt": signal,
              "stop_receipt": {"schema": "runner-stop.v1", "run_id": run_id,
                  "attempt_id": str(authority.get("attempt_id") or request.task.runner_active_attempt_id or ""),
                  "pid": runner.pid, "birth_token": runner.birth_token,
                  "launch_id": str(((request.task.attributes or {}).get("background_start") or {}).get("launch_id") or ""),
                  "runner_status": str(runner.report.get("status") or "")}}
    try:
        report.update(_close_projection(agent, request, authority, by_id=by_id, stop_receipt=report["stop_receipt"],
                                        cleanup_report=report if deferred is not None else None))
    except Exception as exc:
        _note_stop_failure(failed, deferred, exc, _DeferredStopStep(
            "projection", request, _failure(run_id, exc, "subagent_stop.projection"), authority, report))
    resources = None
    if request.kill_process:
        try:
            resources = process_resources.freeze_process_stop(ProcessExecutionScope(
                owner_home=str(getattr(getattr(agent, "home_paths", None), "owner_home_dir", "") or ""),
                run_id=run_id,
            ))
        except Exception as exc:
            failed.append(_failure(run_id, exc, "subagent_stop.resources"))
    confirm_cleanup = (
        partial(_confirm_orphan_cleanup, manager, request, authority)
        if authority_absent and (resources is not None or not request.kill_process) else None
    )
    legacy_exit = None
    if (authority_absent and request.task.status in SUBAGENT_TERMINAL_STATUSES
            and runner.report.get("status") in {"identity_unavailable", "shared_host_cooperative"}):
        legacy_exit = legacy_runner_exit_basis(request.task)
    return FrozenSubagentStop(report, runner, resources, confirm_cleanup, legacy_exit)


# LLM: 只读冻结快照；记录过的宿主取后台启动、取消/缺权威停止回执与进程外会话的 PID+出生令牌。进程内会话的宿主是
#   Gateway 本身，只看它是否自行收尾。字段形状不合法返回 None（不提供任何退出依据）；进程外会话缺 PID 记为不齐全。
# 函数用途: 从停止前已终态的子代理记录中冻结旧宿主退出核对依据。
def legacy_runner_exit_basis(task: SubAgentTask) -> LegacyRunnerExitBasis | None:
    attrs = getattr(task, "attributes", None)
    if not isinstance(attrs, dict):
        return None
    hosts: set[tuple[int, str]] = set()
    complete = True

    def add(pid: object, token: object) -> bool:
        if pid in (None, "", 0):
            return True
        if isinstance(pid, bool) or not isinstance(pid, int) or pid < 0:
            return False
        hosts.add((pid, token if isinstance(token, str) else ""))
        return True

    start = attrs.get("background_start") or {}
    history = attrs.get("runner_session_history", [])
    current = attrs.get("runner_session")
    if not isinstance(start, dict) or not isinstance(history, list):
        return None
    if not add(start.get("pid"), start.get("pid_birth_token")):
        return None
    for key in ("cancel_subagents", "orphan_stop_pending"):
        holder = attrs.get(key) or {}
        receipt = holder.get("stop_receipt") or {} if isinstance(holder, dict) else None
        if not isinstance(receipt, dict) or not add(receipt.get("pid"), receipt.get("birth_token")):
            return None
    sessions = [*history, *([current] if current is not None else [])]
    closed = bool(sessions)
    for session in sessions:
        if not isinstance(session, dict) or session.get("run_id", task.id) != task.id:
            return None
        ended = session.get("ended_at")
        if not (session.get("status") in {"completed", "failed"}
                and type(ended) in (int, float) and math.isfinite(ended) and ended > 0):
            closed = False
        if session.get("in_process") is not True:
            if not session.get("worker_pid"):
                complete = False
            elif not add(session.get("worker_pid"), session.get("worker_birth_token")):
                return None
    return LegacyRunnerExitBasis(tuple(sorted(hosts)), closed, complete)


# LLM: 三态：确证退出（PID 不存在、僵尸或出生令牌证明换代）/确认存活（同出生令牌仍在）/未知（无令牌而 PID 仍在、
#   观察失败）。只读，不发信号；未知绝不改写成退出。
# 函数用途: 核对一个记录过的旧宿主在本机的存活状态。
def round_child_liveness(children, fresh_after):
    """核验旧 runner 出生身份、当前会话心跳及显式挂起状态。"""
    wait = live = legacy_live = False
    last, cursor = 0., []
    for child in children:
        status = child.status
        if status not in SUBAGENT_ENDED_STATUSES and status != 'RUNNING' or status == 'PAUSED':
            wait = True
        if (child.attributes.get('task_control') or {}).get('state') in ('paused', 'pause_requested'):
            wait = True
        session = runner_session_of(child)
        basis = legacy_runner_exit_basis(child)
        if basis is None:
            raise ValueError('child_identity_incomplete')
        hosts = [recorded_host_state(pid, birth) for pid, birth in basis.hosts]
        if status == 'RUNNING' and not basis.complete and not session.get('in_process') and not hosts:
            raise ValueError('child_holder_incomplete')
        if 'unknown' in hosts and status == 'RUNNING':
            raise ValueError('child_holder_unknown')
        if status == 'RUNNING':
            if not session.get('session_id') and 'alive' in hosts:
                legacy_live = True
            live |= 'alive' in hosts or bool(session.get('in_process') and session.get('status') == 'running'
                                             and session.get('heartbeat_at', 0) > fresh_after)
        last = max(last, float(child.updated_at or 0), float(session.get('heartbeat_at') or 0))
        cursor.extend((child.id, status, child.updated_at, session.get('heartbeat_at')))
    return wait, live, legacy_live, last, cursor


def recorded_host_state(pid: int, birth_token: str) -> str:
    try:
        if cancellation_hosts._process_instance_terminated(pid, birth_token):
            return "exited"
        if birth_token:
            current = cancellation_hosts.capture_process_birth_token(pid)
            if current and cancellation_hosts._birth_token_matches(pid, birth_token, current):
                return "alive"
    except (OSError, subprocess.TimeoutExpired, ValueError):
        pass
    return "unknown"


# LLM: 仅当会话全部自行收尾、进程外会话宿主齐全、且每个记录过的宿主都确证退出时才给出退出回执；
#   其余（含任一未知）返回 None，保持原未确认失败，交管理员显式结清。
# 函数用途: 为缺权威旧记录生成与原“已退出”同口径的只读退出证明。
def _legacy_exit_report(basis: LegacyRunnerExitBasis | None) -> dict[str, object] | None:
    if basis is None or not basis.complete or not basis.sessions_closed:
        return None
    if any(recorded_host_state(pid, token) != "exited" for pid, token in basis.hosts):
        return None
    return {"status": "exited", "host_exited": True, "tools_exit_confirmed": True,
            "exit_proof": "legacy_recorded_hosts_exited",
            "recorded_pids": sorted({pid for pid, _token in basis.hosts})}


# LLM: 只读，仅供管理员显式结清（runtime-stale-attempts --settle）判断父定时运行的一个子代理能否随父结清：须已终态、
#   无活动执行轮、无新鲜心跳、权威执行账缺失或已终态；记录过的宿主逐个三态核对，只有“确认存活”拒绝。
#   身份不明（无出生令牌而 PID 仍在、进程外会话缺 PID、会话未自行收尾）如实记为 unknown，不改写成已退出。
# 函数用途: 返回一个子代理的管理员结清事实与原因码，不写任何记录、不发信号。
def admin_stop_settlement_facts(manager: object, task: SubAgentTask) -> dict[str, object]:
    facts: dict[str, object] = {"run_id": str(task.id), "status": str(task.status), "eligible": False}
    if task.status not in SUBAGENT_TERMINAL_STATUSES:
        return {**facts, "reason_code": "CHILD_NOT_TERMINAL"}
    if task.runner_active_attempt_id:
        return {**facts, "reason_code": "CHILD_ATTEMPT_ACTIVE"}
    if has_fresh_runner_session(task):
        return {**facts, "reason_code": "CHILD_RUNNER_HEARTBEAT_FRESH"}
    repo = getattr(manager, "runtime_db", None)
    authority = "not_managed"
    if repo is not None:
        try:
            row = repo.agent_run_for_run_id(task.id)
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            return {**facts, "reason_code": "CHILD_AUTHORITY_UNREADABLE"}
        if row is not None and row["status"] not in AGENT_RUN_TERMINAL_STATUSES:
            return {**facts, "reason_code": "CHILD_AUTHORITY_ACTIVE"}
        authority = "absent" if row is None else "terminal"
    basis = legacy_runner_exit_basis(task)
    states = [(pid, recorded_host_state(pid, token)) for pid, token in (basis.hosts if basis is not None else ())]
    alive = sorted({pid for pid, state in states if state == "alive"})
    if alive:
        return {**facts, "reason_code": "CHILD_RUNNER_STILL_ALIVE", "alive_pids": alive}
    attrs = task.attributes if isinstance(task.attributes, dict) else {}
    published = attrs.get("runner_session") is not None or bool(attrs.get("runner_session_history"))
    if basis is not None and basis.complete and basis.sessions_closed and all(state == "exited" for _pid, state in states):
        runner_exit = "exited"
    elif basis is not None and basis.complete and not basis.hosts and not published:
        runner_exit = "not_started"
    else:
        runner_exit = "unknown"
    unknown = sorted({pid for pid, state in states if state == "unknown"})
    return {**facts, "eligible": True, "reason_code": "CHILD_TERMINAL_NO_LIVE_RUNNER", "authority": authority,
            "runner_exit": runner_exit, **({"unknown_pids": unknown} if unknown else {})}


def _note_stop_failure(failed, deferred, exc, step):
    if deferred is not None and deferrable_stop_error(exc):
        deferred.append(step)
    else:
        failed.append(step.failure)


def _stop_batch(agent, stops, failed, deferred, tasks, closed_ids, signals) -> FrozenSubagentStops:
    if not deferred:
        return FrozenSubagentStops(tuple(stops), tuple(failed))
    steps = tuple(deferred)
    return FrozenSubagentStops(tuple(stops), tuple(failed), tuple(step.failure for step in steps),
                               partial(_redo_stop_steps, agent, steps, tuple(tasks), frozenset(closed_ids), dict(signals)))


# LLM: 重做在原 creation guard 内只处理这些原冻结步骤：authority 重做前复核执行身份，换代后的新执行轮不由旧 stop
#   关闭；projection 重做沿用原请求与原执行权回执，取消投影已写入时保持原样（见 _close_projection）。
# 函数用途: 重做一批可重试的停止步骤，返回新冻结的停止项及仍待重做的步骤。
def _redo_stop_steps(agent, steps, tasks, closed_ids, signals) -> FrozenSubagentStops:
    manager = agent.subagents
    with manager.creation_guard():
        failed, deferred, closed, signals = [], [], {}, dict(signals)
        for step in steps:
            if step.stage != "authority":
                continue
            run_id = step.request.task.id
            try:
                if _control_identity(manager.load(run_id)) != _control_identity(step.request.task):
                    raise RuntimeConflictError("停止目标执行身份已变化，不能沿旧请求重做")
                # 与首次准备同序：先向原执行轮补发中断，再关闭执行权，关权后向排队中的待启动执行轮补发。
                signals[run_id] = signal_runner_attempt(run_id, step.request.task.runner_active_attempt_id)
                closed[run_id] = _close_authority(manager, step.request)
                signals[run_id] = _signal_queued_attempt(run_id, step.request.task.runner_active_attempt_id,
                                                         closed[run_id], signals[run_id])
            except Exception as exc:
                _note_stop_failure(failed, deferred, exc,
                                   replace(step, failure=_failure(run_id, exc, "subagent_stop.authority")))
        closed_ids = set(closed_ids) | {
            run_id for run_id, authority in closed.items() if authority.get("status") != "authority_absent"
        }
        by_id = {task.id: task for task in tasks}
        stops = [_freeze_closed_run(agent, step.request, closed[step.request.task.id], list(tasks), closed_ids,
                                    signals.get(step.request.task.id, "not_found"), failed, deferred, by_id)
                 for step in steps if step.stage == "authority" and step.request.task.id in closed]
        for step in steps:
            if step.stage != "projection":
                continue
            run_id = step.request.task.id
            try:
                step.report.update(_close_projection(agent, step.request, step.authority,
                                                     by_id=by_id, stop_receipt=step.report["stop_receipt"]))
            except Exception as exc:
                _note_stop_failure(failed, deferred, exc,
                                   replace(step, failure=_failure(run_id, exc, "subagent_stop.projection")))
        return _stop_batch(agent, stops, failed, deferred, tasks, closed_ids, signals)


# LLM: 只在锁外清理线程里按退避调用批次自带的重做入口；截止时刻由调用方在清理开始时定下，窗口为 0 时不重做。
#   每次重做后把新冻结的停止项连同当前仍待重做的步骤交给 clean，不等其它仍被拒绝的步骤；窗口耗尽或遇到不可重做错误时，
#   仍待重做的步骤如实计入失败，清理结果 ok=False。
# 函数用途: 重做可重试的停止准备步骤，返回 (重做新冻结的停止项, 失败项, 重做次数)。
def _redo_deferred_stops(batch: FrozenSubagentStops, deadline: float, clean: Callable[[tuple, tuple], None],
                         ) -> tuple[list[FrozenSubagentStop], list[dict[str, object]], int]:
    stops, failed = [], []
    deferred, redo = batch.deferred, batch.redo
    delay, attempts = SUBAGENT_STOP_REDO_BASE_SECONDS, 0
    while deferred and redo is not None and time.monotonic() + delay <= deadline:
        time.sleep(delay)
        delay = min(delay * 2, SUBAGENT_STOP_REDO_MAX_SECONDS)
        attempts += 1
        try:
            extra = redo()
        except Exception as exc:
            if deferrable_stop_error(exc):
                continue
            failed.append(_failure("", exc, "subagent_stop.redo"))
            break
        clean(extra.stops, extra.deferred)
        stops.extend(extra.stops)
        failed.extend(extra.failed)
        deferred, redo = extra.deferred, extra.redo
    failed.extend(deferred)
    return stops, failed, attempts


def _stop_scope_tasks(manager, requests, include_descendants, current):
    from ..memory_store.retention_scan_budget import RETENTION_SCAN_SLICE_ENTRIES
    from .manager import SubAgentManager, request_scope_runs, select_recovery_runs
    from .runner_session_liveness import runner_session_of

    if not isinstance(manager, SubAgentManager):
        return list(manager.list_runs())
    # 在原创建锁内重读授权身份；索引坏账必须在广播中断以前失败。
    selected = dict(current)
    if include_descendants:
        frontier = deque(selected)
        while frontier:
            page = [frontier.popleft() for _ in range(min(len(frontier), RETENTION_SCAN_SLICE_ENTRIES))]
            tasks = request_scope_runs(manager, page, "", None)
            frontier.extend(task.id for task in tasks if task.id not in selected)
            for task in tasks:
                selected.setdefault(task.id, task)
    # 已取齐原子树且没有进程外会话时，freeze_runner_stop 不会选择 PID，
    # 无需为宿主排他性再加载同一 owner 其它根的所有活跃运行。
    if any(request.kill_process for request in requests) and (
        not include_descendants or any(runner_session_of(task).get("in_process") is False for task in selected.values())
    ):
        # 共享宿主的其它活跃轮/未结清理仍参与排他性判定，终态后代保留在原停止范围。
        for task in select_recovery_runs(manager):
            selected.setdefault(task.id, task)
    return list(selected.values())


# LLM: 这些都是原 canonical 字段；不用进度版本作代次，也不把 projection 的空活动编号补成 later current。
# 函数用途: 比较已授权快照的亲属与执行身份，允许同轮新增孩子但拒绝停止后的换代请求。
def _control_identity(task: SubAgentTask) -> tuple:
    start = (task.attributes or {}).get("background_start") or {}
    cancel = (task.attributes or {}).get("cancel_subagents") or {}
    return (
        task.id, task.owner, task.parent_id, task.root_id, task.agent_thread_id,
        task.runner_active_attempt_id, task.runner_last_attempt_at, tuple(task.runner_abandoned_attempt_ids),
        start.get("launch_id"), start.get("attempt_id"), cancel.get("cancelled_at"),
    )


# LLM: 无 agent 参数，无法重新发现后代；逐项异常保留其它资源清理，原业务状态不由进程退出回写。
#   已冻结项立即清理，不等重做；只有投影仍待重做的项要等投影写下停止回执再清理（独占 runner 的工具退出证明要读它）。
#   redo_window_seconds>0 只由锁外异步清理线程传入，窗口从清理开始计，重做新冻结的项随到随清。
# 函数用途: 锁外清理固定批次，独占 runner 升级后仍活/身份不明必须失败，共享宿主不发信号。
def cleanup_subagent_stops(batch: FrozenSubagentStops, *, redo_window_seconds: float = 0.0) -> dict[str, object]:
    deadline = time.monotonic() + max(0.0, redo_window_seconds)
    reports, failed = [], list(batch.failed)
    clean = partial(_cleanup_frozen_stops, reports=reports, failed=failed)
    held: dict[str, FrozenSubagentStop] = {}

    # Neon P1-1：投影仍待重做的项先扣住——独占 runner 的工具退出证明要读投影写下的停止回执，先清理必然判成未确认；
    #   其余项照常立即清理。投影重做成功（不再出现在待重做里）的项随即放行。
    def release(stops, deferred) -> None:
        pending = ({str(row.get("run_id") or "") for row in deferred if row.get("context") == "subagent_stop.projection"}
                   if redo_window_seconds > 0 else set())
        for stop in stops:
            held[str(stop.report["run_id"])] = stop
        clean(tuple(held.pop(run_id) for run_id in tuple(held) if run_id not in pending))

    release(batch.stops, batch.deferred)
    try:
        redone, redo_failed, redo_attempts = _redo_deferred_stops(batch, deadline, release)
    finally:
        # 窗口耗尽、不可重做或异常时，仍扣着的项照样做物理清理；投影未写成的独占 runner 如实计未确认。
        clean(tuple(held.values()))
    failed.extend(redo_failed)
    _log_unconfirmed_stops(failed)
    # 重做之后不再有待重做步骤；未确认只看失败项与各冻结项的资源冻结错误。
    final = FrozenSubagentStops((*batch.stops, *redone), tuple(failed))
    result = {"ok": not final.unconfirmed, "cancelled": reports, "failed": failed, "skipped": []}
    if redo_attempts:
        result["redo_attempts"] = redo_attempts
    return result


# 诊断去重仅保留最近失败，避免动态 run_id 长期积累。调度退避由调用方持有。
# 仅保留最近 1024 条停止失败签名，避免去重表随历史运行无限增长。
_STOP_FAILURE_LOG_COUNT = 1024
_stop_failure_signatures = OrderedDict()
# 退避已到上限后已发过管理员结清提示的 (run_id → 失败签名)；同签名后续重试只记 DEBUG。
_stop_failure_escalations = OrderedDict()
_stop_failure_log_lock = Lock()
_stop_retry_logging = ContextVar("subagent_stop_retry_logging", default=None)
# 只靠本机观察无法自行确认的宿主/工具退出类失败：退避到上限后不再每拍告警；定时轮次由调度在同一时点自行结清
#   （scheduler.dispatch.settle_unconfirmed_cancellation：结果未确认、不重做、提醒一次），管理员可在对话里用治理工具提前结清。
_ADMIN_SETTLE_REASON_CODES = frozenset({
    "RUNNER_EXIT_UNCONFIRMED", "RUNNER_WORKER_EXIT_UNCONFIRMED", "RUNNER_TOOL_EXIT_UNCONFIRMED",
})
# 日志与模型可见的下一步：不让任何人去终端执行命令。
_ADMIN_SETTLE_NEXT_ACTION = ("scheduler_settles_round_as_uncertain"
                             " admin_chat_action=runtime_governance(action=settle_stale_attempts)")


@contextmanager
def subagent_stop_retry_logging(*, attempts: int, next_retry_s: float, backoff_saturated: bool = False):
    """为一次实际的调度重试传递尝试次数、下一次退避间隔，以及退避是否已到上限。"""
    token = _stop_retry_logging.set((attempts, next_retry_s, set(), backoff_saturated))
    try:
        yield
    finally:
        _stop_retry_logging.reset(token)


# LLM: 同签名去重只在无重试上下文时生效；调度重试照常告警，但退避到上限后、失败全属“无法自行确认退出”类时，
#   首次告警注明由调度自行结清（管理员可用对话治理动作提前结清），此后同 run 同签名只记 DEBUG，避免每 15 分钟无限刷屏。
#   签名变化或回到未饱和即恢复告警。
# 函数用途: 记录停止未确认的失败签名并按重试上下文决定告警级别。
def _log_unconfirmed_stops(failed):
    failures = {}
    for failure in failed:
        reason = failure.get("reason_code") or failure.get("error_code") or failure.get("error_type", "UNKNOWN_ERROR")
        run_id = str(failure.get("run_id") or "-")
        failures.setdefault(run_id, set()).add(reason)
    retry = _stop_retry_logging.get()
    attempts, next_retry_s, emitted, saturated = retry if retry is not None else (1, 0.0, set(), False)
    for run_id, reasons in failures.items():
        signature = tuple(sorted(reasons))
        key = (run_id, signature)
        escalated = saturated and run_id != "-" and set(signature) <= _ADMIN_SETTLE_REASON_CODES
        with _stop_failure_log_lock:
            previous = _stop_failure_signatures.get(run_id)
            _stop_failure_signatures[run_id] = signature
            _stop_failure_signatures.move_to_end(run_id)
            if len(_stop_failure_signatures) > _STOP_FAILURE_LOG_COUNT:
                _stop_failure_signatures.popitem(last=False)
            repeated = escalated and _stop_failure_escalations.get(run_id) == signature
            if escalated:
                _stop_failure_escalations[run_id] = signature
                _stop_failure_escalations.move_to_end(run_id)
                if len(_stop_failure_escalations) > _STOP_FAILURE_LOG_COUNT:
                    _stop_failure_escalations.popitem(last=False)
            elif retry is not None:
                _stop_failure_escalations.pop(run_id, None)
        if key in emitted or (previous == signature and retry is None):
            continue
        emitted.add(key)
        message = "SUBAGENT_STOP_UNCONFIRMED run_id=%s reason_code=%s attempts=%d next_retry_s=%.3f"
        values = [run_id, ",".join(signature), attempts, next_retry_s]
        if escalated:
            message += " escalation=self_settle_at_backoff_saturation next_action=%s"
            values.append(_ADMIN_SETTLE_NEXT_ACTION)
        log = logging.getLogger(__name__)
        (log.debug if repeated else log.warning)(message, *values)


# LLM: 逐项异常只记入失败，不中断其它停止项；共享宿主不发信号，独占 runner 升级后仍活或身份不明必须失败。
# 函数用途: 清理一组已冻结的子代理停止项（资源与 runner），把报告与失败项追加到调用方的列表。
def _cleanup_frozen_stops(stops, *, reports: list, failed: list) -> None:
    def cleanup(stop):
        report = dict(stop.report)
        failed = []
        if "activity_failure" in report:
            failed.append(report.pop("activity_failure"))
        try:
            report["resources"] = process_resources.cleanup_process_stop(stop.resources) if stop.resources is not None else {"status": "not_requested"}
            if report["resources"].get("background_confirmed") is False:
                failed.append({
                    "run_id": report["run_id"], "cancellation_attempted": True,
                    "error_code": "BACKGROUND_STOP_UNCONFIRMED",
                })
        except Exception as exc:
            failed.append(_failure(str(report["run_id"]), exc, "subagent_stop.cleanup_resources"))
        try:
            authority_absent = (report.get("runtime_authority") or {}).get("status") == "authority_absent"
            pid_report = (cleanup_runner_stop(stop.runner, strict_exit=True) if authority_absent
                          else cleanup_runner_stop(stop.runner))
            runner_status = stop.runner.report.get("status")
            legacy_exit = (_legacy_exit_report(stop.legacy_exit)
                           if authority_absent and report["thread_interrupt"] != "attempt_signaled" else None)
            if legacy_exit is not None:
                # 停止前已终态的旧记录：记录过的宿主全部确证退出且会话均已自行收尾，按原退出口径确认，零信号。
                pid_report = {**pid_report, **legacy_exit}
            elif runner_status == "cooperative_requested":
                if (not authority_absent and pid_report.get("host_exited") is False
                        and pid_report.get("identity_confirmed") is True):
                    if len(stops) == 1:
                        pid_report.update(escalate_exclusive_runner_stop(stop.runner))
                    else:
                        pid_report.update((yield from cancellation_hosts.runner_stop_steps(stop.runner)))
                if pid_report.get("host_exited") is not True:
                    failed.append({
                        "run_id": report["run_id"], "cancellation_attempted": True,
                        "error_code": "RUNNER_WORKER_STILL_ALIVE" if (
                            pid_report.get("host_exited") is False and pid_report.get("identity_confirmed") is True
                        ) else "RUNNER_WORKER_EXIT_UNCONFIRMED",
                    })
                elif stop.runner.cleanup_unconfirmed and pid_report.get('tools_exit_confirmed') is not True:
                    failed.append({'run_id': report['run_id'], 'cancellation_attempted': True,
                                   'error_code': 'RUNNER_TOOL_EXIT_UNCONFIRMED'})
            elif runner_status == "identity_unavailable":
                failed.append({
                    "run_id": report["run_id"], "cancellation_attempted": True,
                    "error_code": "RUNNER_WORKER_EXIT_UNCONFIRMED",
                })
            if (authority_absent and (report["thread_interrupt"] == "attempt_signaled" or (
                    runner_status not in {"cooperative_requested", "identity_unavailable"}
                    and pid_report.get("status") not in {"no_pid", "exited", "instance_replaced"}
            ))):
                failed.append({
                    "run_id": report["run_id"], "cancellation_attempted": True,
                    "error_code": "RUNNER_EXIT_UNCONFIRMED",
                })
            if report["thread_interrupt"] != "not_found" or pid_report.get("status") == "no_pid":
                pid_report["thread_interrupt"] = report["thread_interrupt"]
            report["pid_report"] = pid_report
        except Exception as exc:
            failure = _failure(str(report["run_id"]), exc, "subagent_stop.cleanup_runner")
            if stop.runner.report.get("status") in {"cooperative_requested", "identity_unavailable"}:
                # 观察或升级异常不能丢掉 runner 未确认这一结构化事实；异常详情仍由原错误报告保留。
                failure["error_code"] = "RUNNER_WORKER_EXIT_UNCONFIRMED"
                report["pid_report"] = {**stop.runner.report, "host_exited": False, "identity_confirmed": False}
            failed.append(failure)
        if stop.confirm_cleanup is not None and "cancel_status" in report and not failed:
            try:
                pty = (report.get("resources") or {}).get("pty") or {}
                if pty.get("status") not in {None, "not_selected"}:
                    failed.append({"run_id": report["run_id"], "cancellation_attempted": True,
                                   "error_code": "ORPHAN_PTY_EXIT_UNCONFIRMED"})
                elif not stop.resources or not (stop.resources.background_freeze_error or stop.resources.pty_request_error):
                    stop.confirm_cleanup()
            except Exception as exc:
                failed.append(_failure(str(report["run_id"]), exc, "subagent_stop.confirm_cleanup"))
        return report, failed

    for report, failures in cancellation_hosts.finish_runner_stops(cleanup(stop) for stop in stops):
        reports.append(report)
        failed.extend(failures)


def _orphan_stop_identity(task: SubAgentTask, authority: dict) -> dict:
    start = (task.attributes or {}).get("background_start") or {}
    return {
        "run_id": task.id, "owner": task.owner, "root_id": task.root_id, "parent_id": task.parent_id,
        "attempt_id": str(authority.get("attempt_id") or ""),
        "last_attempt_at": task.runner_last_attempt_at, "launch_id": str(start.get("launch_id") or ""),
    }


def _confirm_orphan_cleanup(manager, request, authority) -> None:
    """只有原范围的正向物理证明可以撤下规范未结标记。"""
    identity = _orphan_stop_identity(request.task, authority)
    session_keys = ("run_id", "attempt_id", "session_id", "worker_pid", "worker_birth_token", "process_epoch")
    frozen_session = runner_session_of(request.task)

    def confirm(current: SubAgentTask) -> None:
        attrs = current.attributes or {}
        pending = attrs.get("orphan_stop_pending")
        if (_orphan_stop_identity(current, authority) != identity
                or current.runner_active_attempt_id not in ("", identity["attempt_id"])
                or (pending is not None and (not isinstance(pending, dict) or pending.get("identity") != identity))):
            raise RuntimeConflictError("缺权威取消的原执行身份已变化，保留未结责任并核对原执行轮")
        session = runner_session_of(current)
        if any(session.get(key) != frozen_session.get(key) for key in session_keys):
            raise RuntimeConflictError("缺权威取消的原执行身份已变化，保留未结责任并核对原执行轮")
        if pending is not None:
            current.attributes = {key: value for key, value in attrs.items() if key != "orphan_stop_pending"}

    with manager.creation_guard():
        if manager.runtime_db is None or manager.runtime_db.agent_run_for_run_id(request.task.id) is not None:
            raise RuntimeConflictError("缺权威取消的执行账已变化，需重新核对原 run")
        manager.mutate(request.task.id, confirm, defer_projection=True)


# 函数用途: 原会话可能在第一次核证之后才转入历史。只认冻结的同一轮、同一会话，绝不借后继的退出。
def _recorded_runner_exit(task, attempt, sid, receipt):
    if sid:
        wanted = [sid]
    else:
        if (receipt.get("schema") != "runner-stop.v1" or receipt.get("run_id") != task.id
                or receipt.get("attempt_id") != attempt):
            return "unknown"
        wanted = receipt.get("runner_session_ids")
        if not isinstance(wanted, list) or any(not isinstance(key, str) or not key for key in wanted):
            return "unknown"
    current = runner_session_of(task)
    sessions = {}
    if (current.get("run_id") == task.id and current.get("attempt_id") == attempt
            and current.get("session_id") in wanted):
        sessions[current["session_id"]] = current
    missing = set(wanted).difference(sessions)
    if missing or not wanted:
        history = (task.attributes or {}).get("runner_session_history", [])
        if not isinstance(history, list):
            return "unknown"
        for item in history:
            if (isinstance(item, dict) and item.get("run_id") == task.id and item.get("attempt_id") == attempt
                    and isinstance(item.get("session_id"), str) and item["session_id"] in missing):
                sessions[item["session_id"]] = item
    observed = False
    for key in wanted:
        item = sessions.get(key)
        if (not item or item.get("schema_version") != "runner_session_pool.v1"
                or item.get("status") not in ("completed", "failed")):
            return "unknown"
        ended = item.get("ended_at")
        started = item.get("started_at", 0)
        if not (type(ended) in (int, float) and math.isfinite(ended) and type(started) in (int, float)
                and math.isfinite(started) and ended > 0 and ended >= started):
            return "unknown"
        observed |= item.get("exit_evidence") == "worker_identity_gone"
    if (runner_attempt_occupies_slot(task.id, attempt)
            or is_interruptible_registered(f"subagent-runner-attempt:{task.id}:{attempt}")):
        return "unknown"
    return "observed" if observed else "original"


# 函数用途: 按定位文件和规范正文的两份代次读取原任务，未退出者每次照常核对物理身份。
def checkpoint_stopped_runner(manager, run_id, attempt, sid, *, now):
    """核销已撤权的精确 runner 会话；不依据心跳年龄推测物理退出。"""

    run_id = validate_opaque_id(run_id, kind="run_id")
    storage = manager.persistence
    task = storage._cached_run_ref(run_id, storage.workspace / run_id / "task.json")
    if task.id != run_id:
        return "unknown"
    attrs = task.attributes or {}
    session = runner_session_of(task)
    receipt = (attrs.get("cancel_subagents") or {}).get("stop_receipt") or {}
    pid, birth = session.get("worker_pid"), session.get("worker_birth_token")
    if (session.get("schema_version") != "runner_session_pool.v1" or session.get("run_id") != run_id
            or session.get("attempt_id") != attempt or sid and session.get("session_id") != sid
            or not sid and session.get("session_id") not in (receipt.get("runner_session_ids") or ())
            or session.get("status") in ("completed", "failed")):
        return _recorded_runner_exit(task, attempt, sid, receipt)
    if (task.status != "CANCELLED" or session.get("session_id") not in (receipt.get("runner_session_ids") or ())
            or receipt.get("pid") and (receipt["pid"], receipt.get("birth_token")) != (pid, birth)
            or receipt.get("launch_id") and receipt["launch_id"] != session.get("launch_id")
            or session.get("status") not in {"starting", "running"} or not runner_session_matches_stop(task, session)
            or runner_attempt_occupies_slot(run_id, attempt)
            or is_interruptible_registered(f"subagent-runner-attempt:{run_id}:{attempt}")
            or not observed_process_identity_gone(pid, birth)):
        return "unknown"
    repo = manager.runtime_db
    row = repo.runner_attempt_stop_status(run_id, attempt)
    if (row is None or row["current_attempt_id"] != attempt or row["status"] != "cancelled"
            or not _runner_never_started_handler(manager, receipt)):
        # worker 消失不证明由它启动的外部工具已经退出。
        return "unknown"
    observation = {**session, "ended_at": now, "status": "failed", "exit_evidence": "worker_identity_gone"}
    return ("observed" if manager.persistence.save_runner_session(
        run_id, observation, now=now, verify_exit_identity=True) else "unknown")


def _runner_never_started_handler(manager, authority) -> bool:
    """撤权后按原attempt索引证明没有handler启动；无需安装日志，缺权威不能当空闲。"""
    repo = getattr(manager, 'runtime_db', None)
    attempt_id = authority.get('attempt_id')
    if repo is None or not attempt_id or not callable(getattr(repo, '_runtime_connection', None)):
        return False
    try:
        with repo._runtime_connection() as conn:
            attempt = conn.execute('SELECT attempt_id FROM agent_attempts WHERE attempt_id = ?', (attempt_id,)).fetchone()
            if attempt is None:
                return False
            return conn.execute('SELECT 1 FROM tool_operations WHERE attempt_id = ? AND handler_started_at > 0 LIMIT 1',
                                (attempt_id,)).fetchone() is None
    except (OSError, ValueError, TypeError, RuntimeError, sqlite3.Error):
        return False


# LLM: 单点宿主控制不扩大到后代；仍使用同一准备/清理边界，未托管模式不伪造数据库权限。
# 函数用途: 停止一个已授权子代理，供来源生命周期等精确宿主调用方使用。
def cancel_subagent_task(agent: object, request: CancelSubagentTaskRequest) -> dict[str, object]:
    return _cancel_selected(agent, request, include_descendants=False)


# LLM: 分支取消从同一个原快照固定整棵后代树；不在清理后重扫后来创建的孩子。
# 函数用途: 停止一个已授权子代理及其原后代，供模型和用户控制入口使用。
def cancel_subagent_tree(agent: object, request: CancelSubagentTaskRequest) -> dict[str, object]:
    return _cancel_selected(agent, request, include_descendants=True)


# LLM: 原根结果与后代结果只做投影；失败不能让工具结果声称完整停止。
# 函数用途: 将固定批次结果转换为既有单目标取消回执。
def _cancel_selected(agent: object, request: CancelSubagentTaskRequest, *, include_descendants: bool) -> dict[str, object]:
    batch = prepare_subagent_stops(agent, [request], include_descendants=include_descendants)
    return cleanup_subagent_tree(batch, request.task.id)


# LLM: 只按原根 ID 投影已经冻结的结果；资源清理期间不发现新任务，不更改业务历史。
# 函数用途: 完成一个固定分支的清理并区分原根与原后代结果。
def cleanup_subagent_tree(batch: FrozenSubagentStops, root_id: str) -> dict[str, object]:
    result = cleanup_subagent_stops(batch)
    root = next((row for row in result["cancelled"] if row["run_id"] == root_id), {"run_id": root_id})
    return {
        **root, "ok": result["ok"],
        "descendants": {"cancelled": [row for row in result["cancelled"] if row is not root],
                        "failed": result["failed"], "skipped": []},
    }


# LLM: C 内从 RuntimeDB 读取原 current；旧 canonical active 只可指向原轮或未激活 pending，数据库事务再次确认。
# 函数用途: 关闭一个任务的原执行权；文件模式固定原预留供投影撤销，已终态或 UNKNOWN 的历史保持原样。
def _close_authority(manager: object, request: CancelSubagentTaskRequest) -> dict[str, object]:
    task, repo = request.task, manager.runtime_db
    attrs = task.attributes or {}
    record = attrs.get("background_start") or {}
    if repo is None and not request.authority_absent:
        return {"status": "not_managed", "run_id": task.id, "attempt_id": str(record.get("attempt_id") or "")}
    if repo is None:
        raise RuntimeConflictError("原 RuntimeDB 已不可用，不能复核子代理执行权缺行")
    row = repo.agent_run_for_run_id(task.id)
    if request.authority_absent:
        if row is not None:
            raise RuntimeConflictError("子代理执行权已重新出现，需重新授权后再停止")
        cancelled = attrs.get("cancel_subagents") or {}
        attempt_id = task.runner_active_attempt_id or cancelled.get("abandoned_attempt_id") or record.get("attempt_id")
        return {"status": "authority_absent", "run_id": task.id, "attempt_id": str(attempt_id or "")}
    if row is None:
        raise RuntimeConflictError("子代理缺少执行权记录，需在原请求范围内重新授权后再停止")
    current_id = str(row["current_attempt_id"] or "")
    active_id = str(task.runner_active_attempt_id or "")
    pending_only = bool(active_id and active_id != current_id)
    task_run = repo.get_task_run(str(row["task_run_id"]))
    target = RuntimeCancellationTarget(str(task_run["task_id"]) if task_run else "", task.id, row["agent_run_id"], current_id)
    if pending_only:
        attempt = repo.get_attempt(current_id)
        if attempt is None or attempt["status"] != "pending" or attempt["ended_at"]:
            raise RuntimeCancellationConflict(target, "stale_attempt")
    return cancel_runtime_run(
        repo, target, reason=request.reason, source=request.source, pending_only=pending_only,
    )


def _stop_receipt_with_sessions(receipt, task, attempt_id):
    """在撤权的规范行写锁内冻结本轮已发表的会话。只有明确空列表才证明没有发表。"""
    result = dict(receipt or {})
    if (not attempt_id or not task.id or result.get("schema") != "runner-stop.v1"
            or result.get("run_id") != task.id or result.get("attempt_id") != attempt_id):
        return result
    attrs = task.attributes or {}
    history = attrs.get("runner_session_history", [])
    if not isinstance(history, list):
        return result
    sessions = [*history, attrs["runner_session"]] if "runner_session" in attrs else history
    ids = set()
    for session in sessions:
        if (not isinstance(session, dict) or session.get("run_id") != task.id
                or not isinstance(session.get("attempt_id"), str) or not session["attempt_id"]
                or not isinstance(session.get("session_id"), str) or not session["session_id"]):
            return result
        if session["attempt_id"] == attempt_id:
            ids.add(session["session_id"])
    result["runner_session_ids"] = sorted(ids)
    return result


# LLM: 已完成/失败或 UNKNOWN 不改业务终态和执行锁；文件接纳即便处于业务终态也须撤销，DB 事务早已退出。
#   显式 PAUSED/ABANDONED 投影只核同一代 requested 回执后改写这一 run，不写 cancel_subagents、取消失败类型或取消经验；
#   暂停保留未决授权申请、必要输入和原 runner 会话句柄，句柄由原宿主收尾随正向清理证明结束。
# 函数用途: 暂停精确子目标、取消其必要输入并记录投影；兄弟输入和既有业务终态保持。
def _close_projection(agent: object, request: CancelSubagentTaskRequest, authority: dict, *, by_id, stop_receipt=None,
                      confirm_quiescent=None, cleanup_report=None) -> dict[str, object]:
    task = request.task
    projection = request.projection
    now, closed_requests = time.time(), []
    attempt_id = str(task.runner_active_attempt_id or authority.get("attempt_id") or "")
    findings_ledger, findings_recorded = _findings_ledger_snapshot(task)
    preserved = _projection_preserved(request, authority)
    authority_absent = authority.get("status") == "authority_absent"
    orphan_identity = _orphan_stop_identity(task, authority) if authority_absent else None
    applied = [True]

    # LLM: reducer 只操作最新 canonical 行，不能从旧 task 覆盖并发字段；UNKNOWN 不经过此写路径。
    #   S1 重做：上一次尝试已写入同一取消投影（失败发生在其后的步骤）时原样保留，不重写取消记录、不重复记工作日志。
    # 函数用途: 撤销原文件启动，把可停止任务收为请求的投影；保留业务终态和废弃轮记录。
    def close(current: SubAgentTask) -> None:
        if confirm_quiescent is not None:
            confirm_quiescent(current)
        applied[0] = not (not preserved and projection == TaskStatus.CANCELLED.value
                          and _cancel_projection_applied(current, attempt_id))
        if not applied[0] and not authority_absent:
            return
        if current.runner_active_attempt_id != task.runner_active_attempt_id:
            raise RuntimeConflictError("取消投影的执行轮发生变化")
        if authority_absent:
            attrs = current.attributes or {}
            pending = attrs.get("orphan_stop_pending")
            if (_orphan_stop_identity(current, authority) != orphan_identity
                    or (pending is not None and (not isinstance(pending, dict) or pending.get("identity") != orphan_identity))):
                raise RuntimeConflictError("缺权威取消的执行身份已变化，不能沿旧回执投影")
            if pending is None:
                current.attributes = {
                    **attrs, "orphan_stop_pending": {
                        "identity": orphan_identity, "stop_receipt": _stop_receipt_with_sessions(stop_receipt, current, attempt_id),
                    },
                }
            if not applied[0]:
                return
        if agent.subagents.runtime_db is None:
            from .file_runner_start import revoke_file_runner_start

            revoke_file_runner_start(current)
        if preserved:
            return
        attrs = dict(current.attributes or {})
        control = attrs.get(TASK_CONTROL_ATTR) if isinstance(attrs.get(TASK_CONTROL_ATTR), dict) else {}
        if projection != TaskStatus.CANCELLED.value and (
            control.get("state") != "requested" or control.get("target_status") != projection
            or int(control.get("generation") or 0) != request.control_generation
        ):
            raise RuntimeConflictError("任务控制回执已变化，不能沿旧回执投影")
        if attempt_id and attempt_id not in current.runner_abandoned_attempt_ids:
            current.runner_abandoned_attempt_ids.append(attempt_id)
        if projection == TaskStatus.CANCELLED.value:
            # 冻结批次已包含原直属快照；不在取消锁中读盘，也不沿用上轮结果。
            if preview := terminal_snapshot(terminal_lessons(current, [], by_id)):
                attrs["completion_lessons"] = preview
            else:
                attrs.pop("completion_lessons", None)
            closed_requests.extend(_close_pending_capability_requests(current, request.reason))
            attrs["cancel_subagents"] = {
                "cancel_status": "CANCELLED", "source": request.source, "reason": request.reason,
                "cancelled_at": now, "previous_status": str(current.status), "previous_failure_type": str(current.failure_type),
                "abandoned_attempt_id": attempt_id, "closed_capability_request_ids": closed_requests,
                "findings_ledger": findings_ledger, "findings_recorded": findings_recorded,
                "stop_receipt": _stop_receipt_with_sessions(stop_receipt, current, attempt_id),
            }
            session = attrs.get("runner_session")
            if isinstance(session, dict):
                # 逻辑取消不证明宿主或前台命令已退出；原会话由同attempt宿主收尾。
                attrs["runner_session"] = dict(session)
            current.failure_type, current.ended_at = FailureType.CANCELLED.value, now
        else:
            if projection == TaskStatus.ABANDONED.value:
                closed_requests.extend(_close_pending_capability_requests(current, request.reason, label="subagent_abandoned"))
                current.ended_at = now
            else:
                current.failure_type, current.ended_at = "", 0.0
            attrs[TASK_CONTROL_ATTR] = {
                **control, "state": "applied", "applied_at": now, "runtime_authority": str(authority.get("status") or ""),
                "abandoned_attempt_id": attempt_id, "closed_capability_request_ids": closed_requests,
                "findings_ledger": findings_ledger, "findings_recorded": findings_recorded,
            }
        current.attributes = attrs
        current.status = projection
        current.updated_at = now
        current.runner_active_attempt_id = ""

    if confirm_quiescent is not None:
        # 维护只结清已静止的原代，不发进程信号。提交后立即走同版索引和投影发表。
        task = agent.subagents.mutate(task.id, close, expected_revision=task.state_revision)
    elif authority_absent or not preserved or agent.subagents.runtime_db is None:
        # 主任务冻结批次在最外层创建锁退出后发表。独立取消仍交后台重放，不等待正在发表的创建投影。
        task = agent.subagents.mutate(task.id, close, defer_projection=cleanup_report is None)
    if not preserved and applied[0]:
        def append_activity():
            label = "cancel_subagents" if projection == TaskStatus.CANCELLED.value else "task_control"
            agent.subagents.actions._append_task_work_log(task, f"{label}: status={projection} reason={request.reason}")
            if projection == TaskStatus.CANCELLED.value:
                _record_cancelled_lesson_status(task, attempt_id, now)

        def finish_activity(_failure_in_guard):
            try:
                append_activity()
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                cleanup_report["activity_failure"] = _failure(task.id, exc, "subagent_stop.projection")

        if cleanup_report is None or not defer_until_creation_guards_exit(finish_activity):
            append_activity()
    transition_delegated_goal(agent.subagents, task, expected_status="active", status="paused")
    link = _sync_cancelled_conversation_link(agent, task.id, _LINK_STATUS_BY_PROJECTION[projection]) if not preserved else {"status": "preserved"}
    if (not preserved and projection != TaskStatus.PAUSED.value) or task.status == "CANCELLED":
        from ..conversation.input_dependencies import cancel_task_inputs
        cancel_task_inputs(agent, task.root_id, run_id=task.id)
    return {
        "status": task.status, "cancel_status": "preserved" if preserved else projection,
        "abandoned_attempt_id": attempt_id if not preserved else "", "conversation_link": link,
        "findings_ledger": findings_ledger, "findings_recorded": findings_recorded,
    }


# 函数用途: 判断最新 canonical 行是否已带同一执行轮的取消投影（重做时据此保持原样）。
def _cancel_projection_applied(current: SubAgentTask, attempt_id: str) -> bool:
    cancel = (current.attributes or {}).get("cancel_subagents")
    return (current.status == TaskStatus.CANCELLED.value and not current.runner_active_attempt_id
            and isinstance(cancel, dict) and cancel.get("abandoned_attempt_id") == attempt_id)


# 父会话链接的投影状态；interrupted 只允许显式恢复，任何 runner 不得据此隐式重启。
_LINK_STATUS_BY_PROJECTION = {
    TaskStatus.CANCELLED.value: "cancelled",
    TaskStatus.PAUSED.value: "interrupted",
    TaskStatus.ABANDONED.value: "abandoned",
}


# LLM: 原取消只在本次确认关闭执行权（或未托管）且非已关闭终态时投影；显式放弃也接受运行账早已失败/取消的 run，
#   但 UNKNOWN 与运行账已完成必须原样保留；暂停与原取消同口径，不覆盖已结束的执行权。
# 函数用途: 判断这次停止是否只能保留原状态而不写投影。
def _projection_preserved(request: CancelSubagentTaskRequest, authority: dict) -> bool:
    if request.task.status in SUBAGENT_RECOVERY_CLOSED_STATUSES:
        return True
    status = str(authority.get("status") or "")
    if request.projection == TaskStatus.ABANDONED.value:
        return status in {"unknown_preserved", "done"}
    return status not in {"cancelled", "not_managed", "authority_absent"}


# LLM: 状态投影只更新既有链接，不创造新 task；异常交给批次回执，不能伪造同步完成。
# 函数用途: 让父会话的原子任务链接显示停止投影。
def _sync_cancelled_conversation_link(agent: object, task_id: str, status: str = "cancelled") -> dict[str, object]:
    store = getattr(agent, "conversation_store", None)
    if store is None:
        return {"status": "unavailable"}
    link = store.tasks.update_status({"task_id": task_id, "status": status})
    return {"status": "updated" if link is not None else "not_linked"}


# LLM: 仅读取原任务声明的结论账地址，不以内容判定成功或产生额外产物。
# 函数用途: 在取消回执中保留已记录结论的地址和数量。
def _findings_ledger_snapshot(task: SubAgentTask) -> tuple[str, int]:
    path = str(task.agent_run_findings_jsonl or "")
    if not path:
        return "", 0
    try:
        with open(path, encoding="utf-8") as handle:
            return path, sum(1 for line in handle if line.strip())
    except OSError:
        return path, 0


# LLM: 取消也必须按结构化状态在 lesson 账本记一笔（标明 cancelled），不靠文字判断；账本路径来自任务记录字段，
#   写入失败只记日志，绝不能影响取消本身。状态行按 (run, cancelled) 幂等，同一 run 只记一次。
# 函数用途: 给被取消的 run 的经验账本追加一行 run_status=cancelled。
def _record_cancelled_lesson_status(task: SubAgentTask, attempt_id: str, now: float) -> None:
    ledger = str(getattr(task, "agent_run_lessons_jsonl", "") or "").strip()
    if not ledger:
        return
    try:
        append_run_status(
            Path(ledger),
            LessonIdentity(run_id=task.id, attempt_id=attempt_id, task_id=str(getattr(task, "root_id", "") or task.id)),
            "cancelled",
            created_at=now,
        )
    except Exception:  # noqa: BLE001 - 可选账本写入失败不得阻断取消收口。
        logging.getLogger(__name__).warning("取消时写入 lesson 账本状态失败: run_id=%s", task.id)


# LLM: 取消仅关闭仍需父级裁决的原能力申请，不授予能力、不创建新的申请或裁决记录。
# 函数用途: 收起本次已停止任务的未决申请，避免继续等待父级处理。
def _close_pending_capability_requests(task: SubAgentTask, reason: str, *, label: str = "subagent_cancelled") -> list[str]:
    closed = []
    for request in task.capability_requests or []:
        if capability_request_requires_parent_resolution(request.status):
            request.status = "CLOSED"
            request.constraints = {**(request.constraints or {}), "denial_reason": f"{label}: {reason}"}
            closed.append(request.id)
    return closed


# LLM: 只消费已读取的 canonical parent_id，不在遍历中重新查询，也不将展示 projection 作为亲属来源。
# 函数用途: 从同一创建事务的记录中列出原根及后代，抵御坏数据循环。
def subtree_run_ids(tasks: list[SubAgentTask], root_id: str) -> list[str]:
    by_id = {task.id: task for task in tasks}
    return list(_subtree_ids(by_id, _subtree_children(tasks), root_id, set()))


def _subtree_children(tasks):
    children: dict[str, list[str]] = {}
    for task in tasks:
        children.setdefault(task.parent_id, []).append(task.id)
    return children


def _subtree_ids(by_id, children, root_id, seen):
    pending = [root_id]
    while pending:
        run_id = pending.pop()
        if run_id in seen:
            continue
        seen.add(run_id)
        if run_id in by_id:
            yield run_id
        pending.extend(reversed(children.get(run_id, [])))


# LLM: 有副作用准备阶段的错误统一保留 attempted，不改写成未开始；日志本身不授予重试执行权。
# 函数用途: 为部分失败提供原 run 与结构化诊断，供控制入口和受保护日志核对。
def _failure(run_id: str, exc: Exception, context: str) -> dict[str, object]:
    return {"run_id": run_id, "cancellation_attempted": True, **runtime_error_report(exc, context=context)}
