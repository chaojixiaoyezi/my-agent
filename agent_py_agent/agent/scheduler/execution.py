"""定时资产执行沿原工具授权和运行账本，监控业务使用专用有界worker。"""
# LLM: 来源沿原ThreadStore/HostActor与run；旧work双引用证明仅交原queued CAS规范，不产生第二个权限、迁移或模型账。
# 模块用途: 冻结规范定时来源并物化独立线程；同通道通知沿显式继任链解析，执行来源不迁移，失败重投不重执业务。
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import ExitStack, contextmanager
from copy import copy, deepcopy
from dataclasses import asdict, dataclass, replace
from functools import partial
from typing import TYPE_CHECKING

from ..common.step_looks import external_result
from ..conversation.execution_threads import job_thread_id
from . import watchdog
from .delivery_policy import TARGET_DELIVERY_MODES
from .effect_scope import _canonical_scheduled_root
from .execution_policy import (
    freeze_fallback_actor,
    local_execution_origin,
    migrate_queued_execution_origin,
    normalize_execution,
    owner_managed_monitor,
    scheduled_execution_metadata,
)
from .monitor_attention import reports_to_chat

if TYPE_CHECKING:
    from ..conversation.models import ConversationThread
    from .thread_fallback import ReopenedOrigin


class ScheduledModelDeferred(InterruptedError):
    """只交回当前片的两层领取；保留唤醒和任务，沿原中断分路不记失败。"""


def pending_script_step(agent, service, signal, now):
    """仅凭同 owner 的当前运行、同代定义与准确的派发信封判断下一步；不领取或开启工具。"""
    from ..conversation.required_user_action import required_notice_for_signal
    from ..runtime_errors import DataCorruptionError
    from ..settings.thread_model_selection import _require_owner
    from .event_sources import event_run_current
    from .monitor_state import _view, run_matches_definition
    from .policy import queue_expired
    from .repository import SchedulerRepositoryError
    from .service import is_scheduler_run_wake

    try:
        if (service is None or service.conversation_store is not agent.conversation_store
                or service.repository is not agent.scheduler_repository or not is_scheduler_run_wake(signal)
                or signal.status != 'pending' or signal.reason != 'scheduled_job_due'
                or signal.metadata.get('schema_version') != 'scheduler_wake.v1'
                or required_notice_for_signal(signal) is not None):
            return False
        repo = service.repository
        home = agent.home_paths
        if repo.owner != {'provider': home.owner_provider, 'kind': home.owner_kind, 'id': home.owner_id}:
            return False
        run = repo.get_active_run(signal.root_task_id, include_clock=False)
        meta = signal.metadata
        if (not run or run['owner'] != repo.owner or run['status'] != 'queued' or run.get('claim_id')
                or run.get('cancel_requested_at') or run.get('dispatch_retired') or run.get('business_context') is not None
                or run['run_id'] != signal.root_task_id or run['thread_id'] != signal.thread_id
                or not signal.wake_signal_id or run['wake_signal_id'] != signal.wake_signal_id
                or run['job_id'] != meta.get('scheduler_job_id') or run['job_version'] != meta.get('scheduler_job_version')
                or run['trigger'] != meta.get('scheduler_trigger')
                or run['trigger'] not in {'due', 'manual', 'event', 'stall_makeup', 'failure_retry'}
                or run['scheduled_for'] != meta.get('scheduler_scheduled_for') or run['dispatch_after'] > now
                or queue_expired(run, now) or watchdog.budget_expired(run, now)):
            return False
        job = repo.get_job(run['job_id'])
        if (job['job_id'] != run['job_id'] or job['owner'] != run['owner'] or not event_run_current(job, run)
                or run['origin_thread_id'] != (job.get('source_thread_id') or job['thread_id'])):
            return False
        if job.get('rules'):
            rule = next((r for r in job['rules'] if r['id'] == run.get('rule_id')), None)
            if not rule:
                return False
            job = _view(job, rule)
        if job['execution']['mode'] == 'isolated':
            expected = (f"thread-{run['run_id']}",)
        else:
            # 登记在聊天上的任务，每一轮在它自己的会话里跑。
            expected = (job['thread_id'], job_thread_id(home.owner_id, job['thread_id'], job['job_id']))
        if (run['thread_id'] not in expected or not run_matches_definition(job, run)
                or not _script_step_matches(job, run)):
            return False
        for thread_id in {run['thread_id'], run['origin_thread_id']}:
            thread = service.conversation_store.threads.load(thread_id)
            if thread is None or thread.thread_id != thread_id:
                return False
            _require_owner(agent, thread)
        return True
    except (SchedulerRepositoryError, DataCorruptionError, OSError, ValueError, KeyError, TypeError, AttributeError):
        # 证据不完整时不推断无模型；仍由原供应门和原领取决定是否执行、如何结案。
        return False


def _script_step_matches(job, run):
    from .monitor_state import same_definition_value

    if any(not same_definition_value(job.get(k), run.get(k))
           for k in ('execution_target', 'tool', 'pre_script', 'pre_script_inputs')):
        return False
    target, tool, pre = run.get('execution_target'), run.get('tool'), run.get('pre_script')
    if target is not None:
        reference = target.get('execution_definition_ref')
        return (run.get('use_llm') is False and tool is None and not pre and target.get('kind') == 'script'
                and reference is not None and reference == run.get('execution_definition_ref')
                and (('target_start' not in run and 'target_outcome' not in run)
                     or (target_outcome_for_run(run) or {}).get('status') == 'succeeded'))
    if tool is not None:
        args = tool.get('arguments') or {}
        return (run.get('use_llm') is False and job.get('use_llm') is False and not pre
                and tool.get('name') == 'scripts' and args.get('action') == 'run'
                and isinstance(args.get('script_id'), str) and bool(args['script_id'].strip()))
    return (run.get('use_llm') is True and isinstance(pre, str) and bool(pre.strip())
            and run.get('pre_script_observation') is None)


# LLM: 只关闭原 run 精确绑定且尚未开始的 TaskLink；缺失或损坏不补建，跨线程记录不修改，运行收口仍由 scheduler CAS。
# 函数用途: 排队过期或执行前失败时收回已准备的活动链接，避免留下没有执行者的任务。
def close_unstarted_task(service, run: dict, *, now: float) -> None:
    if run.get("started_at"):
        return
    link, error = service.conversation_store.tasks.load_report(str(run["run_id"]))
    if error is None and link is not None and link.thread_id == run["thread_id"] and link.status == "active":
        service.conversation_store.tasks.update_status({"task_id": link.task_id, "status": "cancelled",
                                                        "expected_status": "active", "now": now})
        close_scheduled_successor_links(service.conversation_store, run_id=link.task_id, thread_id=link.thread_id,
                                        status="cancelled", now=now)


# LLM: 只从线程活动索引（有界）选同根、同线程的定时续接派生链接；原根本身、其它根、跨线程、多层派生和非 srun_ 身份都不动。
#   逐条沿原 CAS（expected_status=active）写入与原根相同的状态；单条读写失败只记告警并继续，绝不影响原根收口。
# 函数用途: 定时运行收口时一并关闭它派生出的、仍为 active 的续接任务链接，返回实际关闭的条数。
def close_scheduled_successor_links(store, *, run_id, thread_id, status, now=None) -> int:
    import logging

    from .effect_scope import _canonical_scheduled_root

    run_id, thread_id = str(run_id or ''), str(thread_id or '')
    try:
        links, _errors = store.tasks.active_report(thread_id)
    except Exception as exc:  # noqa: BLE001 - 活动索引读不出时保持原样，交给迟到唤醒判定与既有对账
        logging.getLogger(__name__).warning('scheduled successor links unreadable: run_id=%s error=%s',
                                            run_id, type(exc).__name__)
        return 0
    closed = 0
    for link in links:
        task_id = str(getattr(link, 'task_id', '') or '')
        if task_id == run_id or link.thread_id != thread_id or _canonical_scheduled_root(task_id) != run_id:
            continue
        try:
            if store.tasks.update_status({'task_id': task_id, 'status': status,
                                          'expected_status': 'active', 'now': now}) is not None:
                closed += 1
        except Exception as exc:  # noqa: BLE001 - 派生链接收口失败不反噬原根收口
            logging.getLogger(__name__).warning('scheduled successor link close failed: run_id=%s task_id=%s error=%s',
                                                run_id, task_id, type(exc).__name__)
    return closed


# LLM: 原claim/车道不变；已冻结需处理义务只通知、不重业务，预检与NO沿同一工具执行器，首次拒绝转原零工具表达。
# 函数用途: 在同一领取范围执行一次工作，失败通知重投不会再次认证或执行写操作。
def with_scheduled_work(dependencies, agent, service, claim, signal, *, now: float, on_quiet_close=None):
    # LLM: 原wake义务优先，只有新工作写started；通知的原TaskLink保持active到确认或明确结束，不另建任务。
    # 函数用途: 分离一次实际工作与其失败通知，重启后不重新执行失败业务。
    def run_work(kwargs):
        from ..concurrency.interrupt import is_interrupted
        from ..conversation.background_shutdown import (
            check_background_admission,
            commit_transition_gate,
        )
        from ..conversation.required_user_action import required_notice
        from ..conversation.runtime import _run_request
        from .precheck import admit_prechecked_work

        request = _run_request(kwargs)
        from .monitor_state import retired_workflow
        from .schedule import (
            RETIRED_SPACE_CODE,
            RETIRED_SPACE_MESSAGE,
            RETIRED_WORKFLOW_CODE,
            RETIRED_WORKFLOW_MESSAGE,
        )
        retired = ((RETIRED_WORKFLOW_CODE, RETIRED_WORKFLOW_MESSAGE) if retired_workflow(claim.run)
                   # 旧业务空间快照在任何执行方式之前统一拒绝；终态事务据此暂停监控并只提醒一次。
                   else (RETIRED_SPACE_CODE, RETIRED_SPACE_MESSAGE) if claim.run.get('business_context') is not None
                   else None)
        if retired is not None:
            def retire():
                close_unstarted_task(service, claim.run, now=now)
                terminal = service.finish(claim, status='failed', error_code=retired[0],
                                          error_message=retired[1], now=now)
                if terminal is not None:
                    service.conversation_store.wakes.mark_handled(signal.wake_signal_id, now=now)

            commit_transition_gate(retire, owner=request.thread_id, watermark=claim.run_id, settle=False)
            if retired[0] == RETIRED_SPACE_CODE:
                from ..conversation.background_delivery import flush_attention

                # 终态事务已暂停监控并登记一条提醒；在事务外立即发到监控原通道。
                flush_attention(agent, str(claim.run.get('job_id') or ''))
            return None
        if required_notice(agent, request) is not None:
            return dependencies.run_once(kwargs)
        check_background_admission()
        mark_running = partial(service.repository.mark_run_running, claim.run_id, claim.claim_id, now=now)
        if skill_refs := claim.run.get('skill_refs'):
            if not claim.run.get('started_at'):
                skill_refs, skill_error = service.resolve_skill_references(claim.run)
                if skill_error:
                    def reject():
                        close_unstarted_task(service, claim.run, now=now)
                        terminal = service.finish(claim, status='failed', error_code=skill_error,
                            error_message='本轮未开始。请核对监控选择的 Skill 或能力包是否仍可用。', now=now)
                        if terminal is not None:
                            service.conversation_store.wakes.mark_handled(signal.wake_signal_id, now=now)

                    commit_transition_gate(reject, owner=request.thread_id, watermark=claim.run_id, settle=False)
                    return None
                mark_running = partial(mark_running, skill_refs=skill_refs)
            # 唤醒可能早于实际开工。首次选定随 started_at 一起提交，续跑沿原 run 读取。
            wake = request.wake_signal
            wake = {**wake, 'metadata': {**wake['metadata'], 'scheduler_skill_refs': skill_refs}}
            kwargs = {**kwargs, 'wake_signal': wake}
            request = replace(request, wake_signal=wake)
        if claim.run.get("postcheck") and not claim.run.get("started_at") and "execution_root_ref" not in claim.run:
            ref = _capture_execution_root(agent, service, claim.run, request)
            mark_running = partial(mark_running, execution_root_ref=ref)
        # 开始记录与交接批准共用提交门，业务执行不持有该提交责任。
        commit_transition_gate(mark_running, owner=request.thread_id, watermark=claim.run_id, settle=False)
        if is_interrupted():
            raise InterruptedError("定时任务在进入执行前已被中断")
        check_background_admission()
        if claim.run.get('execution_target') is not None:
            try:
                # 固定脚本不选模、不创建提示；只有失败修复或必要通知才进入原模型入口。
                def notify(work):
                    with scheduled_direct_model_scope(agent, service, claim, request):
                        return dependencies.run_once(work)

                return execute_scheduled_target(agent, service, claim, signal, kwargs, notify=notify,
                                                on_quiet_close=on_quiet_close)
            except BaseException:
                _release_interrupted_target(agent, claim)
                raise
        if not claim.run.get("use_llm", True):
            from .tool_work import execute_scheduled_tool
            with scheduled_direct_model_scope(agent, service, claim, request):
                return execute_scheduled_tool(agent, service, claim, signal, kwargs, notify=dependencies.run_once)
        if claim.run.get('pre_script') and str(claim.run.get('trigger') or '') != 'failure_investigation':
            # 先跑脚本：没打印就安静结束；有输出或出错才把结果交给本轮模型。
            with scheduled_direct_model_scope(agent, service, claim, request):
                proceed, kwargs = admit_pre_script_work(agent, service, claim, signal, run_kwargs=kwargs)
            if not proceed:
                return None
        work_kwargs = _inject_failure_investigation_context(kwargs, claim.run)
        admission = admit_prechecked_work(agent, service, claim, signal, run_kwargs=work_kwargs, now=now, notify=dependencies.run_once)
        if admission is True:
            if claim.run.get('pre_script'):
                from .script_repair import repair_turn

                return repair_turn(claim, dependencies.run_once, work_kwargs)
            return dependencies.run_once(work_kwargs)
        return admission if admission is not False else None

    def terminal_task(kwargs):
        from ..conversation.runtime import _run_request
        # 已保存结果仍有原投递义务；只进入同一收口器，取消仍由 sender 抑制。
        if scheduled_target_outcome(agent, _run_request(kwargs)) is not None:
            return False
        return dependencies.terminal_task(kwargs)

    return replace(dependencies, run_once=run_work, terminal_task=terminal_task)


def _capture_execution_root(agent, service, run, request):
    """沿实际工具工作目录裁决，在 started 事务外读取根目录身份。"""
    from ..agent_core.runtime.loop_models import RunParams
    from ..agent_core.tool_runtime_ledger import write_boundary_with_runtime_ledger
    from ..conversation.runtime import _background_task_attributes
    from ..runtime_errors import DataCorruptionError
    from .execution_policy import scheduled_business_context
    from .postcheck import snapshot_execution_root

    execution = run.get("execution")
    if isinstance(execution, dict) and "cwd" in execution:
        return snapshot_execution_root(execution["cwd"])
    try:
        thread = service.conversation_store.threads.require(run["thread_id"])
        params = RunParams(
            task_id=run["run_id"], run_id=run["run_id"],
            source="scheduler_tool" if run.get("execution_target") or not run.get("use_llm", True) else "background_main_agent",
            task_attributes=_background_task_attributes(thread.thread_id, request, agent, thread=thread),
            business_context=scheduled_business_context(agent, run),
        )
        boundary = write_boundary_with_runtime_ledger(agent, params) or {}
        cwd = boundary.get("execution_cwd") or getattr(getattr(agent, "tools", None), "workspace_root", None)
        return snapshot_execution_root(cwd)
    except (OSError, ValueError, KeyError, DataCorruptionError):
        # 先记录未能取得身份，结案时仍按同一事实报告 unknown。
        return None


def _inject_failure_investigation_context(kwargs: dict, run: dict) -> dict:
    """为 failure_investigation 唤醒注入有界（<= 4096 字节）失败上下文到模型提示中。"""
    if str(run.get("trigger") or "") != "failure_investigation":
        return kwargs
    failure_context = run.get("failure_context")
    if not isinstance(failure_context, dict):
        return kwargs
    raw = json.dumps(failure_context, ensure_ascii=False, indent=2)
    encoded = raw.encode("utf-8")
    if len(encoded) > 4096:
        raw = encoded[:4096].decode("utf-8", errors="ignore")
    updated = dict(kwargs)
    wake = updated.get("wake_signal")
    block = (
        "\n\n[failure_context]\n"
        f"{raw}\n"
        "请只读核查上述失败上下文、历史日志与相关产物，总结根因与修复建议，不要重跑原业务副作用。"
    )
    if isinstance(wake, dict):
        metadata = dict(wake.get("metadata") or {})
        base_prompt = str(metadata.get("scheduler_prompt") or run.get("prompt") or "").strip()
        metadata["scheduler_prompt"] = f"{base_prompt}{block}".strip()
        updated["wake_signal"] = {**wake, "metadata": metadata}
    elif hasattr(wake, "metadata") and isinstance(wake.metadata, dict):
        metadata = dict(wake.metadata)
        base_prompt = str(metadata.get("scheduler_prompt") or run.get("prompt") or "").strip()
        metadata["scheduler_prompt"] = f"{base_prompt}{block}".strip()
        updated["wake_signal"] = replace(wake, metadata=metadata)
    return updated


# LLM: 调用点须已等 worker 交回；清理只处理 quiescent attempt，失败记录类型且不掩盖原异常。
# 函数用途: 定时目标异常交回后释放已失权的工具资源，UNKNOWN 与执行锁仍由原生命周期守护。
def _release_interrupted_target(agent, claim) -> None:
    import logging

    repo = getattr(getattr(agent, 'subagents', None), 'runtime_db', None)
    if repo is None:
        return
    try:
        row = repo.main_agent_run_for_task(claim.run_id)
        if row is None or not row['current_attempt_id']:
            return
        repo.release_terminal_attempt_operations(str(row['current_attempt_id']),
            reason='scheduled_target_interrupted_after_authority_close')
    except (OSError, sqlite3.Error, RuntimeError, KeyError, ValueError) as exc:
        logging.getLogger(__name__).warning('terminal attempt release failed: %s', type(exc).__name__)


# 调度核准本轮当前定义，脚本在实际启动前还要复核来源与内容摘要。
# 函数用途: 通过原工具执行器运行固定资产，保留审批、取消、归档、当前权限上限和 attempt 结算。
def _execute_target_tool(agent, params, target, *, on_target_start=None):
    from ..agent_core._tool_loop_service import _record_tool_call
    from ..agent_core.host_turn_scope import host_turn_scope
    from ..agent_core.tool_call_runtime import (
        ScheduledScriptDispatch,
        ToolCallRuntimeRequest,
        execute_traced_tool_call,
    )
    from ..agent_core.tool_loop.round_execution import ToolCallExecuteParams, ToolCallRecordParams
    from ..agent_core.tool_only_execution import _tool_only_params
    from ..common.cancellation import CancellationToken
    from ..concurrency.interrupt import is_interrupted, register_interrupt_callback
    from ..io.sqlite_scope import sqlite_owner_lane
    from ..settings.model_scope import model_dependencies_scope, prepare_host_tool_dependencies
    from ..settings.owner_permission_config import ApprovalModeError
    from ..tooling.runtime_contracts import ToolCall
    from ..workflows.datasource_runtime import bind_asset_im_notifier
    from .execution_policy import (
        ExecutionTargetError,
        normalize_execution_target,
        resolve_script_definition,
    )

    name = 'scripts'
    target = normalize_execution_target(target, require_reference=False)
    if target is None:
        raise ExecutionTargetError('未提供定时脚本目标，本轮未执行。请核对监控配置。',
                                   error_code='SCHEDULER_EXECUTION_TARGET_UNAVAILABLE')
    try:
        dependencies = prepare_host_tool_dependencies(agent, name, 'run')
    except ApprovalModeError as exc:
        raise ExecutionTargetError(str(exc), error_code='SCHEDULER_EXECUTION_TARGET_UNAVAILABLE',
                                   reason='owner_tool_policy') from exc
    cancellation = CancellationToken(_external_check=is_interrupted)
    with (sqlite_owner_lane(agent.scheduler_repository.root), model_dependencies_scope(agent, dependencies),
          host_turn_scope(agent, params.root_user_prompt, params, reason='host_tool_work',
                          tool_rounds=1, conversation=False) as turn):
        bound = turn.params
        with register_interrupt_callback(cancellation.cancel), ExitStack() as scope:
            if is_interrupted():
                raise InterruptedError('定时资产执行已中断')
            snapshot = agent.tools.runtime_snapshot(allowed_tools=[name], run_id=bound.run_id)
            runtime = snapshot.runtime(name)
            if runtime is None:
                raise ExecutionTargetError('定时执行目标工具当前不可用', error_code='SCHEDULER_EXECUTION_TARGET_UNAVAILABLE')
            if getattr(runtime.handler, 'owner_home', None) != agent.home_paths.owner_home_dir:
                raise ExecutionTargetError('执行目标 owner 不一致', error_code='SCHEDULER_EXECUTION_TARGET_UNAVAILABLE')
            original_snapshot = snapshot
            tool = copy(runtime.handler)
            # 只有 scheduler 冻结的结果出口可通知，不能按当前会话另发一条。
            tool.im_notifier = None
            scope.enter_context(bind_asset_im_notifier(tool.owner_home, lambda _notice: 'suppressed'))
            # 仅替换本次 handler；名称、可用性、schema 和授权策略原样保留。
            snapshot = replace(snapshot, runtimes=tuple(replace(item, handler=tool) if item.model_spec.name == name else item
                for item in snapshot.runtimes))
            arguments = {'action': 'run', 'script_id': target['asset_id'],
                'inputs': deepcopy(target['input_ref']['inputs'])}
            call = ToolCall(call_id=f'host-tool-{params.request_id}', tool_name=name, arguments=arguments,
                source_protocol='text', schema_hash=runtime.model_spec.schema_hash,
                run_id=bound.run_id, turn_id=bound.request_id, attempt_id=bound.attempt_id)

            def prepare_target():
                from ..assets.script_effects import script_effects
                from ..tooling.executor import _operation_identity

                current, definition = resolve_script_definition(agent, target, tool)
                tool.scheduled_script = (current['asset_id'], definition.get('source_scope', 'owner'),
                                         current['execution_definition_ref']['definition_sha256'])
                if on_target_start is not None:
                    on_target_start(current, script_effects(definition), _operation_identity(call, runtime))

            loop = _tool_only_params(bound, snapshot, cancellation, name)
            outputs = []
            execution = execute_traced_tool_call(ToolCallRuntimeRequest(agent,
                ToolCallExecuteParams(loop, 1, 1, call, actor='host'), call, outputs.append),
                scheduled_script=ScheduledScriptDispatch(tool, bound, original_snapshot, prepare_target))
            _record_tool_call(agent, ToolCallRecordParams(loop, 1, 1, execution.call, execution.result,
                execution_states=execution.states, actor='host'), live_prompt=False)
            if is_interrupted():
                raise InterruptedError('定时资产执行已中断')
            # 已确认失败的脚本要在同一任务上交给修复轮；业务结果另存 target_outcome。
            repairable = (target['kind'] == 'script' and on_target_start is not None
                          and execution.result.error_code != 'TOOL_OPERATION_OUTCOME_UNKNOWN')
            turn.runtime_status = 'ok' if execution.result.ok or repairable else 'failed'
            return execution, outputs[-1] if outputs else ''


# 函数用途: 以宿主身份经正常 scripts 工具入口跑一次先跑脚本（始终用最新代码，凭据只用监控绑定的系统）。
def _execute_pre_script_tool(agent, params, arguments, authority):
    from ..agent_core.host_turn_scope import UNSETTLED_HOST_ERRORS, host_turn_scope
    from ..common.cancellation import CancellationToken
    from ..concurrency.interrupt import is_interrupted
    from ..io.sqlite_scope import sqlite_connection_scope

    name = "scripts"
    cancellation = CancellationToken(_external_check=is_interrupted)
    with (sqlite_connection_scope(True),
          host_turn_scope(agent, params.root_user_prompt, params, reason="host_tool_work", tool_rounds=1,
                          conversation=False) as turn):
        try:
            return _pre_script_host_call(agent, params, arguments, turn, name, cancellation, authority)
        except (InterruptedError, *UNSETTLED_HOST_ERRORS):
            raise
        except Exception as exc:  # noqa: BLE001 - 宿主侧异常也交给模型排查
            from ..runtime_errors import compact_error_message

            # 宿主这一轮已经结束、结果交给模型；记成失败会让紧接着的模型轮无法在同一任务上开新执行轮。
            turn.runtime_status = "ok"
            return False, {"error_code": "SCHEDULER_PRE_SCRIPT_FAILED",
                           "error_message": compact_error_message(exc)[:1024]}


# 函数用途: 在已绑定的宿主执行轮里调用一次 scripts run 并记账；返回 (是否成功, 结构化结果)。
def _pre_script_host_call(agent, params, arguments, turn, name, cancellation, authority):
    from ..agent_core._tool_loop_service import _record_tool_call
    from ..agent_core.tool_call_runtime import (
        ScheduledScriptDispatch,
        ToolCallRuntimeRequest,
        execute_traced_tool_call,
    )
    from ..agent_core.tool_loop.round_execution import ToolCallExecuteParams, ToolCallRecordParams
    from ..agent_core.tool_only_execution import _tool_only_params
    from ..concurrency.interrupt import is_interrupted, register_interrupt_callback
    from ..io.sqlite_scope import release_idle_scope_connections, sqlite_connection_scope
    from ..tooling.runtime_contracts import ToolCall
    from ..workflows.datasource_runtime import bind_asset_im_notifier

    bound = turn.params
    with register_interrupt_callback(cancellation.cancel), ExitStack() as scope:
        if is_interrupted():
            raise InterruptedError("先跑脚本已中断")
        snapshot = agent.tools.runtime_snapshot(allowed_tools=[name], run_id=bound.run_id)
        runtime = snapshot.runtime(name)
        if runtime is None:
            turn.runtime_status = "ok"
            return False, {"error_code": "SCHEDULER_PRE_SCRIPT_UNAVAILABLE",
                           "error_message": "固定脚本工具当前不可用，先跑脚本未运行。"}
        tool = copy(runtime.handler)
        # 只给这次宿主复制的处理器，不能由工具参数、运行来源或同轮模型调用继承。
        dispatch = ScheduledScriptDispatch(tool, bound, snapshot, partial(setattr, tool, "pre_script_authority", authority))
        # 先跑脚本的结果只交给本轮；不能按当前会话另发资产通知。
        tool.im_notifier = None
        scope.enter_context(bind_asset_im_notifier(tool.owner_home, lambda _notice: "suppressed"))
        snapshot = replace(snapshot, runtimes=tuple(
            replace(item, handler=tool) if item.model_spec.name == name else item for item in snapshot.runtimes))
        call = ToolCall(call_id=f"host-pre-script-{params.request_id}", tool_name=name, arguments=arguments,
                        source_protocol="text", schema_hash=runtime.model_spec.schema_hash,
                        run_id=bound.run_id, turn_id=bound.request_id, attempt_id=bound.attempt_id)
        loop = _tool_only_params(bound, snapshot, cancellation, name)
        outputs: list = []
        # 监控线程独立于规划线程。宿主准备、工具复核并执行、返回后记账各看自己的文件。
        release_idle_scope_connections()
        with sqlite_connection_scope(False):
            execution = execute_traced_tool_call(ToolCallRuntimeRequest(
                agent, ToolCallExecuteParams(loop, 1, 1, call, actor="host"), call, outputs.append),
                scheduled_script=dispatch)
        _record_tool_call(agent, ToolCallRecordParams(loop, 1, 1, execution.call, execution.result,
                                                      execution_states=execution.states, actor="host"), live_prompt=False)
        if is_interrupted():
            raise InterruptedError("先跑脚本已中断")
        # 脚本失败是交给模型的结果，不是这轮宿主执行失败；记成失败会让紧接着的模型轮无法在同一任务上开新执行轮。
        turn.runtime_status = "ok"
        result = execution.result
        output = getattr(result, "output", None)
        details = (getattr(result, "metadata", None) or {}).get("handler_details")
        if isinstance(details, dict):
            # 展示正文可能被归档成预览加引用；结构化回执才有准确的退出码与报错。
            code = "" if result.ok else str(details.get("error_code") or getattr(result, "error_code", "") or "")
            return bool(result.ok), {**details, **({"error_code": code} if code else {})}
        envelope = getattr(result, "result_envelope", None)
        if isinstance(envelope, dict) and not isinstance(output, dict):
            try:
                loaded = json.loads(output) if isinstance(output, str) else None
            except ValueError:
                loaded = None
            if not isinstance(loaded, dict):
                output = {**envelope, **({"error_message": output} if isinstance(output, str) and output else {})}
        return bool(result.ok), output


# 函数用途: 先跑脚本这一次宿主工具调用的运行参数；与本轮同一 run/task/请求号（后台运行绑定只认这一个身份）。
def _pre_script_params(agent, service, claim, kwargs):
    from ..agent_core.runtime.loop_models import RunParams
    from ..conversation.background_execution import _BackgroundRunControl
    from ..conversation.runtime import (
        _background_task_attributes,
        _background_thread_workspace_ref,
        _run_request,
    )
    from .execution_policy import scheduled_business_context

    thread = service.conversation_store.threads.require(claim.run["thread_id"])
    params = RunParams(request_id=claim.run_id, run_id=claim.run_id, task_id=claim.run_id,
        source="scheduler_tool", root_user_prompt=claim.run["name"],
        conversation_task_binding_callback=_BackgroundRunControl(
            claim.run_id, None, workspace_ref=_background_thread_workspace_ref(agent, thread)),
        task_attributes=_background_task_attributes(thread.thread_id, _run_request(kwargs), agent, thread=thread),
        write_boundary={"task_id": claim.run_id})
    return replace(params, business_context=scheduled_business_context(agent, claim.run))


def _verify_monitor_origin(agent, service, run, scope):
    from ..conversation.execution_threads import EXECUTION_ORIGIN_KEY
    from ..conversation.host_actor import HostActorError, background_host_actor
    from ..user_space.task_credential_storage import CredentialInputError

    actor = background_host_actor(agent, scope.thread_id, scope.root_task_id)
    if run.get('creator') in (None, {'local': True}):
        owner = run['owner']
        if owner['provider'] == 'feishu' and owner['kind'] == 'user':
            # 私聊的本人身份在选卡和取用时都经原审批接收人核验。
            return
        if owner['provider'] != 'local' or (run.get('creator') is None and not owner_managed_monitor(service, run)):
            raise CredentialInputError('CREDENTIAL_NOT_AUTHORIZED', '旧监控缺少创建人和可核验的归属记录，脚本未启动。请本人在原会话确认监控归属。',
                                       stage='monitor_authority')
        expected = local_execution_origin(service, run)
        thread = service.conversation_store.threads.require(scope.thread_id)
        # 本机用户没有外部身份：在原聊天里跑，或在从原聊天分出来的会话里跑，都要对得上冻结的来源。
        if actor is not None or (thread.thread_id != run['origin_thread_id']
                                 and thread.metadata.get(EXECUTION_ORIGIN_KEY) != expected):
            raise HostActorError('CHANNEL_ACTOR_IDENTITY_CONFLICT')
        return
    expected = scheduled_execution_metadata(service, run)[EXECUTION_ORIGIN_KEY]
    if (actor is None or actor.source_thread_id != expected['source_thread_id']
            or actor.binding() != expected['binding'] or actor.entry_request_id != expected['operation_key']):
        raise HostActorError('CHANNEL_ACTOR_IDENTITY_CONFLICT')


def _pre_script_authority(agent, service, claim, scope):
    """以仍在先跑阶段的原认领和冻结来源核验调用，不能借用同任务的后续模型轮。"""
    from ..conversation.host_actor import HostActorError
    from ..user_space.task_credential_storage import CredentialInputError
    from .repository import (
        SchedulerConflictError,
        SchedulerNotFoundError,
        SchedulerStateError,
        _claim_matches,
    )

    run = service.repository.get_active_run(claim.run_id)
    if claim.run.get('owner') != service.repository.owner or (run and run.get('owner') != claim.run.get('owner')):
        raise CredentialInputError('CREDENTIAL_NOT_AUTHORIZED', '监控与本轮认领的所有者不一致，脚本未启动。请本人在原会话确认应由哪个空间运行监控。',
                                   stage='monitor_authority')
    if not run or not _claim_matches(run, claim.claim_id):
        raise CredentialInputError('CREDENTIAL_TASK_NOT_ACTIVE', '本轮认领已失效，脚本未启动，无需操作。', stage='monitor_authority')
    if run.get('cancel_requested_at'):
        raise CredentialInputError('CREDENTIAL_TASK_NOT_ACTIVE', '本轮已请求停止，脚本未启动，无需操作。', stage='monitor_authority')
    if run['status'] != 'running' or (run.get('pre_script_observation') or {}).get('status') != 'started':
        raise CredentialInputError('CREDENTIAL_TASK_NOT_ACTIVE', '本轮已不在先跑脚本阶段，未启动新脚本，无需操作。', stage='monitor_authority')
    if (scope.agent_kind != 'main' or scope.root_task_id != claim.run_id or scope.run_id != claim.run_id
            or scope.thread_id != run['thread_id'] or run['run_id'] != claim.run_id):
        raise CredentialInputError('CREDENTIAL_NOT_AUTHORIZED', '执行任务或会话与监控认领不一致，脚本未启动。请在原会话核对本轮执行记录。',
                                   stage='monitor_authority')
    if any(run.get(key) != claim.run.get(key) for key in (
            'job_id', 'owner', 'creator', 'thread_id', 'origin_thread_id', 'pre_script',
            'credential_targets', 'credential_bindings')):
        raise CredentialInputError('CREDENTIAL_NOT_AUTHORIZED', '本轮监控定义或绑定与认领快照不一致，脚本未启动。请在原会话核对监控设置。',
                                   stage='monitor_authority')
    try:
        _verify_monitor_origin(agent, service, run, scope)
    except HostActorError as exc:
        raise CredentialInputError(exc.error_code, f'监控脚本未启动。{exc}请本人在原会话确认监控归属。',
                                   stage='monitor_authority') from exc
    if run.get('credential_targets') and 'credential_bindings' not in run:
        from ..user_space.task_credentials import legacy_monitor_cards

        try:
            bindings = service.repository.adopt_legacy_monitor_cards(
                run, claim.claim_id, partial(legacy_monitor_cards, agent, scope, run))
        except (SchedulerConflictError, SchedulerNotFoundError, SchedulerStateError) as exc:
            if exc.error_code == 'SCHEDULER_OWNER_MISMATCH':
                raise CredentialInputError('CREDENTIAL_NOT_AUTHORIZED', '监控与本轮认领的所有者不一致，脚本未启动。请本人在原会话确认应由哪个空间运行监控。',
                                           stage='monitor_authority') from exc
            if isinstance(exc, SchedulerStateError) and exc.error_code != 'SCHEDULER_CONFLICT':
                raise
            raise CredentialInputError('SCHEDULER_CONFLICT', '监控已修改或本轮认领已改变，脚本未启动。无需操作，后续按最新设置执行。',
                                       stage='monitor_adoption') from exc
        # 只更新本次工具私有副本，让后续目标和解密复核继续比对同一快照。
        claim.run['credential_bindings'] = bindings
        run['credential_bindings'] = bindings
    return run


# 函数用途: 运行先跑脚本并得到观察；凭据只取监控创建或修改时绑定的系统，脚本运行时不能自己挑。
def observe_pre_script(agent, service, claim, kwargs) -> dict[str, object]:
    import threading

    from ..agent_core.host_turn_scope import UNSETTLED_HOST_ERRORS
    from ..agent_core.runtime_mixin import current_prompt_scope
    from ..concurrency.interrupt import register_interrupt_callback
    from .pre_script import observation_from_result

    run = claim.run
    # 旧预约没有目标快照，不能拿后来修改的监控授权，也不能让旧脚本自己选卡。
    arguments: dict[str, object] = {"action": "run", "script_id": str(run["pre_script"]),
                                    "inputs": deepcopy(run.get("pre_script_inputs") or {}),
                                    "credentials": deepcopy(run.get("credential_targets") or [])}
    params = _pre_script_params(agent, service, claim, kwargs)
    early = threading.Event()
    try:
        with register_interrupt_callback(early.set):
            future = service.monitor_pool.submit(
                agent.home_paths.owner_home_dir, run["job_id"], claim.run_id,
                partial(_run_with_claim_interrupts, _claim_interrupt_names(kwargs), early,
                        partial(_execute_pre_script_tool, agent, params, arguments,
                                partial(_pre_script_authority, agent, service, replace(claim, run=dict(run))))),
                run_params=params, bind_run_params=partial(current_prompt_scope, agent, params.root_user_prompt, conversation=False))
            result = external_result(future)
        if isinstance(result, dict) and result.get("status") == "skipped":
            return {**result, "status": "skipped"}
        ok, output = result
    except (InterruptedError, *UNSETTLED_HOST_ERRORS):
        # 结果未确认的宿主错误留给原认领的未结路径；本轮重来时 started 观察会变成"中断、结果未知"交给模型。
        raise
    except Exception as exc:  # noqa: BLE001 - 宿主侧失败也交给模型排查，不能当成"没新东西"
        from ..runtime_errors import compact_error_message

        return {"status": "failed", "exit_code": None, "stdout": "", "stderr_tail": "",
                "error_code": "SCHEDULER_PRE_SCRIPT_FAILED", "error_message": compact_error_message(exc)[:1024],
                "observed_at": time.time()}
    return observation_from_result(ok, output)


# 函数用途: 先跑脚本没打印时直接收口本轮：完成、静默投递、不叫模型。
def _finish_quiet_pre_script(agent, service, claim, signal) -> None:
    from ..conversation.task_run_closeout import settle_terminal_task_run

    now = time.time()
    tasks = service.conversation_store.tasks
    if tasks.update_status({"task_id": claim.run_id, "status": "completed", "expected_status": "active", "now": now}) is None:
        link = tasks.load(claim.run_id)
        if link is not None and str(link.status or "") != "completed":
            # 脚本跑完前用户停了或删了监控：交给原中断收口，不能记成"完成"。
            raise InterruptedError("先跑脚本这一轮已被停止")
    terminal = service.finish(claim, status="done", delivery_status="suppressed",
                              delivery_reason="pre_script_quiet", model_call_count=0, now=now)
    if terminal is not None:
        service.conversation_store.wakes.mark_handled(signal.wake_signal_id, now=now)
        settle_terminal_task_run(getattr(getattr(agent, "subagents", None), "runtime_db", None),
                                 service.conversation_store, task_id=claim.run_id)


# LLM: 先记 started 再跑脚本；重启续跑看到 started 只当结果未知交给模型，绝不自动重跑脚本。
# 函数用途: 决定本轮是否需要模型；返回 (是否继续模型轮, 注入结果后的参数)。
def admit_pre_script_work(agent, service, claim, signal, *, run_kwargs: dict) -> tuple[bool, dict]:
    if not str(claim.run.get("pre_script") or "").strip():
        return True, run_kwargs
    observation = claim.run.get("pre_script_observation")
    if observation is None:
        service.repository.record_pre_script(claim.run_id, claim.claim_id, {"status": "started", "observed_at": time.time()})
        observation = observe_pre_script(agent, service, claim, run_kwargs)
        if observation.get("status") != "skipped":
            observation = service.repository.record_pre_script(claim.run_id, claim.claim_id, observation)
    elif observation.get("status") == "started":
        observation = service.repository.record_pre_script(
            claim.run_id, claim.claim_id, {"status": "interrupted", "observed_at": time.time()})
    if observation.get("status") == "skipped":
        _close_skipped_target_claim(service, claim, signal, response=json.dumps(observation, ensure_ascii=False),
                                    error_code=str(observation.get("error_code") or "SCHEDULER_MONITOR_POOL_FULL"))
        return False, run_kwargs
    if (observation.get("status") == "failed" and observation.get("started") is False
            and observation.get("error_code") == "SCHEDULER_CONFLICT"):
        # 选卡期间用户修改监控；保留未启动回执，原认领仍有效才关闭任务和唤醒。
        active = service.repository.get_active_run(claim.run_id)
        if active and active.get("cancel_requested_at"):
            raise InterruptedError("先跑脚本这一轮已被停止")
        _close_skipped_target_claim(service, claim, signal, response="", error_code="SCHEDULER_CONFLICT",
                                    superseded=True)
        return False, run_kwargs
    if observation.get("status") == "quiet":
        _finish_quiet_pre_script(agent, service, claim, signal)
        return False, run_kwargs
    from .pre_script import inject_pre_script_context

    return True, inject_pre_script_context(run_kwargs, claim.run, observation)


# LLM: 只读原后台绑定，名称与run_claimed一致；复制ContextVar不等于复制线程中断注册。
# 函数用途: 将当前片的请求或委派回合名、准确claim名交给监控worker。
def _claim_interrupt_names(kwargs) -> tuple[str, ...]:
    from ..conversation.background_claim import _host_delivery_bound_turn
    from ..conversation.claim_execution_binding import current_claim_execution
    from ..conversation.control_commands import (
        conversation_request_interrupt_name,
        session_task_interrupt_name,
    )
    from ..conversation.run_claim import conversation_claim_interrupt_name

    names = []
    bound = _host_delivery_bound_turn(kwargs)
    task_id = str(kwargs.get('task_id') or '').strip()
    if bound:
        names.append(session_task_interrupt_name(bound))
    elif task_id:
        names.append(conversation_request_interrupt_name(task_id))
    execution = current_claim_execution()
    if execution is not None and execution.claim_id:
        names.append(conversation_claim_interrupt_name(execution.claim_id))
    return tuple(names)


# LLM: 登记必须覆盖实际回调；ExitStack退出清旗，不能让复用线程继承上一片的停止。
# 函数用途: 在worker上恢复原片的中断名，并拒绝排队或登记之前已接受的停止。
def _run_with_claim_interrupts(names, early, callback):
    from ..concurrency.interrupt import is_interrupted, register_interruptible

    with ExitStack() as stack:
        for name in names:
            stack.enter_context(register_interruptible(name))
        if early.is_set() or is_interrupted():
            raise InterruptedError('定时资产执行已中断')
        return callback()


def _close_skipped_target_claim(service, claim, signal, *, response, error_code, superseded=False):
    now = time.time()
    delivery = {'delivery_status': 'suppressed', 'delivery_reason': 'superseded', 'model_call_count': 0} if superseded else {}
    if service.finish(claim, status='skipped', response=response, error_code=error_code, now=now, **delivery) is None:
        return
    service.conversation_store.tasks.update_status({
        'task_id': claim.run_id,
        'status': 'cancelled',
        'expected_status': 'active',
        'now': now,
    })
    close_scheduled_successor_links(service.conversation_store, run_id=claim.run_id,
                                    thread_id=claim.run.get('thread_id'), status='cancelled', now=now)
    service.conversation_store.wakes.mark_handled(signal.wake_signal_id, now=now)


# LLM: 业务仅执行一次，原claim停止传入worker且返回后重查；仅在真实 worker 退出后清理终态工具资源，异常不掩盖原中断。
# 函数用途: 执行固定目标并沿原TaskLink、终态和冻结通知收口，保留相同运输身份且不重跑业务。
def execute_scheduled_target(agent, service, claim, signal, kwargs, *, notify=None, on_quiet_close=None):
    import threading

    from ..agent_core.model.call_runtime import model_call_ledger
    from ..agent_core.runtime.loop_models import RunParams
    from ..concurrency.interrupt import is_interrupted, register_interrupt_callback
    from ..conversation.background_execution import _BackgroundRunControl
    from ..conversation.runtime import (
        _background_task_attributes,
        _background_thread_workspace_ref,
        _run_request,
    )
    from .schedule import ScheduleValidationError

    prior = scheduled_target_outcome(agent, _run_request(kwargs))
    if prior is not None:
        if prior.get('repair_waiting_for_supply') is True and notify is not None:
            # 只恢复尚未进入模型的修复步骤。先按原领取清标记，不能因之后的投递重试再做修复。
            prior = dict(prior)
            del prior['repair_waiting_for_supply']
            service.repository.record_rule_result(claim.run_id, claim.claim_id, claim.run.get('structured_result'),
                                                  target_outcome=prior)
            return _repair_or_finish_target(agent, service, claim, signal, kwargs, prior,
                claim.run.get('structured_result'), claim.run.get('model_call_count', 0), notify,
                on_quiet_close=on_quiet_close)
        return _finish_target_execution(agent, service, claim, signal, kwargs, prior['response'],
            ok=prior['status'] == 'succeeded', code=prior['error_code'], count=claim.run.get('model_call_count', 0),
            error_message=prior.get('error_message', ''), on_quiet_close=on_quiet_close)
    from ..settings.thread_model_selection import _require_owner

    thread = service.conversation_store.threads.require(claim.run['thread_id'])
    _require_owner(agent, thread)
    origin_id = claim.run.get('origin_thread_id') or thread.thread_id
    if origin_id != thread.thread_id:
        _require_owner(agent, service.conversation_store.threads.require(origin_id))
    params = RunParams(request_id=claim.run_id, run_id=claim.run_id, task_id=claim.run_id,
        source='scheduler_tool', root_user_prompt=claim.run['name'],
        conversation_task_binding_callback=_BackgroundRunControl(
            claim.run_id, None, workspace_ref=_background_thread_workspace_ref(agent, thread)),
        task_attributes=_background_task_attributes(thread.thread_id, _run_request(kwargs), agent, thread=thread),
        write_boundary={'task_id': claim.run_id})
    script_receipt = None
    script_facts = {}

    def record_start(current, effects, operation):
        service.repository.record_target_start(claim.run_id, claim.claim_id, current, effects, operation)
        # 原 worker 返回后读取同一次开工事实；脚本执行中的新编辑不属于这次结果。
        script_facts.update(script_id=current['asset_id'], script_effects=effects)

    try:
        from .execution_policy import scheduled_business_context

        params = replace(params, business_context=scheduled_business_context(agent, claim.run))
        from ..agent_core.runtime_mixin import current_prompt_scope
        if is_interrupted():
            raise InterruptedError('定时资产执行已中断')
        early = threading.Event()
        # 先在claim线程记住早到停止，再移交；等待真实worker退出后才交回原收口链。
        with register_interrupt_callback(early.set):
            future = service.monitor_pool.submit(agent.home_paths.owner_home_dir, claim.run['job_id'], claim.run_id,
                partial(_run_with_claim_interrupts, _claim_interrupt_names(kwargs), early,
                    partial(_execute_target_tool, agent, params, claim.run['execution_target'], on_target_start=record_start)),
                run_params=params, bind_run_params=partial(current_prompt_scope, agent, params.root_user_prompt,
                                                          conversation=False))
            result = external_result(future)
        if is_interrupted():
            raise InterruptedError('定时资产执行已中断')
        if isinstance(result, dict) and result.get('status') == 'skipped':
            _close_skipped_target_claim(
                service,
                claim,
                signal,
                response=json.dumps(result),
                error_code=result['error_code'],
            )
            return
        else:
            execution, output = result
    except ScheduleValidationError as exc:
        code = getattr(exc, 'error_code', 'SCHEDULER_EXECUTION_TARGET_UNAVAILABLE')
        reason = getattr(exc, 'reason', '')
        detail = {'error_code': code, 'reason': reason}
        if reason in ('target_missing', 'workflow_retired'):
            detail.update(error_message=str(exc), effect_outcome='not_started',
                          next_action='choose_monitor_target_or_pause')
        elif reason == 'owner_tool_policy':
            detail.update(error_message=str(exc), effect_outcome='not_started', started=False)
        ok, output = False, json.dumps(detail, ensure_ascii=False)
    else:
        ok, code = execution.result.ok, execution.result.error_code or ''
        if not ok:
            # 展示输出可能只有预览。以工具回执区分排队超时和脚本运行中超时。
            script_receipt = (getattr(execution.result, 'metadata', None) or {}).get('handler_details')
        if not ok and notify is not None:
            from ..conversation.host_notification_scope import notification_scope
            from ..conversation.required_user_action import (
                freeze_tool_notice,
                required_action_from_result,
            )
            if required_action_from_result(execution.result) is not None:
                request = _run_request(kwargs)
                with notification_scope(agent, request):
                    if freeze_tool_notice(agent, request, execution.result):
                        return notify(kwargs)
    usage = model_call_ledger(agent).cumulative_summary(run_id=claim.run_id)
    count = int(usage['physical_model_attempt_count']) if usage is not None else 0
    # 只有成功且没有模型消耗时才把零计数折进结果提交；失败/非零仍先落账。
    # 已不再重读脚本，原 record_rule_result 事务内仍会核验准确领取。
    merge_zero = ok and count == 0
    if not merge_zero:
        service.repository.record_target_usage(claim.run_id, claim.claim_id, count)
    try:
        parsed = json.loads(output)
    except (ValueError, TypeError):
        if ok:
            if merge_zero:
                service.repository.record_target_usage(claim.run_id, claim.claim_id, count)
            raise
        parsed = output
    message, error_line = ('', '') if ok else tool_failure_detail(parsed)
    exit_code = parsed.get('exit_code') if isinstance(parsed, dict) and type(parsed.get('exit_code')) is int else None
    resolved_code = '' if ok else (code or 'SCHEDULER_EXECUTION_TARGET_FAILED')
    if not ok and not message:
        message = f'定时执行目标失败（{resolved_code}）'
    outcome = {'schema': 'scheduler.target-outcome.v1', 'run_id': claim.run_id,
        'status': 'succeeded' if ok else 'failed', 'response': output,
        'error_code': resolved_code, 'error_message': message if not ok else '',
        **({'error_line': error_line} if error_line else {}),
        **({'exit_code': exit_code} if exit_code is not None else {})}
    if not ok and isinstance(parsed, dict) and (
            parsed.get('reason') in ('target_missing', 'workflow_retired')):
        for extra_key in ('effect_outcome', 'next_action'):
            if extra_key in parsed:
                outcome[extra_key] = parsed[extra_key]
    elif script_facts:
        outcome['script'] = script_facts
    receipt = script_receipt if isinstance(script_receipt, dict) else parsed
    target = claim.run.get('execution_target')
    script_target = isinstance(target, dict) and target.get('kind') == 'script'
    if not ok and script_target and isinstance(receipt, dict):
        if type(receipt.get('started')) is bool:
            outcome['started'] = receipt['started']
        if type(receipt.get('exit_code')) is int:
            outcome['exit_code'] = receipt['exit_code']
    service.repository.record_rule_result(claim.run_id, claim.claim_id, parsed, target_outcome=outcome,
                                          model_call_count=0 if merge_zero else None)
    return _repair_or_finish_target(agent, service, claim, signal, kwargs, outcome, receipt, count, notify,
                                    on_quiet_close=on_quiet_close)


def _repair_or_finish_target(agent, service, claim, signal, kwargs, outcome, receipt, count, notify, *,
                             on_quiet_close=None):
    from ..agent_core.model.call_runtime import model_call_ledger

    ok = outcome['status'] == 'succeeded'
    if not ok and notify is not None and (claim.run.get('execution_target') or {}).get('kind') == 'script':
        from .pre_script import inject_pre_script_context, observation_from_result
        from .script_repair import repair_turn, script_failure

        current = service.repository.get_active_run(claim.run_id)
        if current and (failure := script_failure(current)):
            script_id, _ = failure
            observed = observation_from_result(False, receipt)
            observed['error_code'] = observed['error_code'] or outcome['error_code']
            try:
                report = repair_turn(claim, notify, inject_pre_script_context(kwargs, {'pre_script': script_id}, observed))
            except ScheduledModelDeferred:
                service.repository.record_rule_result(claim.run_id, claim.claim_id, current.get('structured_result'),
                    target_outcome={**outcome, 'repair_waiting_for_supply': True})
                raise
            except RuntimeError as exc:
                # 当前模型不能使用工具，仍要按脚本原始失败交给提醒，不能丢掉已落账的业务结果。
                if getattr(exc, 'error_code', '') != 'TOOL_PROTOCOL_CAPABILITY_UNAVAILABLE':
                    raise
            else:
                usage = model_call_ledger(agent).cumulative_summary(run_id=claim.run_id)
                if usage is not None:
                    service.repository.record_target_usage(claim.run_id, claim.claim_id, int(usage['physical_model_attempt_count']))
                return report
    return _finish_target_execution(agent, service, claim, signal, kwargs, outcome['response'],
        ok=ok, code=outcome['error_code'], count=count, error_message=outcome['error_message'],
        on_quiet_close=on_quiet_close)


def tool_failure_detail(receipt) -> tuple[str, str]:
    """从工具回执取脱敏说明和 stderr 的异常行，先整段脱敏再切行截断以避免拆断多行凭据。"""
    from ..common.log_redaction import redact_sensitive_text

    if not isinstance(receipt, dict):
        return redact_sensitive_text(str(receipt or '').strip())[:500], ''
    context = receipt.get('escalation_context')
    context = context if isinstance(context, dict) else {}
    breakpoint_info = receipt.get('breakpoint')
    breakpoint_info = breakpoint_info if isinstance(breakpoint_info, dict) else {}
    stderr = receipt.get('stderr_preview') or context.get('stderr_preview')
    raw = (receipt.get('error_message') or context.get('error_message') or stderr
           or receipt.get('error') or breakpoint_info.get('error_message') or receipt.get('message') or '')
    redacted = redact_sensitive_text(str(raw).strip())
    message = redacted[:500]
    if isinstance(raw, str) and raw in (
        receipt.get('stderr_preview'),
        context.get('stderr_preview'),
        breakpoint_info.get('error_message'),
    ):
        lines = [line.strip() for line in redacted.splitlines() if line.strip()]
        if len(lines) > 1:
            return message, lines[-1][:300]
    return message, ''


def _finish_target_execution(agent, service, claim, signal, kwargs, output, *, ok, code, count, error_message='',
                             on_quiet_close=None):
    from ..conversation.task_run_closeout import settle_terminal_task_run
    now = time.time()
    service.conversation_store.tasks.update_status({'task_id': claim.run_id, 'status': 'completed' if ok else 'abandoned',
        'expected_status': 'active', 'now': now})
    close_scheduled_successor_links(service.conversation_store, run_id=claim.run_id, thread_id=claim.run.get('thread_id'),
                                    status='completed' if ok else 'abandoned', now=now)
    try:
        commit = _commit_target_result(agent, service, claim, kwargs, output)
    except Exception as error:
        # 保存执行事实后仍抛出投递异常，沿原 wake attempt 记录、退避和有界重试。
        from ..runtime_errors import compact_error_message
        current = service.repository.get_active_run(claim.run_id)
        if current is None:
            raise
        outcome = {**current['target_outcome'], 'delivery_error_type': type(error).__name__,
            'delivery_error_message': compact_error_message(error),
            'delivery_next_action': 'retry_saved_result_delivery_without_execution'}
        service.repository.record_rule_result(claim.run_id, claim.claim_id,
            current.get('structured_result'), target_outcome=outcome)
        raise
    # P1-1：执行已结束就按执行结果收口本轮；外发失败只留同一冻结通知由唤醒单独有界重投，不占住本轮、不挡后续轮次。
    frozen = commit is not None and commit.outbox_frozen
    from .service import scheduler_terminal_status_for_task
    current_status = service.conversation_store.tasks.load(claim.run_id).status
    terminal_status = scheduler_terminal_status_for_task(current_status) or ('done' if ok else 'failed')
    if terminal_status == 'cancelled':
        code, error_message = 'SCHEDULED_TASK_CANCELLED', 'scheduled task cancelled before delivery'
    terminal = service.finish(claim, status=terminal_status, response=output,
        delivery_status='pending' if frozen else (commit.delivery_status if commit is not None else 'suppressed'),
        delivery_reason=(f'result_pending_delivery:{commit.delivery_status or "unknown"}' if frozen
                         else 'execution_target_result'), error_code=code,
        error_message=error_message, model_call_count=count, now=now)
    if terminal is not None and not frozen:
        service.conversation_store.wakes.mark_handled(signal.wake_signal_id, now=now)
    settle_terminal_task_run(getattr(getattr(agent, 'subagents', None), 'runtime_db', None), service.conversation_store, task_id=claim.run_id)
    from ..conversation.background_delivery import flush_attention
    flush_attention(agent, str(claim.run.get('job_id') or ''))
    if (on_quiet_close is not None and not frozen and terminal is not None
            and terminal.get('status') == 'done' and terminal.get('run_id') == claim.run_id
            and terminal.get('claim_epoch') == claim.run.get('claim_epoch')
            and terminal.get('wake_signal_id') == signal.wake_signal_id
            and terminal.get('delivery_status') in {'local_only', 'suppressed'}):
        on_quiet_close(terminal['run_id'])


def scheduled_target_outcome(agent, request):
    """只读取原run中由目标执行器写出的失败事实，不能由聊天或通知正文授权终态投递。"""
    if getattr(request, 'reason', '') != 'scheduled_job_due':
        return None
    run_id = str(getattr(request, 'task_id', '') or '')
    wake = getattr(request, 'wake_signal', None) or {}
    if not run_id or not isinstance(wake, dict) or wake.get('root_task_id') != run_id:
        return None
    repository = getattr(agent, 'scheduler_repository', None)
    run = repository.get_active_run(run_id, include_clock=False) if repository is not None else None
    if run is None and repository is not None:
        # P1-1：投递失败不再占住本轮——run 已按执行结果收口、投递记为 pending；同一唤醒重投时仍凭原终态行核对。
        run = repository.pending_delivery_terminal(run_id)
    if not isinstance(run, dict) or not run.get('execution_target'):
        return None
    thread_id = str(getattr(request, 'thread_id', '') or '')
    wake_id = str(wake.get('wake_signal_id') or '')
    if (not thread_id or thread_id != run.get('thread_id') or wake.get('thread_id') != thread_id
            or not wake_id or wake_id != run.get('wake_signal_id')):
        return None
    metadata = wake.get('metadata', {})
    if (wake.get('reason') != request.reason or not isinstance(metadata, dict)
            or metadata.get('scheduler_run_id') != run_id or metadata.get('scheduler_job_id') != run.get('job_id')):
        return None
    current = agent.conversation_store.wakes.pending_one(wake_id)
    if (current is None or current.thread_id != thread_id or current.root_task_id != run_id
            or current.reason != request.reason or current.metadata.get('scheduler_run_id') != run_id
            or current.metadata.get('scheduler_job_id') != run.get('job_id')):
        return None
    return target_outcome_for_run(run)


def target_outcome_for_run(run):
    facts = run.get('target_outcome')
    run_id = run.get('run_id')
    if run.get('trigger') == 'failure_retry' and run.get('retry_source_run_id'):
        receipt = (run.get('effect_receipts') or {}).get('target:execution')
        if receipt == {'run_id': run['retry_source_run_id'], 'status': 'succeeded'}:
            run_id = run['retry_source_run_id']
    if (not isinstance(facts, dict) or facts.get('schema') != 'scheduler.target-outcome.v1'
            or facts.get('run_id') != run_id or facts.get('status') not in {'failed', 'succeeded'}
            or not isinstance(facts.get('response'), str) or not isinstance(facts.get('error_code'), str)):
        return None
    return facts


def scheduled_target_failure(agent, request):
    outcome = scheduled_target_outcome(agent, request)
    return outcome if outcome is not None and outcome['status'] == 'failed' else None


# LLM: 零模型的定时结果（直接执行目标、工具规则）没有模型声明的通知意图；origin+explicit 下由宿主按结构化成败给出：
#   成功轮次没有对外事项（internal_only，内部成功），失败轮次必须告知（publish）。只读本 run 冻结策略与成败，不看正文。
# 函数用途: 给零模型定时结果补宿主公开意图；非 origin+explicit 返回 None，原 always/local/none 行为不变。
def scheduled_direct_public_receipt(agent, request, *, succeeded: bool) -> dict | None:
    from ..contracts.background_public_receipt import RESULT_SCHEMA
    from .delivery_policy import normalize_delivery

    run = execution_run(agent, request)
    delivery = normalize_delivery(run.get('delivery')) if run is not None else {}
    if delivery.get('mode') != 'origin' or delivery.get('reply_policy', 'always') != 'explicit':
        return None
    return {'schema': RESULT_SCHEMA, 'notification_intent': 'internal_only' if succeeded else 'publish'}


# LLM: 直接执行目标失败（含结果未确认）时，来源会话（origin 任一回执策略、local、none 的结果都落在这里）只收监控提醒：
#   首次失败或未确认、暂停、恢复各一条，同因后续轮次不再发（次数进 /status 与下一条提醒），不逐轮贴原始回执。
#   绑定外部目标（bound/multi/severity_routed）的结果另有收件人与级别路由，照原样投递；调查、采纳等宿主轮次不记提醒，也照原样。
# 函数用途: 判断本轮失败是否改由监控提醒告知（不发本轮原始结果）。
def scheduled_failure_told_by_attention(agent, request) -> bool:
    from .delivery_policy import normalize_delivery
    from .monitor_attention import attention_tracks

    run = execution_run(agent, request)
    if run is None or not attention_tracks({**run, 'status': 'failed'}):
        return False
    return normalize_delivery(run.get('delivery'))['mode'] in {'origin', 'local', 'none'}


# LLM: 仅装配原sender依赖；与redeliver_cached_wake共用上下文/幂等键函数，权限、冻结及canonical仍由原链裁决。
# 函数用途: 将一次固定资产结果交给原后台投递入口，避免初发硬编码run键而重投变成wake键。
def _commit_target_result(agent, service, claim, kwargs, output):
    from ..conversation.background_delivery import (
        BackgroundDeliveryDependencies,
        background_delivery_idempotency_key,
        record_background_response,
        resolve_delivery_channels,
    )
    from ..conversation.background_im_progress import background_delivery_context
    from ..conversation.runtime import _run_request

    request = _run_request(kwargs)
    thread = service.conversation_store.threads.require(claim.run['thread_id'])
    owner_thread, channel, target = resolve_delivery(agent, thread, request, '', '')
    context = background_delivery_context(agent, thread, channel=channel, target=target,
        owner_thread_id=owner_thread.thread_id, task_id=claim.run_id, request=request,
        idempotency_key=background_delivery_idempotency_key(request))
    dependencies = BackgroundDeliveryDependencies(agent, service.conversation_store, resolve_delivery_channels(agent),
        lambda _request: service.conversation_store.tasks.load(claim.run_id).status)
    # 成败只读本 run 已保存的目标执行事实；读不到按失败处理，宁可通知也不静默。
    outcome = target_outcome_for_run(service.repository.get_active_run(claim.run_id) or claim.run)
    succeeded = outcome is not None and outcome['status'] == 'succeeded'
    # 确定失败（含未确认）的一轮由监控提醒告知，本轮按内部结果收口，不把原始工具回执发进会话。
    told = outcome is not None and outcome['status'] == 'failed' and scheduled_failure_told_by_attention(agent, request)
    receipt = scheduled_direct_public_receipt(agent, request, succeeded=succeeded or told)
    internal_only = told or receipt is not None and receipt['notification_intent'] == 'internal_only'
    commit = record_background_response(dependencies, request, context, '' if internal_only else output, deliver=True,
        public_receipt=receipt, delivery_reason='tool_rule_result', local_transcript_only=scheduled_local_delivery(agent, request))
    return commit


@dataclass(frozen=True)
class _ExecutionDraft:
    origin: ConversationThread | None
    context: dict
    marker: dict | None = None
    reopened: ReopenedOrigin | None = None
    own_thread: dict | None = None


# LLM: 来源按原creator冻结；缺源只沿认证目标固定同一actor，旧work仍须双引用且queued未claim，owner/topic门不放宽。
# 函数用途: 入队前规范合法旧来源并冻结交付/宿主身份，原store记录迁移证明，只为isolated创建运行线程。
def prepare_execution(service, run: dict, *, now: float, admitted_job=None, page=None) -> dict | None:
    # 分片恢复在原变更锁内一次校验排队版本和事件代次，避免加锁前读两遍完整账本。
    if admitted_job is None and not service.repository.event_run_is_current(run):
        raise ValueError('事件订阅已停止或更新')
    queued_guard = {"expected_queued": run, "expected_job": admitted_job} if admitted_job is not None else {}
    execution = normalize_execution(run.get("execution"), allow_legacy_cwd=True)
    from ..conversation.models import ConversationThread
    from ..conversation.unbound_thread_store import ensure_unbound_thread
    from .thread_fallback import (
        own_thread_draft,
        reopened_draft,
        resolve_scheduler_execution_thread,
    )

    if run.get('thread_fallback'):
        if admitted_job is not None:
            store = service.repository._store_snapshot(readonly=True, include_clock=False)
            run = service.repository._queued_preparation_run(store, run["run_id"], run, admitted_job)
            if run is None:
                return None
        service.conversation_store.threads.require(run['thread_id'])
        return run

    # 昂贵的来源解析可以独占一片。续点只保留输入，原事务仍须核对排队记录、定义和事件代次。
    draft = page.after.preparation if page is not None else None
    original = service.conversation_store.threads.load(run['origin_thread_id']) if draft is None else draft.origin
    if draft is None and original is None and reports_to_chat(run):
        draft = reopened_draft(service, run, execution, admitted_job)
    if draft is None and original is None:
        identifier, marker = resolve_scheduler_execution_thread(service.conversation_store, run,
            owner_fields={'owner_id': service.repository.owner['id'],
                'owner_home': str(service.repository.quota_enforcer.owner_root)})
        origin = service.conversation_store.threads.require(identifier)
        context = {'origin_thread_id': identifier, 'origin_bindings': freeze_fallback_actor(service, run, marker),
            'defined_model_policy': execution['model_policy'], 'source_selection_revision': origin.model_selection_revision}
        from .delivery_policy import repository_delivery_targets
        context['delivery_target_threads'] = {row['binding_id']: row['thread_id']
            for row in repository_delivery_targets(service.repository)}
        draft = _ExecutionDraft(None, context, marker)
    elif draft is None:
        try:
            draft = own_thread_draft(service, run, _origin_draft(service, run, original, execution, admitted_job),
                                     admitted_job)
        except KeyError:
            draft = reopened_draft(service, run, execution, admitted_job)
    if page is not None:
        page.after.preparation = draft
        if page.expired():
            page.resume_phase = True
            return None
    origin, context, marker = draft.origin, draft.context, draft.marker
    if origin is None:
        return service.repository.prepare_thread_fallback(run['run_id'], context, marker, **queued_guard)
    if draft.reopened is not None:
        run = draft.reopened.publish(service.repository, run, context)
    else:
        migration = context.get('origin_migration')
        run = service.repository.prepare_run_context(
            str(run["run_id"]), context, origin_migration=migration, own_thread=draft.own_thread, **queued_guard,
        )
    if run is None or execution["mode"] != "isolated":
        return run
    identity = {"thread_kind": "scheduled", "scheduler_run_id": run["run_id"],
                "origin_thread_id": origin.thread_id, **scheduled_execution_metadata(service, run)}
    if run.get('event_source') is not None:
        identity['scheduler_event_source'] = run['event_source']
    seed = ConversationThread(
        thread_id=run["thread_id"], canonical_user_id=origin.canonical_user_id,
        owner_id=origin.owner_id, owner_home=origin.owner_home, title=run["name"],
        created_at=now, updated_at=now, cwd=origin.cwd,
        runtime_workspace_roots=origin.runtime_workspace_roots,
        model_profile_id="", metadata=identity,
    )
    migrate_queued_execution_origin(service, run, seed)
    ensure_unbound_thread(service.conversation_store.threads, seed, identity=identity)
    return run


def _origin_draft(service, run, original, execution, admitted_job):
    origin, migration = _execution_origin(service, run, original, job=admitted_job)
    context = {
        "origin_thread_id": origin.thread_id,
        "origin_bindings": _origin_bindings(service, {**run, 'origin_thread_id': origin.thread_id}, origin,
                                            job=admitted_job),
        "defined_model_policy": execution["model_policy"],
        "source_selection_revision": origin.model_selection_revision,
    }
    if (run.get("delivery") or {}).get("follow_latest_channel_session") is False and run["delivery"].get("targets"):
        from .delivery_policy import repository_delivery_targets
        selected = {spec.get("binding_id") for spec in run["delivery"]["targets"]}
        context["delivery_target_threads"] = {row["binding_id"]: row["thread_id"]
            for row in repository_delivery_targets(service.repository) if row["binding_id"] in selected}
    if migration is not None:
        context['origin_migration'] = migration
    return _ExecutionDraft(origin, context)


# LLM: 旧run/source/job须同一work，两份原引用指向同topic/creator且三线程owner/home均属原quota owner_root；不写或猜来源。
# 函数用途: 为旧合法委派计划生成显式old/new及引用证明，真正修改由原queued/context CAS一次完成。
def _execution_origin(service, run, original, *, job=None):
    from ..conversation.execution_threads import EXECUTION_ORIGIN_KEY, execution_origin_thread
    from ..runtime_errors import DataCorruptionError

    threads = service.conversation_store.threads
    if original.owner_id and original.owner_id != run['owner']['id']:
        raise KeyError('定时来源会话不可用')
    origin = execution_origin_thread(threads.require, original)
    if origin.thread_id == original.thread_id:
        return origin, None
    if job is None:
        job = service.repository.get_job(run['job_id'], include_deleted=True)
    plan = threads.require(job['thread_id'])
    source = execution_origin_thread(threads.require, plan)
    before, planned = original.metadata[EXECUTION_ORIGIN_KEY], plan.metadata.get(EXECUTION_ORIGIN_KEY)
    owner_home = service.repository.quota_enforcer.owner_root
    if (any(row.owner_id != run['owner']['id'] or row.owner_home != str(owner_home) for row in (original, plan, origin))
            or planned is None or source.thread_id != origin.thread_id or before['binding'] != planned['binding']
            or job['source_thread_id'] != original.thread_id or run['source_thread_id'] != original.thread_id
            or job['source_task_id'] != run['source_task_id']
            or run.get('creator') != {'channel': before['binding']['channel'], 'actor_id': before['binding']['actor_id']}):
        raise DataCorruptionError('定时运行与原计划来源不一致')
    return origin, {'schema_version': 'scheduler_origin_migration.v1', 'from_thread_id': original.thread_id,
        'to_thread_id': origin.thread_id, 'owner': run['owner'], 'owner_home': str(owner_home), 'source_task_id': run['source_task_id'],
        'plan_thread_id': plan.thread_id, 'source_reference': before, 'plan_reference': planned}


# LLM: 原 IM 计划来源与 run.creator 必须一致；关闭后台开关时也只冻结准确 creator，缺证据的旧记录不补最新成员。
# 函数用途: 将原布置者交给本次运行，不让群内后来的发送者替换通知或审批对象。
def _origin_bindings(service, run, origin, *, job=None):
    from ..conversation.execution_threads import EXECUTION_ORIGIN_KEY, execution_origin_thread
    from ..runtime_errors import DataCorruptionError

    if job is None:
        job = service.repository.get_job(run["job_id"], include_deleted=True)
    plan_thread = origin if origin.thread_id == job["thread_id"] else service.conversation_store.threads.require(job["thread_id"])
    reference = plan_thread.metadata.get(EXECUTION_ORIGIN_KEY)
    if reference is None:
        creator = run.get("creator")
        if isinstance(creator, dict) and set(creator) == {"channel", "actor_id"}:
            group = run["owner"]["kind"] == "group"
            selected = [asdict(replace(row, channel_user_id=creator["actor_id"])) for row in origin.channel_bindings
                if row.channel == creator["channel"] and (group or row.channel_user_id == creator["actor_id"])]
            if not selected:
                raise DataCorruptionError("定时运行创建人没有准确原通道来源")
            return selected
        return [asdict(binding) for binding in origin.channel_bindings]
    source = execution_origin_thread(service.conversation_store.threads.require, plan_thread)
    if source.thread_id != origin.thread_id:
        raise DataCorruptionError("定时运行与原计划来源不一致")
    frozen = reference["binding"]
    creator = run.get("creator")
    if isinstance(creator, dict) and creator.get("actor_id") and creator != {"channel": frozen["channel"], "actor_id": frozen["actor_id"]}:
        raise DataCorruptionError("定时运行创建人与原计划身份冲突")
    for binding in source.channel_bindings:
        if binding.channel == frozen["channel"] and (
                binding.channel_conversation_id == frozen["conversation_id"] if frozen["conversation_id"]
                else binding.channel_user_id == frozen["actor_id"]):
            return [asdict(replace(binding, channel_user_id=frozen["actor_id"],
                                  channel_conversation_id=frozen["conversation_id"]))]
    raise DataCorruptionError("定时计划来源绑定不可用")


# LLM: 只读当前任务精确 run，不信 wake 里的模型配置或正文；run/线程不匹配必须报错，不扩大到其他任务。
#   精确编号未命中时，定时续接派生编号（task_promotion 的 -continue-<8hex>[-visit-n]，多层派生不认）按原根同一规则
#   再查一次；原根只在同一执行线程才认，跨线程照旧不是本线程的定时身份，返回 None 不报错。
# 函数用途: 读取原活动运行；终态多目标只允许原wake冻结欠账定位策略，不恢复业务执行。
def execution_run(agent, request) -> dict | None:
    repository = getattr(agent, "scheduler_repository", None)
    task_id = str(getattr(request, "task_id", "") or "")
    if repository is None or not task_id:
        return None
    for run_id in dict.fromkeys((task_id, _canonical_scheduled_root(task_id))):
        # 模型、通知与来源只取运行身份和已冻结字段，心跳只更新租约时间。
        run = repository.get_active_run(run_id, include_clock=False)
        if run is None and run_id.startswith('srun_'):
            candidate = repository.effect_run(run_id)
            wake = getattr(request, 'wake_signal', None) or {}
            cached = (wake.get('metadata') or {}).get('owner_delivery')
            if candidate is not None and (candidate.get('event_source') is not None
                    or candidate.get('cancel_reason') == watchdog.RUN_BUDGET_CODE
                    or cached and (candidate.get('delivery') or {}).get('mode') in TARGET_DELIVERY_MODES):
                run = candidate
            elif cached:
                # P1-1：本轮已收口、投递仍 pending 时，同一唤醒重投冻结结果仍按原运行的来源线程与绑定核对，
                #   不退回执行线程或按渠道猜新会话。
                run = repository.pending_delivery_terminal(run_id)
        if run is not None:
            break
    if run is not None and str(run["thread_id"]) != request.thread_id:
        if run_id != task_id:
            return None
        raise ValueError("定时执行线程与任务不匹配")
    return run


def _scheduled_dependencies(agent, profile_id):
    """只在绑定前处理本地缺配置，绝不在模型或工具已经执行后重放整轮。"""
    from ..backends.base import UnconfiguredBackend
    from ..backends.errors import ModelNotConfiguredError
    from ..backends.factory import model_configuration_missing
    from ..settings.model_profiles import ModelProfileError, selected_model_config
    from ..settings.model_scope import prepare_model_dependencies

    def prepare(config):
        dependencies = prepare_model_dependencies(agent, config)
        if dependencies is not None and isinstance(dict(dependencies.values)['backend'], UnconfiguredBackend):
            raise ModelNotConfiguredError(profile_id=profile_id, message="监控模型尚未配置好。")
        return dependencies

    try:
        config = selected_model_config(agent, profile_id=profile_id)
        return config, prepare(config), False
    except (ModelProfileError, ModelNotConfiguredError) as error:
        # 不读部署后端，也不挑目录中的其他档案。默认档案仍走本人目录和共享授权。
        config = selected_model_config(agent)
        if model_configuration_missing(config.model_backend, config):
            raise ModelNotConfiguredError(profile_id=profile_id,
                profile_reason=getattr(error, 'reason', '') or getattr(error, 'profile_reason', ''),
                message="原模型不可用，也没有可用的默认模型。") from None
        dependencies = prepare(config)
        if dependencies is None:
            raise ModelNotConfiguredError(profile_id=profile_id, message="当前执行器无法绑定默认模型。") from None
        return config, dependencies, True


# LLM: 固定档案在每片开始解析，片内不消费原会话选模；继承策略的每请求安全点仍由 selection_refresh 唯一采用。
# 函数用途: 为后台执行绑定原模型依赖，并将模型选择来源与实际执行线程分开记录。
@contextmanager
def scheduled_model_scope(agent, thread, request, *, pre_script=False):
    from ..conversation.model_execution_scope import selected_model_scope
    from ..settings.model_scope import (
        ModelSelectionSnapshot,
        model_dependencies_scope,
        model_selection_snapshot,
    )
    from ..settings.thread_model_selection import _require_owner

    run = execution_run(agent, request)
    if run is None:
        with selected_model_scope(agent, thread_id=thread.thread_id):
            yield
        return
    policy = normalize_execution(run.get("execution"), allow_legacy_cwd=True)
    origin_id = str(run.get("origin_thread_id") or run["thread_id"])
    origin = agent.conversation_store.threads.load(origin_id)
    if origin is None:
        raise ValueError("定时模型来源会话不存在")
    _require_owner(agent, origin)
    profile_id = policy["profile_id"] if policy["model_policy"] == "fixed" else origin.model_profile_id
    config, dependencies, fallback = _scheduled_dependencies(agent, profile_id)
    if dependencies is None:
        if policy["model_policy"] == "fixed" or policy["mode"] == "isolated":
            raise ValueError("当前执行器不支持调度模型作用域")
        with selected_model_scope(agent, thread_id=thread.thread_id):
            yield
        return
    if fallback:
        profile_id = model_selection_snapshot(origin, config).resolved_profile_id
        if (not pre_script and run.get('status') == 'running' and run.get('claim_id')
                and run.get('model_fallback_profile_id') != profile_id):
            agent.scheduler_repository.record_model_fallback(run['run_id'], run['claim_id'], profile_id)
    if policy["model_policy"] == "fixed":
        selection = ModelSelectionSnapshot(
            thread.thread_id, profile_id, profile_id, int(run["job_version"]), 0, None, time.time(),
            selection_source="scheduler_fixed", scheduler_run_id=str(run["run_id"]),
        )
    else:
        selection = replace(model_selection_snapshot(origin, config), thread_id=thread.thread_id, profile_id=profile_id,
                            selection_thread_id=origin_id, selection_source="scheduler_inherit",
                            scheduler_run_id=str(run["run_id"]))
    with model_dependencies_scope(agent, replace(dependencies, selection=selection), thread_id=thread.thread_id, active=True):
        yield


# 直接执行与模型轮共用选模。没有可用模型时，纯脚本仍能运行，真正调用模型才报告失败。
# 函数用途: 为定时直接执行绑定 owner 的调度模型依赖，作用域随 monitor worker 的上下文副本一起生效。
@contextmanager
def scheduled_direct_model_scope(agent, service, claim, request):
    from ..backends.base import UnconfiguredBackend
    from ..backends.errors import ModelNotConfiguredError, ProviderConfigurationError
    from ..settings.model_scope import ModelScopeDependencies, model_dependencies_scope

    with ExitStack() as stack:
        try:
            thread = service.conversation_store.threads.require(claim.run['thread_id'])
            # 前置脚本有输出后才会进入模型轮，届时按实际采用的档案记账。
            stack.enter_context(scheduled_model_scope(agent, thread, request, pre_script=bool(claim.run.get('pre_script'))))
        except (ValueError, KeyError, ProviderConfigurationError) as exc:
            policy = claim.run.get('execution') if isinstance(claim.run.get('execution'), dict) else {}
            profile_id = str(policy.get('profile_id') or '')
            reason = str(getattr(exc, 'reason', '') or getattr(exc, 'profile_reason', '') or type(exc).__name__)
            error = ModelNotConfiguredError(profile_id=profile_id, profile_reason=reason, message=(
                '监控的模型来源不可用，本轮模型步骤未执行。请回复想用哪个模型继续。'))
            stack.enter_context(model_dependencies_scope(
                agent, ModelScopeDependencies(agent, (('backend', UnconfiguredBackend(error)),))))
        yield


# LLM: 两种定时执行模式都使用触发时冻结的绑定或明确通知接管引用；旧线程缺 owner 字段时只投影原 run 的准确 owner，不能回落管理员。
# 函数用途: 为后台路由器提供同通道最新继任投影；执行线程和冻结来源记录均不修改。
def delivery_thread(agent, thread, request, *, channel=""):
    from ..conversation.models import ChannelBinding

    run = execution_run(agent, request)
    if run is None:
        return thread
    context = run.get("execution_context") or {}
    follow = (run.get("delivery") or {}).get("follow_latest_channel_session", True)
    notification = run.get('notification_binding')
    if notification is not None:
        from .notification_binding import bound_notification_thread
        origin = bound_notification_thread(agent, notification, follow_latest_channel_session=follow)
        binding = notification['binding']
        selected = tuple(row for row in origin.channel_bindings if row.channel == binding['channel']
            and row.channel_user_id == binding['actor_id'] and row.channel_conversation_id == binding['conversation_id'])
        return replace(origin, channel_bindings=selected)
    if run.get('thread_fallback'):
        from .thread_fallback import fallback_delivery_thread
        return fallback_delivery_thread(agent, run, channel=channel)
    origin = agent.conversation_store.threads.load(str(context.get("origin_thread_id") or ""))
    if origin is None:
        raise KeyError("定时交付来源会话不存在")
    bindings = tuple(ChannelBinding(**item) for item in context.get("origin_bindings", ()))
    origin = _follow_delivery_origin(agent, origin, bindings, follow=follow, channel=channel)
    return replace(origin, channel_bindings=bindings, owner_id=origin.owner_id or str(run['owner']['id']))


# LLM: 仅原冻结三元组与/new范围相同才沿最多16跳的共享校验；其它通道仍留原线程，不能使用owner最近会话。
# 函数用途: 为origin投递选择同通道继任，不改定时任务的执行、creator或模型来源。
def _follow_delivery_origin(agent, origin, bindings, *, follow=True, channel=""):
    from ..conversation.store_threads import resolve_thread_successor_chain

    if not follow:
        return origin
    binding = next((row for row in bindings if row.channel == channel), None) if channel else next(iter(bindings), None)
    if binding is None:
        return origin
    return agent.conversation_store.threads.require(resolve_thread_successor_chain(agent.conversation_store, origin.thread_id, binding=binding))


# LLM: 普通请求保持原 route；所有定时执行只以冻结来源绑定调用原路由器，不能沿用 wake 中的错误目标。
# 函数用途: 将执行线程与交付会话分开，首次发送与冻结重投共用同一解析规则。
def resolve_delivery(agent, thread, request, channel: str, target: str):
    from ..conversation.background_routing import (
        BackgroundRouteDependencies,
        resolve_background_route,
    )

    if scheduled_local_delivery(agent, request):
        return thread, "internal", thread.thread_id
    origin = delivery_thread(agent, thread, request, channel=channel)
    if execution_run(agent, request) is None:
        return origin, channel, target
    channel, target = resolve_background_route(BackgroundRouteDependencies(
        load_thread=lambda _key: origin, owner_paths=lambda: (), owner_identity=lambda: ("", "")), origin.thread_id)
    return origin, channel, target


# LLM: 只读原冻结绑定/代次/目标；此快照不能替代运输前原begin CAS。admitted_completion仅用于已external_sent冻结回执补canonical，不授新发送。
# 函数用途: 核原来源后继或多线认证目标与事件代次；已发送目标只按原outbox补账，不授权任意目标。
def validate_delivery_origin(agent, request, context, *, admitted_completion=False) -> bool:
    run = execution_run(agent, request)
    if run is not None and not admitted_completion and (
            watchdog.budget_blocks_effect(run, time.time(), kind='delivery')
            or not agent.scheduler_repository.event_run_is_current(run)):
        return False
    if run is not None and scheduled_local_delivery(agent, request):
        return context.thread_id == run["thread_id"] and context.channel == "internal" and context.target == run["thread_id"]
    if run is None:
        return True
    follow = (run.get('delivery') or {}).get('follow_latest_channel_session', True)
    if (run.get('delivery') or {}).get('mode') in TARGET_DELIVERY_MODES:
        from .alert_delivery import validate_alert_delivery
        return validate_alert_delivery(agent, request, context, run, admitted_completion=admitted_completion)
    if run.get('notification_binding') is not None:
        from ..conversation.channels import binding_delivery_target
        from .notification_binding import bound_notification_thread
        try:
            notification = run['notification_binding']
            origin = bound_notification_thread(agent, notification, follow_latest_channel_session=follow)
            binding = notification['binding']
            return (context.thread_id == origin.thread_id and context.channel == binding['channel']
                and context.target == binding_delivery_target(binding['channel'], binding['actor_id'], binding['conversation_id'], group=False))
        except (ValueError, KeyError, OSError):
            return False
    frozen = run.get("execution_context") or {}
    origin_id = str(frozen.get("origin_thread_id") or "")
    store = agent.conversation_store
    origin = store.threads.load(origin_id)
    if origin is None or (origin.owner_id and origin.owner_id != run['owner']['id']):
        return False
    from ..conversation.models import ChannelBinding
    try:
        origin = _follow_delivery_origin(agent, origin, tuple(ChannelBinding(**row) for row in frozen.get("origin_bindings", ())),
            follow=follow, channel=context.channel)
    except (ValueError, KeyError):
        return False
    origin_id = origin.thread_id
    if context.thread_id != origin_id:
        return False
    for binding in frozen.get("origin_bindings", ()):
        if binding["channel"] != context.channel:
            continue
        from ..conversation.channels import binding_delivery_target

        expected_target = binding_delivery_target(binding['channel'], binding['channel_user_id'], binding['channel_conversation_id'],
            group='/groups/' in str(run['owner']['id']))
        if context.target != expected_target:
            return False
        current, error = store.threads.resolve_report(channel=binding["channel"],
            channel_conversation_id=binding["channel_conversation_id"], channel_user_id=binding["channel_user_id"])
        return error is None and current is not None and (current.thread_id == origin_id if follow else
            current.owner_id == origin.owner_id and current.owner_home == origin.owner_home)
    return context.channel in {"", "internal"} and context.target in {"", origin_id}


# LLM: 正常结果静默读取原run策略；原wake首次认证拒绝义务独立，仍须原来源和发送前资格门，不据正文取消或外发。
# 函数用途: 区分正常周期结果与必须由原用户处理的通知，local/none不吞掉准确宿主义务。
def scheduled_local_delivery(agent, request) -> bool:
    from ..conversation.required_user_action import required_notice
    from .delivery_policy import delivery_specs, normalize_delivery

    run = execution_run(agent, request)
    if run is not None and required_notice(agent, request) is not None:
        return False
    if run is None:
        return False
    policy = normalize_delivery(run.get("delivery"))
    return policy["mode"] in {"local", "none"} or policy["mode"] == "severity_routed" and not delivery_specs(policy, request)
