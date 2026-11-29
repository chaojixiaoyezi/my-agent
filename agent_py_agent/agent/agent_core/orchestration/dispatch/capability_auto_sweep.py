from __future__ import annotations

# LLM: wake 端机制层兜底(编排稳定性攻坚 §5.1,与 subagents/capability_auto_grant 成对):
#   子代理生命周期唤醒(能力申请/收尾 BLOCKED)进 LLM 整合轮【之前】,先做两件确定性工作:
#   ①信号涉及的子代理还有 OPEN 常规申请 → 机制层自动批(兜"申请端改造前遗留 / 其他
#     路径落的 OPEN 请求",判据同 capability_auto_grant,宁窄勿宽);
#   ②跑一次全量续派 dispatch(apply+start_runners)——候选完全复用既有
#     _is_dispatch_runner_candidate(BLOCKED+新 grant / PLANNING / PENDING 孤儿),
#     把"批完了却没人拉起来续跑"这最后一环也机制化,不再依赖模型调 dispatch_subagents。
#   失败绝不外抛(唤醒轮必须照常进行),结果落 debug 日志与返回摘要。
#   改动时同步检查 conversation/runtime.py(BackgroundMainAgentScheduler._run_wake_signal
#   接入点)、tests/test_capability_auto_grant.py。
#   正常工作片次数不构成存活上限；续跑与故障重试统一复用 runner candidate，UNKNOWN 仍由运行账裁决。
#   失联重排在原 creation guard 内复核 attempt/session；不能拿巡检旧快照覆盖新执行者。
#   收口恢复的 repo/load/save/list/notify 在本模块原调用点装配，不把整个 manager 交给恢复扫描。
# LLM: 各巡检阶段各自实时扫描并先筛选再复制；不得整轮冻结，RUNNING宿主否决仍核全部任务。
# 模块用途: 装配唤醒与监督巡查，按需复制候选但不改变状态、来源或跨阶段新鲜度。
"""Mechanism-level capability sweep before subagent-lifecycle wake turns."""

import logging
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from typing import Any

from ....observability import health_metrics
from ....subagents import runner_completion_wake
from ....subagents.capability_auto_grant import auto_grant_open_requests
from ....subagents.manager import (
    SubAgentManager,
    SubagentRunIndexUnavailable,
    select_current_runs,
    select_recovery_runs,
)
from ....subagents.models import (
    SUBAGENT_ENDED_STATUSES,
    SUBAGENT_RECOVERY_CLOSED_STATUSES,
    task_status_in,
)
from ....subagents.services.runtime_closeout import recover_pending_closeouts
from .conversation_lifecycle_gate import conversation_lifecycle_decisions
from .start_receipt import auto_start_accepted

_LOGGER = logging.getLogger(__name__)
_SUPERVISION_TLS = threading.local()
_PENDING_DEFERRAL_LOCK = threading.Lock()
_PENDING_DEFERRAL_STATE: dict[str, Any] = {
    "total_events": 0,
    "total_runs": 0,
    "by_stage": {},
    "last_deferred_at": 0.0,
    "recent_run_ids": [],
}


def supervision_pending_deferral_snapshot() -> dict[str, Any]:
    """返回监督巡查因待提交规范行而局部推迟的合并计数，供 /status 零 I/O 暴露。"""
    with _PENDING_DEFERRAL_LOCK:
        return {
            "total_events": int(_PENDING_DEFERRAL_STATE["total_events"]),
            "total_runs": int(_PENDING_DEFERRAL_STATE["total_runs"]),
            "by_stage": dict(_PENDING_DEFERRAL_STATE["by_stage"]),
            "last_deferred_at": float(_PENDING_DEFERRAL_STATE["last_deferred_at"]),
            "recent_run_ids": list(_PENDING_DEFERRAL_STATE["recent_run_ids"]),
        }


health_metrics.register_health_provider(
    "execution",
    "supervision_pending_deferrals",
    supervision_pending_deferral_snapshot,
)


def _split_pending_load_errors(
    load_errors: Sequence[Any],
) -> tuple[list[dict[str, Any]], int]:
    deferred = [
        err for err in load_errors
        if isinstance(err, dict) and err.get("reason") == "pending_canonical_commit"
    ]
    return deferred, len(load_errors) - len(deferred)


def _record_supervision_pending_deferrals(
    stage: str,
    deferred: Sequence[dict[str, Any]],
) -> None:
    if not deferred:
        return
    run_ids = list(dict.fromkeys(
        str(item.get("run_id") or "").strip()
        for item in deferred
        if isinstance(item, dict) and str(item.get("run_id") or "").strip()
    ))
    count = len(run_ids) or len(deferred)
    now = time.time()
    with _PENDING_DEFERRAL_LOCK:
        _PENDING_DEFERRAL_STATE["total_events"] = int(_PENDING_DEFERRAL_STATE["total_events"]) + 1
        _PENDING_DEFERRAL_STATE["total_runs"] = int(_PENDING_DEFERRAL_STATE["total_runs"]) + count
        by_stage = _PENDING_DEFERRAL_STATE["by_stage"]
        by_stage[stage] = int(by_stage.get(stage, 0)) + count
        _PENDING_DEFERRAL_STATE["last_deferred_at"] = now
        recent = list(_PENDING_DEFERRAL_STATE["recent_run_ids"])
        for run_id in run_ids:
            if run_id in recent:
                recent.remove(run_id)
            recent.append(run_id)
        _PENDING_DEFERRAL_STATE["recent_run_ids"] = recent[-16:]
    collector = getattr(_SUPERVISION_TLS, "pending_deferred", None)
    if isinstance(collector, list):
        collector.extend(deferred)
    _LOGGER.debug(
        "supervision deferred pending runs (stage=%s, count=%d): %s",
        stage,
        len(deferred),
        ",".join(run_ids),
    )


def _is_index_level_load_error(error: Any) -> bool:
    if not isinstance(error, dict):
        return True
    return not str(error.get("run_id") or "").strip()


def _record_supervision_canonical_errors(
    scope: str,
    errors: list[dict[str, Any]],
    errors_out: list[dict[str, Any]] | None,
) -> None:
    if not errors:
        return
    if errors_out is not None:
        errors_out.extend(errors)
    collector = getattr(_SUPERVISION_TLS, "canonical_errors", None)
    if isinstance(collector, list):
        collector.extend(errors)
    run_ids = [
        str(err.get("run_id") or "").strip()
        for err in errors
        if isinstance(err, dict) and str(err.get("run_id") or "").strip()
    ]
    _LOGGER.warning(
        "supervision %s isolated %d unreadable canonical row(s): %s",
        scope,
        len(errors),
        ",".join(run_ids),
    )


def _sanitize_error_token(value: object) -> str:
    raw = str(value or "").strip()
    if not raw or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,63}", raw):
        return ""
    lowered = raw.lower()
    if lowered.startswith(("sk-", "sk_", "ghp_", "gho_", "ghu_", "ghs_", "xoxb-", "xoxb_", "xoxp-", "xoxp_", "aiza", "bearer")):
        return ""
    return raw


def _load_error_token(error: Any) -> str:
    if isinstance(error, Mapping):
        code = _sanitize_error_token(error.get("error_code") or error.get("code"))
        err_type = _sanitize_error_token(error.get("error_type") or error.get("category"))
        if code and err_type and code != err_type:
            return f"{code}:{err_type}"
        return code or err_type or "UNKNOWN_ERROR"
    if isinstance(error, BaseException):
        return _sanitize_error_token(type(error).__name__) or "UNKNOWN_ERROR"
    return "NON_DICT_ERROR"


def _summarize_index_load_errors(report_errors: Sequence[Any]) -> tuple[dict[str, Any], str]:
    items = list(report_errors)
    ordered = [err for err in items if _is_index_level_load_error(err)]
    if len(ordered) < len(items):
        ordered.extend(err for err in items if not _is_index_level_load_error(err))
    distinct: list[str] = []
    seen: set[str] = set()
    for err in ordered:
        token = _load_error_token(err)
        if token not in seen:
            seen.add(token)
            distinct.append(token)
    sample = distinct[:3]
    truncated = len(distinct) > 3
    summary: dict[str, Any] = {
        "count": len(items),
        "error_types": sample,
        "truncated": truncated,
    }
    suffix = f"load_errors={len(items)}"
    if sample:
        suffix += f", types={','.join(sample)}"
        if truncated:
            suffix += ",+more"
    return summary, suffix


def _raise_on_index_errors(report_errors: list[Any], message: str) -> None:
    if any(_is_index_level_load_error(err) for err in report_errors):
        summary, suffix = _summarize_index_load_errors(report_errors)
        error = SubagentRunIndexUnavailable(f"{message} ({suffix})")
        error.load_errors = report_errors
        error.load_error_summary = summary
        raise error


def _pending_run_receipt(run_id: str, *, stage: str, coverage: str = "unknown",
                         generation: str = "unknown") -> dict[str, Any]:
    return {
        "run_id": run_id,
        "stage": stage,
        "error_code": SubagentRunIndexUnavailable.error_code,
        "error_type": SubagentRunIndexUnavailable.__name__,
        "reason": "pending_canonical_commit",
        "effect_outcome": "not_started",
        "next_action": "retry_on_next_supervision_tick",
        "coverage": coverage,
        "generation": generation,
    }


# LLM: SQLite 索引不可用仍 fail-closed 外抛，但单条坏 canonical 行隔离计数、单条待提交行局部推迟并放行健康兄弟 run。
# 函数用途: 为监督巡查读取可恢复候选列表，避免单条待提交或坏 task.json 阻塞同域健康兄弟监督。
def _select_supervision_recovery_runs(
    manager: Any,
    predicate: Callable[[Any], bool] | None = None,
    *,
    errors_out: list[dict[str, Any]] | None = None,
) -> list[Any]:
    if not isinstance(manager, SubAgentManager):
        return select_recovery_runs(manager, predicate)
    if (
        "list_recovery_runs_report" not in getattr(manager, "__dict__", {})
        and getattr(type(manager), "list_recovery_runs_report", None) is SubAgentManager.list_recovery_runs_report
    ):
        report = manager.list_recovery_runs_report(tolerate_pending=True)
    else:
        report = manager.list_recovery_runs_report()
    report_errors = list(getattr(report, "load_errors", ()) or ())
    if report_errors:
        _raise_on_index_errors(report_errors, "subagent recovery index unavailable")
        _record_supervision_canonical_errors("recovery", report_errors, errors_out)
    deferred = [
        _pending_run_receipt(
            run_id,
            stage="recovery_selection",
            coverage=str(getattr(report, "coverage", "unknown") or "unknown"),
            generation=str(getattr(report, "generation", "unknown") or "unknown"),
        )
        for run_id in getattr(report, "pending_ids", ())
    ]
    if deferred:
        if errors_out is not None:
            errors_out.extend(deferred)
        _record_supervision_pending_deferrals("recovery_selection", deferred)
    runs = list(getattr(report, "runs", ()) or ())
    return [task for task in runs if predicate is None or predicate(task)]


# 函数用途: 为监督巡查读取当前状态活跃候选列表，保留索引级 fail-closed 并隔离逐行读取错误。
def _select_supervision_current_runs(
    manager: Any,
    predicate: Callable[[Any], bool] | None = None,
    *,
    statuses: tuple[str, ...] = (),
    thread_id: str = "",
    include_unbound_thread: bool = False,
    include_open_capabilities: bool = False,
    errors_out: list[dict[str, Any]] | None = None,
) -> list[Any]:
    if not isinstance(manager, SubAgentManager):
        return select_current_runs(
            manager,
            predicate,
            statuses=statuses,
            thread_id=thread_id,
            include_unbound_thread=include_unbound_thread,
            include_open_capabilities=include_open_capabilities,
        )
    report = manager.list_current_runs_report(
        statuses=statuses,
        thread_id=thread_id,
        include_unbound_thread=include_unbound_thread,
        include_open_capabilities=include_open_capabilities,
        tolerate_pending=True,
    )
    report_errors = list(getattr(report, "load_errors", ()) or ())
    if report_errors:
        _raise_on_index_errors(report_errors, "subagent current index unavailable")
        _record_supervision_canonical_errors("current", report_errors, errors_out)
    deferred = [
        _pending_run_receipt(run_id, stage="current_selection", coverage=report.coverage, generation=report.generation)
        for run_id in getattr(report, "pending_ids", ())
    ]
    if deferred:
        if errors_out is not None:
            errors_out.extend(deferred)
        _record_supervision_pending_deferrals("current_selection", deferred)
    runs = list(getattr(report, "runs", ()) or ())
    return [task for task in runs if predicate is None or predicate(task)]

# 与 runner_completion_wake / capability_request_tool / capability_route_service 发出的 reason 对齐；
# redirected/gap 是 RF-W1 的非授权终态通知，唤醒前同样先续派已排队的子代理。
CAPABILITY_SWEEP_REASONS = frozenset(
    {
        "subagent_capability_request_open",
        "subagent_capability_granted",
        "subagent_capability_denied",
        "subagent_capability_redirected",
        "subagent_capability_gap",
        "subagent_runner_finished",
    }
)

def sweep_applies_to_reason(reason: object) -> bool:
    return str(reason or "").strip() in CAPABILITY_SWEEP_REASONS


# 函数用途: 唤醒轮前的机制层预处理——自动批遗留 OPEN 常规申请
#   + 全量续派停滞子代理。
#   注:可派孤儿的 durable 复活不在这条唤醒热路径上做(同步续派已覆盖同批候选),
#   由出口回收就地复活 + 调度器周期 supervision + 定时提醒 sweep 三条常驻路兜底。
def auto_capability_sweep(agent: Any, signal: Any, *, tolerate_pending: bool = False) -> dict[str, object]:
    summary: dict[str, object] = {"auto_granted": 0, "redispatched": 0}
    manager = getattr(agent, "subagents", None)
    if manager is None:
        return summary
    run_id = _signal_run_id(signal)
    pending = (tolerate_pending and run_id and isinstance(manager, SubAgentManager)
               and manager.persistence.run_index.pending_record(run_id) is not None)
    deferred = [_pending_run_receipt(run_id, stage="pre_wake_exact_run")] if pending else []
    if deferred:
        _record_supervision_pending_deferrals("pre_wake_exact_run", deferred)
    if run_id and not pending:
        try:
            grants = auto_grant_open_requests(manager, run_id)
            summary["auto_granted"] = len(grants)
        except Exception:
            _LOGGER.warning("capability auto sweep grant failed (run_id=%s)", run_id, exc_info=True)
    try:
        if _audit_source_lifecycle_signal(signal):
            # A source slice must release the owner-facing scheduler lane.  Use
            # the same durable background start path as periodic orphan
            # recovery, rather than executing the next model slice inside this
            # wake handler.
            if not pending:
                summary["redispatched"] = int(auto_start_orphan_run(agent, run_id).get("started") or 0)
        else:
            revive = auto_start_stalled_orphans(agent)
            summary["redispatched"] = int(revive.get("started") or 0)
            deferred.extend(revive.get("pending_deferred") or [])
    except SubagentRunIndexUnavailable:
        raise
    except Exception:
        _LOGGER.warning("capability auto sweep redispatch failed", exc_info=True)
    if deferred:
        summary["pending_deferred"] = deferred
    return summary


def _audit_source_lifecycle_signal(signal: Any) -> bool:
    metadata = getattr(signal, "metadata", None)
    return isinstance(metadata, dict) and metadata.get("audit_source_worker") is True


# LLM: 可派孤儿的 durable 复活(§8-2 dispatch 路稳定性/§7-7 坑A坑B同治):PLANNING/PENDING
#   且没有任何活 runner 会话的 run(出口回收 requeue 的孤儿、卡在 PLANNING 的接管 run、
#   宿主进程被杀留下的僵尸),经 create_subagents 同款 auto_start(durable 后台派工,
#   scoped owner 走进程内线程/base 走独立进程)拉起——真机实锤唤醒轮上下文里同步
#   _redispatch 拉 PLANNING 不稳,auto_start 可靠。非阻塞(不占唤醒 tick 线程),
#   防重靠 background_start=launching + 候选判定的 launch_in_progress/心跳排除。
# 函数用途: 把"没人管的可派孤儿"用可靠的后台派工路一次性拉起来,返回动作摘要(started 只算真派出去的,复用现存启动记 launch_reused)。
# 函数用途: 只复制可派任务后沿原孤儿复活流程恢复，未命中历史任务不复制。
def auto_start_stalled_orphans(agent: Any) -> dict[str, object]:
    manager = getattr(agent, "subagents", None)
    if manager is None:
        return {"started": 0}
    load_errors: list[dict[str, Any]] = []
    try:
        from ....contracts.state_machine import DISPATCHABLE_STATES, normalize_status

        tasks = _select_supervision_current_runs(
            manager,
            lambda task: normalize_status(str(getattr(task, "status", "") or "")) in DISPATCHABLE_STATES,
            statuses=tuple(DISPATCHABLE_STATES),
            errors_out=load_errors,
        )
        deferred = [error for error in load_errors if error.get("reason") == "pending_canonical_commit"]
        selection_receipt: dict[str, object] = {"canonical_row_load_errors": len(load_errors) - len(deferred)}
        if deferred:
            selection_receipt["pending_deferred"] = deferred
        if not tasks:
            return {
                "started": 0,
                "authority_recovery_blocked": 0,
                "recovery_blocks": [],
                **selection_receipt,
            }
        decisions = conversation_lifecycle_decisions(agent, tasks)
        stalled: list[Any] = []
        recovery_blocks: list[dict[str, str]] = []
        for task in tasks:
            if not _is_stalled_dispatchable_orphan(
                task,
                decisions.get(str(getattr(task, "id", "") or "")),
                agent=agent,
            ):
                continue
            recovery_block = _runtime_authority_recovery_block(manager, task)
            if recovery_block is not None:
                recovery_blocks.append(recovery_block)
                continue
            stalled.append(task)
    except SubagentRunIndexUnavailable:
        raise
    except Exception:
        _LOGGER.warning("orphan revive list_runs failed", exc_info=True)
        return {"started": 0}
    if not stalled:
        return {
            "started": 0,
            "authority_recovery_blocked": len(recovery_blocks),
            "recovery_blocks": recovery_blocks,
            **selection_receipt,
        }
    from ..background.dispatch import auto_start_tasks

    # 60-TUI 实测：同一批绑定停用档案的 run 每次唤醒都被重拉（7 分钟 255 次）；复活前过预算/退避/阻断账。
    stalled, revive_skipped, generation, bindings = _gate_orphan_revivals(agent, manager, stalled)
    if not stalled:
        return {
            "started": 0,
            "authority_recovery_blocked": len(recovery_blocks),
            "recovery_blocks": recovery_blocks,
            "revive_skipped": revive_skipped,
            **selection_receipt,
        }
    result = auto_start_tasks(agent, stalled, {})
    started, reused = _split_auto_start_result(result)
    _record_orphan_revivals(manager, started, generation, bindings)
    return {
        "started": len(started),
        "launch_reused": len(reused),
        "status": str(result.get("status") or ""),
        "run_ids": started,
        "reused_run_ids": reused,
        "authority_recovery_blocked": len(recovery_blocks),
        "recovery_blocks": recovery_blocks,
        "revive_skipped": revive_skipped,
        **selection_receipt,
    }


# LLM: 复活账只是准入建议：取不到模型目录代次或账读写失败都放行原候选（不比改前更严），只记 debug。
#   代次 = 模型目录代次 + 各 run 线程的模型绑定，目录变化或显式改绑都会唤醒被阻断的 run。
# 函数用途: 按复活账筛掉同代次被阻断、已隔离或退避未到期的孤儿，返回剩余候选、跳过原因计数、代次与绑定。
def _gate_orphan_revivals(agent: Any, manager: Any,
                          stalled: list[Any]) -> tuple[list[Any], dict[str, int], str, dict[str, str]]:
    from ....settings.model_profiles import model_catalog_generation
    from .orphan_revive_ledger import gate_revivals, run_model_bindings

    try:
        generation = model_catalog_generation(agent.home_paths)
        bindings = run_model_bindings(manager, stalled)
        allowed, skipped = gate_revivals(manager.workspace, [str(task.id) for task in stalled], generation=generation,
                                         bindings=bindings)
    except Exception:
        _LOGGER.debug("orphan revive ledger gate unavailable", exc_info=True)
        return stalled, {}, "", {}
    counts: dict[str, int] = {}
    for reason in skipped.values():
        counts[reason] = counts.get(reason, 0) + 1
    keep = set(allowed)
    return [task for task in stalled if str(task.id) in keep], counts, generation, bindings


# 函数用途: 给真派出去的孤儿记一次复活（推进退避与预算）；账写失败不影响已派出的工作。reason 只作审计标签。
def _record_orphan_revivals(manager: Any, run_ids: list[str], generation: str,
                            bindings: dict[str, str] | None = None, *, reason: str = "") -> None:
    if not generation or not run_ids:
        return
    from .orphan_revive_ledger import record_revivals

    try:
        record_revivals(manager.workspace, run_ids, generation=generation, bindings=bindings, reason=reason)
    except Exception:
        _LOGGER.debug("orphan revive ledger record failed", exc_info=True)


# LLM: RF-W2：供应类失败（429/断供/请求超时）是环境故障。同一 run 只有在原候选门（_is_dispatch_runner_candidate：
#   用户停止、无进展熔断、父级等待、OPEN 申请/缺口及 provider_transient_redispatch_limit）、会话生命周期门、
#   孤儿复活账（退避/预算/隔离）、RuntimeDB 恢复阻断和进程共享供应商退避窗口全部放行后，才经同一 durable 后台
#   启动（reserve_runner_start CAS）重派；provider_retry_count 仍只由真实启动推进。额度用尽只写一次
#   retry_budget_exhausted 回执并保持原终态。非供应类失败不进入本步。
# 函数用途: 周期监督里把供应恢复后的供应类失败 run 重新派出去，返回动作摘要。
def redispatch_provider_supply_failures(agent: Any) -> dict[str, object]:
    from ....backends.provider_backoff import (
        provider_shared_backoff_open_routes,
        provider_shared_backoff_open_seconds,
    )
    from ....subagents.models import (
        PROVIDER_SUPPLY_FAILURE_TYPES,
        SUBAGENT_RETRYABLE_FAILURE_STATUSES,
        known_failure_type,
    )
    from ....subagents.runner_session_liveness import has_fresh_runner_session
    from ...runner.dispatch import (
        RunnerCandidatePolicy,
        _is_dispatch_runner_candidate,
        runner_failure_retry_limit,
    )

    summary: dict[str, object] = {"provider_supply_redispatched": 0}
    manager = getattr(agent, "subagents", None)
    if manager is None:
        return summary
    load_errors: list[dict[str, Any]] = []
    tasks = _select_supervision_current_runs(
        manager,
        lambda task: known_failure_type(getattr(task, "failure_type", "")) in PROVIDER_SUPPLY_FAILURE_TYPES,
        statuses=tuple(sorted(SUBAGENT_RETRYABLE_FAILURE_STATUSES)),
        errors_out=load_errors,
    )
    deferred, _ = _split_pending_load_errors(load_errors)
    if deferred:
        summary["pending_deferred"] = deferred
    if not tasks:
        return summary
    policy = RunnerCandidatePolicy(
        runner_retry_limit=runner_failure_retry_limit(getattr(agent, "config", None)),
        runtime_guard_policy=getattr(agent, "runtime_guard_policy", None)
        or getattr(getattr(agent, "config", None), "runtime_guard_policy", None),
    )
    decisions = conversation_lifecycle_decisions(agent, tasks)
    eligible: list[Any] = []
    exhausted: list[Any] = []
    for task in tasks:
        decision = decisions.get(str(getattr(task, "id", "") or ""))
        if decision is None or not decision.allowed:
            continue
        if has_fresh_runner_session(task) or _has_live_abandoned_runner_attempt(task):
            continue
        if _is_dispatch_runner_candidate(task, policy=policy):
            eligible.append(task)
        elif _provider_retry_budget_exhausted(task, policy):
            exhausted.append(task)
    if exhausted:
        summary["provider_supply_budget_exhausted"] = _record_provider_budget_exhausted(manager, exhausted, policy)
    if not eligible:
        return summary
    wait = provider_shared_backoff_open_seconds()
    if wait > 0:
        # S1-6（V2-W8）：延后仍按全部线路的最长窗口；同时记下处于退避的线路数，日志不把单一账户退避当整机过载。
        summary.update(provider_supply_window_deferred=len(eligible), provider_window_wait_seconds=round(wait, 3),
                       provider_open_routes=provider_shared_backoff_open_routes())
        return summary
    eligible, skipped, generation, bindings = _gate_orphan_revivals(agent, manager, eligible)
    if skipped:
        summary["provider_supply_revive_skipped"] = skipped
    ready: list[Any] = []
    blocks: list[dict[str, str]] = []
    for task in eligible:
        block = _runtime_authority_recovery_block(manager, task)
        if block is None:
            ready.append(task)
        else:
            blocks.append(block)
    if blocks:
        summary["provider_supply_recovery_blocks"] = blocks
    if not ready:
        return summary
    from ..background.dispatch import auto_start_tasks

    result = auto_start_tasks(agent, ready, {}, retry_failed=True)
    started, reused = _split_auto_start_result(result)
    _record_orphan_revivals(manager, started, generation, bindings, reason="provider_supply_failure")
    summary.update(provider_supply_redispatched=len(started), provider_supply_launch_reused=len(reused),
                   provider_supply_run_ids=started, provider_supply_start_status=str(result.get("status") or ""))
    if started:
        _LOGGER.info("PROVIDER_SUPPLY_REDISPATCHED reason=provider_supply_recovered runs=%s", ",".join(started[:16]))
    return summary


# LLM: 只按与候选门同一口径的计数判断：坏账（计数未知）不算用尽，交原人工复核路径。
# 函数用途: 判断供应类失败 run 的同 run 重派额度是否已经用尽。
def _provider_retry_budget_exhausted(task: Any, policy: Any) -> bool:
    from ....subagents.models import known_failure_type
    from ....subagents.services.recovery.strategy import recovery_count
    from ...runner.dispatch import _provider_supply_retry_limit

    failure_type = known_failure_type(getattr(task, "failure_type", ""))
    limit = max(int(policy.runner_retry_limit or 0),
                _provider_supply_retry_limit(failure_type, runtime_policy=policy.runtime_guard_policy))
    retries = recovery_count(task, "provider_retry_count")
    if retries is None or (recovery_count(task, "recovery_history_unknown_count") or 0) > 0:
        return False
    return retries >= limit


# LLM: 回执只经 canonical mutate 窄写本字段，不改状态/计数/权限；同一计数只写一次，避免每个监督周期重写。
# 函数用途: 给额度用尽的供应类失败 run 写 retry_budget_exhausted 回执，返回本次新写条数。
def _record_provider_budget_exhausted(manager: Any, tasks: list[Any], policy: Any) -> int:
    from ....subagents.models import known_failure_type
    from ....subagents.services.recovery.strategy import recovery_count
    from ...runner.dispatch import _provider_supply_retry_limit

    written = 0
    for task in tasks:
        retries = recovery_count(task, "provider_retry_count")
        failure_type = known_failure_type(getattr(task, "failure_type", ""))
        previous = dict(getattr(task, "attributes", {}) or {}).get("provider_supply_redispatch")
        if (isinstance(previous, dict) and previous.get("status") == "retry_budget_exhausted"
                and previous.get("provider_retry_count") == retries):
            continue
        receipt = {
            "schema_version": "provider_supply_redispatch.v1",
            "status": "retry_budget_exhausted",
            "reason_code": "PROVIDER_SUPPLY_RETRY_BUDGET_EXHAUSTED",
            "failure_type": failure_type,
            "provider_retry_count": retries,
            "limit": max(int(policy.runner_retry_limit or 0),
                         _provider_supply_retry_limit(failure_type, runtime_policy=policy.runtime_guard_policy)),
            "recorded_at": time.time(),
            "side_effect": "not_started",
            "next_action": "供应恢复后由直属父级显式重派或改派；自动重派已停止，任务保持原终态。",
        }

        def record(current: Any, receipt: dict[str, object] = receipt) -> None:
            current.attributes = {**dict(getattr(current, "attributes", {}) or {}),
                                  "provider_supply_redispatch": receipt}

        try:
            manager.mutate(str(task.id), record)
        except Exception:
            _LOGGER.warning("provider supply budget receipt write failed (run_id=%s)", task.id, exc_info=True)
            continue
        written += 1
        _LOGGER.warning("PROVIDER_SUPPLY_RETRY_BUDGET_EXHAUSTED run_id=%s retries=%s limit=%s",
                        task.id, retries, receipt["limit"])
    return written


# 函数用途：在一个 runner session 已经持久化终态后，只续派指定的孤儿 run；
# 复用统一候选判定、会话判活和 durable auto-start，不扫描或带起其他任务。started 只算真派出去的，复用现存启动记 launch_reused。
def auto_start_orphan_run(agent: Any, run_id: str) -> dict[str, object]:
    manager = getattr(agent, "subagents", None)
    key = str(run_id or "").strip()
    if manager is None or not key:
        return {"started": 0, "status": "unavailable", "run_ids": []}
    try:
        task = manager.load(key)
        decision = conversation_lifecycle_decisions(agent, [task]).get(key)
        if not _is_stalled_dispatchable_orphan(task, decision, agent=agent):
            return {"started": 0, "status": "not_needed", "run_ids": []}
        recovery_block = _runtime_authority_recovery_block(manager, task)
        if recovery_block is not None:
            return {
                "started": 0,
                "status": "authority_recovery_blocked",
                "run_ids": [],
                "recovery_block": recovery_block,
            }
    except Exception:
        _LOGGER.warning(
            "targeted orphan revive preflight failed (run_id=%s)",
            key,
            exc_info=True,
        )
        return {"started": 0, "status": "failed", "run_ids": []}
    from ..background.dispatch import auto_start_tasks

    result = auto_start_tasks(agent, [task], {})
    started, reused = _split_auto_start_result(result)
    return {
        "started": len(started),
        "launch_reused": len(reused),
        "status": str(result.get("status") or ""),
        "run_ids": started,
        "reused_run_ids": reused,
    }


# LLM: auto_start_tasks 的 run_ids 含原样复用的现存启动（reused_run_ids，见 runner_start.existing_runner_launch）；
#   只有真正新派出去的才算“复活/启动”，复用单独计数，否则在途启动会让监督日志每轮报假复活。只读回执，不改状态。
#   改动同步 auto_start_stalled_orphans、auto_start_orphan_run 与 test_subagent_reserved_start_restart_pickup。
# 函数用途: 把一次自动启动回执拆成“真派出去的 run”和“复用现存启动的 run”两组。
def _split_auto_start_result(result: dict[str, object]) -> tuple[list[str], list[str]]:
    # T7-01：受管池排队（queued）同样是已派出、会按序开跑的启动，计入复活。
    if not auto_start_accepted(result):
        return [], []
    reused = [str(item) for item in result.get("reused_run_ids") or []]
    return [str(item) for item in result.get("run_ids") or [] if str(item) not in reused], reused


# LLM: Delegate eligibility and failed-run retry policy to the canonical runner candidate gate.
# Lifetime runner_attempts counts healthy child-wait/guidance slices too, never a recovery budget.
# Keep live-session, active-attempt and conversation fences; callers additionally check RuntimeDB UNKNOWN.
# 函数用途: 判断同一 run 能否安全接续；正常等孩子后的第几轮不封顶，真实失败仍走既有重试规则。
def _is_stalled_dispatchable_orphan(task: Any, decision: Any = None, *, agent: Any = None) -> bool:
    from ....contracts.state_machine import DISPATCHABLE_STATES, normalize_status
    from ....subagents.runner_session_liveness import has_fresh_runner_session
    from ...runner.dispatch import RunnerCandidatePolicy, _is_dispatch_runner_candidate

    if normalize_status(str(getattr(task, "status", "") or "")) not in DISPATCHABLE_STATES:
        return False
    if has_fresh_runner_session(task):
        return False
    if _has_live_abandoned_runner_attempt(task):
        # A timed-out attempt is fenced from committing before its transport
        # is interrupted.  It may nevertheless need a short period to unwind.
        # Starting the replacement while that exact execution thread remains
        # registered recreates the connection/thread storm the fence was
        # designed to prevent.
        return False
    if decision is None or not decision.allowed:
        return False
    # 复用派工候选判定(launch 防重/open 能力申请/gap/verified 排除),与 dispatch 同一口径。
    frozen_policy = getattr(agent, "runtime_guard_policy", None) or getattr(
        getattr(agent, "config", None), "runtime_guard_policy", None
    )
    return _is_dispatch_runner_candidate(
        task,
        policy=RunnerCandidatePolicy(runtime_guard_policy=frozen_policy),
    )


# LLM: This read-side preflight mirrors the runtime repository's unknown-state
# gate. It must never infer safety from task projection status, runner prose, or
# retry counts; create_attempt remains the transactional last line of defence.
# 函数用途: 在自动拉起孤儿前读取 runtime.db 权威状态，unknown 时返回结构化阻断事实。
def _runtime_authority_recovery_block(
    manager: Any,
    task: Any,
) -> dict[str, str] | None:
    repo = getattr(manager, "runtime_db", None)
    checker = getattr(repo, "agent_run_recovery_block_for_run_id", None)
    if not callable(checker):
        return None
    run_id = str(getattr(task, "id", "") or "").strip()
    if not run_id:
        return None
    return checker(run_id)


def _has_live_abandoned_runner_attempt(task: Any) -> bool:
    from ....concurrency.interrupt import is_interruptible_registered

    run_id = str(getattr(task, "id", "") or "").strip()
    if not run_id:
        return False
    for attempt_id in getattr(task, "runner_abandoned_attempt_ids", []) or []:
        selected = str(attempt_id or "").strip()
        if selected and is_interruptible_registered(f"subagent-runner-attempt:{run_id}:{selected}"):
            return True
    return False


# LLM: 周期性 supervision(worker-pool self-healing 的 reconcile 半边):事件唤醒(wake)
#   只覆盖"有人发信号"的死亡;宿主进程被 SIGKILL/断电/网关重启类静默死亡不发任何 wake,
#   靠这里周期兜底。动作=回收宿主已死的 RUNNING(requeue)→ Audit 来源岗位按持久
#   watch 补齐 →
#   durable 复活可派孤儿(刚 requeue 的同一轮就被拉起),零 LLM 成本、无候选即 no-op。
# 函数用途: 后台调度器/定时提醒路的机制层巡查:把静默死掉的岗位和孤儿捡回来。
def supervise_stalled_orphans(agent: Any) -> dict[str, object]:
    from ....io.sqlite_scope import sqlite_connection_scope

    manager = getattr(agent, "subagents", None)
    workspace = getattr(manager, "workspace", None)
    if not isinstance(workspace, str | Path):
        with sqlite_connection_scope(True):
            return _supervise_stalled_orphans_unlocked(agent)
    from .lock import _DispatchWatchLock

    stack = ExitStack()
    try:
        stack.enter_context(
            _DispatchWatchLock(Path(workspace) / "subagent_orphan_supervision.lock")
        )
    except RuntimeError:
        # Another trigger path is already reconciling this exact owner workspace.
        # It will persist the new canonical state before releasing the lock; the
        # next scheduled pass recomputes from disk instead of duplicating starts.
        return {
            "running_reclaimed": 0,
            "orphans_revived": 0,
            "orphan_launches_reused": 0,
            "skipped_locked": 1,
        }
    with stack, sqlite_connection_scope(True):
        return _supervise_stalled_orphans_unlocked(agent)


# LLM: 本入口在原 owner 锁下按序巡查并装配收口恢复的必要能力；直属父级等待先于通用孤儿复活。
# 函数用途: 在锁内修复失联 runner、释放已满足的父级等待，再复活真正的孤儿。
def _supervise_stalled_orphans_unlocked(agent: Any) -> dict[str, object]:
    summary: dict[str, object] = {
        "superseded_attempts_reconciled": 0,
        "parent_closed_cancelled": 0,
        "parent_recovery_held": 0,
        "source_workers_completed": 0,
        "source_workers_completion_pending": 0,
        "running_reclaimed": 0,
        "running_terminal_projected": 0,
        "running_source_stalls_reclaimed": 0,
        "running_source_ended_reclaimed": 0,
        "stalled_source_hosts_cleanup_attempted": 0,
        "stalled_source_hosts_terminated": 0,
        "orphans_revived": 0,
        "orphan_launches_reused": 0,
        "orphan_authority_recovery_blocked": 0,
        "runtime_closeouts_recovered": 0,
        "runtime_closeouts_pending": 0,
        "runtime_closeouts_rejected": 0,
        "canonical_row_load_errors": 0,
    }
    canonical_errors: list[dict[str, Any]] = []
    pending_deferred: list[dict[str, Any]] = []
    prev_collector = getattr(_SUPERVISION_TLS, "canonical_errors", None)
    prev_deferred = getattr(_SUPERVISION_TLS, "pending_deferred", None)
    _SUPERVISION_TLS.canonical_errors = canonical_errors
    _SUPERVISION_TLS.pending_deferred = pending_deferred
    try:
        try:
            manager = getattr(agent, "subagents", None)
            repo = getattr(manager, "runtime_db", None)
            reconcile = getattr(repo, "reconcile_superseded_attempts", None)
            if callable(reconcile):
                summary["superseded_attempts_reconciled"] = len(reconcile() or [])
        except Exception:
            _LOGGER.debug("supervision stale attempt reconcile failed", exc_info=True)
        try:
            parent_summary = _reconcile_conversation_parent_lifecycle(agent)
            summary.update(parent_summary)
        except SubagentRunIndexUnavailable:
            raise
        except Exception:
            _LOGGER.debug("supervision parent lifecycle reconcile failed", exc_info=True)
        try:
            reclaimed = _reclaim_dead_running_runs(agent)
            _merge_running_reclaim_summary(summary, reclaimed)
        except SubagentRunIndexUnavailable:
            raise
        except Exception:
            _LOGGER.debug("supervision running reclaim failed", exc_info=True)
        # LLM: runner 终态收口的待重试事实由这个既有关键sweep确定性推进：只补记账（settle 权威
        # run）与补通知（父级 wake），不重跑业务、不建新任务、不读任何自然语言。收口写库临时
        # 失败或"收口后通知前中断"由此收敛，而不是永久留成 task 终态 / runtime created 的矛盾。
        # 函数用途: 绑定原存储和父通知能力，推进待重试收口，不新增扫描器或执行入口。
        try:
            store = manager.conversation_store
            notifier = runner_completion_wake.RunnerCompletionNotifier(
                tasks=store.tasks if store is not None else None,
                wakes=store.wakes if store is not None else None,
                load_task=manager.load, save_task=manager.save,
            )
            summary.update(recover_pending_closeouts(
                getattr(manager, "runtime_db", None), load_task=manager.load, save_task=manager.save,
                list_tasks=partial(_select_supervision_recovery_runs, manager),
                notify_result=notifier.notify_result,
            ))
        except SubagentRunIndexUnavailable:
            raise
        except Exception:
            _LOGGER.debug("supervision runtime closeout recovery failed", exc_info=True)
        summary.update(_reconcile_direct_parent_waits(agent))
        try:
            # Crash/stall recovery is latency-sensitive: once a dead attempt has
            # been fenced and requeued, restart that exact durable run before the
            # broader watch-policy/source-reconciliation scans. Those scans can
            # wait on unrelated file locks and previously delayed an already
            # recovered source worker by another full minute.
            _merge_orphan_revive_summary(summary, auto_start_stalled_orphans(agent))
        except SubagentRunIndexUnavailable:
            raise
        except Exception:
            _LOGGER.debug("supervision immediate orphan revive failed", exc_info=True)
        try:
            # RF-W2: 供应恢复后的供应类失败 run 经同一候选门与复活账重派；孤儿复活之后执行，不抢占其 CAS。
            summary.update(redispatch_provider_supply_failures(agent))
        except SubagentRunIndexUnavailable:
            raise
        except Exception:
            _LOGGER.warning("supervision provider supply redispatch failed", exc_info=True)
        try:
            # Reuse this canonical periodic reconciler: one persisted Audit watch
            # gets one idempotent source worker. No second scheduler or Agent loop.
            from ....ingestion.source_worker import reconcile_audit_source_workers

            source_summary = reconcile_audit_source_workers(agent)
            summary["audit_source_workers"] = source_summary
        except Exception:
            _LOGGER.debug("supervision Audit source worker reconcile failed", exc_info=True)
        else:
            # Reconciliation may materialize a genuinely missing source position.
            # Only that structural creation needs a second pass; ordinary sweeps
            # keep a single auto-start call.
            workers = source_summary.get("workers") if isinstance(source_summary, dict) else []
            if any(
                isinstance(item, dict) and item.get("created") is True
                for item in (workers if isinstance(workers, list) else [])
            ):
                try:
                    revive = auto_start_stalled_orphans(agent)
                    summary["orphans_revived"] += int(revive.get("started") or 0)
                    summary["orphan_launches_reused"] += int(revive.get("launch_reused") or 0)
                except SubagentRunIndexUnavailable:
                    raise
                except Exception:
                    _LOGGER.debug(
                        "supervision reconciled source revive failed",
                        exc_info=True,
                    )
        summary["canonical_row_load_errors"] = len(canonical_errors)
        if canonical_errors:
            error_run_ids = sorted(
                {
                    str(err.get("run_id") or "").strip()
                    for err in canonical_errors
                    if isinstance(err, dict) and str(err.get("run_id") or "").strip()
                }
            )
            if error_run_ids:
                summary["canonical_row_load_error_ids"] = error_run_ids
        if pending_deferred:
            summary["pending_deferred"] = pending_deferred
            summary["pending_deferred_count"] = len(pending_deferred)
        else:
            summary.pop("pending_deferred", None)
        return summary
    finally:
        _SUPERVISION_TLS.canonical_errors = prev_collector
        _SUPERVISION_TLS.pending_deferred = prev_deferred


# LLM: 只将既有回收记录投影到当前监督摘要，不读取 manager、不改运行账；逐项写回保持原异常时已算出的诊断。
# 函数用途: 合并运行回收与宿主清理计数，让监督入口只保留有序调用和错误边界。
def _merge_running_reclaim_summary(
    summary: dict[str, object], reclaimed: list[dict[str, Any]],
) -> None:
    summary["running_reclaimed"] = len(reclaimed)
    summary["running_terminal_projected"] = sum(
        1
        for item in reclaimed
        if item.get("recovery_action") == "terminal_projected"
    )
    summary["running_source_stalls_reclaimed"] = sum(
        1 for item in reclaimed if item.get("reason") == "runner_session_stalled"
    )
    summary["running_source_ended_reclaimed"] = sum(
        1 for item in reclaimed if item.get("reason") == "runner_session_ended"
    )
    cleanup_rows = [item for item in reclaimed if str(item.get("host_cleanup_status") or "")]
    summary["stalled_source_hosts_cleanup_attempted"] = len(
        {
            int(item.get("worker_pid") or 0)
            for item in cleanup_rows
            if int(item.get("worker_pid") or 0) > 0
        }
    )
    summary["stalled_source_hosts_terminated"] = len(
        {
            int(item.get("worker_pid") or 0)
            for item in cleanup_rows
            if str(item.get("host_cleanup_status") or "")
            in {"terminated", "killed", "not_alive"}
            and int(item.get("worker_pid") or 0) > 0
        }
    )


# LLM: Supervisor reporting must distinguish accepted starts from authority
# blocks without duplicating the orphan-start policy or changing task state.
#   orphans_revived 只算真正新派出去的 run；复用现存启动的单独记 orphan_launches_reused（Gateway 日志只按前者触发）。
# 函数用途: 把一次孤儿恢复扫描的结构化结果合并到 Gateway 监督摘要。
def _merge_orphan_revive_summary(
    summary: dict[str, object],
    revive_summary: dict[str, object],
) -> None:
    summary["orphans_revived"] = int(revive_summary.get("started") or 0)
    summary["orphan_launches_reused"] = int(revive_summary.get("launch_reused") or 0)
    summary["orphan_authority_recovery_blocked"] = int(
        revive_summary.get("authority_recovery_blocked") or 0
    )
    if revive_summary.get("recovery_blocks"):
        summary["orphan_recovery_blocks"] = list(
            revive_summary.get("recovery_blocks") or []
        )


# LLM: 一路等待巡检失败不停止其他监督，但必须留下独立失败计数而非零检查假健康。
# 函数用途: 调和直属等待账，把成功扫描与读取失败分开计数并记录告警。
def _reconcile_direct_parent_waits(agent: Any) -> dict[str, object]:
    load_errors: list[dict[str, Any]] = []
    try:
        from ....subagents.direct_parent_lifecycle import (
            _reconcile_parent_wait,
            parent_wait_blocks_dispatch,
        )

        manager = getattr(agent, "subagents", None)
        parents = (
            _select_supervision_recovery_runs(
                manager,
                parent_wait_blocks_dispatch,
                errors_out=load_errors,
            )
            if manager is not None
            else []
        )
        deferred, canonical_count = _split_pending_load_errors(load_errors)
        decisions = []
        for task in parents:
            try:
                decisions.append(_reconcile_parent_wait(manager, str(task.id)))
            except SubagentRunIndexUnavailable as exc:
                if getattr(exc, "pending_canonical_commit", False) is True:
                    receipt = _pending_run_receipt(str(task.id), stage="direct_parent_wait")
                    deferred.append(receipt)
                    _record_supervision_pending_deferrals("direct_parent_wait", [receipt])
                    continue
                raise
        result: dict[str, object] = {
            "direct_parent_waits_checked": len(decisions),
            "direct_parent_waits_released": sum(item.should_resume for item in decisions),
            "direct_parent_waits_errors": 0,
            "canonical_row_load_errors": canonical_count,
        }
        if deferred:
            result["pending_deferred"] = deferred
        return result
    except SubagentRunIndexUnavailable:
        raise
    except Exception:
        _LOGGER.warning("supervision direct parent wait reconcile failed", exc_info=True)
        deferred, canonical_count = _split_pending_load_errors(load_errors)
        result = {
            "direct_parent_waits_checked": 0,
            "direct_parent_waits_released": 0,
            "direct_parent_waits_errors": 1,
            "canonical_row_load_errors": canonical_count,
        }
        if deferred:
            result["pending_deferred"] = deferred
        return result


# LLM: C4 接替提示开关只读唯一 capability 快照（capability_config_for_agent，缺省值与 YAML 同为关）；读不到配置按关闭处理。
#   改动同步 test_subagent_takeover_hint.py。
# 函数用途: 判断执行器退出收口时要不要给直属父级附结构化接替提示。
def _takeover_hint_enabled(agent: Any) -> bool:
    from ....capability.runtime_config_reload import capability_config_for_agent

    return bool(getattr(capability_config_for_agent(agent), "subagent_takeover_hint_enabled", False))


# LLM: 宿主已死的 RUNNING 回收(重启/SIGKILL 韧性的最后一环):RUNNING 但 runner 会话
#   心跳过期【且】会话宿主 pid 已死 → runner 线程必已消亡,abandon 当前 attempt 并
#   requeue PENDING(同一轮 supervision 的复活扫描随即拉起续跑)。判据全结构化且双重
#   保守:心跳新鲜不动;宿主 pid 还活着也不动(可能只是心跳抖动/长 GC,交给出口回收
#   的活性豁免链处置);无会话事实的老数据不动。
# 函数用途: 网关重启/进程被杀后,把"看着在跑其实早死了"的 run 放回队列续命。
# LLM: 优先处理 exact 执行器退出，再走既有来源岗位回收；无 session 不再意味着无法检查执行权。
# 函数用途: 修复实际退出后的假运行，保留慢模型和来源岗位的既有独立生命周期。
# LLM: 先实时筛选RUNNING，无候选不复制历史；有候选再全读以保PENDING兄弟的宿主否决，原回收权限不变。
# 函数用途: 按需读取死亡运行候选后沿原执行权恢复流程回收，不漏掉健康兄弟任务。
def _reclaim_dead_running_runs(agent: Any) -> list[dict[str, object]]:
    manager = getattr(agent, "subagents", None)
    if manager is None:
        return []
    reclaimed: list[dict[str, object]] = []
    running_errors: list[dict[str, Any]] = []
    tasks = _select_supervision_current_runs(
        manager,
        lambda task: str(getattr(task, "status", "") or "").strip().upper() == "RUNNING",
        statuses=("RUNNING",),
        errors_out=running_errors,
    )
    if not tasks:
        return []
    recovery_errors: list[dict[str, Any]] = []
    all_tasks = _select_supervision_recovery_runs(manager, errors_out=recovery_errors)
    # Any unreadable sibling row could belong to a healthy worker on the same
    # shared host PID; refuse host termination until canonical rows are readable.
    pending_siblings = (not running_errors and not recovery_errors and isinstance(manager, SubAgentManager)
                        and manager.persistence.run_index.readiness()["pending"])
    fully_stalled_host_pids = (
        {}
        if (running_errors or recovery_errors or pending_siblings)
        else _fully_stalled_source_host_pids(all_tasks)
    )
    # A suspended host can retain task/watch file locks indefinitely.  Fence
    # the host process before rewriting its durable attempts; doing this in
    # the opposite order made five frozen workers consume several lock
    # timeouts apiece before the process was finally killed.
    stalled_host_cleanup = _terminate_fully_stalled_source_hosts(fully_stalled_host_pids)
    decisions = conversation_lifecycle_decisions(agent, tasks)
    takeover_hint = _takeover_hint_enabled(agent)
    for task in tasks:
        decision = decisions.get(str(getattr(task, "id", "") or ""))
        try:
            from ....common.audit_activation import structured_audit_supervised_worker_attributes
            from ....subagents.services.executor_recovery import recover_exited_runner

            supervised = structured_audit_supervised_worker_attributes(getattr(task, "attributes", {}))
            if not supervised and _reclaim_decision_allows(decision, supervised):
                exited = recover_exited_runner(manager, task, takeover_hint=takeover_hint)
                if exited is not None:
                    reclaimed.append(exited)
                    continue
        except Exception:
            _LOGGER.warning("executor exit recovery failed (run_id=%s)", task.id, exc_info=True)
            continue
        facts = _dead_running_reclaim_facts(
            task,
            decision,
            fully_stalled_host_pids,
            stalled_host_cleanup,
        )
        if facts is None:
            continue
        run_id = str(facts["run_id"])
        reason = str(facts["reason"])
        try:
            if _requeue_dead_running(manager, task, run_id, reason=reason):
                repaired = manager.load(run_id)
                repaired_attrs = getattr(repaired, "attributes", {}) or {}
                projection_repair = (
                    repaired_attrs.get("runtime_terminal_projection_repair")
                    if isinstance(repaired_attrs, dict)
                    else None
                )
                facts["recovery_action"] = (
                    "terminal_projected"
                    if isinstance(projection_repair, dict)
                    and str(projection_repair.get("attempt_id") or "")
                    == str(getattr(task, "runner_active_attempt_id", "") or "")
                    else "requeued"
                )
                reclaimed.append(facts)
        except Exception:
            _LOGGER.warning("supervision reclaim failed (run_id=%s)", run_id, exc_info=True)
    return reclaimed


def _dead_running_reclaim_facts(
    task: Any,
    decision: Any,
    fully_stalled_host_pids: dict[int, str],
    stalled_host_cleanup: dict[int, dict[str, object]],
) -> dict[str, object] | None:
    from ....common.audit_activation import (
        structured_audit_source_worker_attributes,
        structured_audit_supervised_worker_attributes,
    )
    from ....subagents.runner_session_liveness import (
        has_fresh_runner_session,
        runner_session_of,
    )

    if str(getattr(task, "status", "") or "").strip().upper() != "RUNNING":
        return None
    attrs = getattr(task, "attributes", {}) or {}
    supervised = structured_audit_supervised_worker_attributes(attrs)
    if not _reclaim_decision_allows(decision, supervised):
        return None
    session = runner_session_of(task)
    if not session:
        return None
    worker_pid, worker_alive, cross_gen, proven_dead_despite_fresh_heartbeat = (
        _runner_process_reclaim_facts(session)
    )
    # 持久心跳用于容忍慢模型、GC 和磁盘抖动，但已经退出的 OS 进程是更强的客观事实。
    # Gateway 重启后旧 in-process runner 的最后一次心跳可能仍在 45 秒新鲜窗内；若
    # exact PID 已死，就立即回收。PID 仍活（含复用）时继续等心跳过期，避免双执行。
    if has_fresh_runner_session(task) and not proven_dead_despite_fresh_heartbeat:
        return None
    ended = _ended_source_worker_with_work(
        task,
        session,
        structured_audit_source_worker_attributes(attrs),
    )
    if str(session.get("status") or "").strip() not in {"starting", "running"} and not ended:
        return None
    worker_pid = _session_worker_pid(session)
    fully_stalled = worker_pid in fully_stalled_host_pids
    cleanup = stalled_host_cleanup.get(worker_pid, {})
    if fully_stalled and str(cleanup.get("status") or "") not in {
        "terminated",
        "killed",
        "not_alive",
    }:
        return None
    if not cross_gen and not supervised and (worker_pid <= 0 or worker_alive):
        return None
    stalled = supervised and (fully_stalled or worker_pid <= 0 or worker_alive)
    facts: dict[str, object] = {
        "run_id": str(getattr(task, "id", "") or ""),
        "reason": "runner_session_ended"
        if ended
        else ("runner_session_stalled" if stalled else "runner_process_died"),
        "worker_pid": worker_pid,
    }
    if fully_stalled:
        facts.update(
            host_cleanup_status=str(cleanup.get("status") or ""),
            host_cleanup_escalated=bool(cleanup.get("escalated")),
        )
    return facts


# LLM: OS process death may override only an explicitly shaped runner session; legacy rows with
# no process kind stay on heartbeat freshness to avoid an unsafe eager reclaim.
# 函数用途: 提取 runner PID、存活、跨进程代次与“新鲜心跳也可安全回收”四个客观事实。
def _runner_process_reclaim_facts(
    session: dict[str, object],
) -> tuple[int, bool, bool, bool]:
    from ....subagents.process_control import PROCESS_EPOCH, is_pid_alive

    worker_pid = _session_worker_pid(session)
    worker_alive = worker_pid > 0 and is_pid_alive(worker_pid)
    session_epoch = str(session.get("process_epoch") or "")
    in_process = session.get("in_process")
    cross_gen = in_process is True and bool(session_epoch) and session_epoch != PROCESS_EPOCH
    proven_dead = worker_pid > 0 and not worker_alive and (
        in_process is False or (in_process is True and cross_gen)
    )
    return worker_pid, worker_alive, cross_gen, proven_dead


def _reclaim_decision_allows(decision: Any, supervised: bool) -> bool:
    return bool(
        decision is not None
        and (
            decision.allowed
            or decision.should_complete
            or (
                supervised
                and str(getattr(decision, "reason", "") or "") == "audit_source_waiting_for_records"
            )
        )
    )


def _ended_source_worker_with_work(task: Any, session: dict[str, object], source: bool) -> bool:
    if not source or str(session.get("status") or "").strip() not in {"completed", "failed"}:
        return False
    from ....ingestion.source_worker import source_worker_lifecycle_state

    return source_worker_lifecycle_state(task) == "active"


def _session_worker_pid(session: dict[str, object]) -> int:
    try:
        return int(session.get("worker_pid") or 0)
    except (TypeError, ValueError):
        return 0


# LLM: A suspended independent dispatch host can retain memory and file
# descriptors forever even after every durable source attempt on it has been
# fenced and requeued.  Reuse the canonical process-group escalation primitive,
# but only when every still-running session on the PID is an Audit source
# worker and every one has stale heartbeat.  A healthy sibling or an in-process
# gateway runner vetoes host termination.
# LLM: T7-07：同时带出会话记下的宿主出生标识，终止时据此核对仍是同一进程；同一 PID 上的会话标识不一致
#   （PID 曾被别的宿主用过）时无法确认身份，不列入。
# 函数用途: 找出“整个独立来源工作者宿主都已假死”的 PID 及其出生标识；不靠进程名或 Prompt 判断。
def _fully_stalled_source_host_pids(tasks: list[object]) -> dict[int, str]:
    import os

    from ....common.audit_activation import (
        structured_audit_supervised_worker_attributes,
    )
    from ....subagents.process_control import is_pid_alive
    from ....subagents.runner_session_liveness import (
        has_fresh_runner_session,
        runner_session_of,
    )

    sessions_by_pid: dict[int, list[tuple[object, dict[str, object]]]] = {}
    for task in tasks:
        session = runner_session_of(task)
        if str(session.get("status") or "").strip() not in {"starting", "running"}:
            continue
        try:
            pid = int(session.get("worker_pid") or 0)
        except (TypeError, ValueError):
            continue
        if pid <= 0:
            continue
        sessions_by_pid.setdefault(pid, []).append((task, session))

    stalled: dict[int, str] = {}
    for pid, rows in sessions_by_pid.items():
        if pid == os.getpid() or not is_pid_alive(pid):
            continue
        if any(bool(session.get("in_process")) for _task, session in rows):
            continue
        if any(
            not structured_audit_supervised_worker_attributes(getattr(task, "attributes", {}) or {})
            for task, _session in rows
        ):
            continue
        if any(
            str(getattr(task, "status", "") or "").strip().upper() != "RUNNING"
            for task, _session in rows
        ):
            continue
        if any(has_fresh_runner_session(task) for task, _session in rows):
            continue
        tokens = {str(session.get("worker_birth_token") or "") for _task, session in rows}
        if len(tokens) != 1:
            continue
        stalled[pid] = tokens.pop()
    return stalled


# 函数用途: 回收已由上面全宿主判据确认的假死进程；只有终止事实明确后才允许重派。
#   T7-07：按会话记下的出生标识终止；PID 已换主返回 identity_changed、标识为空返回 identity_unavailable，都不发信号。
def _terminate_fully_stalled_source_hosts(
    host_pids: dict[int, str],
) -> dict[int, dict[str, object]]:
    if not host_pids:
        return {}

    from ....subagents.process_control import terminate_pid_with_escalation

    return {pid: dict(terminate_pid_with_escalation(pid, expected_birth_token=host_pids[pid]) or {})
            for pid in sorted(host_pids)}


# LLM: 创建锁内复核原 attempt/session；自然终态走原 finalizer，安全封存的崩溃轮才重排，DB 事务结束后再写 canonical。
# 函数用途: 回收已确认失联的原 runner；自然终态补齐结果，真正崩溃才改成待派状态。
def _requeue_dead_running(
    manager: Any,
    task: Any,
    run_id: str,
    *,
    reason: str,
) -> bool:
    from ....subagents.runner_session_liveness import runner_session_of

    with manager.creation_guard():
        current = manager.load(run_id)
        if (
            str(getattr(current, "status", "")) != "RUNNING"
            or str(getattr(current, "runner_active_attempt_id", "") or "")
            != str(getattr(task, "runner_active_attempt_id", "") or "")
            or runner_session_of(current) != runner_session_of(task)
        ):
            return False
        task = current
        attempt_id = str(getattr(task, "runner_active_attempt_id", "") or "").strip()
        if attempt_id:
            authority = manager.lifecycle.reconcile_dead_runner_attempt(
                run_id,
                attempt_id,
                reason=f"supervision_{reason}_reclaim",
            )
            terminal_projection = authority.get("terminal_projection")
            if isinstance(terminal_projection, dict):
                return _project_runtime_terminal_result(
                    manager,
                    run_id,
                    attempt_id,
                    terminal_projection,
                    reason=reason,
                )
            if not bool(authority.get("ready")):
                _LOGGER.info(
                    "supervision requeue deferred (run_id=%s attempt_id=%s reason=%s)",
                    run_id,
                    attempt_id,
                    str(authority.get("reason") or "runtime_attempt_not_ready"),
                )
                return False
            manager.lifecycle.abandon_runner_attempt(
                run_id,
                attempt_id,
                reason=f"supervision_{reason}_reclaim",
            )
        refreshed = manager.load(run_id)
        from ....ingestion.source_worker import record_source_worker_recovery

        record_source_worker_recovery(refreshed, reason=reason)
        _close_reclaimed_runner_session(refreshed, reason=reason)
        refreshed.status = "PENDING"
        refreshed.failure_type = ""
        from ....subagents.process_control import reclaim_background_start

        reclaim_background_start(refreshed)
        manager.save(refreshed)
        manager.actions._append_task_work_log(
            refreshed,
            f"supervision: requeued RUNNING->PENDING reason={reason}",
        )
        return True


# LLM: This crash repair deliberately reuses the canonical runner-result service,
# including capability/source-worker overrides and parent wake delivery. Runtime
# event fields own lifecycle; no model prose, artifact, or test claim is parsed.
# 函数用途: Gateway 在“运行账本已收口、任务文件还没来得及收口”时补写同一轮结果，避免把已完成子代理再跑一遍。
def _project_runtime_terminal_result(
    manager: Any,
    run_id: str,
    attempt_id: str,
    terminal_projection: dict[str, object],
    *,
    reason: str,
) -> bool:
    from ....subagents.manager_runner_result_payload import RecordRunnerResultParams
    from ....turn_end import infer_turn_end_reason, subagent_outcome_for_turn_end

    runtime_status = str(terminal_projection.get("runtime_status") or "").strip()
    runtime_reason = str(terminal_projection.get("runtime_reason") or "").strip()
    turn_end_reason = infer_turn_end_reason(
        explicit=terminal_projection.get("turn_end_reason"),
        runtime_status=runtime_status,
        runtime_reason=runtime_reason,
    )
    status, failure_type, ok = subagent_outcome_for_turn_end(turn_end_reason)
    result = manager.runner_result.record_runner_result(
        RecordRunnerResultParams(
            run_id=run_id,
            attempt_id=attempt_id,
            dry_run=False,
            ok=ok,
            message=(
                "Gateway 恢复时发现本轮运行账本已收口；"
                "已按结构化终态补齐子代理任务投影。"
            ),
            status=status,
            turn_end_reason=turn_end_reason,
            failure_type=failure_type,
            tool_rounds=max(
                0,
                int(terminal_projection.get("tool_rounds") or 0),
            ),
        )
    )
    repaired = manager.load(run_id)
    if (
        str(getattr(repaired, "status", "") or "").strip().upper() == "RUNNING"
        and str(getattr(repaired, "runner_active_attempt_id", "") or "").strip()
        == attempt_id
    ):
        _LOGGER.warning(
            "runtime terminal projection did not settle task (run_id=%s attempt_id=%s)",
            run_id,
            attempt_id,
        )
        return False
    _close_runtime_terminal_runner_session(
        repaired,
        status=str(getattr(result, "status", "") or repaired.status),
        reason=reason,
    )
    attributes = dict(getattr(repaired, "attributes", {}) or {})
    attributes["runtime_terminal_projection_repair"] = {
        "schema_version": "runtime-terminal-projection-repair.v1",
        "attempt_id": attempt_id,
        "event_id": str(terminal_projection.get("event_id") or ""),
        "run_status": str(terminal_projection.get("run_status") or ""),
        "task_status": str(getattr(repaired, "status", "") or ""),
        "turn_end_reason": turn_end_reason,
        "observed_at": time.time(),
    }
    repaired.attributes = attributes
    manager.save(repaired)
    manager.actions._append_task_work_log(
        repaired,
        "supervision: projected runtime terminal attempt without rerun "
        f"attempt_id={attempt_id} status={repaired.status}",
    )
    return True


# LLM: The dead process cannot emit its runner-session epilogue after restart;
# close only the exact current receipt after the canonical result projection has
# succeeded. This is display/liveness evidence, never task-completion authority.
# 函数用途: 给已由运行账本和结果服务确认收口的旧 runner 会话补上结束时间。
def _close_runtime_terminal_runner_session(
    task: Any,
    *,
    status: str,
    reason: str,
) -> None:
    attrs = dict(getattr(task, "attributes", {}) or {})
    session = attrs.get("runner_session")
    if not isinstance(session, dict):
        return
    if str(session.get("status") or "").strip().lower() not in {
        "starting",
        "running",
    }:
        return
    now = time.time()
    task_status = str(status or "").strip().upper()
    session_status = (
        "completed"
        if task_status == "DONE"
        else "cancelled"
        if task_status in {"CANCELLED", "ABANDONED", "TAKEN_OVER"}
        else "failed"
    )
    closed = dict(session)
    closed.update(
        status=session_status,
        heartbeat_at=now,
        ended_at=now,
        reconcile_reason=str(reason or "runtime_terminal_projection"),
    )
    attrs["runner_session"] = closed
    task.attributes = attrs


# LLM: Once runtime.db has fenced the exact dead attempt, its durable liveness receipt must
# become terminal in the same canonical save as RUNNING->PENDING. Otherwise the immediate
# orphan-start pass sees the old fresh heartbeat and delays a proven-safe restart for 45 seconds.
# 函数用途: 把已确认死亡且已封存的 runner 会话标成失败终态，让同轮监督可以立即续派。
def _close_reclaimed_runner_session(task: Any, *, reason: str) -> None:
    attrs = dict(getattr(task, "attributes", {}) or {})
    session = attrs.get("runner_session")
    if not isinstance(session, dict):
        return
    if str(session.get("status") or "").strip().lower() not in {"starting", "running"}:
        return
    now = time.time()
    closed = dict(session)
    closed.update(
        status="failed",
        heartbeat_at=now,
        ended_at=now,
        reclaim_reason=str(reason or "runner_reclaimed"),
    )
    attrs["runner_session"] = closed
    task.attributes = attrs


# LLM: 只读原TaskLink判断已结算来源；当前run模型使用id/attributes，坏账不当作已完成，旧误取消仍进入修复。
# 函数用途: 排除已投影完成的来源岗位，保留未完成、未知及旧误取消的生命周期复核。
def _source_worker_needs_lifecycle_reconcile(store: Any, record: Any) -> bool:
    status = str(getattr(record, "status", "") or "").strip().upper()
    if status not in SUBAGENT_ENDED_STATUSES:
        return False
    if store is None:
        return True
    link, error = store.tasks.load_report(str(getattr(record, "id", "") or "").strip())
    if error is not None:
        return True
    link_status = str(getattr(link, "status", "") or "").strip().lower()
    if status == "DONE" and str(getattr(record, "verification_status", "") or "").strip().upper() == "VERIFIED":
        return link is not None and link_status != "completed"
    if status in SUBAGENT_RECOVERY_CLOSED_STATUSES:
        attrs = getattr(record, "attributes", None)
        cancel_meta = attrs.get("cancel_subagents") if isinstance(attrs, dict) else None
        legacy = (status == "CANCELLED" and isinstance(cancel_meta, dict)
                  and str(cancel_meta.get("reason") or "").strip() == "conversation_lifecycle:audit_source_watch_complete")
        if not legacy and link is not None and link_status in {"failed", "cancelled", "rejected", "completed"}:
            return False
    return True


# LLM: 在复制前只读筛选未终态或待结算来源，每阶段重核locator；TaskLink与原父级权限裁决不变。
# 函数用途: 按需复制待处理任务后沿原父会话收口和来源完成投影流程执行。
def _reconcile_conversation_parent_lifecycle(agent: Any) -> dict[str, int]:
    manager = getattr(agent, "subagents", None)
    if manager is None:
        return {
            "parent_closed_cancelled": 0,
            "parent_recovery_held": 0,
            "source_workers_completed": 0,
            "source_workers_completion_pending": 0,
            "canonical_row_load_errors": 0,
        }
    from ....common.audit_activation import structured_audit_source_worker_attributes

    store = getattr(agent, "conversation_store", None)
    acknowledged = []
    load_errors: list[dict[str, Any]] = []

    def needs_reconcile(task):
        if not task_status_in(getattr(task, "status", ""), SUBAGENT_ENDED_STATUSES):
            return True
        if not structured_audit_source_worker_attributes(getattr(task, "attributes", {}) or {}):
            return False
        if _source_worker_needs_lifecycle_reconcile(store, task):
            return True
        acknowledged.append(task.id)
        return False

    tasks = _select_supervision_recovery_runs(
        manager, needs_reconcile, errors_out=load_errors
    )
    deferred, canonical_count = _split_pending_load_errors(load_errors)
    if acknowledged and isinstance(manager, SubAgentManager):
        manager.persistence.run_index.acknowledge_source_lifecycles(acknowledged)
    if not tasks:
        empty: dict[str, object] = {
            "parent_closed_cancelled": 0,
            "parent_recovery_held": 0,
            "source_workers_completed": 0,
            "source_workers_completion_pending": 0,
            "canonical_row_load_errors": canonical_count,
        }
        if deferred:
            empty["pending_deferred"] = deferred
        return empty
    decisions = conversation_lifecycle_decisions(agent, tasks)
    cancelled = 0
    completed = 0
    completion_pending = 0
    held = 0
    for task in tasks:
        decision = decisions.get(str(getattr(task, "id", "") or ""))
        if decision is None or decision.allowed:
            continue
        if decision.should_complete:
            outcome = complete_settled_source_worker(agent, task)
            if outcome == "completed":
                completed += 1
            elif outcome == "pending":
                completion_pending += 1
            else:
                held += 1
            continue
        if _cancel_closed_parent_task(agent, task, decision):
            cancelled += 1
            continue
        if not decision.should_cancel:
            held += 1
    result: dict[str, object] = {
        "parent_closed_cancelled": cancelled,
        "parent_recovery_held": held,
        "source_workers_completed": completed,
        "source_workers_completion_pending": completion_pending,
        "canonical_row_load_errors": canonical_count,
    }
    if deferred:
        result["pending_deferred"] = deferred
    return result


# LLM: 父级清理不是新取消指令；只有未结束 child 可进入取消工具，不能把 FAILED 等终态改成 CANCELLED。
# 函数用途: 关闭失去父级执行权的活跃孩子，保留已经结束任务的结果、失败原因和原有用户控制记录。
def _cancel_closed_parent_task(agent: Any, task: Any, decision: Any) -> bool:
    if not decision.should_cancel or task_status_in(
        getattr(task, "status", ""),
        SUBAGENT_ENDED_STATUSES,
    ):
        return False
    if decision.reason == "parent_link_closed":
        _close_inactive_parent_audit_watches(agent, task, decision)
    from ....subagents.cancellation import CancelSubagentTaskRequest, cancel_subagent_task

    cancel_subagent_task(
        agent,
        CancelSubagentTaskRequest(
            task,
            f"conversation_lifecycle:{decision.reason}",
            source="parent_lifecycle_reconciler",
        ),
    )
    return True


def _close_inactive_parent_audit_watches(agent: Any, task: Any, decision: Any) -> None:
    from ....common.audit_activation import structured_audit_source_worker_attributes

    if not structured_audit_source_worker_attributes(getattr(task, "attributes", {}) or {}):
        return
    try:
        from ....conversation.named_work import close_named_audit_watches

        close_named_audit_watches(
            agent,
            decision.parent_task_id,
            reason="audit_parent_inactive",
        )
    except Exception:
        _LOGGER.warning(
            "failed to close Audit watches for inactive parent (task_id=%s)",
            decision.parent_task_id,
            exc_info=True,
        )


def complete_settled_source_worker(agent: Any, task: Any) -> str:
    """Project a naturally settled source ledger to its truthful terminal state.

    A fresh RUNNING attempt is allowed to finish through the ordinary runner
    result path, which already uses the same ledger authority.  This avoids a
    supervisor/result write race.  A stale RUNNING attempt is reclaimed by the
    liveness pass below; a later supervision tick completes the resulting
    non-running task.
    """


    from ....common.audit_activation import (
        AUDIT_SOURCE_OWNER_HOME_ATTR,
        AUDIT_SOURCE_WATCH_ID_ATTR,
        structured_audit_source_worker_attributes,
    )
    from ....ingestion.source_worker import (
        clear_source_worker_lease,
        source_worker_lifecycle_state,
    )
    from ....subagents.model_capabilities import capability_request_counts_as_open
    from ....subagents.process_control import reclaim_background_start

    manager = getattr(agent, "subagents", None)
    if manager is None:
        return "held"
    run_id = str(getattr(task, "id", "") or "").strip()
    try:
        current = manager.load(run_id)
    except Exception:
        return "held"
    attrs = dict(getattr(current, "attributes", {}) or {})
    if (
        not structured_audit_source_worker_attributes(attrs)
        or source_worker_lifecycle_state(current) != "complete"
    ):
        return "held"
    status = str(getattr(current, "status", "") or "").strip().upper()
    if status == "RUNNING":
        from ....subagents.runner_session_liveness import runner_session_of

        session_status = str(runner_session_of(current).get("status") or "").strip().lower()
        if session_status not in {"completed", "failed"}:
            # The runner-result path will mark this same task DONE/VERIFIED. If
            # it has actually hung, the liveness reconciler fences/requeues it.
            return "pending"
        # The runner-result path will mark this same task DONE/VERIFIED.  If it
        # has already ended without projecting the terminal task, it is now
        # safe for supervision to finish the ledger-derived state below.
    if (
        status == "DONE"
        and str(getattr(current, "verification_status", "") or "").strip().upper() == "VERIFIED"
    ):
        _sync_completed_source_worker_link(agent, run_id, expected_status="")
        return "completed"
    cancel_facts = attrs.get("cancel_subagents")
    cancel_facts = cancel_facts if isinstance(cancel_facts, dict) else {}
    legacy_false_cancel = (
        status == "CANCELLED"
        and str(cancel_facts.get("reason") or "")
        == "conversation_lifecycle:audit_source_watch_complete"
    )
    if status in SUBAGENT_RECOVERY_CLOSED_STATUSES and not legacy_false_cancel:
        return "held"

    now = time.time()
    active_attempt = str(getattr(current, "runner_active_attempt_id", "") or "").strip()
    if active_attempt:
        abandoned = list(getattr(current, "runner_abandoned_attempt_ids", None) or [])
        if active_attempt not in abandoned:
            abandoned.append(active_attempt)
        current.runner_abandoned_attempt_ids = abandoned
        current.runner_active_attempt_id = ""
    for request in getattr(current, "capability_requests", []) or []:
        if capability_request_counts_as_open(getattr(request, "status", "OPEN")):
            request.status = "CLOSED"
    if legacy_false_cancel:
        attrs.pop("cancel_subagents", None)
    attrs["audit_source_terminal"] = {
        "schema_version": "audit-source-terminal.v1",
        "reason": "watch_window_settled",
        "previous_status": status,
        "completed_at": now,
    }
    current.attributes = attrs
    current.status = "DONE"
    current.verification_status = "VERIFIED"
    current.failure_type = ""
    current.blockers = []
    current.progress = 1.0
    current.ended_at = now
    current.updated_at = now
    current.heartbeat_at = now
    reclaim_background_start(current)
    clear_source_worker_lease(
        Path(str(attrs.get(AUDIT_SOURCE_OWNER_HOME_ATTR) or "")),
        str(attrs.get(AUDIT_SOURCE_WATCH_ID_ATTR) or ""),
    )
    # 仅旧版由 watch-complete 控制事件误写成 CANCELLED 的来源 worker 可以跨过
    # 终态单调保护；人工/管理员取消在上面的 closed-status 分支已经保持关闭。
    manager.save(current, allow_terminal_reactivation=legacy_false_cancel)
    _sync_completed_source_worker_link(
        agent,
        run_id,
        expected_status="cancelled" if legacy_false_cancel else "active",
    )
    manager.actions._append_task_work_log(
        current,
        "supervision: source worker DONE/VERIFIED reason=watch_window_settled",
    )
    return "completed"


def _sync_completed_source_worker_link(
    agent: Any,
    run_id: str,
    *,
    expected_status: str,
) -> None:
    store = getattr(agent, "conversation_store", None)
    update = getattr(getattr(store, 'tasks', None), 'update_status', None)
    if not callable(update):
        return
    request = {"task_id": run_id, "status": "completed"}
    if expected_status:
        request["expected_status"] = expected_status
    try:
        update(request)
    except Exception:
        _LOGGER.debug(
            "source worker conversation completion sync failed (run_id=%s)",
            run_id,
            exc_info=True,
        )


def _signal_run_id(signal: Any) -> str:
    metadata = getattr(signal, "metadata", None) or {}
    if not isinstance(metadata, dict):
        metadata = {}
    candidates = (
        metadata.get("run_id"),
        metadata.get("task_id"),
        getattr(signal, "source_agent_id", ""),
    )
    return next((text for value in candidates if (text := str(value or "").strip())), "")


__all__ = [
    "CAPABILITY_SWEEP_REASONS",
    "auto_capability_sweep",
    "auto_start_orphan_run",
    "auto_start_stalled_orphans",
    "complete_settled_source_worker",
    "supervise_stalled_orphans",
    "supervision_pending_deferral_snapshot",
    "sweep_applies_to_reason",
]
