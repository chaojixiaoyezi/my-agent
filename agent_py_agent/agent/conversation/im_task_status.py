# LLM: IM 执行策略的只读展示投影；身份、当日设置、SessionTask、准确输入 refs 和孩子终态均读取原事实源，不新增权限或状态账。
# 模块用途: 汇总当前聊天的委派设置、后台运行和待输入，供 Gateway 等控制页面共用。
from __future__ import annotations

from ..common.json_io import read_json_object_report
from .execution_threads import IM_TASK_EXECUTION_KEY
from .input_dependencies import InputDependencyAccess, input_dependency_access


# LLM: 准确根只取原目标线程的 root_task_id；输入 refs 是查找投影，状态仍读每条 canonical 行，坏账不补零。
# 函数用途: 判断一条已接单的后台任务是否待输入，只读该任务引用，不扫描 owner 输入历史。
def _waiting_input_runs(store, inputs, subagents, task):
    target, error = store.threads.load_report(task.target_thread_id)
    if error or target is None:
        raise ValueError('后台目标会话不可读')
    reference = target.metadata.get(IM_TASK_EXECUTION_KEY, {})
    if not isinstance(reference, dict):
        raise ValueError('后台根引用不可读')
    root_id = reference.get('root_task_id', '')
    if not root_id:
        return '', set()
    link, error = store.tasks.load_report(root_id)
    if error or link is None or link.thread_id != target.thread_id:
        raise ValueError('后台任务根不可读或归属冲突')
    waiting = set()
    for input_id in link.input_dependency_refs:
        report = read_json_object_report(inputs.path(input_id), context='im_status.input')
        row = report.payload
        if (report.load_error or not row or row.get('schema_version') != 'task_input.v1'
                or row.get('input_id') != input_id or row.get('scope', {}).get('root_task_id') != root_id
                or row.get('status') not in {'pending', 'ready', 'cancelled', 'expired', 'revoked', 'failed'}
                or not isinstance(row.get('armed'), bool)):
            raise ValueError('后台输入状态不可读或归属冲突')
        if row['status'] == 'pending' and row.get('armed'):
            scope = row['scope']
            origin, error = store.threads.load_report(scope['thread_id'])
            if error or origin is None:
                raise ValueError('输入原会话状态不可读')
            if scope['agent_kind'] == 'subagent':
                child = subagents.load(scope['run_id'])
                if child.root_id != root_id or child.agent_thread_id != scope['thread_id']:
                    raise ValueError('输入子代理归属冲突')
            elif scope['agent_kind'] != 'main' or scope['run_id'] != root_id:
                raise ValueError('输入执行身份不可读')
            if inputs.current(row):
                waiting.add(scope['run_id'])
    return root_id, waiting


# 总量上限同时约束规范文件点读，超额时返回不可用而非部分计数。
_BACKGROUND_CHILD_STATUS_MAX_ROW_COUNT = 256


# LLM: /status只读唯一route及原任务/input refs；无owner的旧只读线程不启用route，坏账仍显式不可用。
# 函数用途: 显示会话路由及后台任务运行与待输入，旧每日偏好不再改变新请求。
def im_task_status_facts(agent, thread, scope):
    from .channels import supports_transcript_delivery

    if scope is None or supports_transcript_delivery(scope.channel):
        return {}
    try:
        return _im_task_status_facts(
            agent.home_paths, agent.config, agent.conversation_store, agent.subagents,
            thread, scope, inputs=input_dependency_access(agent), owner_policy=lambda: agent.owner_policy,
        )
    except (AttributeError, OSError, TypeError, ValueError, RuntimeError, KeyError):
        return {"available": False}


def snapshot_im_task_status(home, config, store, subagents, thread, scope):
    """从认证 owner 的存储与授权边界采集，不初始化执行设施。"""
    from ..user_space.owner_policy import resolve_effective_owner_policy
    from .channels import supports_transcript_delivery

    if supports_transcript_delivery(scope.channel):
        return {}
    inputs = InputDependencyAccess(store, scope.resolved_owner, None, subagents.load, None)
    try:
        return _im_task_status_facts(
            home, config, store, subagents, thread, scope, inputs=inputs,
            owner_policy=lambda: resolve_effective_owner_policy(home), read_only=True,
        )
    except (AttributeError, OSError, TypeError, ValueError, RuntimeError, KeyError) as exc:
        code = getattr(exc, "error_code", None) or f"IM_STATUS_{type(exc).__name__}"
        return {"available": False, "error_code": code}


def _im_task_status_facts(home, config, store, subagents, thread, scope, *, inputs, owner_policy, read_only=False):
    from .route_mode import route_setting_for_paths

    current = thread if thread is not None and thread.owner_id else None
    if current is not None and not read_only:
        current = store.threads.require(current.thread_id)
    setting = route_setting_for_paths(home, current, actor_id=scope.user_id)
    result = {"delegation_enabled": setting["enabled"], "expires_at": 0.0,
              "timezone": config.timezone, "route_mode": setting["enabled"], "route_source": setting["source"]}
    if thread is None:
        return result
    # 两种采集入口都从同一有界的来源线程读口取事实，保持展示与 owner 身份边界。
    page = store.session_tasks.active_sent_tasks(thread.thread_id, limit=100)
    if not page["complete"]:
        if page["unreadable"] and not read_only:
            raise ValueError('后台任务状态不可读')
        code = "IM_STATUS_TASKS_UNREADABLE" if page["unreadable"] else "IM_STATUS_TASKS_PAGE_LIMIT"
        return {**result, "task_counts_available": False, "error_code": code,
                "task_counts_reason": page.get("reason", "source_incomplete")}
    relevant = [task for task in page["items"] if task.sender_thread_id == thread.thread_id]
    accepted = [task for task in relevant if task.status == 'accepted']
    task_inputs = [_waiting_input_runs(store, inputs, subagents, task) for task in accepted]
    waiting_count = sum(bool(runs) for _root, runs in task_inputs)
    result.update({"queued": sum(task.status == "queued" for task in relevant),
                   "running": len(accepted)-waiting_count, "waiting_input": waiting_count})
    from ..subagents.models import SUBAGENT_ENDED_STATUSES

    roots = {root for root, _runs in task_inputs if root}
    children = subagents.root_run_statuses(roots, limit=_BACKGROUND_CHILD_STATUS_MAX_ROW_COUNT) if roots else ()
    input_runs = set().union(*(runs for _root, runs in task_inputs)) if task_inputs else set()
    result["subagent_running"] = sum(status not in SUBAGENT_ENDED_STATUSES for _, status in children)
    result["subagent_waiting"] = sum(status == 'BLOCKED' for _, status in children)
    result["subagent_waiting_input"] = sum(status == 'BLOCKED' and run_id in input_runs for run_id, status in children)
    result["root_subagent_limit"] = config.max_subagents
    result["owner_subagent_limit"] = owner_policy().max_subagents
    residual = _unsupervised_capacity_residual(home)
    if residual:
        result["subagent_unsupervised_residual"] = residual
    return result


# LLM: 只读 owner 容量投影里被维护标为无人监管的活跃占用（RF-W8 合同 read_unsupervised_residual），非阻塞只读事务、不建库；
#   库未建、读失败或为 0 时不加字段，/status 原文逐字不变。它是附加诊断，读不到不能把整块后台状态变成不可用。
# 函数用途: 返回本 owner 被标为无人监管、仍占名额的子代理运行数。
def _unsupervised_capacity_residual(home) -> int:
    import sqlite3
    from pathlib import Path

    from ..contracts.owner_capacity_residual import (
        OWNER_CAPACITY_DATABASE_NAME,
        owner_capacity_directory,
        read_unsupervised_residual,
    )
    from ..io.readonly_sqlite import readonly_sqlite_connection

    workspace = getattr(home, "owner_workspace_dir", None)
    if not isinstance(workspace, str | Path) or not str(workspace).strip():
        return 0
    path = owner_capacity_directory(workspace) / OWNER_CAPACITY_DATABASE_NAME
    try:
        if not path.is_file():
            return 0
        with readonly_sqlite_connection(path, blocking=False, stable_wal_snapshot=True) as connection:
            connection.execute("BEGIN")
            try:
                count = read_unsupervised_residual(connection)["active_runs"]
            finally:
                connection.rollback()
    except (OSError, sqlite3.Error, ValueError):
        return 0
    return count if type(count) is int and count > 0 else 0
