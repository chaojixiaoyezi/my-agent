# LLM: 工具与 slash 共用原 owner 仓库及冻结 actor；删除保留 tombstone，停止只作用于准确 run/task 整树，不移除租约。
# 模块用途: 为监控删除和未来通知接管提供统一控制与准确取消回执，不建立第二份状态账本。
from __future__ import annotations

import time
from contextlib import contextmanager
from contextvars import ContextVar
from functools import partial

from ..conversation.host_actor import HostActorError
from ..user_space.admin_channel_identity import find_admin_channel_identity
from . import watchdog
from .notification_binding import SCHEMA, bound_notification_thread
from .repository import (
    _TERMINAL_RUN_STATUSES,
    SchedulerCancelCleanupProof,
    SchedulerConflictError,
    cancel_cleanup_check,
    owner_stopped_round,
)

_CANCEL_CONFIRMATION_SINK = ContextVar("scheduler_cancel_confirmation_sink", default=None)


@contextmanager
def capture_cancel_confirmation():
    """让当前候选在资源清理结束后把凭证交给下一片写回。"""
    receipts = []
    token = _CANCEL_CONFIRMATION_SINK.set(receipts)
    try:
        yield receipts
    finally:
        _CANCEL_CONFIRMATION_SINK.reset(token)


def _defer_cancel_confirmation(run, *, active):
    sink = _CANCEL_CONFIRMATION_SINK.get()
    if sink is None:
        return False
    sink.append(SchedulerCancelCleanupProof(run, active=active))
    return True


# LLM: 调用方提供宿主冻结actor与明确动作；原创建者沿旧授权，代清理仅允许当前群成员对已证离群创建者stop/delete，不扩大其它写入。
# 函数用途: 核对准确owner/原创建者，或已证明离群的必要止损授权；只读查询仅核owner，工具与命令共用。
def authorize_job(repository, job, actor=None, *, home_root=None, agent=None, operation="manage", host_foreground_interactive: bool = False):
    from .creator_access import local_owner_managed

    if job.get('owner') != repository.owner:
        raise HostActorError('CHANNEL_ACTOR_SCOPE_MISMATCH')
    if operation == 'read':
        return
    # 前台资格由宿主受理证明传入；仓库 owner 与当前绑定仍在本次写前重新核验。
    if host_foreground_interactive is True and repository.owner == {'provider': 'local', 'kind': 'main', 'id': 'local/main'}:
        home = getattr(agent, 'home_paths', None)
        if (home is not None and home.owner_provider == 'local' and home.owner_kind == 'main'
                and home.owner_id == 'local/main'):
            if actor is None:
                return
            if (actor.owner_id == repository.owner['id'] and home_root is not None
                    and find_admin_channel_identity(home_root, actor.channel, actor.actor_id) is not None):
                return
            raise HostActorError('CHANNEL_ACTOR_SCOPE_MISMATCH')
    # 私人入口须由冻结的通道和本人编号还原出同一 owner。旧任务的本机标记不是另一位用户。
    if (operation in {'pause', 'resume', 'settle'} and repository.owner['kind'] == 'user'
            and actor is not None and actor.channel == repository.owner['provider']
            and actor.owner_id == repository.owner['id'] == f'providers/{actor.channel}/users/{actor.actor_id}'):
        return
    creator = job.get('creator')
    local = repository.owner['provider'] == 'local' and repository.owner['kind'] == 'main'
    if (creator == {'local': True} or local_owner_managed(repository, job)) and (local or repository.owner['kind'] == 'user' and actor is None):
        if actor is not None and (actor.owner_id != repository.owner['id'] or home_root is None
                or find_admin_channel_identity(home_root, actor.channel, actor.actor_id) is None):
            raise HostActorError('CHANNEL_ACTOR_SCOPE_MISMATCH')
        return
    if actor is None or creator != {'channel': actor.channel, 'actor_id': actor.actor_id}:
        if agent is None:
            raise HostActorError('CHANNEL_ACTOR_SCOPE_MISMATCH')
        from .creator_access import authorize_departed_creator
        authorize_departed_creator(agent, repository, job, actor, operation)
    if actor.owner_id != repository.owner['id']:
        raise HostActorError('CHANNEL_ACTOR_SCOPE_MISMATCH')


def pause_monitor(repository, job_id, expected_version, actor):
    """仅传递通过本次授权的发起人，不接收工具参数中的身份。"""
    identity = {'channel': actor.channel, 'actor_id': actor.actor_id} if actor else {'local': True}
    return repository.pause_job(job_id, expected_version=expected_version, paused_by=identity)


def reserve_requested_run(agent, repository, job_id, *, rule_id=''):
    """用户明确要求新开一轮。只有已撤权、无活执行者的准确旧轮能交接车道。"""
    import time

    from .dispatch import _stale_cancellation_item

    try:
        return repository.reserve_manual_run(job_id, rule_id=rule_id)
    except SchedulerConflictError as error:
        if 'active_rule_id' not in error.details:
            raise
        lane = error.details['active_rule_id']
        pending = repository.get_job(job_id).get('cancel_pending_run_ids') or ()
        candidates = [row for key in pending if (row := repository.get_active_run(key)) and row['job_id'] == job_id
                      and (not lane or row.get('rule_id') == lane) and owner_stopped_round(row)]
        if len(candidates) != 1:
            raise
        run = candidates[0]
        now = time.time()
        facts = _stale_cancellation_item(agent, repository, agent.scheduler_service, run,
                                         current=now, older_than_seconds=0, apply=False, owner_restart=True)
        if not facts['eligible']:
            raise SchedulerConflictError(f"原轮停止尚未确认（{facts['reason_code']}），请检查当前运行后再要求重跑。",
                details={'effect_outcome': 'not_started', 'reason_code': facts['reason_code']}) from error
    receipt = {**facts['settlement'], 'source': 'owner_requested_new_round', 'admin_authorized': False,
               'settled_by': 'owner'}
    fresh = repository.reserve_manual_run(job_id, rule_id=rule_id, stopped=(run, receipt))
    from ..conversation.background_delivery import flush_attention
    flush_attention(agent, job_id)
    return fresh


# LLM: 删除先在原仓库 CAS 关闭未来与 queued/claimed，再请求准确 active run 整树停止；异常保存 requested，不能宣称已退出。
# 函数用途: 删除已授权监控并回收当前工作；群代清理保留原creator，重复删除沿原tombstone重试未确认取消。
def delete_monitor(agent, repository, job_id, expected_version, *, actor=None, host_foreground_interactive: bool = False):
    return _cancel_monitor(agent, repository, job_id, expected_version, actor=actor, delete=True, host_foreground_interactive=host_foreground_interactive)


# LLM: 取消当前与删除共用原 job/run 控制服务；future schedule 不变，取消意图和历史仍存在原账本。
# 函数用途: 只停止当前所有规则执行，保留未来周期。
def cancel_monitor(agent, repository, job_id, expected_version, *, actor=None, host_foreground_interactive: bool = False):
    return _cancel_monitor(agent, repository, job_id, expected_version, actor=actor, delete=False, host_foreground_interactive=host_foreground_interactive)


def _round_in_progress(agent, runs, job_id):
    """用户在监控跑着的会话里说“删掉它”，这句话由这一轮来答。返回这一轮的编号；先停它，用户就等不到回答。"""
    # absent: 面板和网关命令删监控时没有正在执行的回合。
    task_id = getattr(getattr(agent, "_current_run_params", None), "task_id", "")
    return next((run["run_id"] for run in runs if run["run_id"] == task_id and run["job_id"] == job_id
                 and run["status"] == "running"), "")


# LLM: 已授权原 owner/creator 的版本 CAS 是唯一写入入口；坏 run 排除不代表无执行，读取不完整必须保留取消未确认，不猜原身份。
# 函数用途: 执行当前取消或删除，汇总所有规则的准确取消结果。
def _cancel_monitor(agent, repository, job_id, expected_version, *, actor, delete, host_foreground_interactive=False):
    job = repository.get_job(job_id, include_deleted=delete)
    authorize_job(repository, job, actor, home_root=getattr(getattr(agent, 'home_paths', None), 'root', None),
                  agent=agent, operation='delete' if delete else 'cancel', host_foreground_interactive=host_foreground_interactive)
    before, errors = repository._valid_runs(repository._store_snapshot())
    own_run_id = _round_in_progress(agent, before, job_id) if delete else ""
    deleted = (repository.delete_job(job_id, expected_version=expected_version, own_run_id=own_run_id) if delete
        else repository.cancel_job_runs(job_id, expected_version=expected_version))
    runs, failures = repository._valid_runs(repository._store_snapshot())
    selected = {run['run_id']: run for run in before if run['job_id'] == job_id and run['status'] in {'queued', 'claimed'}}
    selected.update({run['run_id']: run for run in repository.pending_cancellation_runs() if run['job_id'] == job_id})
    cancellation = []
    for run in selected.values():
        stopped = cancel_scheduled_task(agent, repository, run)
        cancellation.append(stopped)
        if not delete and run.get('cancel_initiated_by') == 'system':
            # 已经由看门狗撤权的原轮仍走它的副作用结算；人工停止不再生成自动补跑。
            import time
            supervisor = agent.scheduler_service.round_supervision
            supervisor._finish(run, time.time(), stop=stopped)
    errors.extend(failures)
    return {'job': deleted, 'cancellation': cancellation, 'load_error_codes': sorted(set(errors)),
            'cancellation_status': 'cancel_requested' if errors or any(row['status'] != 'stopped' for row in cancellation) else 'stopped'}


# LLM: 来源只来自当前已认证私人入口；接管目标不能由模型参数指定，保留原 source/creator、当前执行和已预留 run。
# 函数用途: 将本机监控以后的通知转交当前管理员私聊，明确只影响未来触发。
def takeover_notifications(agent, repository, job_id, expected_version, actor):
    from .schedule import ScheduleValidationError

    job = repository.get_job(job_id)
    authorize_job(repository, job, actor, home_root=getattr(getattr(agent, 'home_paths', None), 'root', None))
    home = agent.home_paths
    identity = find_admin_channel_identity(home.root, actor.channel, actor.actor_id) if actor else None
    if (identity is None or repository.owner != {'provider': 'local', 'kind': 'main', 'id': home.owner_id}
            or home.owner_provider != 'local' or home.owner_kind != 'main'
            or not actor.conversation_id or job.get('creator') != {'local': True}):
        raise HostActorError('CHANNEL_ACTOR_SCOPE_MISMATCH')
    source = agent.conversation_store.threads.require(job.get('source_thread_id') or job['thread_id'])
    from ..conversation.channels import supports_transcript_delivery
    if any(not supports_transcript_delivery(row.channel) for row in source.channel_bindings):
        raise ScheduleValidationError('只能接管原本机监控的未来通知')
    previous = job.get('notification_binding')
    binding = {'schema_version': SCHEMA, 'version': int((previous or {}).get('version') or 0) + 1,
        'owner': dict(repository.owner), 'source_thread_id': actor.source_thread_id,
        'binding': actor.binding(), 'admin_bound_at': identity.bound_at, 'request_id': actor.entry_request_id}
    bound_notification_thread(agent, binding)
    if previous and all(previous[key] == binding[key] for key in ('owner', 'source_thread_id', 'binding', 'admin_bound_at')):
        if expected_version is not None and int(job['version']) != expected_version:
            raise SchedulerConflictError('job version changed')
        return job
    return repository.update_notification_binding(job_id, binding, expected_version=expected_version)


def _process_stop_confirmed(report):
    return ((report.get('background_confirmed') is True or report.get('status') in {'not_selected', 'not_requested'})
            and (report.get('pty') or {}).get('status') in {None, 'not_selected'})


def _observe_round_runner_trees(repository, run, stops):
    from ..contracts.storage_lane_budget import STORAGE_LANE_SLICE_ENTRIES, STORAGE_LANE_SLICE_MS
    from ..tooling.process_registry import observe_owned_process_tree

    runners = [stop.runner for stop in stops if (stop.runner.report.get("status") == "cooperative_requested"
               and stop.runner.cleanup_unconfirmed and stop.runner.attempt_id and stop.runner.session_id)]
    if not runners:
        return set()
    job = repository.get_job(run['job_id'], include_deleted=True)
    saved = cancel_cleanup_check(job, run['run_id']).get('runner_trees', {})
    deadline = time.monotonic() + STORAGE_LANE_SLICE_MS / 1000
    observed, exited = {}, set()
    for runner in runners:
        identity = [runner.pid, runner.birth_token, runner.attempt_id, runner.session_id]
        saved_tree = saved.get(runner.run_id, {})
        previous = saved_tree if saved_tree.get("identity") == identity else {}
        tree, confirmed = observe_owned_process_tree(runner.pid, runner.birth_token, previous,
                                                     deadline=deadline, max_descendants=STORAGE_LANE_SLICE_ENTRIES)
        if tree is not None:
            tree["identity"] = identity
            if tree != previous:
                observed[runner.run_id] = tree
        if confirmed:
            exited.add(runner.run_id)
    if observed:
        repository.record_cancel_cleanup_check(run, trees=observed)
    return exited


def _cleanup_confirmation(resources, cleanup, exited_trees, unmanaged_pty, main_signaled):
    main = cleanup['main']
    children = cleanup['children']
    child_reports = children.get('cancelled', ())
    failures = children.get('failed', ())
    outstanding = [failure for failure in failures if not (
        failure.get('error_code') == 'RUNNER_TOOL_EXIT_UNCONFIRMED' and failure.get('run_id') in exited_trees)]
    # 旧 runner 缺结束回执可另行核对；任一后台资源、PTY 或仍在执行的线程均须先收口。
    processes_confirmed = (not resources.unconfirmed and not main_signaled and _process_stop_confirmed(main)
        and (unmanaged_pty or {}).get('status') in {None, 'not_selected'}
        and all(child.get('thread_interrupt') != 'attempt_signaled'
            and _process_stop_confirmed(child.get('resources') or {}) for child in child_reports)
        and all(failure.get('error_code') in {'RUNNER_EXIT_UNCONFIRMED', 'RUNNER_WORKER_EXIT_UNCONFIRMED'}
            for failure in outstanding))
    confirmed = (processes_confirmed and (children.get('ok') is True or (bool(failures) and not outstanding))
        and all((child.get('pid_report') or {}).get('status') in {'no_pid', 'exited', 'instance_replaced'}
            for child in child_reports))
    return processes_confirmed, confirmed


def _cleanup_budget_resources(resources, exited_trees, unmanaged_pty):
    # 工位只消费原冻结清单。主执行线程是否仍在，交给当前拍的活性探测。
    from ..conversation.task_resources import cleanup_task_resources

    cleanup = cleanup_task_resources(resources)
    return _cleanup_confirmation(resources, cleanup, exited_trees, unmanaged_pty, False)


def _budget_cleanup_receipt(agent, repository, run, state, facts):
    from ..concurrency.interrupt import is_interruptible_registered
    from ..conversation.control_commands import conversation_request_interrupt_name
    from .active_run_closeout import _task_execution_claim_live_or_unknown

    pending = {**facts, 'cleanup_confirmation_pending': True}
    if state is None:
        return {**pending, 'cleanup_in_flight': True}
    task_id = run['run_id']
    active = run['status'] not in _TERMINAL_RUN_STATUSES
    if is_interruptible_registered(conversation_request_interrupt_name(task_id)):
        return pending
    if state is not True:
        return {**pending, 'cleanup_in_flight': False,
                'round_processes_confirmed': isinstance(state, tuple) and state[0] is True}
    link, error = agent.conversation_store.tasks.load_report(task_id)
    if error or (link is None and active) or (link and link.thread_id != run['thread_id']):
        return pending
    if _task_execution_claim_live_or_unknown(agent.scheduler_service, run, task_missing=link is None):
        return pending
    if _defer_cancel_confirmation(run, active=active):
        return pending
    repository.record_cancel_cleanup(task_id, confirmed=True, proof=SchedulerCancelCleanupProof(run, active=active))
    return facts if active else {**facts, 'status': 'stopped'}


# LLM: 先 CG 再 Goal/task guard（MP-00），内层 CG 重入；锁内关闭原 RuntimeDB 权限和输入、固定整树资源，claim 留给原执行者收口。
# 函数用途: 请求停止准确定时主根及孩子，并报告已确认与仍待收口的区别。
def cancel_scheduled_task(agent, repository, run):
    from ..concurrency.interrupt import interrupt_by_name
    from ..conversation.control_commands import conversation_request_interrupt_name
    from ..conversation.input_dependencies import cancel_task_inputs
    from ..conversation.task_resources import (
        cleanup_task_resources,
        close_main_task_authority,
        freeze_task_resources,
    )
    from .active_run_closeout import _task_execution_claim_live_or_unknown
    from .execution import close_scheduled_successor_links

    task_id, thread_id = str(run['run_id']), str(run['thread_id'])
    store = agent.conversation_store
    service = getattr(agent, 'scheduler_service', None)
    facts = {'run_id': task_id, 'task_id': task_id, 'thread_id': thread_id, 'status': 'cancel_requested'}
    try:
        if run.get('owner') != repository.owner:
            raise HostActorError('CHANNEL_ACTOR_SCOPE_MISMATCH')
        from contextlib import nullcontext

        from ..conversation.task_resources import round_claim_guard
        from .active_run_closeout import _task_claim_scope
        system_stop = run.get('cancel_initiated_by') == 'system' and run.get('status') not in _TERMINAL_RUN_STATUSES
        budget = run.get('cancel_reason') == watchdog.RUN_BUDGET_CODE
        if budget:
            state = agent.scheduler_stop_cleanup(run)
            if state is not False:
                return _budget_cleanup_receipt(agent, repository, run, state, facts)
        with (agent.subagents.creation_guard(), round_claim_guard(agent, run, _task_claim_scope(agent.scheduler_service, thread_id, task_id)) if system_stop else nullcontext(),
              store.goals.transition_guard(thread_id),
              store.tasks.transition_guard(task_id)):
            current = repository.get_active_run(task_id)
            if current is None:
                job = repository.get_job(run['job_id'], include_deleted=True)
                if task_id not in job.get('cancel_pending_run_ids', ()):
                    return {**facts, 'status': 'stopped'}
            elif current['thread_id'] != thread_id or current['owner'] != repository.owner or not current.get('cancel_requested_at'):
                raise HostActorError('CHANNEL_ACTOR_SCOPE_MISMATCH')
            link, error = store.tasks.load_report(task_id)
            if (link is None and (not error or error.get('error_type') == 'FileNotFoundError')
                    and current is None and not run.get('started_at')):
                if _defer_cancel_confirmation(run, active=False):
                    return {**facts, "cleanup_confirmation_pending": True}
                repository.record_cancel_cleanup(task_id, confirmed=True)
                return {**facts, 'status': 'stopped'}
            archived_link_missing = (link is None and not error and current is None
                                     and run['status'] in _TERMINAL_RUN_STATUSES)
            if (error or (link is None and not archived_link_missing) or (link is not None and link.thread_id != thread_id)):
                return {**facts, 'error_code': 'SCHEDULER_TASK_UNAVAILABLE'}
            if archived_link_missing and (service is None or _task_execution_claim_live_or_unknown(
                    service, run, task_missing=True)):
                return {**facts, 'error_code': 'SCHEDULER_CLAIM_LIVE_OR_UNKNOWN'}
            if system_stop:
                scope = _task_claim_scope(agent.scheduler_service, thread_id, task_id)
                if scope is None:
                    return {**facts, 'error_code': 'SCHEDULER_TASK_UNAVAILABLE'}
                claim, error = store.claims.load_report(thread_id, claim_scope_id=scope)
                if error or (claim.get('task_id') == task_id and claim.get('status') == 'running'
                             and claim.get('claim_id') != run['watchdog']['claim_id']):
                    return {**facts, 'error_code': 'SCHEDULER_LEASE_ACTIVE'}
            with agent.subagents.creation_guard():
                resource_scope = close_main_task_authority(agent.subagents.runtime_db,
                    owner_home=agent.home_paths.owner_home_dir, task_id=task_id, thread_id=thread_id)
                main_signaled = interrupt_by_name(conversation_request_interrupt_name(task_id))
                if link is not None and (link.status == 'active' or budget and link.status in ('completed', 'done')):
                    store.tasks.update_status({'task_id': task_id, 'status': 'cancelled', 'expected_status': link.status})
                if (link is not None and link.status == 'active') or system_stop:
                    close_scheduled_successor_links(store, run_id=task_id, thread_id=thread_id, status='cancelled')
                cancel_task_inputs(agent, task_id)
                resources = freeze_task_resources(agent, resource_scope, task_id)
                unmanaged_pty = None
                if resource_scope is None:
                    from ..tooling.pty_sessions import reclaim_pty_sessions
                    unmanaged_pty = reclaim_pty_sessions(agent.home_paths.owner_home_dir,
                        thread_id=thread_id, root_task_id=task_id)
        try:
            exited_trees = _observe_round_runner_trees(repository, current or run, resources.children.stops)
        except (OSError, RuntimeError, ValueError, KeyError, AttributeError) as exc:
            # 观察和记账失败不能跳过已经冻结的原资源停止。
            exited_trees = set()
            facts['runner_tree_observation_error'] = type(exc).__name__
        if budget:
            try:
                state = agent.scheduler_stop_cleanup(run, cleanup=partial(
                    _cleanup_budget_resources, resources, exited_trees, unmanaged_pty))
            except (OSError, RuntimeError) as exc:
                # 已撤权并冻结；工位拒收也有未确认回执，不能让活动轮无限等待提交。
                state = agent.scheduler_stop_cleanup(run)
                if state != (False, False):
                    raise
                facts['cleanup_submit_error'] = type(exc).__name__
            return _budget_cleanup_receipt(agent, repository, run, state, facts)
        facts['resources'] = cleanup_task_resources(resources)
        facts['unmanaged_pty'] = unmanaged_pty
        processes_confirmed, confirmed = _cleanup_confirmation(
            resources, facts['resources'], exited_trees, unmanaged_pty, main_signaled)
        execution_pending = service is None or _task_execution_claim_live_or_unknown(
            service, run, task_missing=archived_link_missing)
        cleanup_confirmed = confirmed and (current is not None or not execution_pending)
        if cleanup_confirmed and _defer_cancel_confirmation(current or run, active=current is not None):
            return {**facts, "cleanup_confirmation_pending": True}
        if _CANCEL_CONFIRMATION_SINK.get() is not None:
            return {**facts, 'round_processes_confirmed': processes_confirmed}
        proof = SchedulerCancelCleanupProof(run, active=False) if current is None and cleanup_confirmed else None
        repository.record_cancel_cleanup(task_id, confirmed=cleanup_confirmed, proof=proof)
        if service is not None:
            service.reconcile_waiting_run(task_id)
        if repository.get_active_run(task_id) is None and confirmed and not execution_pending:
            if current is not None:
                repository.record_cancel_cleanup(task_id, confirmed=True)
            facts['status'] = 'stopped'
        return facts
    except (OSError, RuntimeError, ValueError, KeyError, AttributeError) as exc:
        return {**facts, 'error_code': getattr(exc, 'error_code', 'SCHEDULER_CANCEL_UNCONFIRMED'), 'error_type': type(exc).__name__}


def _pending_reason(agent, run, current):
    from ..conversation.run_claim import user_input_turn_on_lane
    from ..conversation.runtime import _background_claim_scope_id
    from ..runtime_errors import DataCorruptionError
    from .policy import queue_expired

    service = getattr(agent, "scheduler_service", None)
    if run["status"] == "running":
        # 原执行链先写 started_at，再把脚本交给池。不能把池里别的任务算成本轮排队。
        pool = getattr(service, "monitor_pool", None)
        if pool is not None and pool.waiting_for_capacity(
                agent.home_paths.owner_home_dir, run["job_id"], run["run_id"]):
            return "monitor_pool", "等待监控执行池空位"
        return None
    if run["status"] not in {"queued", "claimed"} or run.get("started_at"):
        return None
    if run.get("cancel_requested_at"):
        return "cancel_requested", "已请求停止，等待确认"
    if queue_expired(run, current):
        return "queue_expired", "排队已超时，等待结清"
    if run["status"] == "claimed":
        return "claimed", "调度已领取，尚未开工"
    if not run.get("wake_signal_id"):
        return "awaiting_dispatch", "已预约，等待派发"
    store, thread = agent.conversation_store, run["thread_id"]
    try:
        if service is None or service.pending_run_wake(run) is None:
            return "wake_unverified", "暂未核实本轮唤醒，等待调度复核"
        if (user_input_turn_on_lane(store, thread, agent=agent)
                or store.claims.turn_blocks_background(thread, current=current, foreground_only=False,
                                                       exclude_task_id=run["run_id"])):
            if not _background_claim_scope_id(store, thread, run["run_id"], run):
                return "conversation_busy", "等待当前会话回合结束"
    except (OSError, ValueError, KeyError, DataCorruptionError):
        return "wake_unverified", "暂未核实本轮唤醒，等待调度复核"
    return "wake_pending", "唤醒已发布，尚未领取"


def pending_run_fields(agent, run, current):
    """从预约时刻计算轮次年龄，不把等待时长当作执行耗时。"""
    reason = _pending_reason(agent, run, current)
    if reason is None:
        return {}
    return {"pending_reason": reason[0], "pending_message": reason[1],
            "pending_age_seconds": round(max(0.0, current - float(run["created_at"])), 3)}


# LLM: 检查只读准确 job 所有 active rules 和 TaskLink，不读正文或其它监控；runner 活性由原出生指纹合同判定。
# 函数用途: 展示当前执行、等待及取消状态，供用户决定是否重新核对或停止。
def inspect_monitor_execution(agent, repository, job_id, *, actor=None):
    from ..conversation.run_claim import user_input_lane_view
    from .repository import _runner_liveness
    job = repository.get_job(job_id)
    authorize_job(repository, job, actor, home_root=getattr(getattr(agent, 'home_paths', None), 'root', None), operation='read')
    rows, errors = repository._valid_runs(repository._store_snapshot(readonly=True))
    result = []
    current = time.time()
    with user_input_lane_view():
        pending_by_run = {
            run['run_id']: pending_run_fields(agent, run, current)
            for run in rows
            if run['job_id'] == job_id
        }
    for run in rows:
        if run['job_id'] != job_id:
            continue
        link, error = agent.conversation_store.tasks.load_report(run['run_id'])
        result.append({'run_id': run['run_id'], 'task_id': run['run_id'], 'thread_id': run['thread_id'],
            'rule_id': run.get('rule_id') or 'rule1', 'status': run['status'],
            'task_status': getattr(link, 'status', 'unknown') if not error else 'unknown',
            'runner_liveness': _runner_liveness(run) if run['status'] in {'claimed', 'running'} else 'not_claimed',
            'cancel_requested': bool(run.get('cancel_requested_at')), 'cancel_cleanup_confirmed': run.get('cancel_cleanup_confirmed') is True,
            'pending_input_count': len(getattr(link, 'input_dependency_refs', ())) if not error else None,
            **pending_by_run[run['run_id']]})
    return {'job_id': job_id, 'version': job['version'], 'definition_generation': job.get('definition_generation', 1),
            'runs': result, 'load_error_codes': errors}


# LLM: recovery 只做原死亡证明与同 ID waiting 对账，禁止重开存活执行或借用另一监控；CAS 由原恢复事务复核。
# 函数用途: 重新核对选定监控的陈旧执行，返回准确恢复和剩余状态，不代替进程迁移。
def recover_monitor(agent, repository, job_id, expected_version, *, actor=None, host_foreground_interactive: bool = False):
    job = repository.get_job(job_id)
    authorize_job(repository, job, actor, home_root=getattr(getattr(agent, 'home_paths', None), 'root', None),
                  agent=agent if host_foreground_interactive else None, host_foreground_interactive=host_foreground_interactive)
    recovered = repository.recover_interrupted_executions(job_id=job_id, expected_version=expected_version)
    for run in repository.pending_cancellation_runs():
        if run['job_id'] == job_id:
            cancel_scheduled_task(agent, repository, run)
    service = getattr(agent, 'scheduler_service', None)
    if service is not None:
        from ..conversation.task_resources import dispatch_due
        from .dispatch import _AttentionWake

        current = time.time()
        rows, _errors = repository._valid_runs(repository._store_snapshot())
        for run in rows:
            if run['job_id'] == job_id and (run['status'] == 'waiting' or dispatch_due(run, current)):
                if service.reconcile_waiting_run(run['run_id'], now=current) is not None:
                    if run['run_id'] not in recovered:
                        recovered.append(run['run_id'])
                    _AttentionWake(job_id).publish(service, now=current)
    return {**inspect_monitor_execution(agent, repository, job_id, actor=actor), 'recovered_run_ids': recovered}


# 用户决定只接受协议值，不从聊天正文推断。
SETTLE_WORDS = {'done': 'confirm_done', 'not_done': 'confirm_not_done', 'redo': 'redo'}


def settle_monitor_occurrence(agent, repository, job, word: str, number: int | None, *,
                              channel: str = '', actor=None, run_id: str = '') -> dict:
    """命令和模型工具共用。调用方先核实本人和监控权限，重做还须有发起新工作的权限。"""
    from contextlib import nullcontext

    from ..user_space.group_authorization_context import group_capability_guard
    from .monitor_attention import (
        clock_text,
        monitor_name,
        open_occurrences,
        record_uncertain_decision,
    )

    open_items = open_occurrences(job)
    if run_id:
        open_items = [item for item in open_items if run_id in (item.get('scheduler_run_id'), item.get('workflow_run_id'))]
    if not open_items:
        return {'ok': False, 'error_code': 'SCHEDULE_NO_UNSETTLED_OCCURRENCE',
                'text': '没有匹配的待确认轮次，未改动。可以让我查看最近执行。'}
    listing = '；'.join(f"{index}. {clock_text(item['at'])} 运行 {item.get('workflow_run_id') or item.get('scheduler_run_id')}"
                       for index, item in enumerate(open_items, 1))
    if number is None and len(open_items) > 1 or number is not None and not 1 <= number <= len(open_items):
        return {'ok': False, 'error_code': 'SCHEDULER_ARGUMENTS_INVALID',
                'text': f"有 {len(open_items)} 个待裁决轮次：{listing}。请回复要处理的轮次序号和决定。"}
    item = open_items[(number or 1) - 1]
    decision = SETTLE_WORDS[word]
    if decision == 'redo':
        from .monitor_state import retired_workflow
        from .schedule import RETIRED_WORKFLOW_CODE, RETIRED_WORKFLOW_MESSAGE

        # 即使监控已换成当前脚本，旧工作流轮次也只能在监控账上记录决定。
        if item.get('workflow_run_id') or retired_workflow(job):
            return {'ok': False, 'error_code': RETIRED_WORKFLOW_CODE, 'text': RETIRED_WORKFLOW_MESSAGE}
        guard = nullcontext()
        if job.get('owner', {}).get('kind') == 'group':
            guard = group_capability_guard(agent, 'monitors.create', thread_id=actor.source_thread_id, actor=actor)
        # 普通监控按当前定义开一轮，不重放旧工具调用。预约和决定共用一次账本提交。
        with guard:
            run = repository.reserve_manual_run(job['job_id'], rule_id=item.get('rule_id') or '',
                redo_occurrence=(item['scheduler_run_id'], channel, job['version']))
        return {'ok': True, 'decision': decision, 'workflow_run_id': '',
                'redo': {'scheduler_run_id': run['run_id'], 'status': run['status']},
                'text': f"监控「{monitor_name(job)}」已按当前设置排队重做一次，原来的计划不变。"}

    def mark(current):
        changed = record_uncertain_decision(current, item['scheduler_run_id'], decision, now=time.time(), channel=channel)
        if changed is None:
            raise SchedulerConflictError('这轮已被处理或不再待确认，请查看最新执行记录，不要重复操作。')
        return changed

    repository.update_job_attention(job['job_id'], mark)
    words = {'confirm_done': '已记录为"已发生"', 'confirm_not_done': '已记录为"未发生/接受不确定"'}
    text = f"监控「{monitor_name(job)}」{clock_text(item['at'])} 那一轮：{words[decision]}。"
    return {'ok': True, 'decision': decision, 'workflow_run_id': item.get('workflow_run_id', ''), 'redo': None, 'text': text}
