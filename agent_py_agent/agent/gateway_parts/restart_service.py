# LLM: Gateway 安全重启的唯一状态源：重启请求文件、进程内排空阶段、排空完成标记与冷却/防循环记录都在这里。
# 两段排空：先停领新请求、等处理中的回合结束（上限 turn_wait）；再关闭 restart_gate、等执行中的副作用工具归零（上限 drain_timeout，
# 0 不限）。第二段超时：graceful 默认取消（调用方可显式允许 restart 强制交接）；fast 计划重启到期即带未退工具数强制交接，
# 由接班进程启动恢复续跑；stop_for_update 不走 fast。标记保留未退工具数，不宣称已物理排空或强杀。
# 只认结构化字段（目标进程号、请求编号、requester身份），不读正文。
# 进程外的接班启动由 cli/gateway_process 负责。改动时同步 test_gateway_restart_service.py 与 docs/design/GATEWAY_SAFE_RESTART.md。
# 模块用途: 让代理、/restart 和终端都能安全地安排 Gateway 重启：先排空再换进程，重启后由新进程续跑并通知发起方。
from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from pathlib import Path

from ..common.json_io import locked_json_path
from ..common.nofollow_fs import read_bytes_beneath
from ..common.startup_checkpoint import startup_checkpoint
from ..common.startup_checkpoint import startup_clock as _startup_clock
from ..concurrency.restart_gate import (
    close_tool_gate,
    executing_tool_count,
    executing_tool_snapshot,
    open_tool_gate,
    wait_until_no_executing_tools,
)
from . import daemon_metadata
from .daemon_metadata import complete_process_identity
from .gateway_state_bounds import (
    GATEWAY_STATE_MAX_BYTES,
    project_gateway_state_lists,
    project_refs,
    ref_count,
    refs_digest,
)
from .io import (
    _transient_read_failure,
    read_json_file_report,
    update_json_file_atomic,
    write_json_file_atomic,
)
from .paths import GatewayPaths

HOSTING_GATEWAY_PID_ENV = "MY_AGENT_HOSTING_GATEWAY_PID"
REQUEST_SCHEMA = "gateway_restart_request.v1"
UPDATE_CHECKPOINT = "gateway_update_checkpoint.v1"
COMPLETED_SCHEMA = "gateway_restart_completed.v1"
STATE_SCHEMA = "gateway_restart_state.v1"
# 重启循环守卫窗口 10 分钟：窗口内连续重启达到上限就停止自动重启。
LOOP_GUARD_WINDOW_SECONDS = 600.0
# 10 分钟窗口内最多自动重启 3 次：超过即熔断，防止死循环重启。
LOOP_GUARD_LIMIT_COUNT = 3
# 重启标记文件超过 10 分钟视为过期：避免旧标记误判为新重启。
MARKER_MAX_AGE_SECONDS = 600.0
# 两代 Gateway 共用墙钟时间戳；容忍校时回拨最多 60 秒，不延长普通标记的过期时间。
MARKER_MAX_FUTURE_SKEW_SECONDS = 60.0
CONTINUATION_EVENT_TYPE = "gateway_restart_completed"
CANCELLED_EVENT_TYPE = "gateway_restart_cancelled"
# 排空轮询间隔 0.25 秒：平滑等待在途请求排空后重启。
_POLL_SECONDS = 0.25
# 排空期间待处理请求上的结构化等待原因（admission_wait_reason），客户端据等待事实续期。
RESTART_DRAIN_HOLD_REASON = "gateway_restart_draining"
# 只有这两种提交结果代表请求已受理；conflict 表示同一进程已有不同操作在位。
RESTART_ADMITTED_STATUSES = frozenset({"scheduled", "coalesced"})
# 不同操作在位时复用已登记的状态冲突合同（先读最新状态再决定，不原样重放）。
RESTART_CONFLICT_ERROR_CODE = "RUNTIME_CONFLICT"

_phase_lock = threading.Lock()
_phase: dict[str, object] = {"phase": "idle", "request_id": "", "since": 0.0}
_STARTUP_PHASES = ("import", "config", "db_open", "index_warm", "mcp_spawn", "listener_ready",
                   "epoch_transfer", "request_continuation")


class _RestartStartupTiming:
    """对启动线程的嵌套阶段独占计时，避免同一时间重复归账。"""

    def __init__(self):
        self.started_ns = self.at_ns = time.perf_counter_ns()
        self.active = "config"
        self.elapsed = dict.fromkeys(_STARTUP_PHASES, 0)
        self.status = {"config": "complete"}

    def _advance(self):
        now = time.perf_counter_ns()
        self.elapsed[self.active] += now - self.at_ns
        self.at_ns = now

    @contextmanager
    def measure(self, name):
        startup_checkpoint()
        self._advance()
        previous, self.active = self.active, name
        try:
            yield
        except BaseException:
            self.status[name] = "failed"
            raise
        else:
            self.status[name] = "complete"
        finally:
            self._advance()
            self.active = previous

    def snapshot(self):
        self._advance()
        return {
            "phases": [{"name": name, "ms": self.elapsed[name] / 1_000_000,
                        "status": self.status.get(name, "pending")} for name in _STARTUP_PHASES],
            "startup_wall_ms": (self.at_ns - self.started_ns) / 1_000_000,
        }


@contextmanager
def restart_startup_timing():
    previous = getattr(_startup_clock, "current", None)
    clock = _RestartStartupTiming()
    _startup_clock.current = clock
    try:
        yield clock
    finally:
        _startup_clock.current = previous


def measure_restart_startup(name):
    clock = getattr(_startup_clock, "current", None)
    return clock.measure(name) if clock is not None else nullcontext()


def mark_restart_startup_phase(name, status):
    clock = getattr(_startup_clock, "current", None)
    if clock is not None:
        clock.status[name] = status


def restart_startup_snapshot():
    clock = getattr(_startup_clock, "current", None)
    return clock.snapshot() if clock is not None else {}


def restart_budget_options(config):
    from ..settings.defaults import config_value_or_default

    # 无配置的调用无法确认已启用快速交接，按排空模式规划。
    mode = "graceful" if config is None else config_value_or_default(config, "gateway_restart_mode")
    return {
        "mode": str(mode),
        "handover_timeout_seconds": float(config_value_or_default(config, "gateway_restart_handover_timeout_seconds")),
        "fast_timeout_seconds": float(config_value_or_default(config, "gateway_restart_fast_timeout_seconds")),
        "turn_wait_seconds": float(config_value_or_default(config, "gateway_restart_turn_wait_seconds") or 0),
        "drain_timeout_seconds": float(config_value_or_default(config, "gateway_restart_drain_timeout_seconds") or 0),
    }


def update_checkpoint_requested(request: dict) -> bool:
    """Only the explicitly versioned offline request can select checkpoint stop."""
    return request.get("operation") == "stop_for_update" and request.get("update_policy") == UPDATE_CHECKPOINT


def update_checkpoint_ready(marker: dict) -> bool:
    """Never treat a pending checkpoint, an ordinary drain or a changed process as a transfer."""
    cleanup = marker.get("cleanup_result")
    refs = marker.get("update_resume_refs")
    identity = complete_process_identity(marker.get("old_process_identity"))
    return bool(
        update_checkpoint_requested(marker) and marker.get("schema") == COMPLETED_SCHEMA
        and identity is not None and identity == marker.get("target_process_identity")
        and identity["pid"] == marker.get("old_pid") == marker.get("target_pid")
        and marker.get("request_id") and isinstance(cleanup, dict)
        and cleanup.get("status") == "update_checkpoint" and cleanup.get("handover_allowed") is True
        and cleanup.get("predecessor_exit_required") is True and not cleanup.get("cleanup_error")
        and isinstance(refs, list) and cleanup.get("checkpoint_count") == len(refs)
        and cleanup.get("checkpoint_digest") == refs_digest(refs)
    )


def restart_receipt(*, operation="restart", mode="graceful", fast_timeout_seconds=2.0, turn_wait_seconds=0.0,
                    drain_timeout_seconds=0.0, http_capacity=None, handover_timeout_seconds=None):
    fast = mode == "fast" and operation == "restart"
    return {
        "mode": "fast" if fast else "drain",
        "phases": [{"name": name, "ms": 0, "status": "pending"} for name in _STARTUP_PHASES],
        "budgets": {"turn_wait_seconds": 0.0 if fast else max(0.0, float(turn_wait_seconds or 0.0)),
                    "drain_seconds": float(fast_timeout_seconds if fast else drain_timeout_seconds or 0.0),
                    **({"handover_seconds": handover_timeout_seconds} if handover_timeout_seconds is not None else {})},
        "blockers": [],
        "http_capacity": dict(http_capacity or {}),
    }


def receipt_with_blockers(receipt, rows):
    return {**receipt, "blockers": project_refs(list(rows))}


def live_restart_capacity(paths, pid):
    try:
        raw = read_bytes_beneath(paths.root, (paths.state.name,), max_bytes=GATEWAY_STATE_MAX_BYTES)
        state = json.loads(raw) if raw is not None else {}
    except (OSError, ValueError, RecursionError):
        return {}
    if isinstance(state, dict) and state.get("pid") == pid and isinstance(state.get("http_capacity"), dict):
        return state["http_capacity"]
    return {}


def render_restart_receipt(receipt):
    if not receipt:
        return ""
    budgets = receipt["budgets"]
    drain = budgets["drain_seconds"]
    budget_text = f"排空预算 {drain:g} 秒" if drain > 0 else "排空无固定时限"
    if "handover_seconds" in budgets:
        total = budgets["handover_seconds"]
        budget_text = f"总排空预算 {total:g} 秒"
        if 0 < drain < total:
            budget_text += f"，工具排空阶段最多 {drain:g} 秒"
    mode = "快速模式" if receipt["mode"] == "fast" else "排空模式"
    if receipt["mode"] == "checkpoint":
        mode = "更新交接"
        budget_text = f"停机总预算 {budgets['handover_seconds']:g} 秒"
    wait = min(budgets["turn_wait_seconds"], budgets.get("handover_seconds", math.inf))
    phases = [f"{phase['name']} {phase['ms']:.1f} ms" if phase["status"] == "complete"
              else f"{phase['name']} {phase['status']}"
              for phase in receipt["phases"] if phase["status"] != "pending"]
    capacity = receipt["http_capacity"].get("max_request_workers")
    blockers = receipt["blockers"]
    parts = [mode, budget_text]
    if wait:
        parts.append(f"回合等待预算 {wait:g} 秒")
    parts.append("阶段 " + "、".join(phases) if phases else "接班阶段待观察")
    if capacity is not None:
        parts.append(f"HTTP 工作线程容量 {capacity}")
    if blockers:
        reasons = "、".join(dict.fromkeys(str(row.get("reason") or "unknown") for row in blockers
                                        if isinstance(row, dict)))
        parts.append(f"未结清 {ref_count(blockers)} 项" + (f"（{reasons}）" if reasons else ""))
    return "，".join(parts) + "。"


# LLM: 托管身份只来自 Gateway 服务进程启动时写进自身环境的进程号（cli/gateway_host_guard 负责写入）；缺失或坏值返回 0。
# 函数用途: 返回托管当前进程的 Gateway 进程号，工具据此确认自己运行在 Gateway 里、能安排安全重启。
def hosting_gateway_pid() -> int:
    try:
        return max(0, int(os.environ.get(HOSTING_GATEWAY_PID_ENV, "") or 0))
    except ValueError:
        return 0


# LLM: 路径只由已确认的 Gateway 根目录派生，不接受调用方传入的任意路径。
# 函数用途: 返回待执行重启请求文件的位置。
def restart_request_path(paths: GatewayPaths) -> Path:
    return Path(paths.root) / "gateway_restart.request"


# LLM: 标记由旧进程在排空成功后写入，新进程启动时消费一次。
# 函数用途: 返回“排空完成、等待接班”标记文件的位置。
def restart_completed_path(paths: GatewayPaths) -> Path:
    return Path(paths.root) / "gateway_restart.completed"


# LLM: 只存冷却与防循环需要的结构化时间点，不存原因正文以外的内容。
# 函数用途: 返回重启冷却与近期记录文件的位置。
def restart_state_path(paths: GatewayPaths) -> Path:
    return Path(paths.root) / "gateway_restart_state.json"


# LLM: 进程内只读快照；draining 表示已停领新请求，调用方据此暂停派发与后台 tick。
# 函数用途: 判断本进程是否处在安全重启排空中。
def restart_draining() -> bool:
    with _phase_lock:
        return _phase["phase"] in {"turn_wait", "tool_drain", "exiting"}


# LLM: 只读快照，供状态投影与测试；返回副本。
# 函数用途: 返回当前排空阶段、请求编号和开始时间。
def restart_phase() -> dict[str, object]:
    with _phase_lock:
        return dict(_phase)


def _set_phase(phase: str, request_id: str = "") -> None:
    with _phase_lock:
        _phase.update(phase=phase, request_id=request_id, since=time.time() if phase != "idle" else 0.0)


# LLM: 测试与异常收尾专用：把阶段和工具关口都恢复到空闲，不动任何文件。
# 函数用途: 重置进程内排空状态并重新打开工具关口。
def reset_restart_drain_state() -> None:
    _set_phase("idle")
    open_tool_gate()


# LLM: 写入在请求文件锁内完成；同一目标进程已有待执行请求时只追加发起方并返回 coalesced，冷却与防循环按结构化时间判断。
# requester 只接受调用方已核验的结构化身份字段；reason 仅供展示，截断到 200 字。
# 函数用途: 提交一次安全重启请求，返回 scheduled / coalesced / cooldown / loop_guard 之一及请求内容；会写请求文件。
# LLM: restart 与 stop_for_update 显式区分，同 PID 的不同操作不合并，仍沿原排空请求文件。
# 函数用途: restart 与 stop_for_update 显式区分，同 PID 的不同操作不合并，仍沿原排空请求文件。 修改需同步原控制、恢复或权限测试。
def submit_restart_request(
    paths: GatewayPaths,
    *,
    target_pid: int,
    requester: dict[str, object],
    reason: str,
    cooldown_seconds: float,
    operation: str = "restart",
    now: float | None = None,
    config: object | None = None,
    target_identity: dict[str, object] | None = None,
    update_timeout_seconds: float | None = None,
) -> dict[str, object]:
    if operation not in {"restart", "stop_for_update"}:
        raise ValueError("排空操作无效")
    current = time.time() if now is None else float(now)
    requester = {str(k): v for k, v in dict(requester or {}).items() if v not in (None, "")}
    refusal = _cooldown_or_loop_refusal(paths, requester, current, cooldown_seconds)
    if refusal is not None:
        return refusal
    outcome: dict[str, object] = {}
    if target_identity is None:
        state = read_json_file_report(paths.state).payload or {}
        target_identity = state.get("process_identity") if state.get("pid") == target_pid else None
    target_identity = complete_process_identity(target_identity)
    if target_identity is not None and target_identity["pid"] != target_pid:
        raise ValueError("排空目标 PID 与原进程出生身份不一致")
    planned = restart_receipt(operation=operation, **restart_budget_options(config),
                              http_capacity=live_restart_capacity(paths, target_pid))

    checkpoint = update_timeout_seconds is not None
    if checkpoint:
        if (operation != "stop_for_update" or target_identity is None
                or not math.isfinite(update_timeout_seconds) or not 0 < update_timeout_seconds <= 15):
            raise ValueError("快速更新停机须指定完整进程身份和不超过 15 秒的正时限")
        planned.update(mode="checkpoint", budgets={
            "turn_wait_seconds": 0.0, "drain_seconds": 0.0, "handover_seconds": update_timeout_seconds,
        })

    def updater(existing: dict) -> dict:
        incumbent_identity = existing.get("target_process_identity")
        if (existing.get("schema") == REQUEST_SCHEMA
                and existing.get("status") in {"pending", "cleanup_started"}
                and not _pending_checkpoint_expired(existing, now=current)
                and existing.get("target_pid") == target_pid
                and (target_identity is None or incumbent_identity in (None, target_identity))):
            if (existing.get("operation", "restart") != operation
                    or update_checkpoint_requested(existing) != checkpoint):
                outcome.update(status="conflict")
                return existing
            extra = list(existing.get("additional_requesters") or [])
            if requester and requester != existing.get("requester") and requester not in extra:
                extra.append(requester)
            outcome.update(status="coalesced")
            return {**existing, "additional_requesters": extra}
        outcome.update(status="scheduled")
        return {
            "schema": REQUEST_SCHEMA,
            "request_id": f"gwrestart-{int(current)}-{uuid.uuid4().hex[:12]}",
            "status": "pending",
            "operation": operation,
            **({"update_policy": UPDATE_CHECKPOINT} if checkpoint else {}),
            "target_pid": int(target_pid),
            **({"target_process_identity": target_identity} if target_identity is not None else {}),
            "reason": str(reason or "").strip()[:200],
            "requested_at": current,
            "requester": requester,
            "additional_requesters": [],
            "restart_receipt": planned,
        }

    payload = update_json_file_atomic(restart_request_path(paths), updater)
    if outcome.get("status") == "conflict":
        # 在位请求原样保留、未登记本次发起方；回执只描述在位操作，入口不得把它渲染成本次受理。
        return {"status": "conflict", "error_code": RESTART_CONFLICT_ERROR_CODE, "side_effect_state": "not_started",
                "requested_operation": operation, "incumbent_operation": str(payload.get("operation") or "restart"),
                "incumbent_request_id": str(payload.get("request_id") or ""), "request": payload,
                "next_step": "等在位排空完成或取消后再提交；用 gateway_status 工具查看在位请求进度，不要原样重试。"}
    if outcome.get("status") == "scheduled":
        _record_recent_request(paths, requester, current)
    return {"status": outcome.get("status", "scheduled"), "request": payload,
            "restart_receipt": payload.get("restart_receipt") or planned}


# LLM: 各入口共用的受理判据：只有新排队或同操作合并算受理；冲突、冷却、防循环都是未开始的拒绝。
# 函数用途: 判断一次重启/停机提交结果是否已被受理。
def restart_request_admitted(result: dict[str, object]) -> bool:
    return str(result.get("status") or "") in RESTART_ADMITTED_STATUSES


def _cooldown_or_loop_refusal(
    paths: GatewayPaths,
    requester: dict[str, object],
    now: float,
    cooldown_seconds: float,
) -> dict[str, object] | None:
    state = read_json_file_report(restart_state_path(paths)).payload or {}
    last_done = float(state.get("last_drained_at") or 0.0)
    remaining = float(cooldown_seconds or 0.0) - (now - last_done)
    if last_done and remaining > 0:
        return {"status": "cooldown", "retry_after_seconds": round(remaining, 1)}
    thread_id = str(requester.get("thread_id") or "")
    if not thread_id:
        return None
    recent = [
        item for item in state.get("recent_requests") or []
        if isinstance(item, dict) and str(item.get("thread_id") or "") == thread_id
        and now - float(item.get("requested_at") or 0.0) <= LOOP_GUARD_WINDOW_SECONDS
    ]
    if len(recent) >= LOOP_GUARD_LIMIT_COUNT:
        return {"status": "loop_guard", "recent_count": len(recent)}
    return None


def _record_recent_request(paths: GatewayPaths, requester: dict[str, object], now: float) -> None:
    def updater(state: dict) -> dict:
        recent = [
            item for item in state.get("recent_requests") or []
            if isinstance(item, dict) and now - float(item.get("requested_at") or 0.0) <= LOOP_GUARD_WINDOW_SECONDS
        ]
        recent.append({"thread_id": str(requester.get("thread_id") or ""), "requested_at": now})
        return {**state, "schema": STATE_SCHEMA, "recent_requests": recent[-20:]}

    update_json_file_atomic(restart_state_path(paths), updater)


# LLM: 只返回目标是本进程的待执行请求；其他进程号或坏文件一律视为无请求。
# 函数用途: 读取指向本 Gateway 进程的待执行重启请求。
def pending_restart_request(paths: GatewayPaths, *, pid: int, blocking: bool = True) -> dict[str, object] | None:
    payload = read_json_file_report(restart_request_path(paths), blocking=blocking).payload or {}
    if payload.get("schema") != REQUEST_SCHEMA or payload.get("status") != "pending":
        return None
    if "update_policy" in payload:
        receipt = payload.get("restart_receipt")
        budgets = receipt.get("budgets") if isinstance(receipt, dict) else None
        timeout = budgets.get("handover_seconds") if isinstance(budgets, dict) else None
        target = complete_process_identity(payload.get("target_process_identity"))
        if (not update_checkpoint_requested(payload) or not target or target["pid"] != pid
                or type(timeout) not in (int, float) or not 0 < timeout <= 15
                or receipt.get("mode") != "checkpoint"):
            return None
    return payload if payload.get("target_pid") == pid else None


def _pending_checkpoint_expired(request: dict, *, now: float) -> bool:
    # 普通排空仍由原宿主裁决到期/取消，后来的发起方只能合并或收到冲突。
    if not update_checkpoint_requested(request):
        return False
    requested_at = request.get("requested_at")
    if (request.get("status") != "pending" or type(requested_at) not in (float, int)
            or not math.isfinite(requested_at)):
        return False
    receipt = request.get("restart_receipt")
    budgets = receipt.get("budgets") if isinstance(receipt, dict) else None
    timeout = budgets.get("handover_seconds") if isinstance(budgets, dict) else None
    return (type(timeout) in (int, float) and math.isfinite(timeout) and timeout > 0
            and restart_request_remaining(request, timeout, now=now) <= 0)


def restart_request_remaining(request: dict, budget: float, *, now: float) -> float:
    """年龄与原回执上限共同约束旧进程与等候端的同一请求。"""
    requested_at = request.get("requested_at")
    if type(requested_at) not in (int, float) or not math.isfinite(requested_at):
        return 0.0
    receipt = request.get("restart_receipt") or {}
    recorded_budget = (receipt.get("budgets") or {}).get("handover_seconds")
    if type(recorded_budget) in (int, float) and math.isfinite(recorded_budget) and recorded_budget > 0:
        budget = min(budget, recorded_budget)
    return max(0.0, budget - max(0.0, now - requested_at))


def admit_restart_request(paths: GatewayPaths, request: dict, *, process_identity: dict,
                          budget: float, begin_cleanup: bool = False) -> tuple[dict | None, str]:
    """在原请求锁内核对未撤的代次与期限，成功后才可进入不可逆收尾。"""
    admitted = None
    reason = "restart_request_changed"

    def update(current):
        nonlocal admitted, reason
        if (current.get("schema") != REQUEST_SCHEMA or current.get("status") != "pending"
                or not _same_restart_request(current, request)
                or (update_checkpoint_requested(request) and current.get("restart_receipt") != request.get("restart_receipt"))):
            return current
        target_identity = current.get("target_process_identity")
        if target_identity is not None and target_identity != process_identity:
            reason = "restart_target_generation_changed"
        elif restart_request_remaining(current, budget, now=time.time()) <= 0:
            reason = "restart_request_expired"
        else:
            reason = ""
            admitted = {**current, "status": "cleanup_started"} if begin_cleanup else current
            return admitted
        return {**current, "status": "cancelled", "cancel_reason": reason}

    try:
        update_json_file_atomic(restart_request_path(paths), update, blocking=False, require_existing=True)
    except FileNotFoundError:
        return None, "restart_request_changed"
    except BlockingIOError:
        return None, "restart_request_lock_busy"
    return admitted, reason


def _same_restart_request(current: dict, request: dict) -> bool:
    return bool(request.get("request_id")) and all(
        current.get(key) == request.get(key)
        for key in ("request_id", "target_pid", "target_process_identity", "requested_at", "operation", "update_policy")
    )


def _remove_restart_request(paths: GatewayPaths, request: dict) -> None:
    path = restart_request_path(paths)
    try:
        with locked_json_path(path, blocking=False):
            raw = read_bytes_beneath(path.parent, (path.name,), max_bytes=GATEWAY_STATE_MAX_BYTES)
            current = json.loads(raw) if raw is not None else None
            if isinstance(current, dict) and _same_restart_request(current, request):
                path.unlink()
    except (OSError, ValueError):
        pass


# LLM: 在服务主线程同步运行；active_turns由调用方合计本进程前台准入与后台活跃片，不数
# processing 目录，避免遗留文件拖满等待）。第一段期间派发与后台 tick 暂停，在跑的回合照常完成；第二段关闭工具关口。
# 成功时保持exiting与关口关闭；停止优先复位，graceful 超时取消，fast 计划重启或显式强制则携带未退工具数交接，不强杀或声称物理归零。
# 函数用途: 执行两段排空并返回结果；会改变进程内排空阶段与工具关口，并通过 on_progress 回报阶段。
def run_restart_drain(
    request: dict[str, object],
    *,
    active_turns: Callable[[], int],
    turn_wait_seconds: float,
    drain_timeout_seconds: float,
    force_on_drain_timeout: bool = False,
    mode: str = "graceful",
    fast_timeout_seconds: float = 2.0,
    stop_requested: Callable[[], bool] = lambda: False,
    on_progress: Callable[[dict[str, object]], None] | None = None,
    handover_timeout_seconds: float | None = None,
    handover_deadline: float | None = None,
) -> dict[str, object]:
    request_id = str(request.get("request_id") or "")
    # fast 只适用于计划重启；旧 drain_timeout=0 仍然是不限等待。
    fast = mode == "fast" and str(request.get("operation") or "restart") == "restart"
    if mode not in {"fast", "graceful"} or (fast and (not math.isfinite(fast_timeout_seconds) or fast_timeout_seconds <= 0)):
        return {"ok": False, "reason": "invalid_restart_policy", "request_id": request_id,
                "error_code": "GATEWAY_RESTART_POLICY_INVALID", "side_effect_state": "not_started",
                "next_step": "设置 gateway_restart_mode=fast|graceful，fast_timeout_seconds 必须为正有限秒数"}
    if handover_timeout_seconds is not None and handover_deadline is None:
        handover_deadline = time.monotonic() + handover_timeout_seconds
    planned = request.get("restart_receipt") or {}
    receipt = restart_receipt(operation=request.get("operation") or "restart", mode=mode,
                              fast_timeout_seconds=fast_timeout_seconds, turn_wait_seconds=turn_wait_seconds,
                              drain_timeout_seconds=drain_timeout_seconds, http_capacity=planned.get("http_capacity"),
                              handover_timeout_seconds=handover_timeout_seconds)

    def finish(result, blockers=()):
        return {**result, "restart_receipt": receipt_with_blockers(receipt, blockers)}

    if update_checkpoint_requested(request):
        # No turn wait and no per-tool wait. Existing durable operation ledgers, not this
        # marker, determine whether anything may be retried after physical exit.
        if stop_requested():
            return {"ok": False, "reason": "stop_requested", "request_id": request_id}
        _set_phase("exiting", request_id)
        close_tool_gate()
        tools = executing_tool_snapshot(limit=None)
        return {"ok": True, "request_id": request_id, "active_turns_at_exit": int(active_turns()),
                "restart_receipt": receipt_with_blockers(planned, tools), "unresolved_operation_refs": tools}

    _set_phase("turn_wait", request_id)
    report = on_progress or (lambda _facts: None)
    deadline = time.monotonic() + (0.0 if fast else max(0.0, float(turn_wait_seconds or 0.0)))
    if handover_deadline is not None:
        deadline = min(deadline, handover_deadline)
    turns = int(active_turns())
    report({"phase": "turn_wait", "active_turns": turns})
    while turns > 0 and time.monotonic() < deadline and not stop_requested():
        time.sleep(min(_POLL_SECONDS, max(0.0, deadline - time.monotonic())))
        turns = int(active_turns())
    if stop_requested():
        reset_restart_drain_state()
        return finish({"ok": False, "reason": "stop_requested", "request_id": request_id})
    _set_phase("tool_drain", request_id)
    close_tool_gate()
    report({"phase": "tool_drain", "active_turns": turns, "executing_tools": executing_tool_count()})
    if stop_requested():
        reset_restart_drain_state()
        return finish({"ok": False, "reason": "stop_requested", "request_id": request_id})
    timeout = float(fast_timeout_seconds) if fast else float(drain_timeout_seconds or 0.0)
    if handover_deadline is None:
        drained = wait_until_no_executing_tools(timeout if timeout > 0 else None)
    else:
        tool_deadline = min(handover_deadline, time.monotonic() + timeout) if timeout > 0 else handover_deadline
        while True:
            remaining = tool_deadline - time.monotonic()
            drained = wait_until_no_executing_tools(min(_POLL_SECONDS, max(0.0, remaining)))
            if drained or remaining <= 0 or stop_requested():
                break
    if stop_requested():
        reset_restart_drain_state()
        return finish({"ok": False, "reason": "stop_requested", "request_id": request_id})
    # fast 计划重启到期仍有执行中工具时不取消：带未退工具事实强制交接，由接班进程启动恢复续跑；
    # graceful 与 stop_for_update 保持原“排空超时即取消”的严格合同。
    if not drained and not fast and (handover_deadline is not None or not force_on_drain_timeout):
        executing = executing_tool_count()
        blockers = executing_tool_snapshot(limit=None)
        reset_restart_drain_state()
        return finish({"ok": False, "reason": "drain_timeout", "executing": executing, "request_id": request_id,
                **({"error_code": "GATEWAY_RESTART_WRITES_UNSETTLED", "side_effect_state": "unknown",
                    "executing_tools": blockers,
                    "next_step": "核对原工具操作回执后重新安排重启；不要重放未确认写入"} if handover_deadline is not None else {})}, blockers)
    _set_phase("exiting", request_id)
    result = {"ok": True, "request_id": request_id, "active_turns_at_exit": turns}
    if fast:
        result["restart_mode"] = "fast"
    if not drained:
        snapshot = executing_tool_snapshot(limit=None)
        result.update(forced_after_drain_timeout=True, executing_tools_at_exit=len(snapshot),
                      executing_tools=snapshot, unresolved_operation_refs=snapshot)
    return finish(result, result.get("unresolved_operation_refs", ()))


# LLM: 旧进程排空或显式强制超时后原子写交接标记；强制保留工具未退事实，不授重放权，不启动任何进程。
# 函数用途: 写入“排空完成、等待接班”标记，供新进程启动时续跑与通知发起方。
def mark_restart_drained(
    paths: GatewayPaths,
    request: dict[str, object],
    *,
    old_pid: int,
    old_process_started_at: float,
    active_turns_at_exit: int,
    forced_after_drain_timeout: bool = False,
    executing_tools_at_exit: int = 0,
    executing_tools: list[dict[str, object]] | None = None,
    unresolved_operation_refs: list[dict[str, object]] | None = None,
    cleanup_result: dict[str, object] | None = None,
    old_process_identity: dict[str, object] | None = None,
    deadline: float | None = None,
) -> dict[str, object]:
    now = time.time()
    marker = {
        **{k: v for k, v in request.items() if k != "status"},
        "schema": COMPLETED_SCHEMA,
        "old_pid": int(old_pid),
        "old_process_started_at": float(old_process_started_at or 0.0),
        "drained_at": now,
        "active_turns_at_exit": int(active_turns_at_exit),
    }
    if forced_after_drain_timeout:
        snapshot = executing_tool_snapshot(limit=None) if executing_tools is None else list(executing_tools)
        marker.update(forced_after_drain_timeout=True, executing_tools_at_exit=int(executing_tools_at_exit),
                      executing_tools=snapshot,
                      unresolved_operation_refs=list(unresolved_operation_refs if unresolved_operation_refs is not None else snapshot))
    elif unresolved_operation_refs is not None:
        marker["unresolved_operation_refs"] = list(unresolved_operation_refs)
    if cleanup_result is not None:
        marker["cleanup_result"] = dict(cleanup_result)
    if old_process_identity is not None:
        marker["old_process_identity"] = dict(old_process_identity)
    write_json_file_atomic(restart_completed_path(paths), marker, deadline=deadline)
    update_json_file_atomic(
        restart_state_path(paths),
        lambda state: {**state, "schema": STATE_SCHEMA, "last_drained_at": now,
                       "last_request_id": str(request.get("request_id") or "")},
        deadline=deadline,
    )
    _remove_restart_request(paths, request)
    return marker


def cancel_restart_request(
    paths: GatewayPaths, request: dict[str, object], result: dict[str, object], *,
    summary_deadline: float | None = None,
) -> bool:
    """持久关闭同一请求的准入，取消摘要仅作尽力记录。"""
    cancelled = False

    def update(current):
        nonlocal cancelled
        reversible_statuses = {"pending", "cancelled"}
        if request.get("status") == "cleanup_started":
            # 主循环持有本次收尾准入，但尚未退出服务循环。初始标记失败时仍可撤销。
            reversible_statuses.add("cleanup_started")
        if current.get("status") not in reversible_statuses or not _same_restart_request(current, request):
            return current
        cancelled = True
        return {**current, "status": "cancelled", "cancel_reason": result.get("reason")}

    try:
        update_json_file_atomic(restart_request_path(paths), update, blocking=False, require_existing=True)
    except (FileNotFoundError, BlockingIOError):
        return False
    if not cancelled:
        return False
    _remove_restart_request(paths, request)
    snapshot = list(result.get("executing_tools") or executing_tool_snapshot())
    # 请求已持久取消，辅助摘要写入失败时由调用方继续发表取消状态。
    try:
        update_json_file_atomic(
            restart_state_path(paths),
            lambda state: {**state, "schema": STATE_SCHEMA, "last_cancelled": {
                "request_id": str(request.get("request_id") or ""),
                "reason": str(result.get("reason") or ""),
                **{key: result[key] for key in ("error_code", "side_effect_state", "next_step") if key in result},
                **({"restart_receipt": result["restart_receipt"]} if "restart_receipt" in result else {}),
                "executing": int(result.get("executing") or 0),
                **({"executing_tools": snapshot} if snapshot else {}),
                "cancelled_at": time.time(),
            }},
            blocking=False, deadline=summary_deadline,
        )
    except OSError as exc:
        logging.getLogger(__name__).warning(
            "gateway_restart_cancel_summary_deferred request_id=%.96r error=%s errno=%s "
            "side_effect_state=request_cancelled next_step=用 gateway_status 工具核验原实例和取消状态",
            request.get("request_id"), type(exc).__name__, exc.errno,
        )
    return True


def _read_restart_marker(path: Path) -> dict[str, object] | None:
    try:
        # lstat 只把真正缺失视为空，不让 Path.exists 吞掉首读的 EIO。
        path.lstat()
        with locked_json_path(path):
            raw = read_bytes_beneath(path.parent, (path.name,))
            marker = json.loads(raw) if raw is not None else None
    except (FileNotFoundError, ValueError):
        return None
    return marker if isinstance(marker, dict) else None


def _confirmed_restart_exit(marker: dict, old_pid: int, cleanup: object) -> bool:
    """两阶段交接不能退回早期的裸 PID 格式。缺证时保留原件，由普通启动恢复独立核对各请求租约。"""
    identity = complete_process_identity(marker.get("old_process_identity"))
    request_id = marker.get("request_id")
    if (identity is None or identity["pid"] != old_pid or not isinstance(cleanup, dict)
            or not isinstance(request_id, str) or not request_id.strip()):
        return False
    # 旧版可不带受理目标身份；若有，最终发布者必须仍是受理时指定的同一代。
    target = marker.get("target_pid", old_pid)
    publisher = cleanup.get("pid", old_pid)
    if (type(target) is not int or target != old_pid or type(publisher) is not int or publisher != old_pid
            or ("target_process_identity" in marker
                and complete_process_identity(marker["target_process_identity"]) != identity)):
        return False
    return daemon_metadata.process_identity_is_live(identity) is False


# 预检和消费核对同一旧代。PID 可复用，出生信息未知不等于已退出。
# 函数用途: 默认消费原完成标记；不支持B4的协调者可只读确认并保留标记，不能先删除再拒绝。
def consume_restart_marker(
    paths: GatewayPaths,
    *,
    old_pid_alive: Callable[[int], bool],
    now: float | None = None,
    consume: bool = True,
    expected_marker: dict[str, object] | None = None,
) -> dict[str, object] | None:
    path = restart_completed_path(paths)
    try:
        marker = _read_restart_marker(path) or {}
    except OSError as error:
        if consume or not _transient_read_failure(error):
            raise
        # 只读首检只重试瞬时 I/O。任何输入都不会将重试变成消费。
        marker = _read_restart_marker(path) or {}
    if marker.get("schema") != COMPLETED_SCHEMA or (expected_marker is not None and marker != expected_marker):
        return None
    old_pid = marker.get("old_pid")
    if type(old_pid) is not int or old_pid <= 0:
        return None
    drained_at = marker.get("drained_at")
    current = time.time() if now is None else float(now)
    if (type(drained_at) not in (int, float) or drained_at <= 0
            or (type(drained_at) is float and not math.isfinite(drained_at)) or not math.isfinite(current)):
        return None
    if drained_at > current + MARKER_MAX_FUTURE_SKEW_SECONDS:
        logging.getLogger(__name__).warning(
            "gateway_restart_marker_refused reason=drained_at_too_far_in_future max_skew_seconds=%g "
            "side_effect_state=marker_retained next_step=核对两代 Gateway 的系统时间，同步时钟后重新确认交接标记",
            MARKER_MAX_FUTURE_SKEW_SECONDS,
        )
        return None
    checkpoint = update_checkpoint_requested(marker)
    cleanup = marker.get("cleanup_result")
    if ("old_process_identity" in marker or "target_process_identity" in marker
            or "cleanup_result" in marker or marker.get("operation") == "stop_for_update"):
        if not _confirmed_restart_exit(marker, old_pid, cleanup):
            return None
    elif old_pid_alive(old_pid):
        # 只兼容早于两阶段收尾且不含代次字段的普通排空标记。
        return None
    if checkpoint:
        if not update_checkpoint_ready(marker):
            return None
        # An offline upgrade can outlast the ordinary ten-minute restart TTL.
        # Never extend that TTL across a different host or a superseding decision.
        state = read_json_file_report(paths.state).payload or {}
        if (state.get("restart_request_id") != marker["request_id"]
                or state.get("pid") != old_pid or state.get("process_identity") != marker["old_process_identity"]
                or state.get("started_at") != marker.get("old_process_started_at")
                or state.get("cleanup_result") != project_gateway_state_lists(cleanup)):
            return None
    elif isinstance(cleanup, dict):
        status = cleanup.get("status")
        if (status not in ("clean_drain", "forced_after_drain_timeout", "safe_model_handoff", "safe_background_handoff")
                or cleanup.get("handover_allowed") is not True):
            return None
        if (status == "safe_model_handoff"
                and (marker.get("restart_mode") != "fast" or cleanup.get("predecessor_exit_required") is not True)):
            return None
        if (status == "safe_background_handoff"
                and (cleanup.get("predecessor_exit_required") is not True or not marker.get("background_resume_refs"))):
            return None
    if consume:
        try:
            with locked_json_path(path):
                raw = read_bytes_beneath(path.parent, (path.name,))
                if raw is None or json.loads(raw) != marker:
                    return None
                path.unlink()
        except (FileNotFoundError, ValueError):
            return None
    if not checkpoint and current - drained_at > MARKER_MAX_AGE_SECONDS:
        return None
    return marker


class _ContinuationSummary(dict):
    def __init__(self, payload: dict[str, object]) -> None:
        filtered_skipped = [
            item for item in list(payload.get("skipped") or [])
            if isinstance(item, dict)
            and item.get("reason") not in {"invalid_requester", "missing_thread_id", "missing_conversation_store_root"}
        ]
        super().__init__(written=int(payload.get("written") or 0), skipped=filtered_skipped)
        self._notification_results = list(payload.get("notification_results") or [])

    def __getitem__(self, key: object) -> object:
        if key == "notification_results":
            return self._notification_results
        return super().__getitem__(key)

    def get(self, key: object, default: object = None) -> object:
        if key == "notification_results":
            return self._notification_results
        return super().get(key, default)


# LLM: 由接班进程在启动恢复后调用；观测文字明确“重启已完成、不要再次重启”，防止续跑回合再触发重启。
# 函数用途: 重启完成后通知发起会话继续原来的工作；返回写入条数与跳过/失败原因（只含异常类型）。
def append_restart_continuations(marker: dict[str, object], *, home_root: str | Path) -> dict[str, object]:
    request_id = str(marker.get("request_id") or "")
    downtime = max(0.0, time.time() - float(marker.get("drained_at") or time.time()))
    summary = (
        f"Gateway 安全重启已完成（请求 {request_id}，旧进程 {int(marker.get('old_pid') or 0)} 已退出，"
        f"新进程 {os.getpid()} 已接班，停顿约 {downtime:.0f} 秒）。重启前未完成的回合会自动续跑。"
        "不要再次调用 restart_gateway，也不要为了验证而重启；如果重启前在排查问题，请直接继续排查并向用户汇报结果。"
    )
    return _ContinuationSummary(
        notify_restart_requesters(marker, home_root=home_root, event_type=CONTINUATION_EVENT_TYPE, summary=summary)
    )


# LLM: 由旧进程在排空超时取消重启后调用；发起方的工具回执写的是“已安排”，这里补上结构化的取消事实。
# 函数用途: 告诉发起会话这次重启已取消、原因和仍在执行的工具数，服务照常运行。
def append_restart_cancellation(
    request: dict[str, object], result: dict[str, object], *, home_root: str | Path,
) -> dict[str, object]:
    summary = (
        f"Gateway 安全重启已取消（请求 {request.get('request_id') or ''}，原因 {result.get('reason') or ''}，"
        f"仍在执行的副作用工具 {int(result.get('executing') or 0)} 个）。"
        + (f"错误码 {result['error_code']}，副作用状态 {result.get('side_effect_state') or 'unknown'}。"
           f"{result.get('next_step') or ''}。" if result.get("error_code") else "")
        + ("最终收尾未完成，已阻止接班，未确认操作仍保持未知。" if result.get("reason") == "drain_incomplete"
           else "Gateway 没有重启、照常服务。") +
        "不要立刻重复安排；先告诉用户哪些工作还在跑，由用户决定等它结束后再重启还是放弃。"
    )
    receipt = result.get("restart_receipt") or request.get("restart_receipt")
    record = {**request, "restart_receipt": receipt} if receipt else request
    return notify_restart_requesters(record, home_root=home_root, event_type=CANCELLED_EVENT_TYPE, summary=summary)


# LLM: 只给记录了会话存储根与会话编号的发起方各写一条观测+唤醒（按事件类型+请求编号去重）；存储根必须位于 my-agent
# 数据根之内且已存在，否则跳过，不创建目录。独立定时运行会话取消时只写被动观测，唤醒转给origin_thread_id防二次触发。
# 函数用途: 把重启完成/取消事实写进发起会话的持久唤醒；返回写入条数与跳过原因（只含异常类型）。
def notify_restart_requesters(
    record: dict[str, object], *, home_root: str | Path, event_type: str, summary: str,
) -> dict[str, object]:
    from ..conversation.store import ConversationStore

    receipt = record.get("restart_receipt")
    if receipt:
        summary += " " + render_restart_receipt(receipt)

    root = Path(home_root).expanduser().resolve(strict=False) if home_root else None
    request_id = str(record.get("request_id") or "")
    written, skipped, results = 0, [], []
    for index, requester in enumerate([record.get("requester"), *list(record.get("additional_requesters") or [])]):
        row = {"requester_index": index, "request_id": request_id, "event_type": event_type,
               "thread_id": str(requester.get("thread_id") or "") if isinstance(requester, dict) else "",
               "status": "skipped", "reason": ""}
        results.append(row)
        if not isinstance(requester, dict):
            row["reason"] = "invalid_requester"
            skipped.append({"thread_id": "", "reason": row["reason"]})
            continue
        thread_id = str(requester.get("thread_id") or "")
        raw_root = str(requester.get("conversation_store_root") or "")
        if not thread_id or not raw_root:
            row["reason"] = "missing_thread_id" if not thread_id else "missing_conversation_store_root"
            skipped.append({"thread_id": thread_id, "reason": row["reason"]})
            continue
        if root is None:
            row["reason"] = "missing_home_root"
            skipped.append({"thread_id": thread_id, "reason": row["reason"]})
            continue
        try:
            store_root = Path(raw_root).expanduser().resolve(strict=False)
        except (OSError, ValueError, RuntimeError) as exc:
            row.update(status="failed", reason=type(exc).__name__)
            skipped.append({"thread_id": thread_id, "reason": row["reason"]})
            continue
        if root not in store_root.parents or not store_root.is_dir():
            row["reason"] = "store_root_outside_home"
            skipped.append({"thread_id": thread_id, "reason": row["reason"]})
            continue
        shared = {"thread_id": thread_id, "urgency": "normal",
                  "metadata": {"restart_request_id": request_id, "old_pid": record.get("old_pid") or record.get("target_pid")}}
        if receipt:
            shared["metadata"]["restart_receipt"] = receipt
        try:
            store = ConversationStore(store_root, initialize=False)
            thread = store.threads.load(thread_id)
            if thread is None:
                row["reason"] = "thread_not_found"
                skipped.append({"thread_id": thread_id, "reason": row["reason"]})
                continue
            meta = thread.metadata if thread is not None and isinstance(thread.metadata, dict) else {}
            if event_type == CANCELLED_EVENT_TYPE and (meta.get("thread_kind") == "scheduled" or thread_id.startswith("thread-srun_")):
                store.observations.append({**shared, "event_type": event_type, "requires_main_agent": False, "summary": summary})
                origin_id = str(meta.get("origin_thread_id") or "")
                if origin_id and origin_id != thread_id and store.threads.load(origin_id) is not None:
                    origin_shared = {**shared, "thread_id": origin_id}
                    store.wakes.append_observation(
                        {**origin_shared, "event_type": event_type, "requires_main_agent": True, "summary": summary},
                        {**origin_shared, "reason": event_type, "summary": summary, "dedupe_key": f"{event_type}:{request_id}"},
                    )
                    row["wake_thread_id"] = origin_id
                else:
                    row["wake_skipped_reason"] = "scheduled_origin_unavailable"
            else:
                store.wakes.append_observation(
                    {**shared, "event_type": event_type, "requires_main_agent": True, "summary": summary},
                    {**shared, "reason": event_type, "summary": summary, "dedupe_key": f"{event_type}:{request_id}"},
                )
            written += 1
            row["status"] = "written"
        except Exception as exc:  # noqa: BLE001 - 单个会话通知失败不能阻止 Gateway 启动或恢复服务
            row.update(status="failed", reason=type(exc).__name__)
            skipped.append({"thread_id": thread_id, "reason": row["reason"]})
    return {"written": written, "skipped": skipped, "notification_results": results}


__all__ = [
    "CANCELLED_EVENT_TYPE",
    "COMPLETED_SCHEMA",
    "CONTINUATION_EVENT_TYPE",
    "HOSTING_GATEWAY_PID_ENV",
    "REQUEST_SCHEMA",
    "RESTART_ADMITTED_STATUSES",
    "RESTART_CONFLICT_ERROR_CODE",
    "RESTART_DRAIN_HOLD_REASON",
    "append_restart_cancellation",
    "append_restart_continuations",
    "cancel_restart_request",
    "consume_restart_marker",
    "hosting_gateway_pid",
    "mark_restart_drained",
    "notify_restart_requesters",
    "pending_restart_request",
    "reset_restart_drain_state",
    "restart_completed_path",
    "restart_draining",
    "restart_phase",
    "restart_request_admitted",
    "restart_request_path",
    "restart_state_path",
    "run_restart_drain",
    "submit_restart_request",
]
