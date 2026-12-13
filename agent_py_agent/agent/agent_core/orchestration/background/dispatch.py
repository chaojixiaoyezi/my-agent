
from __future__ import annotations

# 模块用途: 将子代理交给原进程或线程执行，绑定可信排队 owner 并保存原启动回执、失败与结果。
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from contextlib import ExitStack
from contextvars import Context
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from ....backends.provider_headers import provider_agent_owner_scope
from ....common.cancellation import cancellation_requested
from ....common.fast_dataclass import fast_frozen, fast_replace
from ....common.fast_time import utc_iso_from_ns, utc_now_iso
from ....common.process_spawn import spawn_popen
from ....common.queued_launch_registry import hold_queued_launch, release_queued_launch
from ....common.value_parsing import bool_value
from ....concurrency.interrupt import is_interrupted, register_interruptible
from ....contracts.diagnostics import redact_diagnostic_text
from ....runtime_context import current_subagent_run_id
from ....runtime_errors import compact_error_message, runtime_error_report
from ....subagents.models import SUBAGENT_HANDLED_TERMINAL_STATUSES, FailureType, task_status_in
from ....subagents.reports import DispatchReport
from ..create_constraints import dispatchable_tasks
from ..dispatch.conversation_lifecycle_gate import conversation_lifecycle_decisions
from ..dispatch.params import DispatchExecutionPlan, DispatchParams
from ..dispatch.tool_helpers import _dispatch_capability_config

_BACKGROUND_LAUNCH_PREFIX = "subagent-start-"
# 每个代理保留的近期已完成后台派发历史条数。
_BACKGROUND_DISPATCH_HISTORY_LIMIT = 64
_BACKGROUND_DISPATCH_REGISTRY_LOCK = threading.Lock()
# 冻结原生 Thread 类型与启动函数（兼容 health_metrics.install_thread_start_counter 的 __wrapped__），
# 仅在旧单测显式 monkeypatch dispatch.threading.Thread / Thread.start 时回退裸线程测试接缝。
_NATIVE_THREAD_TYPE = threading.Thread
_NATIVE_THREAD_START = getattr(threading.Thread.start, "__wrapped__", threading.Thread.start)


@fast_frozen
@dataclass(frozen=True, slots=True, weakref_slot=True)
class _BackgroundDispatchRequest:
    agent: object
    run_ids: list[str]
    launch_id: str
    router: object
    cfg: object
    params: DispatchParams
    backend_override: object | None = None
    root_id: str = ""


@dataclass(frozen=True)
class _ProcessStartupFailureRequest:
    agent: object
    dispatch: _BackgroundDispatchRequest
    process: subprocess.Popen
    returncode: int
    mark_errors: list[dict[str, object]]


# LLM: expected_attempt_ids 只接受宿主关键字，不能从模型 request_params 读取；进程启动在 creation 锁外。
#   宿主停机已关闭本进程模型调用准入时（J17 栅栏，见 _host_shutdown_refusal）一律不启动：session 收尾续派、孤儿复活、
#   卡住扫描、控制入口和建子代理的自动启动都经这里，run 保持原状态，重启后由新进程照常续派。
# 函数用途: 自动启动可执行的子代理，保留每个运行的启动回执。
#   retry_failed=True 仅供 RF-W2 供应类失败重派：调用方已用同一候选门核过重试资格，FAILED/TIMEOUT/BLOCKED 的
#   同一 run 也走本入口的停机/生命周期门与 durable 启动；后台批次内的候选收集仍会复核一次。
def auto_start_tasks(
    agent, tasks: list, request_params: dict[str, object], *,
    expected_attempt_ids: dict[str, str] | None = None,
    retry_failed: bool = False,
) -> dict[str, object]:
    skipped_run_ids = [_safe_task_id(task) for task in tasks if _safe_task_id(task)]
    if (refusal := _host_shutdown_refusal(skipped_run_ids)) is not None:
        return refusal
    if (refusal := _stop_fenced_refusal(agent, tasks, skipped_run_ids)) is not None:
        return refusal
    dispatchable = dispatchable_tasks(tasks)
    if retry_failed:
        from ....subagents.models import SUBAGENT_RETRYABLE_FAILURE_STATUSES, task_status_in

        kept = {id(task) for task in dispatchable}
        dispatchable = [task for task in tasks if id(task) in kept or task_status_in(
            getattr(task, "status", ""), SUBAGENT_RETRYABLE_FAILURE_STATUSES)]
    if bool_value(request_params.get("defer_start"), default=False):
        run_ids = [_safe_task_id(task) for task in dispatchable if _safe_task_id(task)]
        return {"status": "deferred", "run_ids": run_ids, "reason": "defer_start=true"}
    startable = [task for task in dispatchable if not _task_defer_start(task)]
    deferred_run_ids = [_safe_task_id(task) for task in dispatchable if _task_defer_start(task) and _safe_task_id(task)]
    decisions = conversation_lifecycle_decisions(agent, startable)
    held = [
        decisions[_safe_task_id(task)].payload()
        for task in startable
        if not decisions[_safe_task_id(task)].allowed
    ]
    startable = [task for task in startable if decisions[_safe_task_id(task)].allowed]
    run_ids = [_safe_task_id(task) for task in startable if _safe_task_id(task)]
    if not run_ids:
        status = "deferred" if deferred_run_ids else "blocked" if held else "not_needed"
        reason = "item.defer_start=true" if deferred_run_ids else "conversation_lifecycle_gate" if held else ""
        return {
            "status": status,
            "run_ids": [],
            "deferred_run_ids": deferred_run_ids,
            "skipped_run_ids": skipped_run_ids,
            "reason": reason,
            "conversation_gate": held,
        }
    if not callable(getattr(agent, "dispatch_subagents", None)):
        return {"status": "unavailable", "run_ids": run_ids, "reason": "agent has no dispatch_subagents"}
    # 结构化前置闸:subagents.workspace 必须是真实路径类型(str/Path)才允许后台派工。
    # 否则(测试里的 mock agent、坏对象)派工线程会把启动日志按对象的 fspath 落成相对路径,
    # 写进当前工作目录任意位置(实锤:MagicMock.__fspath__ 默认值把 repo 里写出
    # MagicMock/mock.subagents.workspace/... 目录树),还白起真线程。
    workspace = getattr(getattr(agent, "subagents", None), "workspace", None)
    if workspace is not None and not isinstance(workspace, (str, Path)):
        return {"status": "unavailable", "run_ids": run_ids, "reason": "subagents workspace is not a real path"}
    try:
        roots = {getattr(task, "root_id", None) for task in startable}
        root = next(iter(roots)) if len(roots) == 1 else None
        root_id = root if isinstance(root, str) else ""
        result = _start_background_dispatch(
            agent, run_ids, expected_attempt_ids=expected_attempt_ids, root_id=root_id)
        if held:
            result["conversation_gate"] = held
        if deferred_run_ids:
            result["deferred_run_ids"] = deferred_run_ids
            result["deferred_reason"] = "item.defer_start=true"
        return result
    except Exception as exc:
        payload: dict[str, object] = {"status": "failed", "run_ids": run_ids, "error": f"{type(exc).__name__}: {exc}"}
        reason_code = getattr(exc, "reason_code", "")
        if isinstance(reason_code, str) and reason_code:
            payload["reason_code"] = reason_code
        return payload


# LLM: 只读本进程模型调用准入的关门事实（contracts.model_call_ledger.model_call_admission_closure），不读文本、不改 run 状态。
#   关门后新启动的 runner 第一次模型调用就会被拒；这里提前返回带结构化错误码的 blocked/host_shutdown。
# 函数用途: 宿主停机后拒绝自动启动子代理，返回拒绝回执；没停机返回 None。
def _host_shutdown_refusal(skipped_run_ids: list[str]) -> dict[str, object] | None:
    from ....contracts.model_call_ledger import (
        MODEL_CALL_ADMISSION_CLOSED_ERROR_CODE,
        model_call_admission_closure,
    )

    closure = model_call_admission_closure()
    if closure is None:
        return None
    return {
        "status": "blocked",
        "run_ids": [],
        "skipped_run_ids": skipped_run_ids,
        "reason": "host_shutdown",
        "error_code": MODEL_CALL_ADMISSION_CLOSED_ERROR_CODE,
        "reason_code": closure.error_code,
    }


def _root_stop_fenced(agent: object, root_ids: set[str]) -> bool:
    repo = getattr(getattr(agent, "subagents", None), "runtime_db", None)
    checker = getattr(repo, "main_agent_run_stop_fenced", None)
    if not callable(checker):
        return False
    for root_id in root_ids:
        try:
            if root_id and checker(root_id):
                return True
        except Exception:  # noqa: BLE001 - 读不到运行库时不提前猜测，交下游启动锁核验。
            continue
    return False


def _stop_fenced_refusal(agent: object, tasks: list, skipped_run_ids: list[str]) -> dict[str, object] | None:
    """原请求已被停止或所属根任务已挂起停止围栏时，取消本次子代理自动启动。"""
    if is_interrupted() or cancellation_requested():
        reason = "stop_requested"
    else:
        roots = {str(getattr(task, "root_id", "") or "").strip() for task in tasks} - {""}
        if not _root_stop_fenced(agent, roots):
            return None
        reason = "stop_fenced"
    return {
        "status": "cancelled",
        "run_ids": [],
        "skipped_run_ids": skipped_run_ids,
        "reason": reason,
    }


def _request_stop_fenced(request: _BackgroundDispatchRequest) -> bool:
    if is_interrupted() or cancellation_requested():
        return True
    root_id = str(getattr(request, "root_id", "") or "").strip()
    return _root_stop_fenced(request.agent, {root_id} if root_id else set())


# LLM: 先在原创建锁固定 pending 和 launch，再释放锁启动线程/进程；任一接纳错误都不能交给执行器。
# 函数用途: 把本次后台启动准确绑定到一批已预留轮次，停止可撤销这些原轮次。
def _start_background_dispatch(
    agent, run_ids: list[str], *, expected_attempt_ids: dict[str, str] | None = None, root_id: str = "",
) -> dict[str, object]:
    from ....subagents.runner_start import (
        existing_runner_launch,
        reserve_runner_start,
        runner_launch_creation_guard,
    )

    if expected_attempt_ids is not None and set(expected_attempt_ids) != set(run_ids):
        raise ValueError("启动身份必须与本批运行范围逐项对应")
    launch_id = f"{_BACKGROUND_LAUNCH_PREFIX}{time.time_ns()}"
    router, cfg, dispatch_params = _auto_start_dispatch_args(
        agent,
        run_ids,
        background_launch_id=launch_id,
    )
    request = _BackgroundDispatchRequest(
        agent,
        run_ids,
        launch_id,
        router,
        cfg,
        dispatch_params,
        _captured_backend_override(agent),
        root_id=root_id,
    )
    root_bound = {"root_id": root_id} if root_id else {}
    with ExitStack() as launch_owner:
        with runner_launch_creation_guard(agent.subagents, root_id):
            reused = [run_id for run_id in run_ids if existing_runner_launch(
                agent.subagents, run_id, expected_attempt_ids[run_id] if expected_attempt_ids is not None else None,
                **root_bound,
            )]
            run_ids = [run_id for run_id in run_ids if run_id not in reused]
            if not run_ids:
                return {"status": "started", "run_ids": reused, "reused_run_ids": reused, "acceptance_status": "accepted"}
            # 创建锁退出后的投影可能等待单 run 发表锁，交接前仍由当前宿主持有本次启动。
            launch_owner.callback(release_queued_launch, launch_id)
            hold_queued_launch(launch_id)
            request = fast_replace(request, run_ids=run_ids)
            dispatch_params.include_run_ids = list(run_ids)
            dispatch_params.expected_attempt_ids = {
                run_id: reserve_runner_start(
                    agent.subagents, run_id,
                    expected_attempt_id=expected_attempt_ids[run_id] if expected_attempt_ids is not None else None,
                    launch_id=launch_id,
                    **root_bound,
                )
                for run_id in run_ids
            }
            mark_errors = mark_background_start(request, status="launching")
        return _with_reused_starts(_handoff_background_dispatch(agent, request, mark_errors), reused)


def _handoff_background_dispatch(
    agent, request: _BackgroundDispatchRequest, mark_errors: list[dict[str, object]],
) -> dict[str, object]:
    if mark_errors:
        mark_errors.extend(mark_background_start(request, status="failed", error="启动批次未全部接纳"))
        return {"status": "failed", "run_ids": request.run_ids, "background_mark_errors": mark_errors}
    if _use_inprocess_autostart(agent):
        return _start_inprocess_dispatch(agent, request, mark_errors)
    return _handoff_background_process(agent, request)


def _handoff_background_process(agent, request: _BackgroundDispatchRequest) -> dict[str, object]:
    from ..dispatch.mixin import _dispatch_context_from_params
    from ..dispatch.runner_batches import (
        RUNNER_ROLE_BLOCKED,
        background_role_blocked_run_ids,
        role_blocked_launch_error,
    )

    # CLI 只收尾自己接到的成员。仍由同一个候选门和角色限流器先结算被策略阻止的预留。
    try:
        ctx = _dispatch_context_from_params(request.router, request.cfg, request.params)
        role_blocked = background_role_blocked_run_ids(agent, ctx)
    except Exception as exc:
        error = redact_diagnostic_text(f"{type(exc).__name__}: {compact_error_message(exc)}")
        mark_errors = mark_background_start(request, status="failed", error=error)
        payload: dict[str, object] = {"status": "failed", "run_ids": request.run_ids, "error": error}
        attach_mark_errors(payload, mark_errors)
        return payload
    if not role_blocked:
        return _start_background_process(agent, request, [])
    request, blocked = _split_unmarked_runs(request, role_blocked)
    mark_errors = mark_background_start(blocked, status="reclaimed", error=role_blocked_launch_error())
    if request.run_ids:
        payload = _start_background_process(agent, request, mark_errors)
    else:
        payload = {"status": "failed" if mark_errors else "blocked", "run_ids": [], "reason": RUNNER_ROLE_BLOCKED}
        attach_mark_errors(payload, mark_errors)
    if blocked.run_ids:
        payload["role_blocked_run_ids"] = blocked.run_ids
    return payload


def _start_background_process(
    agent, request: _BackgroundDispatchRequest, mark_errors: list[dict[str, object]],
) -> dict[str, object]:
    launch_id, run_ids = request.launch_id, request.run_ids
    with _BackgroundProcessWaitOwner(agent, request) as wait_owner:
        process = _spawn_background_dispatch_process(agent, request, wait_owner=wait_owner)
        # Persist the PID before giving the child enough startup time to enter the
        # runner and contend for the same canonical task guard.  The previous
        # poll-first order gave the child a 250 ms head start; on a busy task tree
        # the parent then waited behind repeated runner saves for tens of seconds.
        # An immediate exit is still detected below and is overwritten with the
        # typed startup-failure state.
        mark_errors.extend(mark_background_start(request, status="running", pid=process.pid))
        if (returncode := process_startup_returncode(process)) is not None:
            _remember_background_dispatch(agent, launch_id, run_ids, f"pid:{process.pid}")
            return _background_process_startup_failure(
                _ProcessStartupFailureRequest(agent, request, process, returncode, mark_errors)
            )
        # 孤儿回收前提:pid 必须落盘到任务权威记录(R6a 实锤:此前 pid 只进内存
        # registry,主代理退出后无人能定位后台进程;cancel_subagents 的
        # background_start.pid 终止路径因此永远 no_pid)。
        _remember_background_dispatch(agent, launch_id, run_ids, f"pid:{process.pid}")
        payload = _background_process_started_payload(agent, request, process)
        attach_mark_errors(payload, mark_errors)
        return payload


# LLM: 混合批次分别报告本次新启动与原接纳；失败不能把仍有效的旧启动说成已取消。
# 函数用途: 合并重复投递的启动回执，不修改任何运行状态。
def _with_reused_starts(payload: dict[str, object], reused: list[str]) -> dict[str, object]:
    if reused:
        current = list(payload.get("run_ids") or [])
        payload["run_ids"] = [*reused, *current]
        payload["reused_run_ids"] = list(reused)
        payload["started_run_ids"] = [*reused, *current] if payload.get("status") == "started" else list(reused)
    return payload


def _background_process_startup_failure(request: _ProcessStartupFailureRequest) -> dict[str, object]:
    error = f"background dispatch process exited during startup returncode={request.returncode}"
    dispatch = request.dispatch
    request.mark_errors.extend(mark_background_start(dispatch, status="failed", error=error))
    request.mark_errors.extend(mark_background_channel_failure(dispatch, error=error))
    payload = {
        "status": "failed",
        "dispatch_mode": "background",
        "background_backend": "process",
        "failure_type": FailureType.BACKGROUND_DISPATCH_STARTUP.value,
        "run_ids": dispatch.run_ids,
        "launch_id": dispatch.launch_id,
        "pid": request.process.pid,
        "returncode": request.returncode,
        "log_path": _process_background_log_path(request.agent, dispatch.launch_id, request.process),
        "summary": "subagent dispatch process exited before runner startup; affected tasks were marked channel failed",
    }
    attach_mark_errors(payload, request.mark_errors)
    return payload


# LLM: Startup receipts notify the direct parent through lifecycle events and
# must not advertise an agent-tree polling surface.
# 函数用途: 生成持久子进程已接收本批 child 的结构化启动回执。
def _background_process_started_payload(
    agent,
    request: _BackgroundDispatchRequest,
    process: subprocess.Popen,
) -> dict[str, object]:
    return {
        "status": "started",
        "dispatch_mode": "background",
        "background_backend": "process",
        "run_ids": request.run_ids,
        "launch_id": request.launch_id,
        "pid": process.pid,
        "log_path": _process_background_log_path(agent, request.launch_id, process),
        "acceptance_status": "accepted",
        "summary": "subagent dispatch accepted by a durable process; lifecycle changes will notify the direct parent",
    }


def _use_inprocess_autostart(agent) -> bool:
    config = getattr(agent, "config", None)
    if str(getattr(config, "model_backend", "") or "").strip() == "echo":
        return True
    # S7-1（决策 D-3 方案 A）：常驻 Gateway 服务作用域内，包括 local/main 在内的全部 owner 统一走进程内受管公平池，
    # 消除每批子代理额外拉起 Python 解释器进程与 250ms 轮询/回收线程；高风险 shell/工具仍跑在沙箱子进程内。
    # 纯 CLI（非 Gateway 托管）维持既有逻辑：非 local/main 走进程内，local/main 保持可脱离 CLI 的持久子进程。
    from ....common.capacity_profile import is_gateway_hosted

    if is_gateway_hosted():
        return True
    # 隔离 owner（飞书以及本机 local/user thin TUI）真机实锤：auto-start 子进程命令只带
    # 基础 --config/--workspace-root，不带本次请求冻结的 owner 身份；子进程会重新解析成
    # local/main，跑错 owner home、找不到这批 run_id，子代理因此永久卡在“排队中”。
    # 不能只按 provider 判断，因为 local 同时包含 local/main 与 local/user。这里复用唯一
    # OwnerIdentity 解析，所有非 local/main owner 都改走进程内线程派工：用进程内已经正确
    # scoped 的 agent（owner 不跨进程边界），
    # 线程在常驻 Gateway 进程里自然活得过单条请求。线程必须是 daemon：任务、attempt 和
    # 租约都已持久化并有旧进程 fencing，Gateway 重启后由统一恢复接管；反而让一个卡住的
    # provider 调用作为 non-daemon 阻塞进程退出，会让服务无法完成安全重启。只有精确
    # local/main 仍走 durable 子进程，行为不变。
    raw_provider = str(getattr(config, "my_agent_owner_provider", "") or "").strip()
    if not raw_provider:
        return False

    from ....user_space.owner_resolver import owner_identity_from_config

    owner = owner_identity_from_config(config)
    return not (owner.provider == "local" and owner.owner_kind == "main")


# LLM: 仅保留宿主显式依赖注入；普通模型连接必须由 worker 按 canonical child 配置构造，不继承调度线程的默认连接。
# 函数用途: 捕获测试或嵌入宿主明确提供的替身，防止恢复时未配置的 Gateway 后端覆盖已选子代理模型。
def _captured_backend_override(agent) -> object | None:
    return getattr(agent, "_subagent_worker_backend_override", None)


# 函数用途: 判断当前是否命中了旧单测对 dispatch.threading.Thread 或 Thread.start 的显式替身（不含健康计数包装）。
def _legacy_thread_seam_patched() -> bool:
    if threading.Thread is not _NATIVE_THREAD_TYPE:
        return True
    start = getattr(threading.Thread, "start", None)
    return getattr(start, "__wrapped__", start) is not _NATIVE_THREAD_START


# 函数用途: 为后台派工受管池解析稳定的 owner 公平键，优先读取已解析的 home_paths，再回退配置与管理器归属。
def _background_dispatch_owner_key(agent: object) -> str:
    home = getattr(agent, "home_paths", None)
    if home is not None:
        provider = str(getattr(home, "owner_provider", "") or "").strip()
        kind = str(getattr(home, "owner_kind", "") or "").strip()
        owner_id = str(getattr(home, "owner_id", "") or "").strip()
        if provider or kind or owner_id:
            return "/".join(part for part in (provider, kind, owner_id) if part)
    config = getattr(agent, "config", None)
    if config is not None:
        provider = str(getattr(config, "my_agent_owner_provider", "") or "").strip()
        kind = str(getattr(config, "my_agent_owner_kind", "") or "").strip()
        owner_id = str(getattr(config, "my_agent_owner_id", "") or "").strip()
        if provider:
            return "/".join(part for part in (provider, kind or "main", owner_id or "main") if part)
    subagents = getattr(agent, "subagents", None)
    sub_owner = str(getattr(subagents, "owner_id", "") or "").strip()
    if sub_owner:
        return sub_owner
    return "local/main"


# 函数用途: 构造进程内后台派工回执，如实区分立即开工（started）与进入公平队列（queued）。
def _inprocess_dispatch_payload(
    request: _BackgroundDispatchRequest,
    thread_name: str,
    *,
    status: str,
) -> dict[str, object]:
    summary = (
        "subagent dispatch queued in managed in-process pool; lifecycle changes will notify the direct parent"
        if status == "queued"
        else "subagent dispatch accepted in-process; lifecycle changes will notify the direct parent"
    )
    return {
        "status": status,
        "acceptance_status": "accepted",
        "dispatch_mode": "background",
        "background_backend": "thread",
        "run_ids": request.run_ids,
        "launch_id": request.launch_id,
        "thread_name": thread_name,
        "summary": summary,
    }


# 函数用途: 进程内派工被池拒绝或启动失败时，将持久 background_start 标记为 failed，绝不残留无执行体的 launching 记录。
def _mark_inprocess_start_rejected(request: _BackgroundDispatchRequest, exc: BaseException) -> None:
    if getattr(getattr(request, "agent", None), "subagents", None) is None:
        return
    attempts = getattr(getattr(request, "params", None), "expected_attempt_ids", None)
    if not isinstance(attempts, dict):
        return
    mark_background_start(request, status="failed", error=f"{type(exc).__name__}: {exc}")


# 函数用途: 排队的进程内派工之后交接执行器失败时落定：内存记 failed，持久 background_start 标 failed（T7-04）。
def _settle_queued_dispatch_rejection(agent, request: _BackgroundDispatchRequest, exc: BaseException) -> None:
    _remember_background_completion(agent, request.launch_id, {"status": "failed"})
    _mark_inprocess_start_rejected(request, exc)


# LLM: 进程内派工默认经受管有界 owner 公平池执行，按实返回 started 或 queued 回执；
#   队列满或前台内存余量低时沿原“线程创建失败”路径记内存 failed、把持久 background_start 标 failed 并上抛异常。
#   若旧单测显式替换了 dispatch.threading.Thread / Thread.start，则保持原线程接缝以确保回归兼容。
# 函数用途: 将本批 runner 提交给受管后台派工池执行，并返回等待生命周期事件的结构化回执。
def _start_inprocess_dispatch(
    agent,
    request: _BackgroundDispatchRequest,
    mark_errors: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    thread_name = f"my-agent-{request.launch_id}"
    if _legacy_thread_seam_patched():
        thread = threading.Thread(
            target=Context().run,
            name=thread_name,
            args=(_background_dispatch_worker, request),
            daemon=True,
        )
        _remember_background_dispatch(agent, request.launch_id, request.run_ids, thread.name)
        try:
            thread.start()
        except RuntimeError as exc:
            # Thread.start 的创建错误有明确未出生语义；异步中断不用于裁决线程状态。
            if getattr(thread, "ident", None) is None:
                _remember_background_completion(agent, request.launch_id, {"status": "failed"})
                _mark_inprocess_start_rejected(request, exc)
            raise
        payload = _inprocess_dispatch_payload(request, thread.name, status="started")
        attach_mark_errors(payload, mark_errors or [])
        return payload

    from .dispatch_pool import managed_background_dispatch_pool

    _remember_background_dispatch(agent, request.launch_id, request.run_ids, thread_name)
    try:
        submission = managed_background_dispatch_pool().submit(
            owner_key=_background_dispatch_owner_key(agent),
            launch_id=request.launch_id,
            fn=_background_dispatch_worker,
            args=(request,),
            thread_name=thread_name,
            on_rejected=partial(_settle_queued_dispatch_rejection, agent, request),
        )
    except RuntimeError as exc:
        _remember_background_completion(agent, request.launch_id, {"status": "failed"})
        _mark_inprocess_start_rejected(request, exc)
        raise
    payload = _inprocess_dispatch_payload(request, submission.thread_name, status=submission.status)
    attach_mark_errors(payload, mark_errors or [])
    return payload


class _BackgroundProcessWaitOwner:
    """在Popen前预约原唯一wait线程；启动登记完成或异常退出后才回收。"""

    def __init__(self, agent, request):
        self._agent, self._request, self._process = agent, request, None
        self._setup_done = threading.Event()
        attempts = getattr(getattr(request, 'params', None), 'expected_attempt_ids', None)
        run_ids = getattr(request, 'run_ids', ())
        self._run_attempts = (tuple((run_id, attempts[run_id]) for run_id in run_ids)
                              if isinstance(attempts, dict) and set(attempts) == set(run_ids) else None)
        self.thread = threading.Thread(
            target=Context().run, name=f"my-agent-reap-{request.launch_id}",
            args=(self._consume,), daemon=True,
        )

    def __enter__(self):
        try:
            self.thread.start()
        except BaseException:
            # start可能已出生后才报错；还未Popen，唤醒它空退，不重试起线程。
            self._agent = self._request = self._process = None
            self._run_attempts = None
            self._setup_done.set()
            raise
        return self

    def bind(self, process):
        if self._process is not None:
            raise RuntimeError('background_wait_owner_already_bound')
        self._process = process

    def __exit__(self, _exc_type, _exc_value, _traceback):
        self._setup_done.set()

    def _consume(self):
        try:
            self._setup_done.wait()
            process = self._process
            if process is not None and callable(getattr(process, 'wait', None)):
                _reap_then_settle_unactivated_exit(
                    self._agent, self._request, process, self._run_attempts,
                )
        finally:
            # 完成后不随Thread引用保留请求宿主或Popen；无等待队列/GC回收前置条件。
            self._agent = self._request = self._process = None
            self._run_attempts = None


# LLM: 两处派工日志留存入口都用已加载 owner 配置的留存切片条目与墙钟预算（经 RetentionScanBudget 同一校验），
#   不再依赖字面默认值；非法配置按原留存失败语义抛 ValueError。
# 函数用途: 以已加载配置的留存切片预算推进一片派工日志留存。
def _retire_dispatch_logs_with_loaded_budget(agent, folder):
    from ....memory_store.retention_scan_budget import RETENTION_SCAN_SLICE_MS, RetentionScanBudget
    from .log_retention import retire_dispatch_logs_slice

    config = getattr(agent, 'config', None)
    budget = RetentionScanBudget.default(config)
    return retire_dispatch_logs_slice(folder, max_entries=budget.max_entries,
                                      max_ms=getattr(config, 'retention_scan_slice_ms', RETENTION_SCAN_SLICE_MS))


def _spawn_background_dispatch_process(agent, request: _BackgroundDispatchRequest, *,
                                       wait_owner: _BackgroundProcessWaitOwner) -> subprocess.Popen:
    if (type(wait_owner) is not _BackgroundProcessWaitOwner
            or wait_owner._agent is not agent or wait_owner._request is not request
            or not wait_owner.thread.is_alive() or wait_owner._setup_done.is_set()
            or wait_owner._process is not None):
        raise ValueError('background_wait_owner_scope_changed')
    from .log_retention import pin_dispatch_log

    log_path = Path(_background_log_path(agent, request.launch_id))
    _retire_dispatch_logs_with_loaded_budget(agent, log_path.parent.parent)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    command = _background_dispatch_command(agent, request)
    # 标记后台派工子进程:子进程里记录的 runner 会话据此标 in_process=False,宿主已死回收对它
    # 保留原 pid-liveness(不被网关重启的 epoch 换代判据误杀——它是独立进程,不随网关死)。
    from ....io.bounded_process_log import BOUNDED_STDIO_LIMIT_ENV, BOUNDED_STDIO_PATH_ENV
    from ....subagents.process_control import RUNNER_SUBPROCESS_ENV

    limit = int(getattr(getattr(agent, 'config', None), 'background_dispatch_log_max_bytes', 4 * 1024 * 1024))
    child_env = {**os.environ, RUNNER_SUBPROCESS_ENV: "1", BOUNDED_STDIO_LIMIT_ENV: str(limit),
                 BOUNDED_STDIO_PATH_ENV: str(log_path.absolute())}
    # 由标准FileIO工厂直接拥有opener返回的FD，避免裸FD向fdopen移交时抛错无人关闭。
    log_handle = open(log_path, 'xb', buffering=0,  # noqa: SIM115 显式close以保留原异常，含次生关闭失败回归
                      opener=lambda path, flags: os.open(path, flags | getattr(os, 'O_NOFOLLOW', 0), 0o600))
    try:
        pin_dispatch_log(log_handle)
        process = spawn_popen(
            command,
            cwd=str(_project_root()),
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            env=child_env,
        )
        # 在任何日志metadata/登记可能抛错前，把原Popen交给已出生的同一拥有者。
        wait_owner.bind(process)
        info = os.fstat(log_handle.fileno())
        process._my_agent_background_log_identity = (info.st_dev, info.st_ino)
        process._my_agent_background_log_path = str(log_path)
        process._my_agent_bounded_capture_expected = limit > 0
        log_handle.close()
        return process
    except BaseException as error:
        try:
            log_handle.close()
        except BaseException as cleanup:
            error.add_note(f"background_log_close_error:{type(cleanup).__name__}")
        raise


def process_startup_returncode(process: subprocess.Popen) -> int | None:
    poll = getattr(process, "poll", None)
    if not callable(poll):
        return None
    for index in range(6):
        returncode = poll()
        if returncode is not None:
            return int(returncode)
        if index < 5:
            time.sleep(0.05)
    return None


# LLM: 回收后再核：子进程晚于启动轮询窗口才非零退出、且本批预留轮次在运行库仍是pending（从未进入runner），
#   与"启动期即退"同一结论，沿原launch/attempt条件写启动失败与通道失败，孤儿巡查不再每拍重派同一个必崩启动。
#   已激活的轮次由runner自己收口，这里不碰；轮次读不到（库不可读/无运行库）按未知保守跳过。
# 函数用途: 回收后台派工子进程，并把"未进入runner就退出"收敛为持久启动失败。
def _reap_then_settle_unactivated_exit(agent, request: _BackgroundDispatchRequest, process: subprocess.Popen,
                                     run_attempts=None) -> None:
    returncode = _reap_background_process(agent, request.launch_id, process)
    identity = getattr(process, '_my_agent_background_log_identity', None)
    if type(returncode) is int and run_attempts and isinstance(identity, tuple) and len(identity) == 2:
        from ....user_space.runtime_paths import runtime_owner_root
        from .log_retention import record_dispatch_log_exit

        try:
            log_path = Path(_process_background_log_path(agent, request.launch_id, process))
            record_dispatch_log_exit(log_path, returncode=returncode,
                run_ids=[run_id for run_id, _attempt in run_attempts] if run_attempts else [],
                attempt_ids=dict(run_attempts) if run_attempts else None,
                expected_identity=identity,
                capture_expected=bool(getattr(process, '_my_agent_bounded_capture_expected', False)),
                owner_home=runtime_owner_root(agent))
            _retire_dispatch_logs_with_loaded_budget(agent, log_path.parent.parent)
        except (OSError, ValueError, TypeError):
            pass  # 留存失败保持未知日志；不影响原进程回收及任务收口。
    getter = getattr(getattr(getattr(agent, "subagents", None), "runtime_db", None), "get_attempt", None)
    if type(returncode) is not int or returncode == 0 or not callable(getter):
        return
    pending = []
    for run_id in getattr(request, "run_ids", None) or []:
        try:
            row = getter(request.params.expected_attempt_ids[run_id])
        except Exception:  # noqa: BLE001 读不到轮次即未知，保持原责任不改状态
            continue
        if row is not None and str(row["status"]) == "pending":
            pending.append(run_id)
    if pending:
        _background_process_startup_failure(_ProcessStartupFailureRequest(
            agent, fast_replace(request, run_ids=pending), process, returncode, []))


def _reap_background_process(agent, launch_id: str, process: subprocess.Popen) -> int | None:
    try:
        returncode = process.wait()
        if type(returncode) is not int:
            raise RuntimeError("background_wait_returncode_unavailable")
        error = ""
    except Exception as exc:
        returncode = None
        error = f"{type(exc).__name__}: {exc}"
    terminal = {"status": "finished" if returncode == 0 else "failed", "returncode": returncode}
    if error:
        terminal["reap_error"] = error[:512]
    _remember_background_completion(agent, launch_id, terminal)
    return returncode


# LLM: 通道失败也须按原 launch/attempt 条件提交，不能用失败回执覆盖新轮任务状态。
# 函数用途: 仅标记本次仍有效的启动失败，并保留每项未确认原因。
def mark_background_channel_failure(request: _BackgroundDispatchRequest, *, error: str) -> list[dict[str, object]]:
    from ....subagents.process_control import BackgroundStartUpdate

    manager = getattr(getattr(request, "agent", None), "subagents", None)
    mark_errors: list[dict[str, object]] = []
    root_id = getattr(request, "root_id", "")
    root_bound = {"root_id": root_id} if root_id else {}
    for run_id in request.run_ids:
        try:
            manager.lifecycle.update_background_start(run_id, BackgroundStartUpdate(
                launch_id=request.launch_id, status="failed", error=error,
                attempt_id=request.params.expected_attempt_ids[run_id],
            ), channel_failure=True, **root_bound)
        except Exception as exc:
            mark_errors.append(
                {"run_id": str(run_id), **runtime_error_report(exc, context="background_dispatch.channel_failure.save")}
            )
    return mark_errors


# LLM: background_start 是每个被派任务上的后台启动权威记录(任务 attributes 内,
#   随 manager.save 落盘)。记录构造统一走 process_control.
#   build_background_start_record(R7a 实锤:CLI 侧 mark_background_launch 曾手写
#   dict 抹掉 pid,孤儿回收进程层失效)——pid 是孤儿回收与 cancel_subagents 终止
#   路径的定位事实,任何状态更新不得抹掉。注意:subprocess 路径的 dispatch CLI
#   进程会经 cli/dispatch_background 更新此状态(running/finished/failed),
#   消费方判断进程死活仍只能验 pid 活性,不能信 status 字段。
# 函数用途: 把"这批任务的后台派工进行到哪一步了"写进每个任务的属性里,失败的
#   写不进去的逐个记错误返回,不打断其他任务。
def mark_background_start(
    request: _BackgroundDispatchRequest,
    *,
    status: str,
    error: str = "",
    pid: int = 0,
) -> list[dict[str, object]]:
    from ....subagents.process_control import BackgroundStartUpdate

    manager = getattr(getattr(request, "agent", None), "subagents", None)
    mark_errors: list[dict[str, object]] = []
    root_id = getattr(request, "root_id", "")
    root_bound = {"root_id": root_id} if root_id else {}
    for run_id in list(getattr(request, "run_ids", []) or []):
        try:
            manager.lifecycle.update_background_start(run_id, BackgroundStartUpdate(
                launch_id=request.launch_id, status=status, error=error, pid=pid,
                replace_launch=status == "launching",
                attempt_id=request.params.expected_attempt_ids[run_id],
            ), **root_bound)
        except Exception as exc:
            mark_errors.append(_background_mark_error(str(run_id), exc, "background_dispatch.mark_start.update"))
    return mark_errors


def attach_mark_errors(payload: dict[str, object], errors: list[dict[str, object]]) -> None:
    if errors:
        payload["background_mark_errors"] = errors


def _background_mark_error(run_id: str, exc: BaseException, context: str) -> dict[str, object]:
    return {"run_id": run_id, **runtime_error_report(exc, context=context)}


# LLM: argv 数组显式运输宿主 pending 身份；不拼 shell、不借自然语言备注传权限。
# 函数用途: 让独立派工进程消费与进程内执行相同的一次启动接纳。
def _background_dispatch_command(agent, request: _BackgroundDispatchRequest) -> list[str]:
    command = [
        sys.executable,
        "-u",
        "-m",
        "agent_py_agent",
        "--config",
        _config_path(agent),
        "subagents-dispatch",
        "--workspace-root",
        _workspace_root_arg(agent),
        "--apply",
        "--start-runners",
        "--max-runners",
        str(max(1, len(request.run_ids))),
        "--limit",
        str(max(20, len(request.run_ids))),
        "--reviewer",
        "create-subagents-auto-start",
        "--note",
        f"auto-start after create_subagents launch_id={request.launch_id}",
        "--background-launch-id",
        request.launch_id,
    ]
    for run_id in request.run_ids:
        command.extend(["--run-id", run_id])
        command.extend(["--expected-attempt", run_id, request.params.expected_attempt_ids[run_id]])
    return command


def _workspace_root_arg(agent) -> str:
    root = getattr(agent, "root", None)
    if isinstance(root, (str, Path)) and str(root).strip():
        return str(Path(root).expanduser().resolve())
    manager = getattr(agent, "subagents", None)
    workspace_root = getattr(manager, "workspace_root", None)
    if isinstance(workspace_root, (str, Path)) and str(workspace_root).strip():
        return str(Path(workspace_root).expanduser().resolve())
    return str(_project_root())


def _config_path(agent) -> str:
    config = getattr(agent, "config", None)
    configured = str(getattr(config, "config_path", "") or "").strip()
    if configured:
        return configured
    return str(_project_root() / "agent_py_agent" / "config" / "agent_config.yaml")


def _project_root() -> Path:
    return Path(__file__).resolve().parents[5]


def _background_log_path(agent, launch_id: str) -> str:
    workspace = Path(getattr(getattr(agent, "subagents", None), "workspace", _project_root() / "data" / "subagents"))
    stamp = launch_id.removeprefix(_BACKGROUND_LAUNCH_PREFIX)
    # 规范启动 ID 携带出生纳秒，跨 UTC 日界重读也指向同一份日志。
    utc = utc_iso_from_ns(int(stamp)) if launch_id.startswith(_BACKGROUND_LAUNCH_PREFIX) and stamp.isascii() and stamp.isdecimal() else utc_now_iso()
    return str(workspace.absolute() / "background_dispatch" / utc[:10] / f"{launch_id}.log")


def _process_background_log_path(agent, launch_id: str, process: subprocess.Popen) -> str:
    return getattr(process, "_my_agent_background_log_path", None) or _background_log_path(agent, launch_id)


# LLM: 显式空 Context 隔离含 3.14t 在内的线程继承策略；已解析的 agent.home_paths 是唯一 owner 来源，退出复位且不影响权限。
#   Q-01：整个派工期间持有本 launch_id 的进程内登记（与受管池的持有按引用计数叠加），批内 runner 在准入闸门排队、
#   还没有 runner 心跳时，后台启动残留判定也不会把这批当成宿主已死。
# 函数用途: 在可停止和 owner 公平作用域里执行已接纳的后台派工。
def _background_dispatch_worker(request: _BackgroundDispatchRequest) -> None:
    hold_queued_launch(request.launch_id)
    try:
        # 协作中断(批3):以线程名登记,cancel_subagents 可按名递中断旗;
        # finally 自动清旗,线程复用不带脏状态。
        with register_interruptible(f"my-agent-{request.launch_id}"), provider_agent_owner_scope(request.agent):
            _background_dispatch_worker_inner(request)
    finally:
        release_queued_launch(request.launch_id)


# LLM: 运行标记失败的 run 不得派工；显式后端注入在 finally 恢复，收尾只修改原启动记录。
#   T7-15：每个 run 的 running 标记各是一次归属核对。排队到开工之间，同批某个 run 可能已被取消、暂停或被新启动接管，
#   只把标记成功的成员送去派工；标记失败的成员按原口径记 failed（已关闭或已被接管的会照常拒绝这次写入），全部失败才整批放弃。
# 函数用途: 执行已接纳的后台派工并保存该次真实结果。
def _background_dispatch_worker_inner(request: _BackgroundDispatchRequest) -> None:
    if _request_stop_fenced(request):
        error = "InterruptedError: background dispatch stopped before start"
        mark_background_start(request, status="failed", error=error)
        _remember_background_result(request.agent, request.launch_id, {"ok": False, "error": error})
        return
    previous_backend_override = getattr(request.agent, "_subagent_worker_backend_override", None)
    previous_present = hasattr(request.agent, "_subagent_worker_backend_override")
    if request.backend_override is not None:
        request.agent._subagent_worker_backend_override = request.backend_override
    try:
        mark_errors = mark_background_start(request, status="running")
        if mark_errors:
            request, unmarked = _split_unmarked_runs(request, {str(error.get("run_id")) for error in mark_errors})
            mark_background_start(unmarked, status="failed", error="后台启动身份未确认，未进入派工")
            if not request.run_ids:
                raise RuntimeError("后台启动身份未确认，未进入派工")
        report = request.agent.dispatch_subagents(request.router, request.cfg, params=request.params)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        mark_background_start(request, status="failed", error=error)
        _remember_background_result(request.agent, request.launch_id, {"ok": False, "error": error})
        return
    finally:
        _restore_background_backend_override(request, previous_present, previous_backend_override)
    if isinstance(report, DispatchReport) and request.params.should_start_runners:
        result = _settle_dispatched_runs(request, report)
    else:
        mark_background_start(request, status="finished")
        result = _auto_start_report(request.run_ids, report)
    _remember_background_result(request.agent, request.launch_id, result)


def _settle_dispatched_runs(request: _BackgroundDispatchRequest, report: DispatchReport) -> dict[str, object]:
    from ..dispatch.runner_batches import RUNNER_ROLE_BLOCK_RECEIPT_UNCONFIRMED, RUNNER_ROLE_BLOCKED

    requested = set(request.run_ids)
    started = set()
    blocked = set()
    blocked_errors = []
    for record in report.records:
        if record.run_id not in requested:
            continue
        if record.step == "runner" and record.applied and (
            record.ok or _original_runner_was_activated(request, record.run_id)
        ):
            started.add(record.run_id)
        if record.step == "runner_selection" and record.action == RUNNER_ROLE_BLOCKED:
            blocked.add(record.run_id)
        if record.step == "runner_selection" and record.action == RUNNER_ROLE_BLOCK_RECEIPT_UNCONFIRMED:
            blocked_errors.append({"run_id": record.run_id, "error_code": record.action, "message": record.message})
    # 后续能力授权可能再次进 runner 阶段，实际启动证据优先于较早的未启动记录。
    blocked.difference_update(started)
    _, started_request = _split_unmarked_runs(request, started)
    _, blocked_request = _split_unmarked_runs(request, blocked)
    unsettled, _ = _split_unmarked_runs(request, started | blocked)
    started_errors = mark_background_start(started_request, status="finished")
    mark_background_start(unsettled, status="failed", error="runner_dispatch_unconfirmed: 没有本次 runner 的启动证明")
    mark_errors = [item for item in started_errors if _launch_still_open(request, str(item["run_id"]))]
    mark_errors.extend(blocked_errors)
    return {
        "ok": not unsettled.run_ids and not mark_errors,
        "background_mark_errors": mark_errors,
        "started_run_ids": started_request.run_ids,
        "role_blocked_run_ids": blocked_request.run_ids,
        "unconfirmed_run_ids": unsettled.run_ids,
    }


def _launch_still_open(request: _BackgroundDispatchRequest, run_id: str) -> bool:
    try:
        task = request.agent.subagents.load(run_id)
    except FileNotFoundError:
        return False
    except (OSError, ValueError, sqlite3.Error):
        return True
    start = (task.attributes or {}).get("background_start") or {}
    if not isinstance(start, dict):
        return True
    return (
        not task_status_in(task.status, SUBAGENT_HANDLED_TERMINAL_STATUSES)
        and start.get("launch_id") == request.launch_id
        and start.get("attempt_id") == request.params.expected_attempt_ids[run_id]
    )


def _original_runner_was_activated(request: _BackgroundDispatchRequest, run_id: str) -> bool:
    manager = request.agent.subagents
    expected = request.params.expected_attempt_ids[run_id]
    try:
        if manager.runtime_db is None:
            start = (manager.load(run_id).attributes or {}).get("background_start") or {}
            return (isinstance(start, dict) and start.get("launch_id") == request.launch_id
                    and start.get("attempt_id") == expected and float(start.get("activated_at") or 0) > 0)
        attempt = manager.runtime_db.get_attempt(expected)
        if attempt is None:
            return False
        activated = json.loads(attempt["metadata_json"])
        return isinstance(activated, dict) and type(activated.get("runner_pid")) is int and activated["runner_pid"] > 0
    except (OSError, KeyError, ValueError, TypeError, sqlite3.Error):
        return False


# LLM: 只收窄本次派工的成员、派工过滤和预期执行轮，启动身份与执行计划不变；原请求不被修改。
# 函数用途: 把启动请求拆成"标记成功、继续派工"与"标记失败、不派工"两份。
def _split_unmarked_runs(
    request: _BackgroundDispatchRequest, unmarked: set[str],
) -> tuple[_BackgroundDispatchRequest, _BackgroundDispatchRequest]:
    kept = [run_id for run_id in request.run_ids if run_id not in unmarked]
    kept_ids = set(kept)
    params = request.params
    narrowed = fast_replace(
        params,
        include_run_ids=None if params.include_run_ids is None
        else [run_id for run_id in params.include_run_ids if run_id in kept_ids],
        expected_attempt_ids=None if params.expected_attempt_ids is None
        else {run_id: attempt for run_id, attempt in params.expected_attempt_ids.items() if run_id in kept_ids},
    )
    return (fast_replace(request, run_ids=kept, params=narrowed),
            fast_replace(request, run_ids=[run_id for run_id in request.run_ids if run_id in unmarked]))


def _restore_background_backend_override(
    request: _BackgroundDispatchRequest,
    previous_present: bool,
    previous_backend_override: object,
) -> None:
    if request.backend_override is None:
        return
    if previous_present:
        request.agent._subagent_worker_backend_override = previous_backend_override
        return
    try:
        delattr(request.agent, "_subagent_worker_backend_override")
    except AttributeError:
        return


def _remember_background_dispatch(agent, launch_id: str, run_ids: list[str], thread_name: str) -> None:
    with _BACKGROUND_DISPATCH_REGISTRY_LOCK:
        registry = getattr(agent, "_background_subagent_dispatches", None)
        if not isinstance(registry, dict):
            registry = {}
            agent._background_subagent_dispatches = registry
        registry[launch_id] = {
            "run_ids": list(run_ids),
            "thread_name": thread_name,
            "status": "running",
            "started_at": time.time(),
        }


def _remember_background_result(agent, launch_id: str, result: dict[str, object]) -> None:
    _remember_background_completion(
        agent, launch_id, {
            "status": "finished" if result.get("ok") is True else "failed",
            **{key: result[key] for key in (
                "started_run_ids", "role_blocked_run_ids", "unconfirmed_run_ids", "background_mark_errors",
            ) if result.get(key)},
        },
    )


def _remember_background_completion(agent, launch_id: str, terminal: dict[str, object]) -> None:
    # 子进程与线程收尾共享有限诊断历史。运行中的派工不进入淘汰队列。
    with _BACKGROUND_DISPATCH_REGISTRY_LOCK:
        registry = getattr(agent, "_background_subagent_dispatches", None)
        if not isinstance(registry, dict):
            return
        history = getattr(agent, "_completed_background_dispatches", None)
        if history is None:
            history = OrderedDict()
            agent._completed_background_dispatches = history
        previous = registry.get(launch_id, {})
        registry[launch_id] = {
            **{key: previous[key] for key in ("thread_name", "started_at") if key in previous},
            **terminal,
            "finished_at": time.time(),
        }
        history[launch_id] = None
        history.move_to_end(launch_id)
        while len(history) > _BACKGROUND_DISPATCH_HISTORY_LIMIT:
            oldest, _ = history.popitem(last=False)
            if registry.get(oldest, {}).get("status") != "running":
                registry.pop(oldest, None)


def _auto_start_dispatch_args(
    agent,
    run_ids: list[str],
    *,
    background_launch_id: str = "",
) -> tuple[object, object, DispatchParams]:
    cfg = _dispatch_capability_config(agent)
    router = getattr(agent, "capability_router", None)
    if router is None:
        raise RuntimeError("agent capability router is unavailable")
    params = DispatchParams(
        execution_plan=DispatchExecutionPlan.from_parts(
            mutate_state=True,
            start_runners=True,
            max_runners=len(run_ids),
        ),
        limit=max(20, len(run_ids)),
        reviewer="create-subagents-auto-start",
        note="auto-start after create_subagents",
        parent_run_id=current_subagent_run_id(agent),
        include_run_ids=run_ids,
        background_launch_id=background_launch_id,
    )
    return router, cfg, params


def _auto_start_report(run_ids: list[str], report: object) -> dict[str, object]:
    summary = getattr(report, "summary", "")
    records = getattr(report, "records", [])
    if not isinstance(summary, str) or not isinstance(records, list):
        return {"status": "started", "run_ids": run_ids, "summary": "dispatch started"}
    return {
        "status": "started",
        "run_ids": run_ids,
        "summary": summary,
        "record_count": len(records),
        "dry_run": bool(getattr(report, "dry_run", False)),
    }


def _safe_task_id(task: object) -> str:
    value = getattr(task, "id", "")
    return value.strip() if isinstance(value, str) else ""


def _task_defer_start(task: object) -> bool:
    attrs = getattr(task, "attributes", {}) or {}
    if not isinstance(attrs, dict):
        return False
    return bool_value(attrs.get("defer_start"), default=False)


__all__ = ["auto_start_tasks"]
