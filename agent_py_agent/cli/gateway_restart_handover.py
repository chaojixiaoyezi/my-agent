# LLM: Gateway 安全重启的进程级接线：服务主循环里执行排空、收尾后交给接班进程、接班进程等旧进程退出再启动恢复。
# 请求/排空/标记的状态源在 agent/gateway_parts/restart_service；这里只做进程与服务管理器相关的动作，不读对话正文。
# systemd 托管（cgroup 属于本服务单元）或 launchd 托管（XPC_SERVICE_NAME 等于本服务标签）时返回退出码 75 交给管理器拉起，
# 否则自己拉起带 --after-pid 的接班进程。改动须同步 test_gateway_safe_restart.py 与 docs/design/GATEWAY_SAFE_RESTART.md。
# 模块用途: 让 Gateway 排空已接纳的请求、安全换进程，并通知发起方。
from __future__ import annotations

import logging
import math
import os
import sys
import time
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path

from ..agent.common.json_io import check_io_deadline
from ..agent.conversation.background_shutdown import SHUTDOWN_WAIT_SECONDS
from ..agent.gateway_parts import daemon_metadata, is_pid_alive, wait_for_pid_exit
from ..agent.gateway_parts.daemon_control import (
    GATEWAY_SERVICE_RESTART_EXIT_CODE,
    build_process_identity,
    get_running_pid,
    stop_request_targets_process,
)
from ..agent.gateway_parts.gateway_state_bounds import (
    GatewayStateOversized,
    fit_or_refuse,
    project_gateway_state_lists,
    project_refs,
    ref_count,
    refs_digest,
)
from ..agent.gateway_parts.io import (
    gateway_terminal_cleanup_scope,
    read_json_file,
    read_json_file_report,
    update_json_file_atomic,
)
from ..agent.gateway_parts.request_worker import admission
from ..agent.gateway_parts.restart_service import (
    _POLL_SECONDS as _RESTART_POLL_SECONDS,
)
from ..agent.gateway_parts.restart_service import (
    admit_restart_request,
    append_restart_cancellation,
    append_restart_continuations,
    cancel_restart_request,
    consume_restart_marker,
    live_restart_capacity,
    mark_restart_drained,
    mark_restart_startup_phase,
    measure_restart_startup,
    pending_restart_request,
    receipt_with_blockers,
    render_restart_receipt,
    reset_restart_drain_state,
    restart_budget_options,
    restart_completed_path,
    restart_receipt,
    restart_request_admitted,
    restart_request_remaining,
    restart_startup_snapshot,
    run_restart_drain,
    submit_restart_request,
    update_checkpoint_ready,
    update_checkpoint_requested,
)
from ..agent.gateway_parts.status_rendering import (
    GATEWAY_STALE_SECONDS,
    StartupProgress,
    StartupWatch,
    gateway_readiness,
    render_drain_progress,
)
from .gateway_host_guard import refuse_stopping_hosting_gateway
from .gateway_service import _get_launchd_label, get_service_name
from .models import GatewayRunContext

# 重启交接等待前任进程退出最多 60 秒，超时按异常处理
PREDECESSOR_EXIT_WAIT_SECONDS = 60.0


# LLM: 只在服务主循环里调用；有指向本进程的请求才排空。停止请求优先于重启：排空期间收到停止请求就撤销重启，
# 交回主循环按停止处理。graceful/stop_for_update 排空超时取消时给发起会话写一条取消通知；fast 计划重启到期仍有工具或后台未结
# 则记 forced_after_drain_timeout 强制交接。成功时返回带 restart 标记的结束报告，其余返回 None 继续服务。
# 函数用途: 汇总前后台回合后两段排空；按重启策略记录强制超时，停止请求优先并复位工具门。
def drain_for_requested_restart(context: GatewayRunContext, process_identity: dict[str, object]) -> dict | None:
    paths = context.paths
    request = pending_restart_request(paths, pid=os.getpid(), blocking=False)
    if request is None:
        return None
    budgets = restart_budget_options(context.agent.config)
    checkpoint = update_checkpoint_requested(request)
    timeout = budgets["handover_timeout_seconds"]
    if checkpoint:
        timeout = min(timeout, 15.0, request["restart_receipt"]["budgets"]["handover_seconds"])
    publish_reserve = min(SHUTDOWN_WAIT_SECONDS, timeout / 20)
    checked, refusal = admit_restart_request(paths, request, process_identity=process_identity, budget=timeout)
    if refusal in {"restart_request_changed", "restart_request_lock_busy"}:
        return None
    if checked is None:
        _cancel_reversible_restart(context, request, {"reason": refusal},
                                   request.get("restart_receipt"), summary_budget=publish_reserve)
        return None
    request = checked
    request_id = str(request.get("request_id") or "")
    # 只有 fast 策略下的计划重启才允许到期强制交接；graceful 与 stop_for_update 保持严格排空即取消。
    fast_restart = budgets["mode"] == "fast" and str(request.get("operation") or "restart") == "restart"
    background_shutdown = getattr(context, "background_shutdown", None)
    now = time.monotonic()
    hard_deadline = now + restart_request_remaining(request, timeout, now=time.time())
    if checkpoint:
        # One absolute budget from CLI submission through observed exit. Keep part for
        # post-publication teardown and polling; a late poll never earns fresh grace.
        available = max(0.0, hard_deadline - now)
        hard_deadline -= min(2.0, available / 4)
        publish_reserve = min(2.0, available / 4)
    # 先收尾、再复核续点、最后发表标记。三段都消费旧进程的同一绝对期限。
    cleanup_deadline = max(now, hard_deadline - publish_reserve)
    final_proof_deadline = hard_deadline - publish_reserve / 2
    deadline = max(now, cleanup_deadline - min(SHUTDOWN_WAIT_SECONDS, timeout / 10))

    # LLM: 仅合计前台准入与后台纯内存片计数，不把blockers/数据库/指标投影当生命周期权威。
    # 函数用途: 让后台发起重启的当前回合也能在开门阶段完成工具收尾。
    def active_turns() -> int:
        foreground = int(admission.snapshot().get("total") or 0)
        background = (int(background_shutdown.active_slice_count())
                      if background_shutdown is not None and hasattr(background_shutdown, "active_slice_count") else 0)
        return foreground + background

    def stop_requested() -> bool:
        return paths.stop_request.exists() and stop_request_targets_process(
            read_json_file(paths.stop_request), process_identity, process_started_at=context.process_started_at,
        )

    def progress(facts: dict[str, object]) -> None:
        _publish_drain_state(paths, {**facts, "request_id": request_id})

    result = run_restart_drain(
        request,
        active_turns=active_turns,
        **budgets,
        handover_deadline=deadline,
        stop_requested=stop_requested,
        on_progress=progress,
    )
    receipt = result.get("restart_receipt") or request.get("restart_receipt") or restart_receipt(**budgets)
    if result.get("ok") and stop_requested():
        reset_restart_drain_state()
        result = {"ok": False, "reason": "stop_requested", "request_id": request_id}
    if result.get("ok") and background_shutdown is not None and not checkpoint:
        blockers = []
        try:
            blockers = background_shutdown.pause_for_restart(
                deadline=deadline, cleanup_deadline=cleanup_deadline, stop_requested=stop_requested,
            )
            resume_refs = (background_shutdown.prepare_restart_resume(
                blockers, process_identity=process_identity, deadline=cleanup_deadline,
            ) if blockers and not stop_requested() else [])
        except Exception as exc:
            blockers.append({"reason": "background_drain_unreadable", "error_type": type(exc).__name__})
            resume_refs = []
        if stop_requested():
            reset_restart_drain_state()
            result = {"ok": False, "reason": "stop_requested", "request_id": request_id}
        elif blockers and not resume_refs and fast_restart:
            # fast 计划重启不因后台未结而取消：带未结事实强制交接，后台工作由接班进程的通用启动恢复接续。
            refs = [*(result.get("unresolved_operation_refs") or []), *blockers]
            receipt = receipt_with_blockers(receipt, refs)
            result.update(forced_after_drain_timeout=True, unresolved_operation_refs=refs)
        elif blockers and not resume_refs:
            reset_restart_drain_state()
            result = {"ok": False, "reason": "background_unsettled", "request_id": request_id,
                      "error_code": "GATEWAY_RESTART_BACKGROUND_RECOVERY_UNCONFIRMED",
                      "side_effect_state": "not_started",
                      "next_step": "核对所列后台操作或等待其结清后再重试；不要重放未知写入。",
                      "unresolved_operation_refs": blockers}
        elif resume_refs:
            receipt = receipt_with_blockers(receipt, blockers)
            result.update(background_resume_refs=resume_refs, unresolved_operation_refs=blockers)
    if result.get("ok") and stop_requested():
        reset_restart_drain_state()
        result = {"ok": False, "reason": "stop_requested", "request_id": request_id}
    if result.get("ok"):
        checked, refusal = admit_restart_request(paths, request, process_identity=process_identity,
                                                  budget=timeout, begin_cleanup=True)
        if checked is not None:
            try:
                with gateway_terminal_cleanup_scope(deadline=cleanup_deadline):
                    report = _mark_drained_restart(
                        context, checked, {**result, "restart_receipt": receipt}, deadline=cleanup_deadline,
                    )
            except OSError as error:
                # 仍在服务循环。原工作准入可复原，pending 标记没有接班权。
                request = checked
                result = {
                    "reason": "restart_marker_unavailable",
                    "error_code": "GATEWAY_RESTART_MARKER_UNAVAILABLE",
                    "error_type": type(error).__name__,
                    "side_effect_state": "not_started",
                    "next_step": "核对交接标记的存储和占用者。原实例继续服务，确认恢复后再提交重启或更新。",
                }
            else:
                report["final_proof_deadline"] = final_proof_deadline
                report["restart_publish_deadline"] = hard_deadline
                if checkpoint:
                    report["update_deadline"] = cleanup_deadline
                return report
        else:
            result = {"reason": refusal}
    _cancel_reversible_restart(context, request, result, receipt, summary_budget=publish_reserve)
    return None


def _cancel_reversible_restart(context, request, result, receipt, *, summary_budget):
    reason = result.get("reason")
    if reason == "restart_request_expired":
        result = {**result, "error_code": "GATEWAY_RESTART_REQUEST_EXPIRED", "side_effect_state": "not_started",
                  "next_step": "用 my-agent gateway status 核验原实例正常服务后，再提交一次更新或重启。"}
    reset_restart_drain_state()
    background_shutdown = getattr(context, "background_shutdown", None)
    if background_shutdown is not None:
        background_shutdown.resume_after_restart_cancel()
    refs = result.get("unresolved_operation_refs") or result.get("executing_tools")
    if receipt:
        result["restart_receipt"] = receipt_with_blockers(receipt, refs) if refs is not None else receipt
    # 尚可被下一拍领取的原件不能向等待端报告取消。
    if not cancel_restart_request(
        context.paths, request, result, summary_deadline=time.monotonic() + summary_budget,
    ):
        return
    _publish_drain_state(context.paths, {"phase": "cancelled", "reason": reason,
                                        "request_id": request["request_id"], "service_cleanup_started": False,
                                        "unresolved_operation_refs": result.get("unresolved_operation_refs", []),
                                        "restart_receipt": result.get("restart_receipt")})
    home_root = getattr(getattr(context.agent, "home_paths", None), "root", None)
    append_restart_cancellation(request, result, home_root=home_root)


# LLM: 只复用原完成标记写者；强制超时事实同样传给持久标记和事件，不启动进程，不清理未退工具。
# 函数用途: 保存排空交接结果并生成主循环的重启结束报告。
def _mark_drained_restart(context, request: dict, result: dict, *, deadline: float | None = None) -> dict:
    receipt = result.get("restart_receipt") or request.get("restart_receipt")
    marker = mark_restart_drained(
        context.paths, {**request, **({"restart_receipt": receipt} if receipt else {}),
                        **({"restart_mode": result["restart_mode"]} if "restart_mode" in result else {}),
                        **({"background_resume_refs": result["background_resume_refs"]}
                           if "background_resume_refs" in result else {})}, old_pid=os.getpid(),
        old_process_started_at=float(context.process_started_at or 0.0),
        active_turns_at_exit=int(result.get("active_turns_at_exit") or 0),
        forced_after_drain_timeout=bool(result.get("forced_after_drain_timeout")),
        executing_tools_at_exit=int(result.get("executing_tools_at_exit") or 0),
        executing_tools=result.get("executing_tools"),
        unresolved_operation_refs=result.get("unresolved_operation_refs"),
        cleanup_result={"status": "pending"},
        old_process_identity=dict(getattr(context, "process_identity", {}) or {}),
        deadline=deadline,
    )
    summary = "update checkpoint pending" if update_checkpoint_requested(marker) else "safe restart drained"
    return {"summary": summary, "restart": marker}


# LLM: 仅在本模块 state updater 内抛出，令原子更新不落盘；由 _update_owned_state 吞掉，不外泄给调用方。
# 类用途: 标记磁盘 state 已不属于本次交接的旧代。
class _StateNotOwned(Exception):
    pass


# LLM: updater 抛出的非本代/超预算拒写只表示本次不落盘（原文件逐字节保留、缺失时不新建）；其它异常照常上抛。
# 函数用途: 执行一次可被拒绝的 state 原子更新。
def _update_owned_state(
    path: Path,
    updater: Callable[[dict], dict],
    *,
    blocking: bool = True,
    require_existing: bool = False,
    deadline: float | None = None,
) -> None:
    try:
        update_json_file_atomic(
            path, updater, blocking=blocking, require_existing=require_existing, deadline=deadline,
        )
    except (_StateNotOwned, GatewayStateOversized):
        pass


def _reference_identity(row):
    if isinstance(row, dict):
        return dict, frozenset((key, _reference_identity(value)) for key, value in row.items())
    if isinstance(row, list):
        return list, tuple(_reference_identity(value) for value in row)
    if isinstance(row, tuple):
        return tuple, tuple(_reference_identity(value) for value in row)
    return row


def _finalize_reference_sets(marker, cleanup, executing):
    refs = list(marker.get("unresolved_operation_refs") or [])
    seen = {_reference_identity(row) for row in refs}
    background = cleanup.get("background_blockers") or []
    for rows in (cleanup.get("unresolved_operation_refs") or [], background, executing):
        for row in rows:
            identity = _reference_identity(row)
            if identity not in seen:
                refs.append(row)
                seen.add(identity)
    blockers, foreground, models = [], [], []
    allow_model_continuation = marker.get("restart_mode") == "fast" or bool(marker.get("background_resume_refs"))
    for row in refs:
        reason = row.get("reason") if isinstance(row, dict) else None
        if reason == "foreground_turn_unsettled" and row.get("ref") == "gateway_admission":
            foreground.append(row)
        elif allow_model_continuation and (reason == "model_call_retained"
                       or (reason == "bounded_call_retained" and row.get("purpose") == "model")):
            models.append(row)
        else:
            blockers.append(row)
    model_ids = {_reference_identity(row) for row in models}
    effective_background = [row for row in background if _reference_identity(row) not in model_ids] if model_ids else background
    return blockers, foreground + models, models, effective_background


# LLM: 原服务cleanup之后、spawn之前裁决；只更新同request/旧代标记，所有等待已在调用方锁外完成；关口前停住的前台回合只入continuation_refs，不豁免其它阻塞。
# 函数用途: 区分正常排空、续跑交接、明确强制与意外未排空，把未确认责任完整交给接班回执，停在关口前的回合交接班续跑。
def finalize_restart_cleanup(context, marker: dict, cleanup: dict, *, proof_deadline: float | None = None,
                             publish_deadline: float | None = None) -> dict:
    from ..agent.concurrency.restart_gate import executing_tool_snapshot

    refs, continuation, model_continuations, effective_background = _finalize_reference_sets(
        marker, cleanup, executing_tool_snapshot(limit=None))
    checkpoint = update_checkpoint_requested(marker)
    candidates = cleanup.get("update_resume_refs")
    if checkpoint:
        cleanup = {key: value for key, value in cleanup.items() if key != "update_resume_refs"}
    background_resume = marker.get("background_resume_refs") or []
    if any(row.get("pending_wake") for row in background_resume):
        control = getattr(context, "background_shutdown", None)
        if control is None:
            refs.append({"reason": "background_restart_proof_unavailable", "ref": "original_pending_wake"})
        else:
            refs.extend(control.verify_restart_resume(background_resume, deadline=proof_deadline))
    planned = marker.get("restart_receipt")
    receipt = receipt_with_blockers(planned, refs) if planned else {}
    receipt_fields = {"restart_receipt": receipt} if receipt else {}
    # fast 计划重启到期强制交接与显式强制同样放行；stop_for_update 从不强制。接班须等旧进程真正退出后再启动恢复。
    forced = marker.get("forced_after_drain_timeout") is True and marker.get("operation", "restart") == "restart"
    settled = not cleanup.get("alive_threads") and not effective_background
    clean = not refs and (cleanup.get("drain_complete") is True or (bool(continuation) and settled))
    proven_lanes = {row["lane"] for row in background_resume if row.get("resume") is True and not row.get("curator")
                    and (row.get("pending_wake") or row.get("reselect_lane") is True)}
    proven_curators = {row["lane"] for row in background_resume if row.get("resume") is True and row.get("curator") is True
                       and (row.get("curator_lease_id") or row.get("reselect_lane") is True)}
    safe_background = bool(proven_lanes or proven_curators) and not cleanup.get("alive_threads") and all(
        isinstance(row, dict) and (
            (row.get("reason") in {"background_slice_running", "background_future_unsettled",
                                   "background_model_worker_unsettled"} and row.get("ref") in proven_lanes)
            or (row.get("reason") == "background_curator_future_unsettled" and row.get("ref") in proven_curators)
        ) for row in refs
    )
    allowed = (clean or forced or safe_background) and not cleanup.get("cleanup_error")
    if checkpoint:
        # Transfer ownership of recovery, never authority to repeat unconfirmed work.
        # Missing snapshot, changed generation, HTTP cleanup fault or failed publication
        # remain failures, even if ordinary drain counters happened to look clean.
        allowed = bool(isinstance(candidates, list) and not cleanup.get("cleanup_error")
                       and marker.get("old_process_identity") == marker.get("target_process_identity")
                       and marker.get("target_pid") == marker.get("old_pid"))
    status = "incomplete"
    if allowed:
        if checkpoint:
            status = "update_checkpoint"
        elif forced:
            status = "forced_after_drain_timeout"
        elif safe_background:
            status = "safe_background_handoff"
        elif model_continuations:
            status = "safe_model_handoff"
        else:
            status = "clean_drain"
    result = {**cleanup, "status": status, "handover_allowed": bool(allowed),
              "forced_after_drain_timeout": forced, "unresolved_operation_refs": refs,
              "continuation_refs": continuation,
              **({"predecessor_exit_required": True} if forced or model_continuations or safe_background else {})}
    if checkpoint and allowed:
        result.update(predecessor_exit_required=True, checkpoint_count=len(candidates),
                      checkpoint_digest=refs_digest(candidates))
    identity = marker.get("old_process_identity")
    binding = ("request_id", "old_pid", "old_process_identity", "old_process_started_at")

    def same_marker(current):
        return bool(marker.get("request_id")) and all(current.get(key) == marker.get(key) for key in binding)

    def same_state(state):
        return (bool(identity) and identity == getattr(context, "process_identity", None)
                and state.get("pid") == marker.get("old_pid")
                and state.get("process_identity") == identity
                and state.get("started_at") == marker.get("old_process_started_at"))

    owned = refused = False
    def update_state(state):
        nonlocal owned, refused
        if not same_state(state):
            raise _StateNotOwned
        # GW-18：裁决已按完整行做完；state 只存紧凑投影（每原因 count+摘要，无逐条明细），完整证明留在 marker。
        fields = {"restart_request_id": marker.get("request_id"), "cleanup_result": project_gateway_state_lists(result),
                  "forced_after_drain_timeout": forced, "unresolved_operation_refs": project_refs(refs), **receipt_fields}
        if checkpoint:
            fields.update(status="stopped" if result["handover_allowed"] else "failed",
                          stopped_at=time.time(), termination_kind="planned_update_stop",
                          termination_reason=str(marker.get("reason") or "update checkpoint"),
                          exit_code=0 if result["handover_allowed"] else 2)
        if not result["handover_allowed"]:
            fields["restart_drain"] = {"phase": "cleanup_failed", "reason": result.get("reason") or "drain_incomplete",
                                       "service_cleanup_started": True,
                                       "request_id": marker.get("request_id")}
        # C1：最终合并结果按写预算核对；超限在 updater 内抛出，原文件逐字节保留，交接按未完成处理。
        try:
            fitted = fit_or_refuse({**state, **fields})
        except GatewayStateOversized:
            refused = True
            raise
        owned = True
        return fitted

    marker_path = restart_completed_path(context.paths)
    published = False

    def publish(current):
        nonlocal published
        if not same_marker(current) or (checkpoint and current != marker):
            return current
        state = read_json_file(context.paths.state)
        # 标记 CAS 与最终替换共用原期限，避免在等待任一把锁之后补发许可。
        check_io_deadline(publish_deadline)
        if not same_state(state) or state.get("cleanup_result") != project_gateway_state_lists(result):
            return current
        published = True
        return {**current, "cleanup_result": result, "unresolved_operation_refs": refs, **receipt_fields,
                **({"update_resume_refs": candidates} if checkpoint else {})}

    scope = (nullcontext() if publish_deadline is None
             else gateway_terminal_cleanup_scope(deadline=publish_deadline))
    try:
        with scope:
            # 磁盘 marker 此时仍 pending，只有最后一笔 CAS 才授予接班。
            _update_owned_state(context.paths.state, update_state, deadline=publish_deadline)
            if not owned:
                result.update(status="incomplete", handover_allowed=False,
                              reason="gateway_state_oversized" if refused else "gateway_generation_changed")
            if result["handover_allowed"]:
                update_json_file_atomic(marker_path, publish, deadline=publish_deadline, require_existing=True)
                if not published:
                    result.update(status="incomplete", handover_allowed=False, reason="restart_marker_changed")
    except OSError as error:
        if publish_deadline is None and not isinstance(error, FileNotFoundError):
            raise
        published = False
        expired = publish_deadline is not None and time.monotonic() >= publish_deadline
        reason = "restart_marker_publish_deadline" if expired else "restart_marker_publish_failed"
        result.update(status="incomplete", handover_allowed=False, reason=reason, error_type=type(error).__name__)

    if published and safe_background:
        _report_background_handoff({**marker, "unresolved_operation_refs": [*refs, *model_continuations]})
    if not result["handover_allowed"]:
        if publish_deadline is None or time.monotonic() < publish_deadline:
            home_root = getattr(getattr(context.agent, "home_paths", None), "root", None)
            notifications = append_restart_cancellation(
                marker, {"reason": "drain_incomplete", **receipt_fields}, home_root=home_root,
            )
            result["notification_results"] = notifications["notification_results"]

        def record_failure(current):
            if not same_marker(current):
                return current
            return {**current, "cleanup_result": result, "unresolved_operation_refs": refs, **receipt_fields}

        if publish_deadline is None:
            _update_owned_state(context.paths.state, update_state)
            update_json_file_atomic(marker_path, record_failure)
        else:
            # 超时后只尝试落拒绝回执，不再无界等待同一把锁。无法写入的 marker 保持 pending。
            for path, updater in ((context.paths.state, update_state), (marker_path, record_failure)):
                try:
                    _update_owned_state(path, updater, blocking=False, require_existing=True)
                except OSError as error:
                    logging.getLogger(__name__).warning(
                        "gateway_restart_cleanup_failure_write_deferred request_id=%.96r record=%s error=%s",
                        marker.get("request_id"), path.name, type(error).__name__,
                    )
        logging.getLogger(__name__).warning(
            "gateway_restart_cleanup_failed request_id=%.96r reason=%.96r",
            marker.get("request_id"), result.get("reason"),
        )
    return {**result, **receipt_fields}


def _publish_drain_state(paths, facts: dict[str, object]) -> None:
    try:
        # GW-18/C1：排空阶段的阻塞引用同样只按每原因 count+摘要落盘；合并后超出写预算则在 updater 内拒写、保留原文件。
        update_json_file_atomic(paths.state, lambda state: fit_or_refuse({**state, "restart_drain": dict(facts)}))
    except (OSError, GatewayStateOversized):
        pass


# LLM: 服务管理器事实只认结构化环境：本进程 cgroup 属于本服务 systemd 单元，或 launchd 给本服务标签设置的 XPC_SERVICE_NAME。
# systemd 下自己拉起的接班进程会随旧进程所在 cgroup 被清理，所以托管时必须交给管理器。
# 函数用途: 判断本 Gateway 是否由 systemd/launchd 托管、应当用退出码 75 让管理器重启。
def service_manager_restarts_gateway() -> bool:
    if os.environ.get("XPC_SERVICE_NAME", "") == _get_launchd_label():
        return True
    try:
        cgroup = Path("/proc/self/cgroup").read_text(encoding="utf-8")
    except OSError:
        return False
    return f"/{get_service_name()}.service" in cgroup


# LLM: 只在计划内安全重启完成收尾之后调用；spawn 与 start_files 由调用方传入，保证与 gateway start 同一套启动命令和 pid 记录。
# 函数用途: 托管时返回 75 交给服务管理器；否则拉起带 --after-pid 的接班进程并写入它的 pid 记录，返回旧进程退出码。
def hand_over_to_successor(context: GatewayRunContext, *, pid: int, command: list[str], spawn, write_start_files) -> int:
    if service_manager_restarts_gateway():
        return GATEWAY_SERVICE_RESTART_EXIT_CODE
    successor_command = [*command, "--after-pid", str(pid)]
    try:
        process = spawn(successor_command)
    except OSError as exc:
        logging.getLogger(__name__).warning("gateway_restart_handover_failed old_pid=%d error_type=%s",
                                           pid, type(exc).__name__)
        return 2
    write_start_files(process.pid, successor_command)
    return 0


# LLM: 接班进程在创建 Agent 之前调用；旧进程收尾有界（循环 join 与 HTTP 停止），等不到也继续启动，由常规恢复兜底。
# 函数用途: 等旧 Gateway 进程真正退出，保证启动恢复把它留下的回合当作已死租约立刻重排。
def wait_for_predecessor_exit(after_pid: int, *, checkpoint=None) -> bool:
    if after_pid <= 0 or after_pid == os.getpid():
        return True
    if checkpoint is None:
        return bool(wait_for_pid_exit(after_pid, PREDECESSOR_EXIT_WAIT_SECONDS))
    deadline = time.monotonic() + PREDECESSOR_EXIT_WAIT_SECONDS
    while True:
        checkpoint()
        remaining = deadline - time.monotonic()
        if wait_for_pid_exit(after_pid, min(_RESTART_POLL_SECONDS, max(0.0, remaining))):
            return True
        if remaining <= 0:
            return False


def take_restart_marker(source, *, consume: bool = True) -> dict[str, object] | None:
    """以取得接班权的时间验龄，消费前仍核对同一标记、前任退出及交接许可。"""
    paths, startup = (source.paths, source.startup_recovery) if isinstance(source, GatewayRunContext) else (source, None)
    boot = startup.launch if startup else None
    with measure_restart_startup("epoch_transfer"):
        marker = boot.restart_marker if boot else consume_restart_marker(paths, old_pid_alive=is_pid_alive, consume=False)
        if consume and marker is not None:
            deferred = (marker.get("cleanup_result") or {}).get("status") in {"safe_background_handoff", "update_checkpoint"}
            # 延后消费且刚刚现读时，首读已核实前任退出；早先取得的启动快照仍要重验。
            if (boot is not None or not deferred) and consume_restart_marker(
                paths, old_pid_alive=is_pid_alive, expected_marker=marker,
                now=boot.process_started_at if boot else None, consume=not deferred,
            ) is None:
                raise RuntimeError("交接标记已变更，尚未启动通用恢复。请核对原 Gateway 的交接状态。")
    if marker is None:
        mark_restart_startup_phase("epoch_transfer", "not_applicable")
    return marker


# LLM: 在启动恢复之后调用；续跑通知写进发起会话的持久唤醒，由后台调度按原 owner/thread 权限处理。
# 函数用途: 记录重启完成回执并通知发起会话“重启已完成、不要再次重启”。
def announce_restart_completed(agent, marker: dict[str, object], *, requeued: int,
                               paths=None, expected_generation=None, recovery_pending: bool = False) -> dict:
    if paths is None:
        from ..agent.gateway_parts.paths import gateway_paths

        paths = gateway_paths(agent)
    with measure_restart_startup("listener_ready"):
        observation = gateway_readiness(paths, pid=os.getpid(), expected_generation=expected_generation,
                                        restart_request_id=str(marker.get("request_id") or ""))
        capacity = live_restart_capacity(paths, os.getpid()) if observation.ready else {}
    if not observation.ready:
        mark_restart_startup_phase("listener_ready", "not_ready")
    planned = marker.get("restart_receipt") or restart_receipt(mode=marker.get("restart_mode") or "graceful")
    completed = {**planned, **restart_startup_snapshot(), "http_capacity": capacity,
                 "requeued_requests": requeued,
                 **({"processing_recovery_pending": True} if recovery_pending else {})}
    receipt = {"ready_observation": observation.ready_observation,
               "cleanup_result": dict(marker.get("cleanup_result") or {}), "notification_results": [],
               "restart_receipt": completed}
    if not observation.ready:
        return receipt
    home_root = getattr(getattr(agent, "home_paths", None), "root", None)
    continuations = append_restart_continuations({**marker, "restart_receipt": completed}, home_root=home_root)
    receipt["notification_results"] = continuations["notification_results"]
    return receipt


# LLM: 终端 `my-agent gateway restart` 的默认路径：Gateway 在跑时写一份 kind=cli 的安全重启请求，按状态文件里的结构化事实
# 等新进程号 running（或本请求被取消）；Gateway 没在跑返回 None，由调用方走原来的启动路径。托管自己的工具进程仍被拒绝，
# 否则它自己就是“执行中的工具”，第二段会一直等到超时。改动须同步 test_gateway_safe_restart.py 与 CLI_REFERENCE.md。
# 函数用途: 从终端安排安全重启并等待结果；返回退出码，Gateway 未运行时返回 None。
def safe_restart_from_cli(agent, paths, ready_timeout=None) -> int | None:
    pid = get_running_pid(paths.pid)
    if not pid or not is_pid_alive(pid):
        return None
    if refuse_stopping_hosting_gateway(pid):
        return 2
    config = agent.config
    result = submit_restart_request(
        paths, target_pid=pid, requester={"kind": "cli"}, reason="终端执行 my-agent gateway restart",
        cooldown_seconds=float(getattr(config, "gateway_restart_cooldown_seconds", 30) or 0),
        config=config, now=time.time(),
    )
    if result.get("status") == "conflict":
        _report_conflict(result)
        return 2
    if result.get("status") in {"cooldown", "loop_guard"}:
        retry = result.get("retry_after_seconds")
        hint = f"刚完成过一次安全重启，请 {retry} 秒后再试" if retry is not None else "短时间内重启次数过多"
        print(f"{hint}；确需立即重启可加 --force 先停后起。", file=sys.stderr)
        return 2
    if not restart_request_admitted(result):
        print(f"重启请求未被受理（status={result.get('status')!r}），未等待任何请求。", file=sys.stderr)
        return 2
    request_id = str((result.get("request") or {}).get("request_id") or "")
    receipt = result.get("restart_receipt") or restart_receipt(**restart_budget_options(config))
    print(f"已安排安全重启 request_id={request_id}。{render_restart_receipt(receipt)}", flush=True)
    handover_budget = receipt["budgets"].get("handover_seconds")
    budget = _drain_wait_budget(receipt)
    if handover_budget is not None:
        budget = restart_request_remaining(result["request"], budget, now=time.time())
    return _wait_for_cli_restart(paths, pid, request_id, budget, separate_startup=handover_budget is not None,
                                 ready_timeout=ready_timeout)


# LLM: 等待策略只从本次请求的有效回执推导：排空模式 drain_seconds=0 是“不限时排空”，返回 None，
# 终端不能自行换成固定时限；有限预算与快速模式沿原“回合等待+排空+接班”合计。
# 函数用途: 计算终端等待排空阶段的总预算秒数，不限时返回 None。
def _drain_wait_budget(receipt: dict) -> float | None:
    budgets = receipt["budgets"]
    if "handover_seconds" in budgets:
        return budgets["handover_seconds"]
    if receipt.get("mode") != "fast" and not budgets["drain_seconds"]:
        return None
    return budgets["turn_wait_seconds"] + budgets["drain_seconds"] + GATEWAY_STALE_SECONDS


# LLM: 冲突是写入前拒绝：在位请求原样保留，本次未登记发起方，也不等待在位请求的编号。
# 函数用途: 告诉终端用户哪个操作在位、本次未产生副作用以及下一步。
def _report_conflict(result: dict) -> None:
    print(f"已有 {result.get('incumbent_operation')} 请求（{result.get('incumbent_request_id')}）在排队，"
          f"本次未登记（{result.get('error_code')}，{result.get('side_effect_state')}）。{result.get('next_step')}",
          file=sys.stderr)


# LLM: 新PID只是候选；出生身份由宿主取得，ready必须同时匹配原代次和本次request_id。
# 排空和接班各自计时。显式启动时限不随心跳变化。
# 函数用途: 复用控制入口同一就绪判据等待接班，取消/失败/缺引用均返回明确失败。
def _wait_for_cli_restart(paths, old_pid: int, request_id: str, budget: float | None, *,
                          separate_startup=False, ready_timeout=None) -> int:
    deadline = None if budget is None else time.monotonic() + budget
    observe_exit = deadline is None or separate_startup or ready_timeout is not None
    watch, progress = StartupWatch(), StartupProgress()
    startup_deadline = None
    while True:
        state = read_json_file(paths.state)
        drain = state.get("restart_drain") if isinstance(state.get("restart_drain"), dict) else {}
        if drain.get("request_id") == request_id and drain.get("phase") in {"cancelled", "cleanup_failed"}:
            _report_unsuccessful_drain({**drain, "restart_receipt": drain.get("restart_receipt") or state.get("restart_receipt")}, old_pid)
            return 2
        new_pid = get_running_pid(paths.pid)
        if new_pid and new_pid != old_pid:
            generation = build_process_identity(new_pid)
            legacy_unversioned = (
                generation.get("start_time") is None
                and "process_identity" not in state
                and "restart_request_id" not in state
            )
            observation = gateway_readiness(
                paths,
                pid=new_pid,
                process_alive=is_pid_alive(new_pid),
                expected_generation=None if legacy_unversioned else generation,
                restart_request_id=None if legacy_unversioned else request_id,
            )
            if observation.starting:
                progress.show(observation.starting)
                if ready_timeout is None:
                    startup_deadline = watch.observe(observation.starting, time.monotonic())
            receipt = state.get("restart_receipt") if (
                state.get("pid") == new_pid and state.get("restart_request_id") == request_id
                and state.get("process_identity") == generation
            ) else None
            if observation.ready and (not receipt or "startup_wall_ms" in receipt):
                rendered = render_restart_receipt(receipt)
                print(f"gateway 已安全重启 pid {old_pid} → {new_pid}" + (f"。{rendered}" if rendered else ""))
                return 0
            if observation.state == "failed" or (state.get("pid") == new_pid and not state.get("restart_request_id")):
                print("安全重启接班未通过同代就绪检查或缺少重启请求引用。", file=sys.stderr)
                return 2
        now = time.monotonic()
        if observe_exit and startup_deadline is None and ((new_pid and new_pid != old_pid) or not is_pid_alive(old_pid)):
            startup_deadline = now + (GATEWAY_STALE_SECONDS if ready_timeout is None else ready_timeout)
        waiting_until = startup_deadline if startup_deadline is not None else deadline
        if waiting_until is not None and now >= waiting_until:
            break
        time.sleep(0.5 if waiting_until is None else min(0.5, waiting_until - now))
    if new_pid and new_pid != old_pid and observation.starting:
        print("等待超时，网关仍在启动，无需再次启动。可用 my-agent gateway status 查看。", file=sys.stderr)
    else:
        print("等待安全重启超时：Gateway 可能仍在排空，可用 my-agent gateway status 查看。", file=sys.stderr)
    return 2


__all__ = [
    "PREDECESSOR_EXIT_WAIT_SECONDS",
    "announce_restart_completed",
    "drain_for_requested_restart",
    "hand_over_to_successor",
    "safe_restart_from_cli",
    "service_manager_restarts_gateway",
    "take_restart_marker",
    "wait_for_predecessor_exit",
]


# LLM: 停止使用原 restart 请求、两段排空和完成标记，仅终态 operation 区分不拉起旧版本；晚到旧请求不能换目标进程。
# 函数用途: 为离线更新排空并停止准确 Gateway；可逆取消保原服务，收尾后失败明确要求核验恢复，不强杀工具。
def checkpoint_stop_for_update(agent, paths, pid, *, started_at, timeout=None):
    """A bounded caller never falls back to TERM, a stale PID, or a second timeout."""
    limit = restart_budget_options(agent.config)["handover_timeout_seconds"]
    if timeout is not None:
        if not math.isfinite(timeout) or timeout <= 0:
            print("更新停机时限必须为正的有限秒数。", file=sys.stderr)
            return 2
        limit = min(limit, timeout)
    deadline = started_at + min(15.0, limit)
    try:
        with gateway_terminal_cleanup_scope(deadline=deadline):
            return safe_stop_for_update(agent, paths, pid, update_deadline=deadline)
    except OSError as exc:
        print(f"未取得更新交接确认（{type(exc).__name__}），未切换版本。", file=sys.stderr)
        return 2


def safe_stop_for_update(agent, paths, pid, *, update_deadline=None):
    original_identity = daemon_metadata.complete_process_identity(build_process_identity(pid))
    if original_identity is None or original_identity["pid"] != pid:
        print(f"GATEWAY_RESTART_IDENTITY_UNCONFIRMED：无法确认原进程 PID {pid} 的出生身份，尚未提交更新停机。"
              "请用 my-agent gateway status 核验原实例后再更新。", file=sys.stderr)
        return 2
    checkpoint = update_deadline is not None
    options = {}
    if checkpoint:
        remaining = update_deadline - time.monotonic()
        if remaining <= 0:
            return 2
        options["update_timeout_seconds"] = min(remaining, 15.0)
    result = submit_restart_request(
        paths, target_pid=pid, requester={"kind": "cli"}, reason="离线更新交接" if checkpoint else "离线更新排空",
        cooldown_seconds=0, operation="stop_for_update", config=agent.config, target_identity=original_identity,
        now=time.time(), **options,
    )
    if result.get('status') == 'conflict':
        _report_conflict(result)
        return 2
    if not restart_request_admitted(result):
        print('当前有其它重启/排空请求，请等待完成后更新。',file=sys.stderr)
        return 2
    request = result["request"]
    request_id = request["request_id"]
    receipt = result.get("restart_receipt") or restart_receipt(operation='stop_for_update', **restart_budget_options(agent.config))
    budget = receipt.get('budgets', {}).get('handover_seconds')
    if budget is None:
        budget = _drain_wait_budget(receipt)
    deadline = None if budget is None else time.monotonic() + restart_request_remaining(request, budget, now=time.time())
    if checkpoint:
        deadline = min(update_deadline, deadline) if deadline is not None else update_deadline
    exit_deadline = None
    print(render_drain_progress("exiting" if checkpoint else "turn_wait") + render_restart_receipt(receipt), flush=True)
    # 每次先核原代退出/取消，再按同一预算决定是否继续等待。
    while True:
        state = read_json_file_report(paths.state, blocking=False).payload or {}
        phase=state.get('restart_drain') or {}
        if phase.get('request_id')==request_id and phase.get('phase') in {'cancelled', 'cleanup_failed'}:
            _report_unsuccessful_drain({**phase, "restart_receipt": phase.get("restart_receipt") or state.get("restart_receipt")}, pid)
            return 2
        # 先核原代再读最终标记；同号新进程不是前驱，无法确认时仍等原预算。
        alive = daemon_metadata.process_identity_is_live(original_identity) is not False
        marker_report = read_json_file_report(restart_completed_path(paths), blocking=False)
        marker = marker_report.payload or {}
        cleanup = marker.get('cleanup_result') or {}
        original = (marker.get('request_id') == request_id and marker.get('old_pid') == pid
                    and marker.get('operation') == 'stop_for_update'
                    and marker.get('old_process_identity') == original_identity
                    and cleanup.get('handover_allowed') is True)
        safe_background = (cleanup.get('status') == 'safe_background_handoff'
                           and cleanup.get('predecessor_exit_required') is True and marker.get('background_resume_refs'))
        if checkpoint:
            authorized = original and update_checkpoint_ready(marker) and time.monotonic() <= deadline
        else:
            authorized = original and (cleanup.get('status') == 'clean_drain' or safe_background)
        if not alive and not marker_report.lock_busy:
            if authorized:
                if safe_background:
                    _report_background_handoff(marker)
                return 0
            if checkpoint:
                print("原进程已退出，但未在时限内确认本次更新交接，未切换版本。", file=sys.stderr)
                return 2
            print('原进程已退出，但未取得本次完整排空证明，未更新。请用 my-agent gateway status 核验，'
                  '确认原进程退出后用 my-agent gateway start 恢复原版本；未知操作仍须沿原恢复流程处理。', file=sys.stderr)
            return 2
        now = time.monotonic()
        if authorized and exit_deadline is None:
            # 合法的最终标记只授一次物理退出等待，重复读同一标记不会延长。
            exit_deadline = deadline if checkpoint else max(deadline or now, now + SHUTDOWN_WAIT_SECONDS)
        waiting_until = exit_deadline if exit_deadline is not None else deadline
        if waiting_until is None:
            time.sleep(_RESTART_POLL_SECONDS)
            continue
        remaining = waiting_until - now
        if remaining <= 0:
            if exit_deadline is not None:
                print(f"已确认交接，但原进程 PID {pid} 未在退出宽限内结束，未切换版本。请用 my-agent gateway status 核验。",
                      file=sys.stderr)
                return 2
            break
        time.sleep(min(_RESTART_POLL_SECONDS, remaining))
    print('等待排空超时，未切换版本。请用 my-agent gateway status 核验当前实例。',file=sys.stderr)
    return 2


def _report_background_handoff(marker: dict) -> None:
    proofs = marker.get("background_resume_refs") or []
    work = []
    if any(row.get("curator") for row in proofs):
        work.append("记忆整理")
    if any(not row.get("curator") for row in proofs):
        work.append("后台会话或定时任务")
    print(f"已保存{'、'.join(work)}的进度，下次启动会自动续办。request_id={marker.get('request_id')}",
          file=sys.stderr, flush=True)


def _report_unsuccessful_drain(drain: dict, pid: int) -> None:
    """只报告已发表的生命周期阶段，不把取消意图或 PID 存活当作服务就绪。"""
    rendered = render_restart_receipt(drain.get("restart_receipt"))
    if rendered:
        print(rendered, file=sys.stderr)
    if drain.get('phase') == 'cancelled' and drain.get('service_cleanup_started') is False and is_pid_alive(pid):
        # 取消原因与未结清项数取自已发表的排空状态，让用户知道为何未切换以及何时可以再试。
        reason = str(drain.get('reason') or '')
        refs = drain.get('unresolved_operation_refs')
        count = ref_count(refs)
        detail = f'（原因 {reason}' + (f'，未结清 {count} 项' if count else '') + '）' if reason else ''
        hint = "请用 my-agent gateway status 核验服务就绪。"
        if reason == "background_unsettled":
            reasons = {row.get("reason") for row in refs or () if isinstance(row, dict)}
            hint = "后台工作结清后可再试。"
            if "background_operation_unsettled" in reasons:
                hint += "后台写入结果尚未确认，系统不会自动重做。"
            if "background_commit_in_flight" in reasons:
                hint += "正在保存后台任务的进度。"
            if "background_curator_future_unsettled" in reasons:
                hint += "原进程会继续处理未完成的记忆整理。"
        print(f'排空已取消{detail}，尚未开始服务收尾；原进程仍存活，未更新。{hint}', file=sys.stderr)
    else:
        print('排空未完整确认，未更新；原实例可能已进入不可逆收尾或退出。请用 my-agent gateway status 核验，'
              '确认原进程退出后用 my-agent gateway start 恢复原版本；未知操作仍须沿原恢复流程处理。', file=sys.stderr)
