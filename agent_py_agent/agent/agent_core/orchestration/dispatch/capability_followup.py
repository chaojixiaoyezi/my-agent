
from __future__ import annotations

import logging
from typing import Any

from ....memory_archive import agent_run_workspace as _run_ws
from ....runtime_errors import runtime_error_report
from .runner_batches import run_dispatch_runner_stage
from .service import make_capability_route_records


def run_post_runner_capability_followup(agent: Any, state: tuple[Any, Any, list]) -> list:
    ctx, params, existing_records = state
    records = list(existing_records)
    if not _should_follow_up(ctx):
        return records
    route_records = make_capability_route_records(
        agent,
        ctx,
        mutate_state=True,
    )
    records.extend(route_records)
    if not _created_grant(route_records):
        return records
    _raise_grant_wake_signals(agent, route_records)
    ctx.runner_instruction = _with_capability_followup_instruction(agent, ctx, records)
    return run_dispatch_runner_stage(agent, ctx=ctx, params=params, records=records)


def _should_follow_up(ctx: Any) -> bool:
    router = getattr(ctx, "router", None)
    plan = getattr(ctx, "execution_plan", None)
    return bool(
        getattr(plan, "mutate_state", False)
        and getattr(plan, "start_runners", False)
        and hasattr(router, "search")
    )


def _created_grant(records: list) -> bool:
    return any(
        str(getattr(item, "step", "")) == "capability_route"
        and str(getattr(item, "action", "")) == "granted"
        for item in records
    )


def _with_capability_followup_instruction(agent: Any, ctx: Any, records: list) -> str:
    addition = _capability_followup_instruction(agent, records)
    existing = str(getattr(ctx, "runner_instruction", "") or "").strip()
    return "\n\n".join(item for item in [existing, addition] if item)


def _capability_followup_instruction(agent: Any, records: list) -> str:
    run_ids = _granted_run_ids(records)
    snippets = _granted_task_snippets(agent, run_ids)
    lines = [
        "父级已处理上一轮 capability_request；本轮是同一个 run 的授权后续跑。",
        "不要从头重做任务；先看当前 task 的 blockers、next_actions、artifact_refs 和已有文件，再继续完成缺失部分。",
        "如果获批了 write_file/apply_patch，优先补齐或修复目标产物；完成后用普通最终回复汇报真实结果。",
    ]
    if snippets:
        lines.extend(["", "授权后续跑上下文：", *snippets])
    return "\n".join(lines)


def _granted_run_ids(records: list) -> list[str]:
    run_ids: list[str] = []
    for item in records:
        if str(getattr(item, "step", "")) != "capability_route":
            continue
        if str(getattr(item, "action", "")) != "granted":
            continue
        run_id = str(getattr(item, "run_id", "") or "").strip()
        if run_id and run_id not in run_ids:
            run_ids.append(run_id)
    return run_ids


def _granted_task_snippets(agent: Any, run_ids: list[str]) -> list[str]:
    snippets: list[str] = []
    owner_home = _run_ws.field_path_text(agent.subagents, "owner_scope_root", "owner_home_dir")
    for run_id in run_ids[:5]:
        try:
            task = agent.subagents.load(run_id)
        except Exception as exc:
            snippets.append(_task_load_error_snippet(run_id, exc))
            continue
        tools = sorted({tool for grant in getattr(task, "capability_grants", []) for tool in getattr(grant, "tools", [])})
        blockers = [str(item) for item in (getattr(task, "blockers", []) or []) if str(item).strip()]
        next_actions = _task_next_actions(task, owner_home)
        paths = [str(item) for item in (getattr(task, "artifact_refs", []) or []) if str(item).strip()]
        snippets.append(
            f"- run_id={run_id}; granted_tools={','.join(tools[:8]) or 'none'}; "
            f"blockers={'; '.join(blockers[:2]) or 'none'}; "
            f"next_actions={'; '.join(next_actions[:2]) or 'none'}; "
            f"artifact_refs={'; '.join(paths[:3]) or 'none'}"
        )
    return snippets


def _raise_grant_wake_signals(agent: Any, records: list) -> None:
    store = getattr(agent, "conversation_store", None)
    if store is None:
        return
    for run_id in _granted_run_ids(records):
        _raise_grant_wake_signal_for_run(agent, store, run_id)


def _raise_grant_wake_signal_for_run(agent: Any, store: Any, run_id: str) -> None:
    try:
        task = agent.subagents.load(run_id)
        thread = store.tasks.thread_for(run_id)
        if thread is None:
            return
        observation = store.observations.append(_grant_wake_observation(thread, task, run_id))
        signal = store.wakes.raise_signal(_grant_wake_signal_request(thread, task, run_id, observation))
        _record_grant_wake(agent, task, signal.wake_signal_id)
    except Exception as exc:
        _record_grant_wake_error(agent, run_id, exc)


def _grant_wake_observation(thread: Any, task: Any, run_id: str) -> dict[str, object]:
    return {
        "thread_id": thread.thread_id,
        "event_type": "subagent_capability_granted",
        "summary": f"子代理 {run_id} 的 capability_request 已授权，继续同一任务后续执行。",
        "urgency": "normal",
        "source_agent_id": run_id,
        "parent_agent_id": str(getattr(task, "parent_id", "") or ""),
        "root_task_id": str(getattr(task, "root_id", "") or run_id),
        "requires_main_agent": True,
        "metadata": {"run_id": run_id, "grant_wake": True},
    }


def _grant_wake_signal_request(thread: Any, task: Any, run_id: str, observation: Any) -> dict[str, object]:
    return {
        "thread_id": thread.thread_id,
        "observation": observation,
        "urgency": "normal",
        "reason": "subagent_capability_granted",
        "source_agent_id": run_id,
        "parent_agent_id": str(getattr(task, "parent_id", "") or ""),
        "root_task_id": str(getattr(task, "root_id", "") or run_id),
        "dedupe_key": f"capability-granted:{run_id}",
        "metadata": {"run_id": run_id, "grant_wake": True},
    }


def _record_grant_wake(agent: Any, task: Any, wake_signal_id: str) -> None:
    attrs = dict(getattr(task, "attributes", {}) or {})
    attrs["capability_grant_wake"] = {
        "schema_version": "capability_grant_wake.v1",
        "wake_signal_id": wake_signal_id,
        "status": "raised",
    }
    task.attributes = attrs
    agent.subagents.save(task)


def _record_grant_wake_error(agent: Any, run_id: str, exc: BaseException) -> None:
    # grant-wake 已失败,这里尽力把错误注记落到子代理 task;原始 grant-wake 错误先记日志,
    # 否则它"无处查"(即便后续 load/save 也失败也不至于彻底无声)。
    logging.getLogger(__name__).warning(
        "capability grant-wake failed (run_id=%s): %s", run_id, exc, exc_info=True
    )
    try:
        task = agent.subagents.load(run_id)
    except Exception:
        logging.getLogger(__name__).warning(
            "capability grant-wake-error annotate skipped: load failed (run_id=%s)",
            run_id,
            exc_info=True,
        )
        return
    attrs = dict(getattr(task, "attributes", {}) or {})
    attrs["capability_grant_wake_error"] = runtime_error_report(exc, context="dispatch_capability_followup.grant_wake")
    task.attributes = attrs
    try:
        agent.subagents.save(task)
    except Exception:
        logging.getLogger(__name__).warning(
            "capability grant-wake-error attribute save failed (run_id=%s)",
            run_id,
            exc_info=True,
        )
        return


def _task_next_actions(task: Any, owner_home: str = "") -> list[str]:
    import json

    path = str(getattr(task, "next_actions_json", "") or "").strip()
    if not path:
        return []
    try:
        raw = _run_ws.read_agent_run_bytes_nofollow(path, task_root=_run_ws.field_path_text(task, "task_workspace_dir"), owner_home=owner_home)
        if raw is None:
            raise FileNotFoundError(f"未找到后续动作文件: {path}")
        payload = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError) as exc:
        report = runtime_error_report(exc, context="dispatch_capability_followup.next_actions.load")
        return [
            "next_actions_load_error="
            f"{report.get('category', 'unknown')}; "
            f"context={report.get('context', '')}; "
            f"message={report.get('message', '')}"
        ]
    values = payload.get("next_actions", []) if isinstance(payload, dict) else []
    return [str(item) for item in values if str(item or "").strip()]


def _task_load_error_snippet(run_id: str, exc: BaseException) -> str:
    report = runtime_error_report(exc, context="dispatch_capability_followup.subagents.load")
    return (
        f"- run_id={run_id}; load_error={report.get('category', 'unknown')}; "
        f"context={report.get('context', '')}; message={report.get('message', '')}"
    )
