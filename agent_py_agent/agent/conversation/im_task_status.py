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


# LLM: 子代理状态只按本会话已接单根读取原 report；root 索引只是选择，读取错误不得静默当零。
# 函数用途: 读取相关后台任务的孩子，避免扫描 owner 全历史并明确暴露坏账。
def _background_children(subagents, roots):
    children = []
    for root in roots:
        report = subagents.list_runs_for_root_report(root)
        if report.load_errors:
            raise ValueError('后台子代理状态不可读')
        children.extend(report.runs)
    return children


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
        return {"available": False, "error_code": f"IM_STATUS_{type(exc).__name__}"}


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
    if read_only:
        # 现有索引按接收线程分页；来源线程暂以原规范目录的有限页核验。
        # 未覆盖完整时仍显示可信路由设置，队列和运行数不补零。
        page = store.session_tasks.list_page(limit=100, read_only=True)
        if page["next_cursor"] is not None or page["load_errors"]:
            code = "IM_STATUS_TASKS_UNREADABLE" if page["load_errors"] else "IM_STATUS_TASKS_PAGE_LIMIT"
            return {**result, "task_counts_available": False, "error_code": code}
        tasks = page["items"]
    else:
        tasks, errors = store.session_tasks.list_report(limit=0)
        if errors:
            raise ValueError('后台任务状态不可读')
    relevant = [task for task in tasks if task.sender_thread_id == thread.thread_id]
    accepted = [task for task in relevant if task.status == 'accepted']
    task_inputs = [_waiting_input_runs(store, inputs, subagents, task) for task in accepted]
    waiting_count = sum(bool(runs) for _root, runs in task_inputs)
    result.update({"queued": sum(task.status == "queued" for task in relevant),
                   "running": len(accepted)-waiting_count, "waiting_input": waiting_count})
    from ..subagents.models import SUBAGENT_ENDED_STATUSES

    children = _background_children(subagents, {root for root, _runs in task_inputs if root})
    input_runs = set().union(*(runs for _root, runs in task_inputs)) if task_inputs else set()
    result["subagent_running"] = sum(run.status not in SUBAGENT_ENDED_STATUSES for run in children)
    result["subagent_waiting"] = sum(run.status == 'BLOCKED' for run in children)
    result["subagent_waiting_input"] = sum(run.status == 'BLOCKED' and run.id in input_runs for run in children)
    result["root_subagent_limit"] = config.max_subagents
    result["owner_subagent_limit"] = owner_policy().max_subagents
    return result
