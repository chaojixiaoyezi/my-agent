
from __future__ import annotations

import inspect


def exact_dispatch_tasks(manager, run_ids, *, allow_missing=False) -> list:
    """规范文件仍是权威；显式 include 的不存在项留给原诊断，不吞损坏和未知。"""
    from ....subagents.services.persistence.run_index import SubagentRunIndexUnavailable

    report = manager.list_runs_by_ids_report(run_ids)
    errors = [item for item in report.load_errors
              if not (allow_missing and item.get("error_type") == "FileNotFoundError")]
    if errors:
        error = SubagentRunIndexUnavailable("dispatch canonical candidates unavailable")
        error.load_errors = errors
        raise error
    return report.runs


def dispatch_scope_tasks(agent, ctx=None, *, limit: int = 0) -> list:
    """按原宿主 scope 先取索引 ID；无请求的显式历史入口保留原列表合同。"""
    from ....subagents.manager import SubAgentManager, creation_run_index, request_scope_runs
    from ....subagents.services.persistence.run_index import request_selection
    from ..create_policy import current_orchestration_requester_run_id
    from ..run_scope import remembered_orchestration_run_ids

    manager = agent.subagents
    if (not isinstance(manager, SubAgentManager)
            or getattr(manager.list_runs, "__func__", None) is not SubAgentManager.list_runs):
        return manager.list_runs()
    included = [str(item).strip() for item in (getattr(ctx, "include_run_ids", None) or []) if str(item).strip()]
    if included:
        return exact_dispatch_tasks(manager, included, allow_missing=True)
    parent, root = (str(getattr(ctx, key, "") or "").strip() for key in ("parent_run_id", "root_id"))
    key = root or parent or current_orchestration_requester_run_id(agent)
    if not key:
        remembered = remembered_orchestration_run_ids(agent)
        if not remembered:
            return manager.list_runs()
        tasks = exact_dispatch_tasks(manager, sorted(remembered))
        return request_scope_runs(manager, {task.root_id or task.id for task in tasks}, "", None)
    selection = ({key}, "", None) if root or parent else request_selection(agent, key)
    if limit <= 0:
        return request_scope_runs(manager, *selection)
    identity = manager.persistence._run_index_identity()
    index = creation_run_index(manager)
    ids = _limited_child_ids(index, key, limit, selection[2])
    manager.persistence._require_run_index_identity(identity)
    tasks = exact_dispatch_tasks(manager, ids)
    _verify_dispatch_scope(tasks, key, selection[2])
    return tasks


def _limited_child_ids(index, parent_id: str, limit: int, epoch) -> list[str]:
    """展示从原 parent 投影限量，未决义务优先；不读孙代理或其它请求正文。"""
    with index.connect() as db:
        db.execute("BEGIN")
        index._require_complete(db)
        return [row[0] for row in db.execute(
            "SELECT l.run_id FROM run_lookup l JOIN runs r ON r.run_id=l.run_id WHERE l.parent_id=? "
            "AND (? IS NULL OR r.audit_epoch=?) "
            "ORDER BY EXISTS (SELECT 1 FROM membership m WHERE m.scope_id='' AND m.kind='capability' "
            "AND m.run_id=l.run_id) DESC,l.cover_open DESC,r.updated DESC,l.run_id LIMIT ?",
            (parent_id, epoch, epoch, limit))]


def _verify_dispatch_scope(tasks, parent_id, epoch) -> None:
    from ....subagents.services.persistence.run_index import SubagentRunIndexUnavailable

    for task in tasks:
        attrs = task.attributes if isinstance(task.attributes, dict) else {}
        try:
            current_epoch = max(0, int(attrs.get("audit_run_epoch") or 0))
        except (ValueError, TypeError):
            current_epoch = None
        if task.parent_id != parent_id or epoch is not None and epoch != current_epoch:
            raise SubagentRunIndexUnavailable("dispatch index canonical relation changed")


def candidate_ids_kwargs(method, run_ids: list[str]) -> dict:
    """C-BOARD 并行集成期间只给支持该 keyword 的原方法传精确来源，执行错误不降级。"""
    parameters = inspect.signature(method).parameters.values()
    if any(item.name == "candidate_ids" or item.kind == inspect.Parameter.VAR_KEYWORD for item in parameters):
        return {"candidate_ids": run_ids}
    return {}
