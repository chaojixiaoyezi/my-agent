from __future__ import annotations

"""Structured lifecycle authority for one named durable conversation work item."""

import json
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from ..common.cancellation import conversation_request_attempt_interrupt_name
from ..concurrency.interrupt import interrupt_by_name
from ..tooling.models import (
    BaseTool,
    EffectResolverPolicy,
    IdempotencyPolicy,
    ResourceScopePolicy,
    ToolHandlerOutcome,
    ToolModelHints,
    ToolModelSpec,
    ToolRuntimePolicy,
)
from .claim_execution_binding import current_claim_execution
from .control_commands import conversation_request_interrupt_name
from .models import THREAD_TASK_LINK_INACTIVE_STATUSES
from .run_claim import conversation_claim_interrupt_name, detached_task_claim_scope_id


@dataclass(frozen=True)
class NamedWorkStopResult:
    ok: bool
    kind: str
    name: str
    task_id: str = ""
    error_code: str = ""


class StopNamedWorkTool(BaseTool):
    """Let the main agent honor an ordinary-language request to stop one named item."""

    model_spec = ToolModelSpec(
        name="stop_named_work",
        description=(
            "Stop or cancel one exact user-named persistent Audit or Goal in the current conversation. "
            "Use it when the user explicitly names the work to stop; it does not stop the foreground reply."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["audit", "goal"], "description": "Optional persistent work kind."},
                "name": {"type": "string", "minLength": 1, "maxLength": 64, "description": "Exact user-visible work name."},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
        hints=ToolModelHints(
            category="conversation",
            use_cases=(
                "The user explicitly asks to stop or cancel an exact named Audit or Goal",
                "用户说停止某个已命名的长期审计或目标",
            ),
            avoid_when=(
                "The user asks to stop only the current reply",
                "The user did not identify an exact persistent work name",
            ),
            keywords=("stop named audit", "stop named goal", "cancel persistent work", "停止命名审计", "取消命名目标"),
            default_deferred=True,
            deferred_summary="停止或取消当前会话里点名的一个持续目标或审计",
        ),
    )
    runtime_policy = ToolRuntimePolicy(
        effect_resolver=EffectResolverPolicy("dangerous"),
        idempotency_policy=IdempotencyPolicy("operation"),
        resource_scopes=ResourceScopePolicy(parameter_names=("kind", "name"),
            parameter_kinds={"kind": "logical", "name": "logical"}),
    )

    def __init__(self, agent: object):
        self.agent = agent

    def execute(self, params: dict[str, Any]) -> ToolHandlerOutcome:
        run_params = getattr(self.agent, "_current_run_params", None)
        attrs = getattr(run_params, "task_attributes", None)
        thread_id = (
            str(attrs.get("conversation_thread_id") or "").strip()
            if isinstance(attrs, dict)
            else ""
        )
        kind = str(params.get("kind") or "").strip().lower()
        name = str(params.get("name") or "").strip()
        if not thread_id:
            return _tool_result(
                False,
                kind=kind,
                name=name,
                error_code="CONVERSATION_CONTEXT_REQUIRED",
            )
        # 本轮自己的可中断名：在目标自己的后台轮内停止它时，正在生成的这条回复不能被自身打断。
        current_request = str(getattr(run_params, "request_id", "") or "").strip()
        request_spare = (
            conversation_request_interrupt_name(current_request) if current_request else ""
        )
        stopped = stop_named_conversation_work(
            self.agent,
            thread_id=thread_id,
            kind=kind,
            name=name,
            spare_interrupt_name=request_spare,
            spare_interrupt_names=_current_turn_interrupt_names(self.agent, thread_id),
        )
        return _tool_result(
            stopped.ok,
            kind=stopped.kind,
            name=stopped.name,
            error_code=stopped.error_code,
        )


def stop_named_conversation_work(
    agent: object,
    *,
    thread_id: str,
    kind: str,
    name: str,
    spare_interrupt_name: str = "",
    spare_interrupt_names: Iterable[str] = (),
) -> NamedWorkStopResult:
    """Stop one owner/thread-scoped work item selected by exact structured fields."""
    selected_kind = str(kind or "").strip().lower()
    selected_name = str(name or "").strip()
    if selected_kind not in {"", "audit", "goal"} or not selected_name:
        return NamedWorkStopResult(
            False,
            selected_kind,
            selected_name,
            error_code="TOOL_INVALID_ARGUMENTS",
        )
    store = getattr(agent, "conversation_store", None)
    if store is None:
        return NamedWorkStopResult(
            False,
            selected_kind,
            selected_name,
            error_code="CONVERSATION_TASK_STATE_UNAVAILABLE",
        )
    try:
        if not selected_kind:
            selected_kind, error_code = _resolve_named_work_kind(
                store,
                thread_id,
                selected_name,
            )
            if not selected_kind:
                return NamedWorkStopResult(
                    False,
                    "",
                    selected_name,
                    error_code=error_code,
                )
        if selected_kind == "goal":
            task_id, error_code = _remove_named_goal(store, thread_id, selected_name)
        else:
            task_id, error_code = _select_named_audit(store, thread_id, selected_name)
        if not task_id:
            return NamedWorkStopResult(
                False,
                selected_kind,
                selected_name,
                error_code=error_code,
            )
        # LLM: Named-work closure and Audit source-open commit share the exact
        # task transition guard.  Whichever transition wins first leaves one
        # durable authority for the loser to observe; a late source cannot
        # escape the watch-close snapshot after its parent was cancelled.
        # 函数用途: 串行化命名任务终止与来源正式启用，堵住 clear 同时 open 的漏网子代理。
        with store.tasks.transition_guard(task_id):
            _cancel_task_projection(store, task_id)
            _disable_task_policies(store, task_id)
            stop_named_work_runtime(
                agent,
                task_id=task_id,
                kind=selected_kind,
                spare_interrupt_name=spare_interrupt_name,
                spare_interrupt_names=spare_interrupt_names,
            )
        return NamedWorkStopResult(True, selected_kind, selected_name, task_id=task_id)
    except Exception:
        return NamedWorkStopResult(
            False,
            selected_kind,
            selected_name,
            error_code="CONVERSATION_TASK_STATE_UNAVAILABLE",
        )


def _resolve_named_work_kind(
    store: object,
    thread_id: str,
    name: str,
) -> tuple[str, str]:
    goals = store.goals.list(thread_id)
    goal_matches = [
        goal
        for goal in goals
        if str(getattr(goal, "name", "") or "").casefold() == name.casefold()
        and str(getattr(goal, "status", "") or "") != "complete"
    ]
    links, errors = store.tasks.active_report(thread_id)
    if errors:
        return "", "CONVERSATION_TASK_STATE_UNAVAILABLE"
    audit_matches = [
        link
        for link in links
        if str(getattr(link, "work_kind", "") or "") == "audit"
        and str(getattr(link, "work_name", "") or "") == name
        and str(getattr(link, "status", "") or "").strip().lower()
        not in THREAD_TASK_LINK_INACTIVE_STATUSES
    ]
    matches = [
        *(["goal"] if len(goal_matches) == 1 else []),
        *(["audit"] if len(audit_matches) == 1 else []),
    ]
    if len(goal_matches) > 1 or len(audit_matches) > 1 or len(matches) > 1:
        return "", "NAMED_WORK_CONFLICT"
    return (matches[0], "") if matches else ("", "NAMED_WORK_NOT_FOUND")


def _remove_named_goal(store: object, thread_id: str, name: str) -> tuple[str, str]:
    with store.goals.transition_guard(thread_id):
        goals = store.goals.list(thread_id)
        matching = [
            goal
            for goal in goals
            if str(getattr(goal, "name", "") or "").casefold() == name.casefold()
            and str(getattr(goal, "status", "") or "") != "complete"
        ]
        if len(matching) > 1:
            return "", "NAMED_WORK_CONFLICT"
        if not matching:
            return "", "NAMED_WORK_NOT_FOUND"
        goal = matching[0]
        deleted = store.goals.delete(thread_id, expected_goal_id=goal.goal_id)
        return (
            (str(getattr(deleted, "task_id", "") or ""), "")
            if deleted is not None
            else ("", "NAMED_WORK_CONFLICT")
        )


def _select_named_audit(store: object, thread_id: str, name: str) -> tuple[str, str]:
    links, errors = store.tasks.active_report(thread_id)
    if errors:
        return "", "CONVERSATION_TASK_STATE_UNAVAILABLE"
    matching = [
        link
        for link in links
        if str(getattr(link, "work_kind", "") or "") == "audit"
        and str(getattr(link, "work_name", "") or "") == name
        and str(getattr(link, "status", "") or "").strip().lower()
        not in THREAD_TASK_LINK_INACTIVE_STATUSES
    ]
    if len(matching) > 1:
        return "", "NAMED_WORK_CONFLICT"
    return (
        (str(getattr(matching[0], "task_id", "") or ""), "")
        if matching
        else ("", "NAMED_WORK_NOT_FOUND")
    )


def _cancel_task_projection(store: object, task_id: str) -> None:
    store.tasks.update_status({"task_id": task_id, "status": "cancelled"})


def _disable_task_policies(store: object, task_id: str) -> None:
    for policy in store.progress.list(enabled_only=True):
        if str(getattr(policy, "task_id", "") or "") == task_id:
            store.progress.disable(policy.policy_id)


def _interrupt_registry(agent: object, task_id: str) -> None:
    try:
        registry = agent.local_store.task_registry
        current = registry.lookup_task(task_id)
        status = str((current or {}).get("status") or "").strip()
        if status:
            registry.update_task_status(task_id, "cancelled", expected_status=status)
    except Exception:
        return


def _cancel_named_work_subagents_async(
    agent: object,
    task_id: str,
    *,
    kind: str,
) -> None:
    def cancel() -> None:
        try:
            run_ids = agent.subagent_run_ids_for_request(task_id)
        except Exception:
            return
        from ..subagents.cancellation import (
            CancelSubagentTaskRequest,
            cancel_subagent_task,
        )
        from ..subagents.models import SUBAGENT_ENDED_STATUSES, task_status_in

        for run_id in run_ids:
            try:
                task = agent.subagents.load(run_id)
            except Exception:
                continue
            is_audit_source = _is_audit_source_worker(task)
            if kind == "audit":
                if not _audit_worker_can_stop_after_clear(
                    agent,
                    task,
                    task_id=task_id,
                ):
                    continue
            # A source runner can finish after the watch is durably closed but
            # before this asynchronous tree walk reaches it.  BLOCKED/DONE is
            # therefore not an escape hatch from exact named Audit clear:
            # typed source workers whose exact watch is closed are projected
            # to CANCELLED even if their final model turn arrived late.
            if task_status_in(getattr(task, "status", ""), SUBAGENT_ENDED_STATUSES):
                if kind != "audit" or not is_audit_source:
                    continue
                if str(getattr(task, "status", "") or "").upper() == "CANCELLED":
                    continue
            try:
                cancel_subagent_task(
                    agent,
                    CancelSubagentTaskRequest(
                        task=task,
                        reason=f"named_{kind}_clear",
                        source="named_work_lifecycle",
                    ),
                )
            except Exception:
                continue

    threading.Thread(
        target=cancel,
        name=f"clear-named-work-{task_id}",
        daemon=True,
    ).start()


def _is_audit_source_worker(task: object) -> bool:
    from ..common.audit_activation import (
        structured_audit_source_worker_attributes,
    )

    return structured_audit_source_worker_attributes(
        getattr(task, "attributes", {}) or {}
    )


def _audit_worker_can_stop_after_clear(
    agent: object,
    task: object,
    *,
    task_id: str,
) -> bool:
    """Fail closed only for typed source workers whose exact watch is not closed."""
    from ..common.audit_activation import (
        AUDIT_SOURCE_WATCH_ID_ATTR,
        structured_audit_source_worker_attributes,
    )

    attrs = getattr(task, "attributes", {}) or {}
    if not structured_audit_source_worker_attributes(attrs):
        return True
    owner_home = str(
        getattr(getattr(agent, "home_paths", None), "owner_home_dir", "")
        or ""
    ).strip()
    watch_id = str(attrs.get(AUDIT_SOURCE_WATCH_ID_ATTR) or "").strip()
    if not owner_home or not watch_id:
        return False
    from pathlib import Path

    from ..ingestion.watch_state import load_state

    state = load_state(Path(owner_home), watch_id)
    return bool(
        state is not None
        and state.closed
        and state.audit_guarantee
        and state.audit_root_task_id == task_id
    )


def _append_interrupt_target(targets: list[str], seen: set[str], raw_name: object) -> None:
    name = str(raw_name or "").strip()
    if name and name not in seen:
        seen.add(name)
        targets.append(name)


def _read_claim_snapshot(claims: object, thread_id: str, claim_scope_id: str) -> dict[str, Any] | None:
    try:
        if callable(getattr(claims, "load_report", None)):
            claim, load_error = claims.load_report(thread_id, claim_scope_id=claim_scope_id)
            if load_error is not None:
                return None
        elif callable(getattr(claims, "load", None)):
            claim = claims.load(thread_id, claim_scope_id=claim_scope_id)
        else:
            return None
    except Exception:
        return None
    if not isinstance(claim, dict) or claim.get("load_error"):
        return None
    return claim


def _row_field(row: object, key: str) -> str:
    if row is None:
        return ""
    if isinstance(row, Mapping):
        return str(row.get(key) or "").strip()
    keys_fn = getattr(row, "keys", None)
    if callable(keys_fn):
        try:
            keys = set(keys_fn())
        except Exception:
            return ""
        if key not in keys:
            return ""
        try:
            return str(row[key] or "").strip()
        except Exception:
            return ""
    return ""


def _resolve_main_agent_attempt(
    agent: object,
    task_id: str,
    *,
    thread_id: str = "",
) -> tuple[str, str]:
    """读取主链运行行与当前代次状态；兼容真实 sqlite3.Row（无 task_id/thread_id 列）及映射替身。"""
    runtime_db = getattr(getattr(agent, "subagents", None), "runtime_db", None)
    if runtime_db is None or not callable(getattr(runtime_db, "main_agent_run_for_task", None)):
        return "", ""
    try:
        row = runtime_db.main_agent_run_for_task(task_id)
    except Exception:
        return "", ""
    if row is None:
        return "", ""
    row_task = _row_field(row, "task_id")
    if row_task and row_task != task_id:
        return "", ""
    row_thread = _row_field(row, "thread_id")
    if thread_id and row_thread and row_thread != thread_id:
        return "", ""
    attempt_id = _row_field(row, "current_attempt_id")
    if not attempt_id:
        return "", ""
    attempt_status = ""
    if callable(getattr(runtime_db, "get_attempt", None)):
        try:
            attempt = runtime_db.get_attempt(attempt_id)
        except Exception:
            attempt = None
        attempt_status = _row_field(attempt, "status").lower()
    return attempt_id, attempt_status


def _current_turn_interrupt_names(agent: object, thread_id: str) -> tuple[str, ...]:
    """收集当前执行回合自持的中断注册名，防止目标在自身后台轮调用 stop_named_work 时误伤自己。"""
    targets: list[str] = []
    seen: set[str] = set()
    run_params = getattr(agent, "_current_run_params", None)
    attrs = getattr(run_params, "task_attributes", None)
    current_request = str(getattr(run_params, "request_id", "") or "").strip()
    if current_request:
        _append_interrupt_target(targets, seen, conversation_request_interrupt_name(current_request))
    current_task = str(
        getattr(run_params, "task_id", "")
        or (attrs.get("conversation_task_id") if isinstance(attrs, dict) else "")
        or ""
    ).strip()
    current_attempt = str(getattr(run_params, "attempt_id", "") or "").strip()
    if current_task and current_attempt:
        _append_interrupt_target(
            targets, seen, conversation_request_attempt_interrupt_name(current_task, current_attempt),
        )
    claim_binding = current_claim_execution()
    if claim_binding is None:
        return tuple(targets)
    binding_thread = str(getattr(claim_binding, "thread_id", "") or "").strip()
    claim_id = str(getattr(claim_binding, "claim_id", "") or "").strip()
    if binding_thread and thread_id and binding_thread != thread_id:
        return tuple(targets)
    if claim_id:
        _append_interrupt_target(targets, seen, conversation_claim_interrupt_name(claim_id))
    claims = getattr(claim_binding, "claims", None)
    claim_record = (
        _read_claim_snapshot(
            claims,
            binding_thread or thread_id,
            str(getattr(claim_binding, "claim_scope_id", "") or "").strip(),
        )
        if claims is not None and (binding_thread or thread_id)
        else None
    )
    claim_task = current_task
    if isinstance(claim_record, dict) and str(claim_record.get("claim_id") or "").strip() == claim_id:
        claim_task = str(claim_record.get("task_id") or "").strip() or claim_task
        if claim_task:
            _append_interrupt_target(
                targets,
                seen,
                conversation_request_attempt_interrupt_name(claim_task, claim_record.get("attempt_id")),
            )
        authority = claim_record.get("runtime_authority")
        if isinstance(authority, dict):
            auth_task = str(authority.get("task_id") or "").strip() or claim_task
            if auth_task:
                _append_interrupt_target(
                    targets,
                    seen,
                    conversation_request_attempt_interrupt_name(auth_task, authority.get("attempt_id")),
                )
    if claim_task:
        _append_interrupt_target(targets, seen, conversation_request_interrupt_name(claim_task))
        attempt_id, _attempt_status = _resolve_main_agent_attempt(
            agent,
            claim_task,
            thread_id=binding_thread or thread_id,
        )
        if attempt_id:
            _append_interrupt_target(
                targets,
                seen,
                conversation_request_attempt_interrupt_name(claim_task, attempt_id),
            )
    return tuple(targets)


# 函数用途: 解析当前任务在 scope_isolated_bg 模式下真实登记的活 claim 与活跃 attempt 中断名，严格隔离跨线程和已结束代次。
def active_task_runtime_interrupt_names(
    agent: object,
    task_id: str,
    *,
    thread_id: str = "",
) -> tuple[str, ...]:
    selected_task = str(task_id or "").strip()
    selected_thread = str(thread_id or "").strip()
    if not selected_task:
        return ()
    targets: list[str] = []
    seen: set[str] = set()
    store = getattr(agent, "conversation_store", None)
    tasks = getattr(store, "tasks", None) if store is not None else None
    if tasks is not None and callable(getattr(tasks, "load", None)):
        try:
            link = tasks.load(selected_task)
        except Exception:
            link = None
        if link is not None:
            link_thread = str(getattr(link, "thread_id", "") or "").strip()
            if selected_thread and link_thread and link_thread != selected_thread:
                return ()
            if not selected_thread:
                selected_thread = link_thread
    running_claim_without_authority = False
    claims = getattr(store, "claims", None) if store is not None else None
    if selected_thread and claims is not None:
        detached_scope = detached_task_claim_scope_id(selected_thread, selected_task)
        candidate_scopes = ("", detached_scope) if detached_scope else ("",)
        for scope_id in candidate_scopes:
            claim = _read_claim_snapshot(claims, selected_thread, scope_id)
            if not isinstance(claim, dict):
                continue
            if str(claim.get("status") or "").strip().lower() != "running":
                continue
            claim_thread = str(claim.get("thread_id") or "").strip()
            if claim_thread and claim_thread != selected_thread:
                continue
            claim_task = str(claim.get("task_id") or "").strip()
            authority = claim.get("runtime_authority")
            auth_task = str(authority.get("task_id") or "").strip() if isinstance(authority, dict) else ""
            if claim_task:
                if claim_task != selected_task or (auth_task and auth_task != selected_task):
                    continue
            elif auth_task != selected_task:
                continue
            if claim_id := str(claim.get("claim_id") or "").strip():
                _append_interrupt_target(targets, seen, conversation_claim_interrupt_name(claim_id))
            if isinstance(authority, dict) and auth_task in {"", selected_task}:
                _append_interrupt_target(
                    targets,
                    seen,
                    conversation_request_attempt_interrupt_name(selected_task, authority.get("attempt_id")),
                )
            else:
                running_claim_without_authority = True
            _append_interrupt_target(
                targets,
                seen,
                conversation_request_attempt_interrupt_name(selected_task, claim.get("attempt_id")),
            )
    attempt_id, attempt_status = _resolve_main_agent_attempt(
        agent,
        selected_task,
        thread_id=selected_thread,
    )
    if attempt_id and (attempt_status in {"pending", "running"} or running_claim_without_authority):
        _append_interrupt_target(
            targets,
            seen,
            conversation_request_attempt_interrupt_name(selected_task, attempt_id),
        )
    return tuple(targets)


# LLM: This is the single runtime-stop path for one already-resolved durable
# work id. Audit watches are closed before descendant discovery, preventing a
# concurrent source-worker ensure from escaping the cancellation snapshot.
# 函数用途: 在任务名称已经解析成稳定 task_id 后，按类型停止它的运行现场；Audit 会先关来源再取消整棵子代理树。
def stop_named_work_runtime(
    agent: object,
    *,
    task_id: str,
    kind: str,
    spare_interrupt_name: str = "",
    spare_interrupt_names: Iterable[str] = (),
) -> tuple[str, ...]:
    selected_task = str(task_id or "").strip()
    selected_kind = str(kind or "").strip().lower()
    if not selected_task or selected_kind not in {"audit", "goal"}:
        return ()
    spared = {
        clean
        for raw in (spare_interrupt_name, *spare_interrupt_names)
        if (clean := str(raw or "").strip())
    }
    targets = [
        conversation_request_interrupt_name(selected_task),
        *active_task_runtime_interrupt_names(agent, selected_task),
    ]
    seen: set[str] = set()
    # 工具在目标自己的回合内调用时跳过本轮自身（含 request/claim/attempt 隔离注册名）；/stop控制路径不传该名，照常中断。
    for target in targets:
        if not target or target in seen or target in spared:
            continue
        seen.add(target)
        interrupt_by_name(target)
    _interrupt_registry(agent, selected_task)
    closed_watches = (
        close_named_audit_watches(agent, selected_task)
        if selected_kind == "audit"
        else ()
    )
    _cancel_named_work_subagents_async(
        agent,
        selected_task,
        kind=selected_kind,
    )
    return closed_watches


# LLM: Audit watch selection is delegated to the ingestion ledger and uses only the exact typed root task id.
# 函数用途: 命名 Audit 被停止时关闭它自己的数据流；原始 spool/archive 保留，不影响同用户其他 Audit。
def close_named_audit_watches(
    agent: object,
    task_id: str,
    *,
    reason: str = "named_audit_clear",
) -> tuple[str, ...]:
    owner_home = str(
        getattr(getattr(agent, "home_paths", None), "owner_home_dir", "")
        or ""
    ).strip()
    if not owner_home or not str(task_id or "").strip():
        return ()
    from pathlib import Path

    from ..ingestion.watch_state import close_audit_watches_for_task

    return close_audit_watches_for_task(
        Path(owner_home),
        task_id,
        reason=reason,
    )


def _tool_result(
    ok: bool,
    *,
    kind: str,
    name: str,
    error_code: str = "",
) -> ToolHandlerOutcome:
    return ToolHandlerOutcome(
        "stop_named_work",
        ok,
        json.dumps(
            {
                "ok": ok,
                "kind": kind,
                "name": name,
                "error_code": error_code,
            },
            ensure_ascii=False,
        ),
        error_code=error_code,
    )


__all__ = [
    "NamedWorkStopResult",
    "StopNamedWorkTool",
    "active_task_runtime_interrupt_names",
    "close_named_audit_watches",
    "stop_named_work_runtime",
    "stop_named_conversation_work",
]
